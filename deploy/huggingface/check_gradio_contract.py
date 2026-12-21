"""Check real Gradio HTTP/queue integration with a labelled model fixture.

Install the Gradio bundle requirements, then run:
python deploy/huggingface/check_gradio_contract.py --bundle <exported-folder>
This does NOT download a model, use CUDA or verify HF quota/inference quality.
"""
import argparse
import importlib.util
import importlib.metadata
import json
import os
from pathlib import Path
import secrets
import sys
import threading
import types
import httpx


def run(bundle, port):
    sys.path.insert(0, str(bundle.resolve()))
    os.environ['PORT'] = str(port)
    os.environ['GRADIO_SERVER_PORT'] = str(port)
    os.environ['AI_CHAT_SERVICE_KEY'] = secrets.token_urlsafe(32)
    os.environ['GRADIO_ANALYTICS_ENABLED'] = 'False'
    # HF may enable SSR by environment; the app must still start one listener.
    os.environ['GRADIO_SSR_MODE'] = 'true'
    fixture = {'question': 'Bình gốm dùng để làm gì?', 'options': ['Đựng nước', 'Dệt vải', 'Ghi chép', 'Nấu cơm'],
        'correctIndex': 0, 'explanation': 'Bình gốm được dùng để đựng nước.',
        'evidenceQuote': 'Bình gốm được dùng để đựng nước.'}
    fixtures = [fixture,
        {**fixture, 'question': 'Bình gốm được làm bằng chất liệu gì?', 'options': ['Đất nung', 'Sắt', 'Nhựa', 'Thủy tinh'], 'evidenceQuote': 'Chất liệu là đất nung.'},
        {**fixture, 'question': 'Miệng bình có đặc điểm gì?', 'options': ['Loe rộng', 'Thu hẹp', 'Thẳng đứng', 'Khép kín'], 'evidenceQuote': 'Miệng bình loe rộng.'},
        {**fixture, 'question': 'Thân bình có loại hoa văn gì?', 'options': ['Khắc chìm', 'In nổi', 'Dát vàng', 'Không trang trí'], 'evidenceQuote': 'Thân bình có hoa văn khắc chìm.'},
        {**fixture, 'question': 'Bình được làm bằng kỹ thuật gì?', 'options': ['Bàn xoay', 'Đúc khuôn', 'Thổi thủy tinh', 'In máy'], 'evidenceQuote': 'Bình được làm bằng kỹ thuật bàn xoay.'}]
    for item in fixtures[1:]: item['explanation'] = item['evidenceQuote']
    full_source = ' '.join(item['evidenceQuote'] for item in fixtures)

    class FixtureEngine:
        device = 'cpu-fixture'
        def __init__(self, **kwargs):
            self.lock = threading.Lock()
            self.force_duplicate = False
            self.fail_after = None
            self.fail_once = False
            self.wrong_evidence = False
            self.targets = []
        def generate_json(self, prompt, validator, **kwargs):
            from app.engine import ChatFailure
            payload = json.JSONDecoder().raw_decode(prompt.rsplit('<|im_start|>user\n', 1)[1].split('<|im_end|>')[0])[0]
            if kwargs.get('prefix', '').startswith(('Mời ', 'Theo tư liệu,', 'Chúng ta cùng', 'Trước khi ')):
                # Labelled writing fixture, not an inference-quality claim.
                narration = ('Mời quý khách dừng lại trước chiếc bình và cùng tìm hiểu thông tin về công dụng của hiện vật. '
                    'Theo tư liệu, đây là một chiếc bình gốm dùng để chứa nước. '
                    'Hãy dành một chút thời gian quan sát hiện vật trước khi tiếp tục hành trình tham quan. '
                    'Khi nhìn lại chiếc bình, quý khách hãy ghi nhớ công dụng đựng nước được giới thiệu trong tư liệu. '
                    'Đây là điểm chính mà phần giới thiệu muốn gửi tới quý khách khi quan sát hiện vật này.')
                if self.wrong_evidence:
                    narration += ' Hiện vật có từ năm 1900.'
                else:
                    # Distinct fixture paragraphs for the bounded three-part flow.
                    narration += [' Hãy bắt đầu quan sát.',' Hãy nhìn kỹ hiện vật.',' Cảm ơn quý khách.'][len(payload.get('alreadyWritten', []))]
                return validator(narration)
            if 'passage0' in payload:
                return validator(json.dumps({'title': 'The Ceramic Vessel', 'passage0': 'The vessel was used to hold water.'}))
            if 'option0' in payload:
                translations = {'Đựng nước': 'Holding water', 'Dệt vải': 'Weaving cloth', 'Ghi chép': 'Writing',
                                'Nấu cơm': 'Cooking rice', 'Thắp sáng': 'Lighting', 'Đựng thóc': 'Storing grain'}
                return validator(json.dumps({key: translations.get(value, value) if key.startswith('option') else
                    'What was the vessel used for?' if key == 'question' else 'The vessel held water.'
                    for key, value in payload.items()}))
            excluded = payload['EXCLUDED']
            if self.fail_once:
                self.fail_once = False
                raise ChatFailure('Invalid first fixture draft.', 502)
            if self.fail_after is not None and len(excluded) >= self.fail_after:
                raise ChatFailure('GPU quota fixture exhausted.', 503)
            target=payload.get('TARGET_EVIDENCE')
            if target:
                self.targets.append(target['id'])
                candidate=next((item for item in fixtures if item['evidenceQuote']==target['text']),fixture)
                if self.force_duplicate: candidate=fixture
                if self.wrong_evidence: candidate=fixtures[(target['id']+1)%len(fixtures)]
                candidate = {key: candidate[key] for key in ('question', 'options', 'correctIndex')}
                if payload.get('QUESTION_ONLY'): candidate={'question':candidate['question']}
            else:
                candidate=fixture
            return validator(json.dumps(candidate, ensure_ascii=False))

    replacement = types.ModuleType('pytorch_engine')
    replacement.TorchQuizEngine = FixtureEngine
    replacement.NARRATION_MODEL_ID = 'labelled-narration-model-fixture'
    replacement.NARRATION_REVISION = 'fixture'
    sys.modules['pytorch_engine'] = replacement
    spec = importlib.util.spec_from_file_location('space_entry', bundle / 'app.py')
    entry = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry)
    from cpu_studio import CpuStudio
    entry.CPU_STUDIO = CpuStudio(loader=FixtureEngine)
    # Exercise the actual SDK hook used by ZeroGPU, without claiming GPU access.
    from spaces.zero.gradio import one_launch
    hook_calls = []
    one_launch(lambda: hook_calls.append('startup'))
    entry.launch(prevent_thread_lock=True)
    report = {'model_fixture': True, 'real_model_inference': False, 'hf_zerogpu_tested': False,
        'dependencies': {name: importlib.metadata.version(name) for name in
            ('gradio', 'spaces', 'torch', 'transformers', 'huggingface-hub')}, 'checks': []}

    def check(label, actual, expected):
        report['checks'].append({'name': label, 'actual': actual, 'expected': expected, 'passed': actual == expected})

    try:
        with httpx.Client(base_url=f'http://127.0.0.1:{port}', timeout=40, trust_env=False) as client:
            check('UI', client.get('/').status_code, 200)
            check('ZeroGPU launch hook runs once (probe)', hook_calls, ['startup'])
            check('SSR disabled despite environment default', entry.demo.ssr_mode, False)
            config = client.get('/config').json()
            count_component = next(component for component in config['components'] if component['props'].get('label') == 'Số lượng câu hỏi')
            check('default quiz set size', count_component['props']['value'], 5)
            check('readiness', client.get('/ready').status_code, 200)
            payload = {'artifactId': 1, 'artifactName': 'Bình gốm DEMO',
                'sourceText': 'Bình gốm được dùng để đựng nước. Đây là tư liệu giả lập để kiểm thử phần mềm.',
                'mode': 'quiz', 'difficulty': 'easy'}
            route = '/api/v1/studio/drafts'
            headers = {'X-Service-Key': os.environ['AI_CHAT_SERVICE_KEY']}
            check('missing service key', client.post(route, json=payload).status_code, 401)
            check('missing key cannot initialize CPU fallback', entry.CPU_STUDIO.ready, False)
            check('forced CPU cannot bypass auth', client.post(route, headers={'X-AI-Runtime-Preference': 'cpu'}, json=payload).status_code, 401)
            narration_payload = {**payload, 'mode': 'narration', 'audience': 'children', 'tone': 'academic'}
            check('narration requires key', client.post(route, json=narration_payload).status_code, 401)
            narration = client.post(route, headers=headers, json=narration_payload)
            check('narration REST enters real Gradio queue', narration.status_code, 200)
            check('narration schema matches BE', sorted(narration.json()), ['evidenceQuotes', 'narrationText', 'title'])
            check('narration evidence comes only from source', all(q in narration_payload['sourceText'] for q in narration.json().get('evidenceQuotes', [])), True)
            entry.NARRATION_ENGINE.wrong_evidence = True
            invalid_narration = client.post(route, headers=headers, json=narration_payload)
            check('narration with invented numeric facts rejected', invalid_narration.status_code, 502)
            entry.NARRATION_ENGINE.wrong_evidence = False
            check('unknown studio mode rejected', client.post(route, headers=headers, json={**payload, 'mode': 'unknown'}).status_code, 422)
            check('short source', client.post(route, headers=headers, json={**payload, 'sourceText': 'short'}).status_code, 422)
            check('invalid difficulty', client.post(route, headers=headers, json={**payload, 'difficulty': 'invalid'}).status_code, 422)
            check('too many exclusions', client.post(route, headers=headers, json={**payload, 'excludeQuestions': ['x'] * 6}).status_code, 422)
            result = client.post(route, headers=headers, json=payload)
            check('REST through real Gradio queue', result.status_code, 200)
            report['quiz_response'] = result.json()
            check('raw quiz schema preserved',sorted(result.json()),sorted(fixture))
            check('raw quiz correct answer grounded',result.json()['options'][result.json()['correctIndex']].casefold(),'đựng nước')
            duplicate = client.post(route, headers=headers, json={**payload, 'excludeQuestions': [fixture['question']]})
            check('duplicate fixture quiz rejected', duplicate.status_code, 502)
            entry.ENGINE.fail_after = 0
            quota = client.post(route, headers=headers, json=payload)
            check('GPU quota uses real CPU adapter fixture', quota.status_code, 200)
            check('CPU fallback runtime is explicit', quota.headers.get('X-AI-Runtime'), 'onnx-cpu')
            check('CPU fallback result is still grounded', quota.json().get('evidenceQuote'), fixture['evidenceQuote'])
            from hf_queue import queue_failure
            check('queue distinguishes GPU quota from model rejection', queue_failure('GPU quota exhausted').headers['X-AI-Error-Code'], 'HF_GPU_QUOTA')
            entry.ENGINE.fail_after = None
            original_queued_narration = entry.queued_narration
            async def unavailable_narration(body, x_service_key, ip_token=''):
                from fastapi import HTTPException
                raise HTTPException(503, 'HF chưa cấp được tiến trình suy luận. Vui lòng thử lại sau.',
                                    headers={'X-AI-Error-Code': 'HF_GPU_UNAVAILABLE'})
            entry.queued_narration = unavailable_narration
            try:
                unavailable = client.post(route, headers=headers, json=narration_payload)
                check('HF_GPU_UNAVAILABLE narration falls back to CPU', unavailable.status_code, 200)
                check('HF_GPU_UNAVAILABLE fallback runtime is explicit', unavailable.headers.get('X-AI-Runtime'), 'onnx-cpu')
            finally:
                entry.queued_narration = original_queued_narration
            cpu_narration = client.post(route, headers={**headers, 'X-AI-Runtime-Preference': 'cpu'}, json=narration_payload)
            check('explicit CPU narration is real validated output', cpu_narration.status_code, 200)
            check('explicit CPU runtime header', cpu_narration.headers.get('X-AI-Runtime'), 'onnx-cpu')
            for preference in ({}, {'X-AI-Runtime-Preference': 'cpu'}):
                for mode in ('narration', 'quiz'):
                    english = client.post(route, headers={**headers, **preference}, json={**payload, 'languageCode': 'en', 'mode': mode})
                    check(f'English {mode} via {preference or "queue"}', english.status_code, 200)
                    field = 'narrationText' if mode == 'narration' else 'explanation'
                    check(f'English {mode} content', 'water' in english.json().get(field, ''), True)
            batch_route = '/api/v1/studio/quiz-sets'
            batch_payload = {**payload, 'sourceText': full_source}
            check('batch requires service key', client.post(batch_route, json=batch_payload).status_code, 401)
            batch = client.post(batch_route, headers=headers, json=batch_payload)
            check('batch HTTP', batch.status_code, 200)
            batch = batch.json()
            report['five_question_fixture_response'] = batch
            check('default batch generates five', batch['generatedCount'], 5)
            check('five-question batch is complete', batch['complete'], True)
            check('five unique questions', len(set(q['question'] for q in batch['questions'])), 5)
            check('five distinct source facts', len(set(q['evidenceQuote'] for q in batch['questions'])),5)
            check('four options per question', [len(q['options']) for q in batch['questions']], [4]*5)
            check('batch count three', client.post(batch_route, headers=headers, json={**batch_payload,'count':3}).json()['generatedCount'], 3)
            check('unsupported count', client.post(batch_route, headers=headers, json={**batch_payload,'count':2}).status_code, 422)
            # The current FE still requests five single-item BE drafts with exclusions.
            previous=[]
            for _ in range(5):
                item=client.post(route, headers=headers, json={**batch_payload,'excludeQuestions':previous})
                if item.status_code != 200: break
                previous.append(item.json()['question'])
            check('legacy FE five sequential drafts', len(set(previous)), 5)
            entry.ENGINE.force_duplicate = True
            partial=client.post(batch_route, headers=headers,json=batch_payload).json()
            check('duplicate does not pad batch', partial['generatedCount'], 1)
            check('duplicate batch marked incomplete', partial['complete'], False)
            check('partial batch explains failure', bool(partial['warnings']), True)
            entry.ENGINE.force_duplicate = False
            entry.ENGINE.fail_after = 2
            partial=client.post(batch_route, headers=headers,json=batch_payload).json()
            check('quota failure preserves two valid questions', partial['generatedCount'], 2)
            check('quota failure is incomplete', partial['complete'], False)
            entry.ENGINE.fail_after = None
            from quiz_set import generate_quiz_set
            from app.engine import ChatFailure
            try:
                generate_quiz_set(entry.ENGINE, 'Bình', full_source, 'easy', [], 5, budget_seconds=0)
                expired = False
            except ChatFailure as error:
                expired = error.status == 504
            check('batch deadline enforced', expired, True)
            from grounded_quiz import validate_indexed_question, evidence_passages
            passages = evidence_passages(full_source)
            raw={'question':fixture['question'],'options':fixture['options'],'correctIndex':0}
            grounded, _ = validate_indexed_question(json.dumps(raw), full_source, passages,0, [])
            check('quote is copied exactly from selected source', grounded['evidenceQuote'], passages[0])
            for label, bad, target in [('out-of-range evidence index',raw,999),
                ('wrong evidence for correct option',raw,1),
                ('invented quote field',{**raw,'evidenceQuote':'Invented text.'},0),
                ('model cannot override assigned source',{**raw,'evidenceIndex':1},0)]:
                try:
                    validate_indexed_question(json.dumps(bad), full_source, passages,target, [])
                    rejected=False
                except ChatFailure:
                    rejected=True
                check(label+' rejected', rejected, True)
            long_source='A'*1100+' '+full_source
            check('long source passages are exact substrings', all(part in long_source and 6<=len(part)<=1000 for part in evidence_passages(long_source)),True)
            check('duplicate source passages deduplicated',len(evidence_passages(full_source+' '+full_source)),5)
            entry.ENGINE.fail_once=True
            retried=client.post(batch_route,headers=headers,json=batch_payload).json()
            check('one invalid draft retried within batch budget', retried['generatedCount'],5)
            entry.ENGINE.wrong_evidence=True
            try:
                entry.gpu_quiz('Bình',full_source,'easy',[],5)
                worker_message=False
            except entry.gr.Error as error:
                worker_message=any(word in str(error) for word in ('đoạn tư liệu','dữ kiện'))
            finally:
                entry.ENGINE.wrong_evidence=False
            check('GPU worker preserves actionable validation error',worker_message,True)
    finally:
        entry.demo.close()
    return report


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--port', type=int, default=17861)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = run(args.bundle, args.port)
    if args.output: args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if not all(item['passed'] for item in result['checks']): sys.exit(1)
