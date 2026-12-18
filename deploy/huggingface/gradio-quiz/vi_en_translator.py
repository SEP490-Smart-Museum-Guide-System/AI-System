"""Dedicated CPU Vietnamese-to-English translator for grounded museum quiz drafts.

Runs purely on CPU (no ZeroGPU quota, no LLM JSON-formatting failures) using
Helsinki-NLP/opus-mt-vi-en by default, or VinAI/vinai-translate-vi2en-v2 via
SMGS_TRANSLATE_MODEL_ID.
"""
import json
import logging
import os
import threading
import time

from app.engine import ChatFailure
from app.studio import norm, validate_draft
from quiz_quality import question_guidance

LOGGER = logging.getLogger(__name__)
DEFAULT_TRANSLATE_MODEL_ID = 'Helsinki-NLP/opus-mt-vi-en'

ENGLISH_STEMS = {
    'purpose': 'What was this object used for?',
    'material': 'What material is the object made of?',
    'technique': 'Which technique was used to make this object?',
    'decoration': 'What kind of decoration does the object have?',
    'shape': 'How is the object shaped?',
}


def _english_stem(name, quote):
    guidance = question_guidance(name, quote)
    topic = guidance['topic'] if guidance['answer'] else None
    stem = ENGLISH_STEMS.get(topic)
    if topic == 'shape' and quote.lower().startswith('miệng'):
        stem = 'How is the mouth of the object shaped?'
    return stem


def _clean_text(text, *, ensure_question_mark=False):
    value = ' '.join(str(text or '').split()).strip()
    if not value:
        return value
    value = value[0].upper() + value[1:]
    if ensure_question_mark and not value.endswith('?'):
        value = value.rstrip('.!') + '?'
    return value


def _dedupe_options(translated_options, original_options):
    """Preserve four distinct option strings if MT collapses two distractors."""
    seen = set()
    result = []
    for translated, original in zip(translated_options, original_options):
        candidate = _clean_text(translated) or original.strip()
        key = norm(candidate)
        if key in seen:
            fallback = f'{candidate} ({original.strip()})'
            if norm(fallback) not in seen and len(fallback) <= 300:
                candidate = fallback
            else:
                suffix = 2
                while norm(f'{candidate} ({suffix})') in seen:
                    suffix += 1
                candidate = f'{candidate} ({suffix})'
        seen.add(norm(candidate))
        result.append(candidate[:300])
    return result


class _TransformersBatchTranslator:
    """Lazy CPU Seq2Seq translator supporting MarianMT (Opus-MT) and MBart (VinAI)."""

    def __init__(self, model_id, revision=None):
        import torch
        from transformers import AutoModelForSeq2SeqLM, AutoTokenizer

        cpu_threads = max(1, min(int(os.environ.get('SMGS_CPU_THREADS', min(max(os.cpu_count() or 2, 2), 6))), 8))
        torch.set_num_threads(cpu_threads)
        kwargs = {'trust_remote_code': False}
        if revision:
            kwargs['revision'] = revision
        self._torch = torch
        self.model_id = model_id
        is_zero_gpu = os.environ.get('SPACES_ZERO_GPU', '').strip().lower() in {'1', 'true', 'yes'}
        use_cuda = (not is_zero_gpu) and torch.cuda.is_available()
        self.device = 'cuda' if use_cuda else 'cpu'
        self.tokenizer = AutoTokenizer.from_pretrained(model_id, **kwargs)
        model = AutoModelForSeq2SeqLM.from_pretrained(model_id, **kwargs)
        if use_cuda:
            model = model.to('cuda', dtype=torch.float16)
        else:
            model = model.to('cpu')
        self.model = model.eval()
        self._forced_bos_id = None
        if hasattr(self.tokenizer, 'lang_code_to_id') and 'en_XX' in getattr(self.tokenizer, 'lang_code_to_id', {}):
            self.tokenizer.src_lang = 'vi_VN'
            self._forced_bos_id = self.tokenizer.lang_code_to_id['en_XX']

    def translate_batch(self, texts, *, batch_size=16):
        if not texts:
            return []
        outputs = []
        generate_kwargs = {
            'num_beams': 1,
            'do_sample': False,
            'max_new_tokens': 256,
        }
        if self._forced_bos_id is not None:
            generate_kwargs['decoder_start_token_id'] = self._forced_bos_id
        with self._torch.inference_mode():
            for offset in range(0, len(texts), batch_size):
                chunk = texts[offset:offset + batch_size]
                encoded = self.tokenizer(
                    chunk,
                    return_tensors='pt',
                    padding=True,
                    truncation=True,
                    max_length=512,
                )
                if self.device == 'cuda':
                    encoded = {key: value.to('cuda', non_blocking=True) for key, value in encoded.items()}
                generated = self.model.generate(**encoded, **generate_kwargs)
                decoded = self.tokenizer.batch_decode(generated, skip_special_tokens=True)
                outputs.extend(item.strip() for item in decoded)
        return outputs


class ViEnTranslator:
    """Thread-safe lazy CPU translator for Vietnamese quiz drafts."""

    def __init__(self, model_id=None, revision=None, loader=None):
        self.model_id = model_id or os.environ.get('SMGS_TRANSLATE_MODEL_ID', DEFAULT_TRANSLATE_MODEL_ID)
        self.revision = revision or os.environ.get('SMGS_TRANSLATE_REVISION') or None
        self._loader = loader or (lambda: _TransformersBatchTranslator(self.model_id, self.revision))
        self._backend = None
        self._lock = threading.Lock()

    @property
    def ready(self):
        return self._backend is not None

    def _get_backend(self):
        if self._backend is None:
            LOGGER.warning('Loading CPU VI->EN translator model=%s', self.model_id)
            self._backend = self._loader()
        return self._backend

    def translate_texts(self, texts):
        unique = list(dict.fromkeys(t.strip() for t in texts if isinstance(t, str) and t.strip()))
        if not unique:
            return {}
        with self._lock:
            backend = self._get_backend()
            translated = backend.translate_batch(unique)
        if len(translated) != len(unique):
            raise ChatFailure('Model dịch không trả đủ số lượng câu.', 502)
        return dict(zip(unique, translated))

    def translate_quiz_set(self, name, source, source_questions, excluded, count):
        started = time.monotonic()
        validated = []
        for raw in (source_questions or [])[:count]:
            if not isinstance(raw, dict):
                continue
            candidate = {
                'question': raw.get('question', ''),
                'options': raw.get('options', []),
                'correctIndex': raw.get('correctIndex', -1),
                'explanation': raw.get('explanation') or raw.get('evidenceQuote', ''),
                'evidenceQuote': raw.get('evidenceQuote', ''),
            }
            try:
                checked = validate_draft(json.dumps(candidate, ensure_ascii=False), source, 'quiz', [])
            except ChatFailure:
                continue
            validated.append(checked)

        if not validated:
            raise ChatFailure('Không có câu hỏi tiếng Việt hợp lệ khớp với tư liệu để dịch.', 422)

        stems = [_english_stem(name, item['evidenceQuote']) for item in validated]
        to_translate = []
        for item, stem in zip(validated, stems):
            if not stem:
                to_translate.append(item['question'])
            to_translate.extend(item['options'])
            to_translate.append(item['explanation'])

        mapping = self.translate_texts(to_translate)
        excluded_norm = {norm(x) for x in (excluded or [])}
        questions = []
        for item, stem in zip(validated, stems):
            raw_question = stem if stem else mapping.get(item['question'].strip(), item['question'])
            question_text = _clean_text(raw_question, ensure_question_mark=True)[:1000]
            if norm(question_text) in excluded_norm:
                continue
            raw_options = [mapping.get(opt.strip(), opt) for opt in item['options']]
            options = _dedupe_options(raw_options, item['options'])
            raw_explanation = mapping.get(item['explanation'].strip(), item['explanation'])
            explanation = _clean_text(raw_explanation)[:1500]
            if len(question_text) < 5 or len(explanation) < 5 or len(options) != 4:
                continue
            excluded_norm.add(norm(question_text))
            questions.append({
                'question': question_text,
                'options': options,
                'correctIndex': item['correctIndex'],
                'explanation': explanation,
                'evidenceQuote': item['evidenceQuote'],
            })

        if not questions:
            raise ChatFailure('Không dịch được câu hỏi tiếng Anh hợp lệ.', 502)

        elapsed = time.monotonic() - started
        LOGGER.warning('CPU VI->EN quiz translation done count=%d/%d seconds=%.2f model=%s',
                       len(questions), count, elapsed, self.model_id)
        complete = len(questions) == count
        warnings = [] if complete else [
            f'Mới dịch {len(questions)}/{count} câu hợp lệ từ bản tiếng Việt; cần kiểm tra và tạo tiếp phần còn thiếu.'
        ]
        return {
            'requestedCount': count,
            'generatedCount': len(questions),
            'complete': complete,
            'isDraft': True,
            'reviewRequired': True,
            'distinctEvidenceCount': len({q['evidenceQuote'] for q in questions}),
            'questions': questions,
            'warnings': warnings,
        }
