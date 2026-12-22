"""Space-only Qwen adapter; local SMGS ONNX services are unchanged."""
import json
import os
import threading
import logging
import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, StoppingCriteria, StoppingCriteriaList
from app.engine import ChatFailure

MODEL_ID = 'Qwen/Qwen3-4B-Instruct-2507'
REVISION = 'cdbee75f17c01a7cc42f958dc650907174af0554'
NARRATION_MODEL_ID = MODEL_ID
NARRATION_REVISION = REVISION
LOGGER = logging.getLogger(__name__)


def is_dedicated_gpu_runtime():
    if os.environ.get('SPACES_ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}:
        return False
    if os.environ.get('ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}:
        return False
    try:
        return torch.cuda.is_available()
    except Exception:
        return False


def is_zero_gpu_space():
    if os.environ.get('SPACES_ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}:
        return True
    if os.environ.get('ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}:
        return True
    # On HF ZeroGPU Spaces, SPACE_ID is set while CUDA is allocated lazily per @spaces.GPU call.
    return bool(os.environ.get('SPACE_ID')) and not is_dedicated_gpu_runtime()


def _select_cuda_dtype():
    override = os.environ.get('SMGS_TORCH_DTYPE', '').strip().lower()
    if override in {'bf16', 'bfloat16'}:
        return torch.bfloat16
    if override in {'fp16', 'float16'}:
        return torch.float16
    # ZeroGPU runs on NVIDIA H200 (Hopper), where BF16 is native for Qwen3-4B.
    if is_zero_gpu_space():
        return torch.bfloat16
    try:
        if torch.cuda.is_available() and torch.cuda.is_bf16_supported():
            return torch.bfloat16
    except Exception:
        pass
    return torch.float16


def _configure_cuda_perf():
    try:
        torch.backends.cuda.matmul.allow_tf32 = True
        torch.backends.cudnn.allow_tf32 = True
        torch.set_float32_matmul_precision('high')
        if hasattr(torch.backends.cuda, 'enable_flash_sdp'):
            torch.backends.cuda.enable_flash_sdp(True)
        if hasattr(torch.backends.cuda, 'enable_mem_efficient_sdp'):
            torch.backends.cuda.enable_mem_efficient_sdp(True)
    except Exception:
        pass


class JsonComplete(StoppingCriteria):
    def __init__(self, tokenizer, prompt_length, prefix, brace_ids=None):
        self.tokenizer, self.prompt_length, self.prefix = tokenizer, prompt_length, prefix
        self.brace_ids = brace_ids

    def __call__(self, input_ids, scores, **kwargs):
        if self.brace_ids is not None and int(input_ids[0, -1]) not in self.brace_ids:
            return False
        text = self.prefix + self.tokenizer.decode(input_ids[0, self.prompt_length:], skip_special_tokens=True).strip()
        try:
            return isinstance(json.loads(text), dict)
        except ValueError:
            return False


class TorchQuizEngine:
    draft_budget_seconds = 26 if is_zero_gpu_space() else 80

    def __init__(self, model_id=MODEL_ID, revision=REVISION):
        default_device = 'cuda' if (is_zero_gpu_space() or is_dedicated_gpu_runtime()) else 'cpu'
        self.device = os.environ.get('SMGS_DEVICE', default_device)
        if self.device not in {'cuda', 'cpu'}:
            raise ValueError('Unsupported SMGS_DEVICE')
        self.draft_budget_seconds = 26 if is_zero_gpu_space() else 80
        cpu_threads = max(1, min(int(os.environ.get('SMGS_CPU_THREADS', min(max(os.cpu_count() or 2, 2), 8))), 8))
        torch.set_num_threads(cpu_threads)
        self.dtype = _select_cuda_dtype() if self.device == 'cuda' else torch.float32
        self.attn_implementation = 'sdpa' if self.device == 'cuda' else 'eager'
        self.gpu_name = None
        if self.device == 'cuda':
            _configure_cuda_perf()
            if is_dedicated_gpu_runtime():
                try:
                    self.gpu_name = torch.cuda.get_device_name(0)
                except Exception:
                    self.gpu_name = 'CUDA GPU'
            elif is_zero_gpu_space():
                self.gpu_name = 'HF ZeroGPU'
        self.tokenizer = AutoTokenizer.from_pretrained(model_id, revision=revision, trust_remote_code=False)
        self._brace_ids = {
            token_id for token, token_id in self.tokenizer.get_vocab().items()
            if '}' in token or '}' in self.tokenizer.decode([token_id], skip_special_tokens=False)
        }
        load_kwargs = {
            'revision': revision,
            'trust_remote_code': False,
            'dtype': self.dtype,
            'low_cpu_mem_usage': True,
        }
        if self.device == 'cuda':
            load_kwargs['attn_implementation'] = self.attn_implementation
        try:
            self.model = AutoModelForCausalLM.from_pretrained(model_id, **load_kwargs).to(self.device).eval()
        except TypeError:
            load_kwargs.pop('attn_implementation', None)
            self.attn_implementation = 'default'
            self.model = AutoModelForCausalLM.from_pretrained(model_id, **load_kwargs).to(self.device).eval()
        if is_dedicated_gpu_runtime() and os.environ.get('SMGS_TORCH_COMPILE', '').strip().lower() in {'1', 'true', 'yes'}:
            try:
                self.model = torch.compile(self.model, mode='reduce-overhead')
                LOGGER.info('Compiled CUDA model with torch.compile(mode=reduce-overhead)')
            except Exception as error:
                LOGGER.warning('Skipping torch.compile: %s', type(error).__name__)
        self.lock = threading.Lock()

    def generate_json(self, prompt, validator, *, max_new_tokens=None, prefix='', deadline_seconds=None,
            temperature=0.0, seed=None, min_new_tokens=0, repetition_penalty=1):
        inputs = self.tokenizer(prompt, return_tensors='pt', add_special_tokens=False)
        length = inputs['input_ids'].shape[1]
        # The model supports a much larger context than the old 2k hard cap.
        # Keep a conservative 4k budget so ordinary approved artifact records fit
        # without turning long, multi-question prompts into slow GPU/CPU requests.
        if length > 4096:
            raise ChatFailure('Tư liệu và chỉ dẫn vượt giới hạn 4.096 token. Hãy rút gọn tư liệu hoặc câu hỏi đã có.', 422)
        inputs = {name: value.to(self.device, non_blocking=self.device == 'cuda') for name, value in inputs.items()}
        sampling = temperature > 0
        devices = [torch.cuda.current_device()] if self.device == 'cuda' else []
        token_cap = min(max_new_tokens or 350, 1280)
        expect_json = bool(prefix.lstrip().startswith('{'))
        gen_kwargs = {
            'do_sample': sampling,
            'temperature': temperature if sampling else None,
            'top_p': 0.9 if sampling else None,
            'top_k': 40 if sampling else None,
            'max_new_tokens': token_cap,
            'min_new_tokens': min(min_new_tokens, token_cap),
            'repetition_penalty': repetition_penalty,
            'use_cache': True,
            'max_time': min(deadline_seconds or self.draft_budget_seconds, 110),
            'pad_token_id': self.tokenizer.eos_token_id,
        }
        if expect_json:
            gen_kwargs['stopping_criteria'] = StoppingCriteriaList(
                [JsonComplete(self.tokenizer, length, prefix, self._brace_ids)]
            )
        output = None
        try:
            with torch.inference_mode(), torch.random.fork_rng(devices=devices):
                if seed is not None:
                    torch.manual_seed(seed)
                output = self.model.generate(**inputs, **gen_kwargs)
            text = prefix + self.tokenizer.decode(output[0, length:], skip_special_tokens=True).strip()
            generated = output.shape[1] - length
        except RuntimeError as error:
            if self.device == 'cuda' and ('out of memory' in str(error).casefold() or 'cuda' in str(error).casefold()):
                LOGGER.warning('CUDA runtime/OOM failure type=%s inputTokens=%d', type(error).__name__, length)
                try:
                    torch.cuda.empty_cache()
                except Exception:
                    pass
                failure = ChatFailure('GPU tạm tràn bộ nhớ. Hệ thống đang chuyển sang chế độ dự phòng.', 503)
                failure.code = 'GPU_OOM'
                raise failure from error
            raise
        finally:
            del inputs
            if output is not None:
                del output
        # The shared SMGS validator rejects incomplete JSON, fabricated numbers and unsupported answers.
        try:
            return validator(text)
        except ChatFailure as error:
            code = getattr(error, 'code', 'invalid_draft')
            if code == 'invalid_json' and generated >= token_cap:
                code = 'output_token_limit'
                error.code = code
            LOGGER.warning('Draft rejected code=%s generatedTokens=%d outputChars=%d', code, generated, len(text))
            raise
