"""Compose a bounded quiz set inside one GPU allocation, using SMGS validators."""
import time
import logging
from app.engine import ChatFailure
from app.studio import batch_english_questions, english_question, norm
from grounded_quiz import evidence_passages, generate_grounded_question, validate_source_question
from quiz_quality import DiversityGuard, all_fact_guidances, evidence_order, question_guidance


ENGLISH_STEMS = {
    'purpose': 'What was this object used for?',
    'material': 'What material is the object made of?',
    'technique': 'Which technique was used to make this object?',
    'decoration': 'What kind of decoration does the object have?',
    'shape': 'How is the object shaped?',
}


class DeadlineEngine:
    def __init__(self, engine, deadline, clock):
        self.engine, self.deadline, self.clock = engine, deadline, clock
        self.lock = engine.lock
        self.fast_constrained = getattr(engine, 'fast_constrained', False)
        self.single_attempt_quiz = getattr(engine, 'single_attempt_quiz', False)

    def generate_json(self, prompt, validator, **kwargs):
        remaining = self.deadline - self.clock()
        if remaining < 1:
            raise ChatFailure('Đã hết thời gian tạo bộ câu hỏi trong lượt GPU này.', 504)
        kwargs['deadline_seconds'] = min(kwargs.get('deadline_seconds') or remaining, remaining)
        return self.engine.generate_json(prompt, validator, **kwargs)


def _english_stem(name, quote):
    guidance = question_guidance(name, quote)
    topic = guidance['topic'] if guidance['answer'] else None
    stem = ENGLISH_STEMS.get(topic)
    if topic == 'shape' and quote.lower().startswith('miệng'):
        stem = 'How is the mouth of the object shaped?'
    return stem


def _translate_candidates(bounded, name, candidates, excluded):
    """Translate validated Vietnamese questions to English in small 2-item chunks for reliable JSON output."""
    if not candidates:
        return [], None
    raw_stems = [_english_stem(name, item['evidenceQuote']) for item in candidates]
    excluded_norm = {norm(x) for x in (excluded or [])}
    stem_counts = {}
    for s in raw_stems:
        if s:
            stem_counts[norm(s)] = stem_counts.get(norm(s), 0) + 1
    stems = [
        s if (s and stem_counts.get(norm(s), 0) == 1 and norm(s) not in excluded_norm) else None
        for s in raw_stems
    ]
    translated, last_error = [], None
    # Keep batches small to reduce malformed JSON and avoid wasting the inference budget on retries.
    chunk_size = 2
    for offset in range(0, len(candidates), chunk_size):
        chunk = candidates[offset:offset + chunk_size]
        chunk_stems = stems[offset:offset + chunk_size]
        previous_all = [*excluded, *(q['question'] for q in translated)]
        if len(chunk) >= 2:
            if not bounded.lock.acquire(timeout=10):
                last_error = ChatFailure('Model đang bận. Vui lòng thử lại.', 503)
                break
            try:
                translated.extend(batch_english_questions(bounded, chunk, previous_all, stems=chunk_stems))
                continue
            except ChatFailure as error:
                logging.getLogger(__name__).warning('Batch EN translation fallback: code=%s status=%s',
                    getattr(error, 'code', error.status), error.status)
                if error.status != 502:
                    last_error = error
                    break
            finally:
                bounded.lock.release()

        fatal = False
        for item, stem in zip(chunk, chunk_stems):
            previous = [*excluded, *(q['question'] for q in translated)]
            if not bounded.lock.acquire(timeout=10):
                last_error = ChatFailure('Model đang bận. Vui lòng thử lại.', 503)
                fatal = True
                break
            try:
                translated.append(english_question(bounded, item, previous, question_stem=stem))
            except ChatFailure as error:
                last_error = error
                logging.getLogger(__name__).warning('Single EN translation rejected: code=%s',
                    getattr(error, 'code', error.status))
                if error.status != 502:
                    fatal = True
                    break
            finally:
                bounded.lock.release()
        if fatal:
            break
    return translated, last_error


def _validated_source_questions(source_questions, source, count):
    validated = []
    seen_quotes = set()
    for raw in (source_questions or [])[:count]:
        try:
            checked = validate_source_question(raw, source)
        except ChatFailure:
            continue
        validated.append(checked)
        seen_quotes.add(checked['evidenceQuote'])
    return validated, seen_quotes


def generate_quiz_set(engine, name, source, difficulty, excluded, count=5, *, language='vi',
                      source_questions=None, translator=None, budget_seconds=85, clock=time.monotonic):
    if type(count) is not int or count not in (1, 3, 5):
        raise ValueError('Chọn bộ 1, 3 hoặc 5 câu hỏi.')
    if language not in ('vi', 'en'):
        raise ValueError('Unsupported draft language')
    bounded = DeadlineEngine(engine, clock() + budget_seconds, clock)
    questions, warnings, used_evidence = [], [], []
    last_error = None

    # Fast path: translate already-grounded Vietnamese questions directly to English.
    if language == 'en' and source_questions:
        if translator is not None:
            try:
                translated_set = translator.translate_quiz_set(name, source, source_questions, excluded, count)
                if translated_set.get('complete'):
                    return translated_set
                questions.extend(translated_set.get('questions', []))
                used_evidence.extend(q['evidenceQuote'] for q in questions)
            except Exception as error:
                logging.getLogger(__name__).warning('Dedicated translator fallback: %s', type(error).__name__)
        if len(questions) < count:
            validated_sources, _ = _validated_source_questions(source_questions, source, count)
            used_quote_counts = {}
            for q in questions:
                used_quote_counts[q['evidenceQuote']] = used_quote_counts.get(q['evidenceQuote'], 0) + 1
            remaining_sources = []
            for q in validated_sources:
                quote_key = q['evidenceQuote']
                if used_quote_counts.get(quote_key, 0) > 0:
                    used_quote_counts[quote_key] -= 1
                    continue
                remaining_sources.append(q)
            if remaining_sources:
                translated, last_error = _translate_candidates(bounded, name, remaining_sources, [*excluded, *(q['question'] for q in questions)])
                questions.extend(translated)
                used_evidence.extend(q['evidenceQuote'] for q in translated)
                if len(questions) >= count:
                    return {
                        'requestedCount': count, 'generatedCount': len(questions[:count]), 'complete': True,
                        'isDraft': True, 'reviewRequired': True,
                        'distinctEvidenceCount': len(set(used_evidence)),
                        'questions': questions[:count], 'warnings': [],
                    }

    passages = evidence_passages(source)
    order = evidence_order(passages, name, excluded)
    guard = DiversityGuard(name, excluded)
    calls, max_calls, fatal = 0, max(4, count * 3), False
    pending_vi = []
    needed = count - len(questions)

    attempts_per_passage = (1,) if getattr(bounded, 'single_attempt_quiz', False) else (1, 2)
    for target_index in order:
        if len(questions) + len(pending_vi) >= count or calls >= max_calls:
            break
        if passages[target_index] in used_evidence:
            continue
        previous = [*excluded, *(q['question'] for q in questions), *(q['question'] for q in pending_vi)]
        feedback = None
        for attempt in attempts_per_passage:
            if calls >= max_calls:
                break
            calls += 1
            try:
                question, evidence_index = generate_grounded_question(bounded, name, source, difficulty,
                    previous, passages, target_index, attempt, feedback)
                guard.accept(question)
                if language == 'vi':
                    questions.append(question)
                    used_evidence.append(evidence_index)
                else:
                    pending_vi.append(question)
                break
            except ChatFailure as error:
                last_error = error
                logging.getLogger(__name__).warning('Quiz candidate rejected: passage=%d attempt=%d code=%s',
                    target_index, attempt, getattr(error, 'code', error.status))
                if error.status != 502:
                    fatal = True
                    break
                feedback = {'code': getattr(error, 'code', 'invalid_draft'), 'message': str(error)}
        if fatal:
            break

    # Pass 2A: If compound museum sentences contain multiple distinct verifiable facts
    # (e.g., ceramic line + dynasty + design form in one sentence), extract remaining
    # structured facts without calling the LLM so 3-paragraph narrations still reach 5/5.
    if not fatal and len(questions) + len(pending_vi) < count:
        for target_index in order:
            if len(questions) + len(pending_vi) >= count:
                break
            extra_guidances = all_fact_guidances(name, passages[target_index])
            for extra in extra_guidances:
                if len(questions) + len(pending_vi) >= count:
                    break
                previous = [*excluded, *(q['question'] for q in questions), *(q['question'] for q in pending_vi)]
                previous_norm = {norm(q) for q in previous}
                if not extra.get('question') or norm(extra['question']) in previous_norm:
                    continue
                try:
                    question, evidence_index = generate_grounded_question(
                        bounded, name, source, difficulty, previous, passages,
                        target_index, 1, None, guidance_override=extra,
                    )
                    guard.accept(question, source_topic=extra['topic'])
                    if language == 'vi':
                        questions.append(question)
                        used_evidence.append(evidence_index)
                    else:
                        pending_vi.append(question)
                except ChatFailure as error:
                    if error.status != 502:
                        last_error = error
                        fatal = True
                        break
            if fatal:
                break

    # Pass 2B: If still short of count, ask the LLM for an additional distinct detail
    # from rich sentences (>= 18 words) that already yielded a grounded question,
    # never re-running passages that already failed unconstrained generation in Pass 1.
    if not fatal and len(questions) + len(pending_vi) < count and calls < max_calls:
        rich_indices = [idx for idx in order if idx in used_evidence and len(passages[idx].split()) >= 18]
        for target_index in rich_indices:
            if len(questions) + len(pending_vi) >= count or calls >= max_calls:
                break
            previous = [*excluded, *(q['question'] for q in questions), *(q['question'] for q in pending_vi)]
            calls += 1
            try:
                question, evidence_index = generate_grounded_question(
                    bounded, name, source, difficulty, previous, passages,
                    target_index, 1, None, force_unconstrained=True,
                )
                guard.accept(question, source_topic=None)
                if language == 'vi':
                    questions.append(question)
                    used_evidence.append(evidence_index)
                else:
                    pending_vi.append(question)
            except ChatFailure as error:
                last_error = error
                logging.getLogger(__name__).warning('Quiz secondary candidate rejected: passage=%d code=%s',
                    target_index, getattr(error, 'code', error.status))
                if error.status != 502:
                    fatal = True
                    break

    if language == 'en' and pending_vi:
        existing_en = [*excluded, *(q['question'] for q in questions)]
        translated = []
        if translator is not None:
            try:
                translated = translator.translate_quiz_set(name, source, pending_vi, existing_en, len(pending_vi)).get('questions', [])
            except Exception as error:
                logging.getLogger(__name__).warning('Dedicated translator fallback on generated VI: %s', type(error).__name__)
        if not translated:
            translated, trans_error = _translate_candidates(bounded, name, pending_vi, existing_en)
            if trans_error is not None:
                last_error = trans_error
        questions.extend(translated)
        used_evidence.extend(q['evidenceQuote'] for q in translated)

    if not questions and last_error:
        raise last_error
    complete = len(questions) == count
    if not complete:
        if last_error:
            msg = str(last_error)
            if any(marker in msg for marker in ('TARGET_EVIDENCE', 'ANSWER_HINT', 'DISTRACTOR_CHOICES', 'EXPECTED_ANSWER', 'JSON')):
                msg = 'Một số đoạn tư liệu chưa đủ dữ kiện rõ để đặt câu hỏi trắc nghiệm bám sát nguồn.'
            warnings.append(msg)
        if len(order) < count and not source_questions:
            warnings.append('Chưa đủ đoạn tư liệu khác nhau để phân bổ mỗi câu một dữ kiện; hãy bổ sung nguồn.')
        warnings.insert(0, f'Mới tạo {len(questions)}/{count} câu hợp lệ. Bộ câu hỏi chưa hoàn tất; cần kiểm tra và tạo tiếp.')
    return {'requestedCount': count, 'generatedCount': len(questions), 'complete': complete,
        'isDraft': True, 'reviewRequired': True, 'distinctEvidenceCount': len(set(used_evidence)),
        'questions': questions, 'warnings': warnings}
