"""Read Gradio queue failures instead of losing them as simple-API data:null."""
import asyncio
import json
import logging
import time
import uuid

import httpx
from fastapi import HTTPException

LOGGER = logging.getLogger(__name__)
_FN_INDEX_CACHE = {}


def _classify_reason_hint(text):
    for tag, markers in (
        ('quota', ('quota', 'gpu time', 'daily limit')),
        ('duration', ('duration',)),
        ('oom', ('out of memory', 'oom', 'tràn bộ nhớ')),
        ('timeout', ('hết thời gian', 'timeout', 'timed out')),
        ('busy', ('đang bận', 'busy')),
        ('auth', ('sign in', 'login', 'unauthenticated', 'unauthorized', 'token')),
        ('queue_full', ('queue full', 'queue is full', 'too many requests')),
        ('no_gpu', ('no gpu', 'unavailable', 'capacity', 'resource')),
        ('worker_error', ('gpu_worker_error', 'cuda', 'runtimeerror', 'exception', 'traceback')),
    ):
        if any(marker in text for marker in markers):
            return tag
    return 'unknown'


def queue_failure(error):
    # Classify known infrastructure errors without logging source text, headers
    # or opaque exception bodies from third-party libraries.
    # Infrastructure/OOM/timeout checks MUST precede content-rejection keywords
    # so messages like "Đã hết thời gian tạo bộ câu hỏi..." still fall back to CPU.
    text = str(error or '').casefold()
    reason = _classify_reason_hint(text)
    if 'quota' in text or 'gpu time' in text or 'daily limit' in text:
        status, code = 429, 'HF_GPU_QUOTA'
        detail = 'HF ZeroGPU đã hết hạn mức cho lượt gọi API. Cần chờ hạn mức được cấp lại.'
    elif 'duration' in text and ('exceed' in text or 'larger' in text or 'maximum' in text):
        status, code = 503, 'HF_GPU_DURATION'
        detail = 'HF chưa cấp được lượt GPU với thời gian yêu cầu.'
    elif any(word in text for word in ('out of memory', 'oom', 'tràn bộ nhớ')):
        status, code = 503, 'GPU_OOM'
        detail = 'GPU tạm tràn bộ nhớ. Hệ thống đang chuyển sang chế độ dự phòng.'
    elif any(word in text for word in ('gpu_worker_error', 'cuda', 'đang bận', 'busy')):
        status, code = 503, 'GPU_WORKER_ERROR'
        detail = 'GPU worker đang bận hoặc gặp sự cố tạm thời.'
    elif any(word in text for word in ('hết thời gian', 'timeout', 'timed out')):
        status, code = 504, 'HF_QUEUE_TIMEOUT'
        detail = 'HF phản hồi quá thời gian.'
    elif any(word in text for word in ('bản nháp', 'căn cứ', 'trích dẫn', 'câu hỏi', 'dữ kiện')):
        status, code = 502, 'MODEL_DRAFT_REJECTED'
        detail = 'Model chưa trả bản nháp đúng cấu trúc và trích dẫn. Chưa tạo kết quả.'
    else:
        status, code = 503, 'HF_GPU_UNAVAILABLE'
        detail = 'HF chưa cấp được tiến trình suy luận. Vui lòng thử lại sau.'
    LOGGER.warning('HF queue failed code=%s reason=%s errorType=%s', code, reason, type(error).__name__)
    return HTTPException(status, detail, headers={'X-AI-Error-Code': code})


async def _resolve_fn_index(client, port, api_name):
    cached = _FN_INDEX_CACHE.get((port, api_name))
    if cached is not None:
        return cached
    config = await client.get('/config')
    config.raise_for_status()
    for dep in config.json().get('dependencies', []):
        name = dep.get('api_name')
        if name:
            _FN_INDEX_CACHE[(port, name)] = dep['id']
    if (port, api_name) not in _FN_INDEX_CACHE:
        raise StopIteration(api_name)
    return _FN_INDEX_CACHE[(port, api_name)]


async def queued_result(port, api_name, data, ip_token='', timeout=180, queue_wait_timeout=15):
    session = uuid.uuid4().hex
    started_at = time.monotonic()
    try:
        async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}', timeout=timeout, trust_env=False,
                                    headers={'x-ip-token': ip_token} if ip_token else {}) as client:
            function = await _resolve_fn_index(client, port, api_name)
            joined = await client.post('/gradio_api/queue/join', json={'data': data, 'fn_index': function,
                                                                       'session_hash': session})
            if joined.status_code == 503:
                raise queue_failure('queue full')
            if joined.status_code >= 400:
                _FN_INDEX_CACHE.pop((port, api_name), None)
            joined.raise_for_status()
            event = joined.json()['event_id']
            LOGGER.info('HF queue submitted api=%s event=%s hasIpToken=%s', api_name, event, bool(ip_token))
            processing_started = False
            async with client.stream('GET', '/gradio_api/queue/data', params={'session_hash': session}) as response:
                response.raise_for_status()
                lines = response.aiter_lines()
                while True:
                    elapsed = time.monotonic() - started_at
                    total_left = timeout - elapsed
                    if total_left <= 0:
                        raise httpx.TimeoutException('HF queue total timeout')
                    if not processing_started and queue_wait_timeout:
                        wait_left = queue_wait_timeout - elapsed
                        if wait_left <= 0:
                            LOGGER.warning('HF queue start wait exceeded api=%s waitSeconds=%.1f', api_name, elapsed)
                            raise httpx.TimeoutException('HF queue start timeout')
                        step_timeout = min(total_left, wait_left)
                    else:
                        step_timeout = total_left
                    try:
                        line = await asyncio.wait_for(lines.__anext__(), timeout=step_timeout)
                    except StopAsyncIteration:
                        break
                    except asyncio.TimeoutError as exc:
                        if not processing_started:
                            LOGGER.warning('HF queue start wait timed out api=%s waitSeconds=%.1f', api_name, time.monotonic() - started_at)
                        raise httpx.TimeoutException('HF queue stream timeout') from exc
                    if not line.startswith('data: '):
                        continue
                    message = json.loads(line[6:])
                    if message.get('event_id') not in (None, event):
                        continue
                    msg_type = message.get('msg')
                    if msg_type in ('process_starts', 'process_generating'):
                        processing_started = True
                        continue
                    if msg_type == 'process_completed':
                        output = message.get('output', {})
                        if message.get('success') is not True:
                            raise queue_failure(output.get('error'))
                        result = output.get('data')
                        if isinstance(result, list) and len(result) == 1 and isinstance(result[0], dict):
                            return result[0]
                        break
                    if msg_type in ('unexpected_error', 'server_stopped'):
                        raise queue_failure(message.get('message'))
    except httpx.TimeoutException as error:
        raise HTTPException(504, 'HF phản hồi quá thời gian.', headers={'X-AI-Error-Code': 'HF_QUEUE_TIMEOUT'}) from error
    except (httpx.HTTPError, ValueError, KeyError, StopIteration) as error:
        _FN_INDEX_CACHE.pop((port, api_name), None)
        raise HTTPException(502, 'Hàng đợi HF chưa trả dữ liệu hợp lệ.', headers={'X-AI-Error-Code': 'HF_QUEUE_PROTOCOL'}) from error
    raise HTTPException(502, 'Chưa nhận được bản nháp hoàn chỉnh từ HF.', headers={'X-AI-Error-Code': 'HF_QUEUE_INCOMPLETE'})
