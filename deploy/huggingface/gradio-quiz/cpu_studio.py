"""Bounded ONNX CPU inference on the existing Space when ZeroGPU quota is gone."""
import logging
import os
import threading
import time
from collections import deque

from huggingface_hub import snapshot_download

from app.engine import ChatFailure, OnnxChat
from app.studio import generate_draft
from quiz_set import generate_quiz_set

LOGGER = logging.getLogger(__name__)
MODEL_ID = 'onnx-community/Qwen2.5-1.5B-Instruct'
REVISION = 'd54957e3af1be04546436e874a60fe386041b244'
NARRATION_MODEL_ID = 'onnx-community/Qwen3-4B-Instruct-2507-ONNX'
NARRATION_REVISION = '2bdfea4417ee390519508a6bc7dfbc36f3572981'
# BE/frontend requests time out at 240s; a 60s queue wait plus the 170s CPU
# inference budget leaves a small response margin for the active request.
CPU_SLOT_WAIT_SECONDS = 60
MAX_CPU_QUEUE_WAITERS = 8


class _BudgetedEngine:
    """Per-request deadline wrapper so CPU fallback fits inside the caller timeout."""

    def __init__(self, engine, budget_seconds):
        self._engine = engine
        self.lock = engine.lock
        self.draft_budget_seconds = budget_seconds

    def generate_json(self, prompt, validator, **kwargs):
        kwargs['deadline_seconds'] = min(kwargs.get('deadline_seconds') or self.draft_budget_seconds, self.draft_budget_seconds)
        return self._engine.generate_json(prompt, validator, **kwargs)


class CpuStudio:
    def __init__(self, loader=None, translator=None):
        self._loader = loader or self._load
        self._narration_loader = loader or self._load_narration
        self._translator = translator
        self._engine = None
        self._narration_engine = None
        self._queue_condition = threading.Condition()
        self._waiters = deque()
        self._active = False

    @staticmethod
    def _load():
        return CpuStudio._load_model(MODEL_ID, REVISION)

    @staticmethod
    def _load_narration():
        return CpuStudio._load_model(NARRATION_MODEL_ID, NARRATION_REVISION, prose=True)

    @staticmethod
    def _load_model(model_id, revision, prose=False):
        path = snapshot_download(model_id, revision=revision, token=False,
            allow_patterns=['onnx/model_q4.onnx*', 'config.json', 'generation_config.json',
                            'tokenizer.json', 'tokenizer_config.json'])
        cpu_threads = max(1, min(int(os.environ.get('SMGS_CPU_THREADS', min(max(os.cpu_count() or 2, 2), 6))), 8))
        engine = OnnxChat(path, threads=cpu_threads, max_input_tokens=4096, max_new_tokens=768, deadline_seconds=170)

        class Adapter:
            lock = engine.lock
            draft_budget_seconds = 170
            def generate_json(self, prompt, validator, **kwargs):
                # Preserve greedy quiz decoding. Narration alone opts into
                # bounded prose sampling/minimum length, matching the GPU path.
                if not prose:
                    kwargs.pop('temperature', None)
                    kwargs.pop('seed', None)
                    kwargs.pop('repetition_penalty', None)
                kwargs['deadline_seconds'] = min(kwargs.get('deadline_seconds') or 170, 170)
                return engine.generate_json(prompt, validator, **kwargs)
        return Adapter()

    @property
    def ready(self):
        return self._engine is not None or self._narration_engine is not None

    def _acquire_slot(self, mode, wait_seconds=CPU_SLOT_WAIT_SECONDS):
        queued_at = time.monotonic()
        ticket = object()
        wait_limit = max(5, min(float(wait_seconds), CPU_SLOT_WAIT_SECONDS))
        with self._queue_condition:
            if len(self._waiters) >= MAX_CPU_QUEUE_WAITERS:
                LOGGER.warning('CPU draft queue full mode=%s waiters=%d', mode, len(self._waiters))
                error = ChatFailure('Model CPU đang bận và hàng đợi đã đầy. Hệ thống sẽ thử lại tự động.', 503)
                error.code = 'CPU_STUDIO_BUSY'
                raise error
            self._waiters.append(ticket)
            deadline = queued_at + wait_limit
            while self._active or self._waiters[0] is not ticket:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._waiters.remove(ticket)
                    self._queue_condition.notify_all()
                    LOGGER.warning('CPU draft queue timed out mode=%s waiters=%d', mode, len(self._waiters))
                    error = ChatFailure('Model CPU đang bận. Lượt chưa tới hạn xử lý; hệ thống sẽ thử lại tự động.', 503)
                    error.code = 'CPU_STUDIO_BUSY'
                    raise error
                self._queue_condition.wait(remaining)
            self._waiters.popleft()
            self._active = True
            waited = time.monotonic() - queued_at
            LOGGER.warning('CPU draft dequeued mode=%s waitSeconds=%.1f waiters=%d', mode, waited, len(self._waiters))
            return waited

    def _release_slot(self):
        with self._queue_condition:
            self._active = False
            self._queue_condition.notify_all()

    def generate(self, body, count=None, *, budget_seconds=170):
        total_budget = max(30.0, min(float(budget_seconds or 170), 215.0))
        slot_wait_cap = min(CPU_SLOT_WAIT_SECONDS, max(5.0, total_budget - 35.0))
        queue_wait = self._acquire_slot(body.mode, wait_seconds=slot_wait_cap)
        started = time.monotonic()
        LOGGER.warning('CPU draft started mode=%s sourceChars=%d queueWaitSeconds=%.1f budgetSeconds=%.1f',
                       body.mode, len(body.sourceText), queue_wait, total_budget)
        try:
            attribute = '_narration_engine' if body.mode == 'narration' else '_engine'
            engine = getattr(self, attribute)
            if engine is None:
                LOGGER.warning('Loading pinned CPU studio model; no GPU quota is used')
                try:
                    engine = (self._narration_loader if body.mode == 'narration' else self._loader)()
                    setattr(self, attribute, engine)
                except Exception as error:
                    LOGGER.error('CPU model initialization failed type=%s', type(error).__name__)
                    raise ChatFailure('Model CPU chưa tải xong. Vui lòng thử lại sau.', 503) from error
            elapsed = queue_wait + (time.monotonic() - started)
            inference_budget = max(20.0, min(170.0, total_budget - elapsed))
            if body.mode == 'narration':
                return generate_draft(_BudgetedEngine(engine, inference_budget), body)
            result = generate_quiz_set(engine, body.artifactName, body.sourceText, body.difficulty,
                                       body.excludeQuestions, count or 1, language=getattr(body, 'languageCode', 'vi'),
                                       source_questions=getattr(body, 'sourceQuestions', None),
                                       translator=self._translator, budget_seconds=inference_budget)
            if count is not None:
                return result
            if result.get('generatedCount') != 1 or not result.get('complete'):
                raise ChatFailure('Model chưa tạo được một câu hỏi hợp lệ.', 502)
            return result['questions'][0]
        except ChatFailure as error:
            LOGGER.warning('CPU draft failed status=%d code=%s', error.status, getattr(error, 'code', 'CPU_STUDIO_FAILED'))
            raise
        finally:
            LOGGER.warning('CPU draft finished mode=%s seconds=%.1f', body.mode, time.monotonic() - started)
            self._release_slot()
