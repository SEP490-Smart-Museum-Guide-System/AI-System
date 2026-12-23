"""Gradio ZeroGPU quiz/narration studio + authenticated REST bridge for BE."""
import json
import asyncio
import logging
import os
import secrets
import time
from typing import Literal
import spaces  # Must initialize ZeroGPU before loading the PyTorch model.
import gradio as gr
from fastapi import FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from app.engine import ChatFailure
from app.studio import generate_draft
from pytorch_engine import TorchQuizEngine, MODEL_ID, NARRATION_MODEL_ID, NARRATION_REVISION
from quiz_set import generate_quiz_set
from hf_queue import queued_result
from cpu_studio import CpuStudio
from vi_en_translator import ViEnTranslator

LOGGER = logging.getLogger(__name__)
ENGINE = TorchQuizEngine()  # CUDA placement at module scope, per ZeroGPU guidance.
NARRATION_ENGINE = ENGINE  # Quiz and narration share the same pinned 4B model instance.
TRANSLATOR = ViEnTranslator()
CPU_STUDIO = CpuStudio(translator=TRANSLATOR)
KEY = os.environ.get('AI_CHAT_SERVICE_KEY', '')
DIFFICULTIES = ['easy', 'medium', 'hard']
PORT = int(os.environ.get('GRADIO_SERVER_PORT', os.environ.get('PORT', '7860')))
IS_ZERO_GPU = (
    os.environ.get('SPACES_ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}
    or os.environ.get('ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}
    or getattr(ENGINE, 'gpu_name', None) == 'HF ZeroGPU'
)
DEDICATED_GPU = (not IS_ZERO_GPU) and getattr(ENGINE, 'device', 'cpu') == 'cuda' and bool(getattr(ENGINE, 'gpu_name', None))
# ZeroGPU reserves quota upfront by declared duration; tight windows on RTX PRO 6000 Blackwell
# get higher queue priority and fit more calls inside the free daily quota without falling back to CPU.
NARRATION_GPU_DURATION = max(20, min(int(os.environ.get('SMGS_GPU_NARRATION_DURATION', '30')), 240))
QUIZ_SINGLE_GPU_DURATION = max(15, min(int(os.environ.get('SMGS_GPU_QUIZ_SINGLE_DURATION', '25')), 240))
QUIZ_BATCH_GPU_DURATION = max(35, min(int(os.environ.get('SMGS_GPU_QUIZ_BATCH_DURATION', '60')), 240))
GPU_INFRA_FALLBACK_CODES = {
    'HF_GPU_QUOTA',
    'HF_GPU_DURATION',
    'HF_GPU_UNAVAILABLE',
    'HF_QUEUE_TIMEOUT',
    'HF_QUEUE_PROTOCOL',
    'HF_QUEUE_INCOMPLETE',
    'GPU_OOM',
    'GPU_WORKER_ERROR',
}
REQUEST_TOTAL_BUDGET_SECONDS = 220
QUEUE_WAIT_TIMEOUT_SECONDS = max(5, min(int(os.environ.get('SMGS_QUEUE_WAIT_TIMEOUT', '15')), 60))
_ON_HF_SPACE = bool(os.environ.get('SPACE_ID'))
ZEROGPU_QUOTA_COOLDOWN_SECONDS = max(0, int(os.environ.get('SMGS_ZEROGPU_QUOTA_COOLDOWN_SECONDS', '180' if _ON_HF_SPACE else '0')))
ZEROGPU_FAIL_COOLDOWN_SECONDS = max(0, int(os.environ.get('SMGS_ZEROGPU_FAIL_COOLDOWN_SECONDS', '60' if _ON_HF_SPACE else '0')))
PREWARM_TRANSLATOR = os.environ.get('SMGS_PREWARM_TRANSLATOR', '1' if _ON_HF_SPACE else '0').strip().lower() in {'1', 'true', 'yes'}
_ZEROGPU_COOLDOWN_UNTIL = 0.0


def _zerogpu_cooldown_remaining():
    return max(0.0, _ZEROGPU_COOLDOWN_UNTIL - time.monotonic())


def _trip_zerogpu_cooldown(error_code):
    global _ZEROGPU_COOLDOWN_UNTIL
    seconds = ZEROGPU_QUOTA_COOLDOWN_SECONDS if error_code == 'HF_GPU_QUOTA' else ZEROGPU_FAIL_COOLDOWN_SECONDS
    if seconds > 0:
        _ZEROGPU_COOLDOWN_UNTIL = max(_ZEROGPU_COOLDOWN_UNTIL, time.monotonic() + seconds)
        LOGGER.warning('ZeroGPU cooldown active seconds=%d code=%s', seconds, error_code)


def reset_zerogpu_cooldown():
    global _ZEROGPU_COOLDOWN_UNTIL
    _ZEROGPU_COOLDOWN_UNTIL = 0.0


INTERNAL_PROMPT_MARKERS = (
    'TARGET_EVIDENCE', 'ANSWER_HINT', 'DISTRACTOR_CHOICES',
    'EXPECTED_ANSWER', 'QUESTION_HINT', 'EXCLUDED', 'JSON',
)
PUBLIC_DRAFT_REJECTED_MESSAGE = 'AI chưa tạo thêm được câu hỏi bám sát đoạn tư liệu hiện có. Hãy bổ sung thêm chi tiết lịch sử hoặc bấm Tạo tiếp.'


def _public_error_detail(error):
    text = str(error or '').strip()
    if not text or any(marker in text for marker in INTERNAL_PROMPT_MARKERS):
        return PUBLIC_DRAFT_REJECTED_MESSAGE
    return text


def _chat_failure_code(error, default='MODEL_DRAFT_REJECTED'):
    status = getattr(error, 'status', 502)
    # Any 502 ChatFailure/CandidateFailure (grounding, wrong_topic, schema, duplicate)
    # MUST emit MODEL_DRAFT_REJECTED so Backend treats it as a non-retryable 422
    # instead of re-running the entire heavy request 3 times as a transient 502.
    if status == 502:
        return 'MODEL_DRAFT_REJECTED'
    explicit = getattr(error, 'code', None)
    if explicit:
        return explicit
    if status == 504:
        return 'HF_QUEUE_TIMEOUT'
    if status == 429:
        return 'HF_GPU_QUOTA'
    if status == 503:
        return 'GPU_WORKER_ERROR'
    if status == 422:
        return 'INVALID_INPUT'
    return default


def checked(name, source, difficulty, excluded_json='[]'):
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 300:
        raise ValueError('Nhập tên hiện vật từ 1 đến 300 ký tự.')
    if not isinstance(source, str) or not 20 <= len(source.strip()) <= 12000:
        raise ValueError('Nhập tư liệu từ 20 đến 12.000 ký tự.')
    if difficulty not in DIFFICULTIES: raise ValueError('Mức độ không hợp lệ.')
    try: excluded = json.loads(excluded_json)
    except (ValueError, TypeError) as error: raise ValueError('Danh sách câu hỏi đã có phải là JSON array.') from error
    if not isinstance(excluded, list) or len(excluded) > 5 or any(not isinstance(q,str) or not q.strip() or len(q)>1000 for q in excluded):
        raise ValueError('Danh sách có tối đa 5 câu hỏi, mỗi câu 1–1000 ký tự.')
    return name.strip(), source.strip(), difficulty, excluded


@spaces.GPU(duration=lambda name, source, difficulty, excluded, count, language='vi', source_questions=None: QUIZ_SINGLE_GPU_DURATION if count == 1 else QUIZ_BATCH_GPU_DURATION)
def gpu_quiz(name, source, difficulty, excluded, count, language='vi', source_questions=None):
    try:
        budget = (QUIZ_SINGLE_GPU_DURATION - 5) if count == 1 else (QUIZ_BATCH_GPU_DURATION - 10)
        return generate_quiz_set(ENGINE, name, source, difficulty, excluded, count,
                                 language=language, source_questions=source_questions,
                                 translator=TRANSLATOR,
                                 budget_seconds=budget)
    except ChatFailure as error:
        # Convert inside the worker: ZeroGPU otherwise discards custom error text.
        raise gr.Error(str(error)) from error
    except gr.Error:
        raise
    except Exception as error:
        LOGGER.warning('GPU quiz worker error: %s', type(error).__name__)
        raise gr.Error('GPU worker gặp sự cố tạm thời (GPU_WORKER_ERROR).') from error


def submit(name, source, difficulty, excluded_json='[]', count=5, language='vi', source_questions_json='[]'):
    try:
        name, source, difficulty, excluded = checked(name, source, difficulty, excluded_json)
        if type(count) is not int or count not in (1, 3, 5):
            raise ValueError('Chọn bộ 1, 3 hoặc 5 câu hỏi.')
        try:
            source_questions = json.loads(source_questions_json or '[]')
        except (ValueError, TypeError) as error:
            raise ValueError('Danh sách câu hỏi nguồn phải là JSON array.') from error
        if not isinstance(source_questions, list) or len(source_questions) > 5:
            raise ValueError('Danh sách câu hỏi nguồn tối đa 5 câu.')
        return gpu_quiz(name, source, difficulty, excluded, count, language, source_questions)
    except gr.Error:
        raise
    except (ValueError, ChatFailure) as error:
        raise gr.Error(str(error)) from error


@spaces.GPU(duration=NARRATION_GPU_DURATION)
def gpu_narration(payload):
    try:
        request = QuizPayload.model_validate(payload)
        return {'ok': True, 'result': generate_draft(NARRATION_ENGINE, request)}
    except ChatFailure as error:
        return {'ok': False, 'error': {'status': error.status, 'detail': _public_error_detail(error),
                                      'code': _chat_failure_code(error)}}
    except Exception as error:
        LOGGER.warning('GPU narration worker error: %s', type(error).__name__)
        return {'ok': False, 'error': {'status': 503, 'detail': 'GPU worker gặp sự cố tạm thời.',
                                      'code': 'GPU_WORKER_ERROR'}}


def submit_narration(name, source, audience='general', tone='vivid', language='vi'):
    try:
        request = QuizPayload(artifactId=1, artifactName=name, sourceText=source,
                              mode='narration', audience=audience, tone=tone, languageCode=language)
    except ValueError as error:
        raise gr.Error('Kiểm tra tên hiện vật, tư liệu và phong cách thuyết minh.') from error
    return gpu_narration(request.model_dump())


demo = gr.Interface(fn=submit,
    inputs=[gr.Textbox(label='Tên hiện vật', value='Bình gốm DEMO', max_length=300),
        gr.Textbox(label='Tư liệu hiện vật đã kiểm duyệt', lines=7, max_length=12000,
            value='Bình gốm được dùng để đựng nước. Chất liệu là đất nung. Miệng bình loe rộng. Thân bình có hoa văn khắc chìm. Bình được làm bằng kỹ thuật bàn xoay. Đây là tư liệu giả lập để kiểm thử phần mềm, không phải hồ sơ hiện vật thật.'),
        gr.Dropdown(DIFFICULTIES, value='easy', label='Mức độ'),
        gr.Textbox(label='Câu hỏi đã có (JSON array, tùy chọn)', value='[]', max_length=6000),
        gr.Dropdown([1, 3, 5], value=5, label='Số lượng câu hỏi'),
        gr.Dropdown(['vi', 'en'], value='vi', label='Ngôn ngữ bản nháp'),
        gr.Textbox(label='Câu hỏi nguồn để dịch (JSON array, nội bộ)', value='[]', visible=False, max_length=20000)],
    outputs=gr.JSON(label='Bộ quiz nháp — kiểm tra số câu, đáp án và nguồn trước khi lưu'),
    title='SMGS · Quiz và thuyết minh từ tư liệu hiện vật',
    description='Mặc định tạo bộ 5 câu trắc nghiệm tiếng Việt, mỗi câu theo một dữ kiện riêng. AI soạn câu hỏi; đáp án và trích dẫn bám nguồn. Với dữ kiện nhận diện được, lựa chọn nhiễu lấy từ danh sách tiếng Việt có kiểm soát. Kết quả cần người duyệt. Cả bộ dùng một lượt cấp GPU; nếu thiếu câu sẽ ghi complete=false. Chỉ dán tư liệu được phép công khai; ZeroGPU có quota và hàng đợi.',
    submit_btn='Tạo bộ câu hỏi',
    flagging_mode='never', api_name='tao_quiz', concurrency_limit=1)

with demo:
    with gr.Accordion('Soạn thuyết minh từ tư liệu', open=False):
        narration_name = gr.Textbox(label='Tên hiện vật', value='Bình gốm DEMO', max_length=300)
        narration_source = gr.Textbox(label='Tư liệu thuyết minh', lines=6, max_length=12000)
        narration_audience = gr.Dropdown(['children', 'general', 'scholar'], value='general', label='Đối tượng')
        narration_tone = gr.Dropdown(['vivid', 'inspiring', 'academic'], value='vivid', label='Phong cách')
        narration_language = gr.Dropdown(['vi', 'en'], value='vi', label='Ngôn ngữ bản nháp')
        narration_result = gr.JSON(label='Bản nháp có trích dẫn — cần người duyệt')
        gr.Button('Soạn thuyết minh').click(submit_narration,
            [narration_name, narration_source, narration_audience, narration_tone, narration_language], narration_result,
            api_name='soan_thuyet_minh', concurrency_limit=1)
demo.queue(max_size=8, default_concurrency_limit=1)
api = FastAPI(title='SMGS Gradio quiz bridge')


@api.get('/ready')
def ready():
    runtime_mode = 'dedicated-gpu' if DEDICATED_GPU else ('zerogpu' if IS_ZERO_GPU else 'cpu')
    return {'status': 'ok', 'model_ready': True, 'model': f'{MODEL_ID.rsplit("/", 1)[-1]} / PyTorch',
        'device': ENGINE.device, 'runtime_mode': runtime_mode,
        'gpu_name': getattr(ENGINE, 'gpu_name', None),
        'dtype': str(getattr(ENGINE, 'dtype', '')).replace('torch.', '') or None,
        'attn_implementation': getattr(ENGINE, 'attn_implementation', None),
        'studio_modes': ['quiz', 'narration'],
        'cpu_fallback_enabled': not DEDICATED_GPU, 'cpu_model_loaded': CPU_STUDIO.ready,
        'zerogpu_cooldown_remaining_seconds': round(_zerogpu_cooldown_remaining(), 1),
        'translator_model': TRANSLATOR.model_id, 'translator_ready': TRANSLATOR.ready,
        'narration_model': NARRATION_MODEL_ID,
        'note': 'Dedicated GPU active — direct CUDA inference.' if DEDICATED_GPU else 'Readiness does not guarantee available ZeroGPU quota.'}


class QuizPayload(BaseModel):
    languageCode: Literal['vi', 'en'] = 'vi'
    model_config = ConfigDict(extra='forbid')
    artifactId: int = Field(gt=0)
    artifactName: str = Field(min_length=1, max_length=300)
    sourceText: str = Field(min_length=20, max_length=12000)
    mode: Literal['quiz', 'narration'] = 'quiz'
    difficulty: Literal['easy', 'medium', 'hard'] = 'medium'
    audience: Literal['children', 'general', 'scholar'] = 'general'
    tone: Literal['vivid', 'inspiring', 'academic'] = 'vivid'
    excludeQuestions: list[str] = Field(default_factory=list, max_length=5)
    sourceQuestions: list[dict] = Field(default_factory=list, max_length=5)
    sourceTitle: str | None = Field(default=None, max_length=200)
    sourceNarration: str | None = Field(default=None, max_length=3500)
    count: Literal[1] = 1  # BE includes count on single quiz and narration requests.


class QuizSetPayload(QuizPayload):
    count: Literal[1, 3, 5] = 5


async def queued_quiz(body, x_service_key, count, ip_token=''):
    if not KEY: raise HTTPException(503, 'Chưa cấu hình AI_CHAT_SERVICE_KEY trong Secrets.')
    if not secrets.compare_digest(x_service_key.encode(), KEY.encode()): raise HTTPException(401, 'Service key không hợp lệ.')
    if body.mode != 'quiz': raise HTTPException(422, 'Space này chỉ triển khai mode quiz.')
    try: name, source, difficulty, excluded = checked(body.artifactName, body.sourceText, body.difficulty, json.dumps(body.excludeQuestions))
    except ValueError as error: raise HTTPException(422, str(error)) from error
    gpu_duration = QUIZ_SINGLE_GPU_DURATION if count == 1 else QUIZ_BATCH_GPU_DURATION
    return await queued_result(PORT, 'tao_quiz', [
        name, source, difficulty, json.dumps(excluded, ensure_ascii=False), count, body.languageCode,
        json.dumps(body.sourceQuestions, ensure_ascii=False),
    ], ip_token, timeout=max(45, gpu_duration + 20), queue_wait_timeout=QUEUE_WAIT_TIMEOUT_SECONDS)


async def queued_narration(body, x_service_key, ip_token=''):
    if not KEY: raise HTTPException(503, 'Chưa cấu hình AI_CHAT_SERVICE_KEY trong Secrets.')
    if not secrets.compare_digest(x_service_key.encode(), KEY.encode()):
        raise HTTPException(401, 'Service key không hợp lệ.')
    result = await queued_result(
        PORT,
        'soan_thuyet_minh',
        [body.artifactName, body.sourceText, body.audience, body.tone, body.languageCode],
        ip_token,
        timeout=max(45, NARRATION_GPU_DURATION + 20),
        queue_wait_timeout=QUEUE_WAIT_TIMEOUT_SECONDS,
    )
    if result.get('ok') is True:
        return result['result']
    error = result.get('error', {})
    raise HTTPException(error.get('status', 503), error.get('detail', 'Chưa tạo được thuyết minh.'),
                        headers={'X-AI-Error-Code': error.get('code', 'MODEL_DRAFT_REJECTED')})


async def translate_quiz_on_cpu(body, response, count):
    result = await asyncio.to_thread(
        TRANSLATOR.translate_quiz_set,
        body.artifactName.strip(),
        body.sourceText.strip(),
        body.sourceQuestions,
        body.excludeQuestions,
        count,
    )
    response.headers['X-AI-Runtime'] = 'cpu-translator'
    return result


async def translate_narration_on_cpu(body, response):
    result = await asyncio.to_thread(
        TRANSLATOR.translate_narration,
        body.artifactName.strip(),
        body.sourceText.strip(),
        source_title=body.sourceTitle,
        source_narration=body.sourceNarration,
    )
    response.headers['X-AI-Runtime'] = 'cpu-translator'
    return result


async def direct_dedicated_gpu_narration(body, response):
    try:
        result = await asyncio.to_thread(generate_draft, NARRATION_ENGINE, body)
    except ChatFailure as error:
        raise HTTPException(error.status, _public_error_detail(error),
                            headers={'X-AI-Error-Code': _chat_failure_code(error)}) from error
    response.headers['X-AI-Runtime'] = 'dedicated-gpu'
    return result


async def direct_dedicated_gpu_quiz(body, response, count):
    try:
        name, source, difficulty, excluded = checked(
            body.artifactName, body.sourceText, body.difficulty, json.dumps(body.excludeQuestions)
        )
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    try:
        budget = (QUIZ_SINGLE_GPU_DURATION - 5) if count == 1 else (QUIZ_BATCH_GPU_DURATION - 10)
        result = await asyncio.to_thread(
            generate_quiz_set, ENGINE, name, source, difficulty, excluded, count,
            language=body.languageCode, source_questions=body.sourceQuestions,
            translator=TRANSLATOR, budget_seconds=budget,
        )
    except ChatFailure as error:
        raise HTTPException(error.status, _public_error_detail(error),
                            headers={'X-AI-Error-Code': _chat_failure_code(error)}) from error
    response.headers['X-AI-Runtime'] = 'dedicated-gpu'
    return result


@api.post('/api/v1/studio/drafts')
async def rest_quiz(body: QuizPayload, request: Request, response: Response, x_service_key: str = Header(default='')):
    request_started = time.monotonic()
    if not KEY or not secrets.compare_digest(x_service_key.encode(), KEY.encode()):
        raise HTTPException(401, 'Service key không hợp lệ.')
    if PREWARM_TRANSLATOR and body.languageCode == 'vi':
        TRANSLATOR.warm_async()
    if body.mode == 'quiz' and body.languageCode == 'en' and body.sourceQuestions:
        try:
            translated = await translate_quiz_on_cpu(body, response, 1)
            if translated.get('generatedCount') == 1 and translated.get('complete'):
                return translated['questions'][0]
        except Exception as error:
            LOGGER.warning('CPU VI->EN single translator fallback: %s', type(error).__name__)
    if body.mode == 'narration' and body.languageCode == 'en':
        try:
            return await translate_narration_on_cpu(body, response)
        except Exception as error:
            LOGGER.warning('CPU VI->EN narration translator fallback: %s', type(error).__name__)
    if request.headers.get('x-ai-runtime-preference') == 'cpu':
        return await cpu_draft(body, response)
    if DEDICATED_GPU:
        if body.mode == 'narration':
            return await direct_dedicated_gpu_narration(body, response)
        result = await direct_dedicated_gpu_quiz(body, response, 1)
        if result.get('generatedCount') != 1 or not result.get('complete'):
            raise HTTPException(502, 'Chưa nhận được một câu hỏi hợp lệ.',
                                headers={'X-AI-Error-Code': 'MODEL_DRAFT_REJECTED'})
        return result['questions'][0]
    if _zerogpu_cooldown_remaining() > 0:
        return await cpu_draft(body, response, budget_seconds=REQUEST_TOTAL_BUDGET_SECONDS)
    try:
        if body.mode == 'narration':
            result = await queued_narration(body, x_service_key, request.headers.get('x-ip-token', ''))
            response.headers['X-AI-Runtime'] = 'zerogpu'
            return result
        result = await queued_quiz(body, x_service_key, 1, request.headers.get('x-ip-token', ''))
        if result.get('generatedCount') != 1 or not result.get('complete'):
            raise HTTPException(502, 'Chưa nhận được một câu hỏi hợp lệ.',
                                headers={'X-AI-Error-Code': 'MODEL_DRAFT_REJECTED'})
        response.headers['X-AI-Runtime'] = 'zerogpu'
        return result['questions'][0]
    except HTTPException as error:
        error_code = (error.headers or {}).get('X-AI-Error-Code')
        if error_code not in GPU_INFRA_FALLBACK_CODES:
            raise
        _trip_zerogpu_cooldown(error_code)
    remaining_budget = max(45.0, REQUEST_TOTAL_BUDGET_SECONDS - (time.monotonic() - request_started))
    return await cpu_draft(body, response, budget_seconds=remaining_budget)
    # Existing BE/FE requests one item at a time with prior questions excluded.
    # Preserve that contract rather than unexpectedly returning an array here.

async def cpu_draft(body, response, count=None, budget_seconds=170):
    try:
        result = await asyncio.to_thread(CPU_STUDIO.generate, body, count, budget_seconds=budget_seconds)
    except ChatFailure as error:
        raise HTTPException(error.status, _public_error_detail(error),
                            headers={'X-AI-Error-Code': _chat_failure_code(error, default='CPU_STUDIO_FAILED')}) from error
    response.headers['X-AI-Runtime'] = 'onnx-cpu'
    return result


@api.post('/api/v1/studio/quiz-sets')
async def rest_quiz_set(body: QuizSetPayload, request: Request, response: Response, x_service_key: str = Header(default='')):
    request_started = time.monotonic()
    if not KEY or not secrets.compare_digest(x_service_key.encode(), KEY.encode()):
        raise HTTPException(401, 'Service key không hợp lệ.')
    if PREWARM_TRANSLATOR and body.languageCode == 'vi':
        TRANSLATOR.warm_async()
    partial_cpu_translation = None
    if body.mode == 'quiz' and body.languageCode == 'en' and body.sourceQuestions:
        try:
            translated = await translate_quiz_on_cpu(body, response, body.count)
            if translated.get('complete'):
                return translated
            partial_cpu_translation = translated
        except Exception as error:
            LOGGER.warning('CPU VI->EN batch translator fallback: %s', type(error).__name__)
    if request.headers.get('x-ai-runtime-preference') == 'cpu':
        return await cpu_draft(body, response, body.count)
    if DEDICATED_GPU:
        return await direct_dedicated_gpu_quiz(body, response, body.count)
    if _zerogpu_cooldown_remaining() <= 0:
        try:
            result = await queued_quiz(body, x_service_key, body.count, request.headers.get('x-ip-token', ''))
            response.headers['X-AI-Runtime'] = 'zerogpu'
            return result
        except HTTPException as error:
            error_code = (error.headers or {}).get('X-AI-Error-Code')
            if error_code not in GPU_INFRA_FALLBACK_CODES:
                if partial_cpu_translation is not None:
                    response.headers['X-AI-Runtime'] = 'cpu-translator'
                    return partial_cpu_translation
                raise
            _trip_zerogpu_cooldown(error_code)
    try:
        remaining_budget = max(45.0, REQUEST_TOTAL_BUDGET_SECONDS - (time.monotonic() - request_started))
        return await cpu_draft(body, response, body.count, budget_seconds=remaining_budget)
    except HTTPException:
        if partial_cpu_translation is not None:
            response.headers['X-AI-Runtime'] = 'cpu-translator'
            return partial_cpu_translation
        raise


def launch(*, prevent_thread_lock=False):
    # ZeroGPU's startup_report hooks Blocks.launch; direct uvicorn bypasses it.
    # Keep a single server. SSR's Node listener must not compete for port 7860.
    routes = [route for route in api.routes if route.path == '/ready' or route.path.startswith('/api/v1/')]
    return demo.launch(server_name='0.0.0.0', server_port=PORT, ssr_mode=False,
        app_kwargs={'routes': routes}, prevent_thread_lock=prevent_thread_lock)


if __name__ == '__main__':
    launch()
