"""HF-only PyTorch adapter using the shared grounded-answer prompt and evidence guard."""
import json
import os
import threading

import torch
from transformers import AutoModelForCausalLM, AutoTokenizer, StoppingCriteria, StoppingCriteriaList

from app.engine import ChatFailure, ground_answer, make_prompt, parse_answer

MODEL_ID = 'Qwen/Qwen2.5-3B-Instruct'
REVISION = 'aa8e72537993ba99e69dfaafa59ed015b17504d1'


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
    return bool(os.environ.get('SPACE_ID')) and not is_dedicated_gpu_runtime()


def _select_cuda_dtype():
    if is_zero_gpu_space():
        return torch.bfloat16
    try:
        if torch.cuda.is_available() and torch.cuda.is_bf16_supported():
            return torch.bfloat16
    except Exception:
        pass
    return torch.float16


class JsonComplete(StoppingCriteria):
    def __init__(self, tokenizer, prompt_length, brace_ids=None):
        self.tokenizer, self.prompt_length, self.brace_ids = tokenizer, prompt_length, brace_ids

    def __call__(self, input_ids, scores, **kwargs):
        if self.brace_ids is not None and int(input_ids[0, -1]) not in self.brace_ids:
            return False
        text = self.tokenizer.decode(input_ids[0, self.prompt_length:], skip_special_tokens=True).strip()
        try:
            value = json.loads(text)
        except ValueError:
            return False
        return isinstance(value, dict) and set(value) == {'answer', 'supported', 'evidence'}


class TorchGuideEngine:
    def __init__(self):
        default_device = 'cuda' if (is_zero_gpu_space() or is_dedicated_gpu_runtime()) else 'cpu'
        self.device = os.environ.get('SMGS_DEVICE', default_device)
        if self.device not in {'cuda', 'cpu'}:
            raise ValueError('Unsupported SMGS_DEVICE')
        torch.set_num_threads(max(1, min(os.cpu_count() or 2, 6)))
        self.dtype = _select_cuda_dtype() if self.device == 'cuda' else torch.bfloat16
        self.attn_implementation = 'sdpa' if self.device == 'cuda' else 'eager'
        self.gpu_name = None
        if self.device == 'cuda':
            if is_dedicated_gpu_runtime():
                try:
                    self.gpu_name = torch.cuda.get_device_name(0)
                except Exception:
                    self.gpu_name = 'CUDA GPU'
            elif is_zero_gpu_space():
                self.gpu_name = 'HF ZeroGPU'
            try:
                torch.backends.cuda.matmul.allow_tf32 = True
                torch.backends.cudnn.allow_tf32 = True
                torch.set_float32_matmul_precision('high')
            except Exception:
                pass
        self.tokenizer = AutoTokenizer.from_pretrained(MODEL_ID, revision=REVISION, trust_remote_code=False)
        self._brace_ids = {
            token_id for token, token_id in self.tokenizer.get_vocab().items()
            if '}' in token or '}' in self.tokenizer.decode([token_id], skip_special_tokens=False)
        }
        load_kwargs = {
            'revision': REVISION,
            'trust_remote_code': False,
            'dtype': self.dtype,
            'low_cpu_mem_usage': True,
        }
        if self.device == 'cuda':
            load_kwargs['attn_implementation'] = self.attn_implementation
        try:
            self.model = AutoModelForCausalLM.from_pretrained(MODEL_ID, **load_kwargs).to(self.device).eval()
        except TypeError:
            load_kwargs.pop('attn_implementation', None)
            self.attn_implementation = 'default'
            self.model = AutoModelForCausalLM.from_pretrained(MODEL_ID, **load_kwargs).to(self.device).eval()
        self.lock = threading.Lock()
        self.deadline_seconds = 45
        self.max_input_tokens = 4096

    def answer(self, context, question, history):
        if not self.lock.acquire(timeout=0.5):
            raise ChatFailure('Trợ lý đang xử lý câu hỏi khác. Vui lòng thử lại.', 503)
        try:
            inputs = self.tokenizer(make_prompt(context, question, history, require_evidence=True), return_tensors='pt', add_special_tokens=False)
            length = inputs['input_ids'].shape[1]
            if length > self.max_input_tokens:
                raise ChatFailure('Tư liệu và lịch sử hội thoại vượt giới hạn 4.096 token. Hãy rút gọn tư liệu hoặc bắt đầu cuộc trò chuyện mới.', 422)
            inputs = {key: value.to(self.device, non_blocking=self.device == 'cuda') for key, value in inputs.items()}
            with torch.inference_mode():
                output = self.model.generate(
                    **inputs, do_sample=False, use_cache=True, max_new_tokens=384, max_time=self.deadline_seconds,
                    pad_token_id=self.tokenizer.eos_token_id,
                    stopping_criteria=StoppingCriteriaList([JsonComplete(self.tokenizer, length, self._brace_ids)]),
                )
            text = self.tokenizer.decode(output[0, length:], skip_special_tokens=True).strip()
            return ground_answer(parse_answer(text), context, question, require_evidence=True)
        finally:
            self.lock.release()
