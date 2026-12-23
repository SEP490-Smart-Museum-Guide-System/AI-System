"""Regression tests for GPU overflow/timeout/unavailable -> CPU fallback across narration and quiz."""
import asyncio
import importlib.util
import os
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'deploy/huggingface/gradio-quiz'))
sys.path.insert(0, str(ROOT / 'AI Chat'))

from fastapi import HTTPException, Response
from starlette.requests import Request
from app.engine import ChatFailure
import hf_queue
from cpu_studio import CpuStudio


def _load_space_app():
    """Import gradio-quiz/app.py with lightweight stubs for HF-only packages."""
    saved = {k: sys.modules.get(k) for k in ('spaces', 'gradio', 'pytorch_engine')}
    old_key = os.environ.get('AI_CHAT_SERVICE_KEY')
    try:
        spaces_mod = types.ModuleType('spaces')
        spaces_mod.GPU = lambda *a, **kw: (lambda fn: fn)
        sys.modules['spaces'] = spaces_mod

        class DummyCtx:
            def __init__(self, *a, **kw):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def launch(self, *a, **kw):
                pass
            def click(self, *a, **kw):
                pass
            def queue(self, *a, **kw):
                return self

        gr_mod = types.ModuleType('gradio')
        gr_mod.Error = type('GradioError', (Exception,), {})
        for name in ('Blocks', 'Markdown', 'Tab', 'Tabs', 'Row', 'Column', 'Textbox',
                     'Dropdown', 'Button', 'JSON', 'Number', 'Radio', 'Checkbox',
                     'Group', 'Accordion', 'Interface', 'TabbedInterface'):
            setattr(gr_mod, name, DummyCtx)
        sys.modules['gradio'] = gr_mod

        pe_mod = types.ModuleType('pytorch_engine')
        class FakeEngine:
            device = 'cpu'
            gpu_name = 'HF ZeroGPU'
            dtype = 'bfloat16'
            attn_implementation = 'sdpa'
        pe_mod.TorchQuizEngine = FakeEngine
        pe_mod.MODEL_ID = 'fake'
        pe_mod.NARRATION_MODEL_ID = 'fake'
        pe_mod.NARRATION_REVISION = 'main'
        sys.modules['pytorch_engine'] = pe_mod

        os.environ['AI_CHAT_SERVICE_KEY'] = 'test-key'
        spec = importlib.util.spec_from_file_location('space_app_fallback_test', ROOT / 'deploy/huggingface/gradio-quiz/app.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        for key, value in saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value
        if old_key is None:
            os.environ.pop('AI_CHAT_SERVICE_KEY', None)
        else:
            os.environ['AI_CHAT_SERVICE_KEY'] = old_key


class GpuFallbackTests(unittest.TestCase):
    def test_queue_failure_prioritizes_infra_oom_and_timeout_over_content_keywords(self):
        # Quiz GPU timeout mentions "câu hỏi", but MUST be classified as 504 HF_QUEUE_TIMEOUT, not MODEL_DRAFT_REJECTED.
        timeout_exc = hf_queue.queue_failure('Đã hết thời gian tạo bộ câu hỏi trong lượt GPU này.')
        self.assertEqual(timeout_exc.status_code, 504)
        self.assertEqual(timeout_exc.headers['X-AI-Error-Code'], 'HF_QUEUE_TIMEOUT')

        oom_exc = hf_queue.queue_failure('CUDA out of memory. Tried to allocate 2.00 GiB')
        self.assertEqual(oom_exc.status_code, 503)
        self.assertEqual(oom_exc.headers['X-AI-Error-Code'], 'GPU_OOM')

        oom_vi_exc = hf_queue.queue_failure('GPU tạm tràn bộ nhớ. Hệ thống đang chuyển sang chế độ dự phòng.')
        self.assertEqual(oom_vi_exc.status_code, 503)
        self.assertEqual(oom_vi_exc.headers['X-AI-Error-Code'], 'GPU_OOM')

        worker_exc = hf_queue.queue_failure('GPU worker gặp sự cố tạm thời (GPU_WORKER_ERROR).')
        self.assertEqual(worker_exc.status_code, 503)
        self.assertEqual(worker_exc.headers['X-AI-Error-Code'], 'GPU_WORKER_ERROR')

        quota_exc = hf_queue.queue_failure('GPU quota exhausted')
        self.assertEqual(quota_exc.status_code, 429)
        self.assertEqual(quota_exc.headers['X-AI-Error-Code'], 'HF_GPU_QUOTA')

        duration_exc = hf_queue.queue_failure('Requested duration exceeds maximum')
        self.assertEqual(duration_exc.status_code, 503)
        self.assertEqual(duration_exc.headers['X-AI-Error-Code'], 'HF_GPU_DURATION')

        rejected_exc = hf_queue.queue_failure('Model chưa trả bản nháp đúng cấu trúc và trích dẫn.')
        self.assertEqual(rejected_exc.status_code, 502)
        self.assertEqual(rejected_exc.headers['X-AI-Error-Code'], 'MODEL_DRAFT_REJECTED')

        unavail_exc = hf_queue.queue_failure('Sign in required for ZeroGPU')
        self.assertEqual(unavail_exc.status_code, 503)
        self.assertEqual(unavail_exc.headers['X-AI-Error-Code'], 'HF_GPU_UNAVAILABLE')

    def test_cpu_studio_respects_caller_budget_without_mutating_shared_engine(self):
        seen_deadlines = []

        class FakeNarrationEngine:
            lock = threading.Lock()
            draft_budget_seconds = 170

            def generate_json(self, prompt, validator, **kwargs):
                seen_deadlines.append(kwargs.get('deadline_seconds'))
                return {
                    'title': 'Bình gốm',
                    'narrationText': 'Quý khách hãy quan sát bình gốm được dùng để đựng nước và chế tác từ đất nung thời cổ.',
                    'evidenceQuotes': ['Bình gốm được dùng để đựng nước.'],
                }

        shared = FakeNarrationEngine()
        studio = CpuStudio(loader=lambda: shared)
        body = types.SimpleNamespace(
            mode='narration',
            artifactName='Bình gốm',
            sourceText='Bình gốm được dùng để đựng nước. Chất liệu là đất nung.',
            audience='general',
            tone='vivid',
            languageCode='vi',
            difficulty='medium',
            excludeQuestions=[],
        )
        result = studio.generate(body, budget_seconds=95)
        self.assertEqual(result['title'], 'Bình gốm')
        self.assertEqual(shared.draft_budget_seconds, 170)
        self.assertTrue(seen_deadlines and seen_deadlines[0] <= 95.0)

    def test_app_gpu_failures_fall_back_to_cpu_while_draft_rejection_stays_502(self):
        entry = _load_space_app()
        req = lambda: Request({'type': 'http', 'headers': []})
        source = 'Bình gốm được dùng để đựng nước. Chất liệu là đất nung. Miệng bình loe rộng.'
        narration_payload = entry.QuizPayload(
            artifactId=1, artifactName='Bình gốm', sourceText=source, mode='narration', languageCode='vi'
        )
        batch_payload = entry.QuizSetPayload(
            artifactId=1, artifactName='Bình gốm', sourceText=source, mode='quiz', languageCode='vi', count=5
        )
        fake_narration = {'title': 'Bình gốm', 'narrationText': 'CPU fallback narration ok', 'evidenceQuotes': ['Bình gốm được dùng để đựng nước.']}
        fake_batch = {'questions': [], 'generatedCount': 0, 'requestedCount': 5, 'complete': False}

        # gpu_narration maps 504 -> HF_QUEUE_TIMEOUT, 503 -> GPU_WORKER_ERROR, 502 -> MODEL_DRAFT_REJECTED.
        with patch.object(entry, 'generate_draft', side_effect=ChatFailure('Hết thời gian.', 504)):
            out = entry.gpu_narration(narration_payload.model_dump())
            self.assertEqual(out['error']['code'], 'HF_QUEUE_TIMEOUT')
        with patch.object(entry, 'generate_draft', side_effect=ChatFailure('Đang bận.', 503)):
            out = entry.gpu_narration(narration_payload.model_dump())
            self.assertEqual(out['error']['code'], 'GPU_WORKER_ERROR')
        with patch.object(entry, 'generate_draft', side_effect=ChatFailure('Thiếu căn cứ.', 502)):
            out = entry.gpu_narration(narration_payload.model_dump())
            self.assertEqual(out['error']['code'], 'MODEL_DRAFT_REJECTED')
        with patch.object(entry, 'generate_draft', side_effect=RuntimeError('unexpected crash')):
            out = entry.gpu_narration(narration_payload.model_dump())
            self.assertEqual(out['error']['code'], 'GPU_WORKER_ERROR')

        # gpu_quiz converts unexpected worker crashes into GPU_WORKER_ERROR gr.Error.
        with patch.object(entry, 'generate_quiz_set', side_effect=RuntimeError('boom')):
            with self.assertRaises(entry.gr.Error) as ctx:
                entry.gpu_quiz('Bình gốm', source, 'easy', [], 5)
            classified = hf_queue.queue_failure(ctx.exception)
            self.assertEqual(classified.headers['X-AI-Error-Code'], 'GPU_WORKER_ERROR')

        async def exercise():
            # All infra codes fall back to CPU with bounded remaining budget.
            for code in (
                'HF_GPU_QUOTA', 'HF_GPU_DURATION', 'HF_GPU_UNAVAILABLE',
                'HF_QUEUE_TIMEOUT', 'HF_QUEUE_PROTOCOL', 'HF_QUEUE_INCOMPLETE',
                'GPU_OOM', 'GPU_WORKER_ERROR',
            ):
                async def fail_queue(*a, _code=code, **kw):
                    raise HTTPException(503, 'infra fail', headers={'X-AI-Error-Code': _code})

                seen_budgets = []
                def fake_cpu(body, count=None, *, budget_seconds=170):
                    seen_budgets.append(budget_seconds)
                    return fake_narration if body.mode == 'narration' else fake_batch

                resp1 = Response()
                with patch.object(entry, 'queued_narration', side_effect=fail_queue), \
                     patch.object(entry.CPU_STUDIO, 'generate', side_effect=fake_cpu):
                    out1 = await entry.rest_quiz(narration_payload, req(), resp1, 'test-key')
                    self.assertEqual(out1, fake_narration)
                    self.assertEqual(resp1.headers.get('X-AI-Runtime'), 'onnx-cpu')

                resp2 = Response()
                with patch.object(entry, 'queued_quiz', side_effect=fail_queue), \
                     patch.object(entry.CPU_STUDIO, 'generate', side_effect=fake_cpu):
                    out2 = await entry.rest_quiz_set(batch_payload, req(), resp2, 'test-key')
                    self.assertEqual(out2, fake_batch)
                    self.assertEqual(resp2.headers.get('X-AI-Runtime'), 'onnx-cpu')
                self.assertTrue(all(45.0 <= b <= 220.0 for b in seen_budgets))

            # MODEL_DRAFT_REJECTED stays 502 and never invokes CPU fallback.
            async def reject_draft(*a, **kw):
                raise HTTPException(502, 'Thiếu căn cứ.', headers={'X-AI-Error-Code': 'MODEL_DRAFT_REJECTED'})
            with patch.object(entry, 'queued_narration', side_effect=reject_draft), \
                 patch.object(entry.CPU_STUDIO, 'generate', side_effect=AssertionError('must not fallback')):
                with self.assertRaises(HTTPException) as exc:
                    await entry.rest_quiz(narration_payload, req(), Response(), 'test-key')
                self.assertEqual(exc.exception.status_code, 502)

            # queued_quiz & queued_narration use bounded timeouts leaving room for CPU fallback inside 240s.
            timeouts = {}
            async def capture_timeout(port, api_name, data, ip_token='', timeout=180, queue_wait_timeout=15):
                key = (api_name, len(data) if api_name == 'soan_thuyet_minh' else data[4])
                timeouts[key] = (timeout, queue_wait_timeout)
                return {'ok': True, 'result': fake_narration} if api_name == 'soan_thuyet_minh' else fake_batch

            with patch.object(entry, 'queued_result', side_effect=capture_timeout):
                await entry.queued_narration(narration_payload, 'test-key')
                await entry.queued_quiz(batch_payload, 'test-key', 1)
                await entry.queued_quiz(batch_payload, 'test-key', 5)
            self.assertEqual(timeouts[('soan_thuyet_minh', 5)], (max(45, entry.NARRATION_GPU_DURATION + 20), entry.QUEUE_WAIT_TIMEOUT_SECONDS))
            self.assertEqual(timeouts[('tao_quiz', 1)], (max(45, entry.QUIZ_SINGLE_GPU_DURATION + 20), entry.QUEUE_WAIT_TIMEOUT_SECONDS))
            self.assertEqual(timeouts[('tao_quiz', 5)], (max(45, entry.QUIZ_BATCH_GPU_DURATION + 20), entry.QUEUE_WAIT_TIMEOUT_SECONDS))

            # ZeroGPU cooldown skips repeated GPU queue stalls and goes straight to CPU.
            async def quota_fail(*a, **kw):
                raise HTTPException(429, 'quota', headers={'X-AI-Error-Code': 'HF_GPU_QUOTA'})
            entry.reset_zerogpu_cooldown()
            with patch.object(entry, 'ZEROGPU_QUOTA_COOLDOWN_SECONDS', 120):
                resp_trip = Response()
                with patch.object(entry, 'queued_narration', side_effect=quota_fail), \
                     patch.object(entry.CPU_STUDIO, 'generate', return_value=fake_narration):
                    await entry.rest_quiz(narration_payload, req(), resp_trip, 'test-key')
                self.assertGreater(entry.ready()['zerogpu_cooldown_remaining_seconds'], 0)
                # Next request during cooldown MUST NOT even call queued_narration or queued_quiz.
                resp_skip = Response()
                with patch.object(entry, 'queued_narration', side_effect=AssertionError('should skip ZeroGPU during cooldown')), \
                     patch.object(entry.CPU_STUDIO, 'generate', return_value=fake_narration):
                    out_skip = await entry.rest_quiz(narration_payload, req(), resp_skip, 'test-key')
                    self.assertEqual(out_skip, fake_narration)
                    self.assertEqual(resp_skip.headers.get('X-AI-Runtime'), 'onnx-cpu')
            entry.reset_zerogpu_cooldown()

            # English narration & quiz with sourceQuestions run purely on CPU translator without touching GPU.
            en_narration = entry.QuizPayload(
                artifactId=1, artifactName='Bình gốm', sourceText=source, mode='narration', languageCode='en',
                sourceTitle='Bình gốm', sourceNarration='Bình gốm được dùng để đựng nước và chế tác từ đất nung.'
            )
            resp_en = Response()
            with patch.object(entry.TRANSLATOR, 'translate_narration', return_value=fake_narration), \
                 patch.object(entry, 'queued_narration', side_effect=AssertionError('GPU must not be called for EN narration')):
                res_en = await entry.rest_quiz(en_narration, req(), resp_en, 'test-key')
                self.assertEqual(res_en, fake_narration)
                self.assertEqual(resp_en.headers.get('X-AI-Runtime'), 'cpu-translator')

        asyncio.run(exercise())

    def test_fast_constrained_cpu_quiz_and_historical_topics_skip_redundant_llm_calls(self):
        from quiz_set import generate_quiz_set
        from vi_en_translator import ViEnTranslator

        class FastCpuNeverCall:
            lock = threading.Lock()
            fast_constrained = True

            def generate_json(self, *args, **kwargs):
                raise AssertionError('Constrained facts should resolve without CPU LLM calls')

        basic_source = (
            'Bình gốm được dùng để đựng nước. '
            'Chất liệu là đất nung. '
            'Miệng bình loe rộng. '
            'Thân bình có hoa văn khắc chìm. '
            'Bình được làm bằng kỹ thuật bàn xoay.'
        )
        res = generate_quiz_set(FastCpuNeverCall(), 'Bình gốm DEMO', basic_source, 'easy', [], 5)
        self.assertTrue(res['complete'])
        self.assertEqual(res['generatedCount'], 5)
        self.assertEqual(res['distinctEvidenceCount'], 5)

        # Historical museum prose resolves deterministically even without fast_constrained (both GPU & CPU).
        class StrictNeverCall:
            lock = threading.Lock()

            def generate_json(self, *args, **kwargs):
                raise AssertionError('Reviewed historical facts should not require LLM calls')

        hist_source = (
            'Trong thế kỷ XV–XVI, nghề sản xuất gốm phát triển mạnh, đặc biệt là dòng gốm hoa lam. '
            'Các sản phẩm được xuất khẩu thông qua những tuyến thương mại hàng hải quốc tế. '
            'Người thợ còn chế tác ấm hình chim phượng độc đáo. '
            'Hiện vật được tìm thấy trong tàu cổ Cù Lao Chàm. '
            'Tác phẩm góp phần giới thiệu di sản đến công chúng trong nước và quốc tế.'
        )
        hist_res = generate_quiz_set(StrictNeverCall(), 'Ấm gốm hoa lam', hist_source, 'medium', [], 5)
        self.assertTrue(hist_res['complete'])
        self.assertEqual(hist_res['generatedCount'], 5)

        # Translator background pre-warm sets ready without blocking.
        warmed = threading.Event()
        class FakeMT:
            def translate_batch(self, texts):
                return texts
        def loader():
            warmed.set()
            return FakeMT()
        translator = ViEnTranslator(loader=loader)
        translator.warm_async()
        self.assertTrue(warmed.wait(timeout=2.0))

    def test_kinnari_narration_avoids_tiny_fragments_and_502_candidate_failure_maps_to_model_draft_rejected(self):
        from grounded_quiz import evidence_passages
        from quiz_quality import CandidateFailure, question_guidance
        from quiz_set import generate_quiz_set
        from vi_en_translator import ViEnTranslator

        text = (
            'Quý khách hãy cùng nhìn vào chiếc bình gốm hoa nâu này – một hiện vật có hình dáng rất khác biệt, '
            'với thiết kế đầu người, thân chim, mang đậm dấu ấn độc đáo của thời Lý.\n\n'
            'Chiếc bình được chế tác bằng kỹ thuật thủ công, từng phần được làm riêng rồi ghép lại, '
            'thể hiện sự tinh tế và khéo léo trong việc phối hợp giữa các yếu tố hình khối.\n\n'
            'Dù chưa rõ chính xác chức năng, nhưng có thể bình này đã góp mặt trong những buổi lễ cung đình '
            'hoặc nghi lễ tôn giáo thời kỳ đó, phản ánh nét văn hóa và tín ngưỡng của thời đại.'
        )
        passages = evidence_passages(text)
        self.assertEqual(len(passages), 3)
        self.assertFalse(any(len(p.split()) < 4 for p in passages), passages)
        self.assertEqual(question_guidance('test', passages[0])['answer'], 'gốm hoa nâu')
        self.assertEqual(question_guidance('test', passages[1])['answer'], 'từng phần được làm riêng rồi ghép lại')

        # 3-paragraph narration containing 5+ distinct verifiable facts now generates full 5/5 with 0 LLM calls.
        class FastCpuNeverCall:
            lock = threading.Lock()
            fast_constrained = True
            single_attempt_quiz = True

            def generate_json(self, prompt, validator, **kwargs):
                raise AssertionError('Multi-fact museum narration should reach 5/5 without extra CPU LLM calls')

        res = generate_quiz_set(FastCpuNeverCall(), 'Bình gốm hoa nâu', text, 'medium', [], 5)
        self.assertTrue(res['complete'])
        self.assertEqual(res['generatedCount'], 5)
        self.assertEqual(len({q['question'] for q in res['questions']}), 5)
        for q in res['questions']:
            self.assertEqual(len(q['options']), 4)
            self.assertIn(q['options'][q['correctIndex']].casefold(), q['evidenceQuote'].casefold())

        # Shared-quote questions translate 5/5 cleanly to English via CPU translator.
        class FakeMT:
            def translate_batch(self, texts):
                return [f'EN: {t}' for t in texts]
        en_res = ViEnTranslator(loader=FakeMT).translate_quiz_set('Bình gốm hoa nâu', text, res['questions'], [], 5)
        self.assertTrue(en_res['complete'])
        self.assertEqual(en_res['generatedCount'], 5)

        # single_attempt_quiz still limits failing unconstrained passages to 1 attempt on CPU fallback.
        calls = []
        class SingleAttemptCpu:
            lock = threading.Lock()
            fast_constrained = True
            single_attempt_quiz = True

            def generate_json(self, prompt, validator, **kwargs):
                calls.append(prompt)
                raise CandidateFailure('grounding', 'bad draft')

        unconstrained_text = 'Hiện vật được bảo quản cẩn thận trong tủ kính trung tâm tại phòng trưng bày tầng hai.'
        with self.assertRaises(CandidateFailure):
            generate_quiz_set(SingleAttemptCpu(), 'Hiện vật', unconstrained_text, 'medium', [], 1)
        self.assertEqual(len(calls), 1)

        # Any 502 CandidateFailure emits MODEL_DRAFT_REJECTED and strips internal prompt tokens.
        entry = _load_space_app()
        raw_err = CandidateFailure('grounding', 'Chỉ dùng đáp án có nguyên văn trong TARGET_EVIDENCE, kèm ba phương án khác.')
        self.assertEqual(entry._chat_failure_code(raw_err), 'MODEL_DRAFT_REJECTED')
        sanitized = entry._public_error_detail(raw_err)
        self.assertNotIn('TARGET_EVIDENCE', sanitized)
        self.assertIn('đoạn tư liệu', sanitized)


if __name__ == '__main__':
    unittest.main()
