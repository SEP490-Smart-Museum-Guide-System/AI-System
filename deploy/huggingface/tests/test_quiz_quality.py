"""Adversarial checks for fact diversity and bounded recovery; no model download."""
import json
from pathlib import Path
import sys
import threading
import unittest

ROOT=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(ROOT/'deploy/huggingface/gradio-quiz'))
sys.path.insert(0,str(ROOT/'AI Chat'))
from app.engine import ChatFailure
from grounded_quiz import evidence_passages, validate_indexed_question
from quiz_quality import CandidateFailure, DiversityGuard, evidence_order, facet, question_guidance, questions_equivalent
from quiz_set import generate_quiz_set
from vi_en_translator import ViEnTranslator

NAME='Bình gốm DEMO'
FACTS=[
 ('Bình gốm được dùng để đựng nước.','Bình gốm dùng để làm gì?',['Đựng nước','Dệt vải','Ghi chép','Nấu cơm']),
 ('Chất liệu là đất nung.','Bình gốm được làm bằng chất liệu gì?',['Đất nung','Sắt','Nhựa','Thủy tinh']),
 ('Miệng bình loe rộng.','Miệng bình có đặc điểm gì?',['Loe rộng','Thu hẹp','Thẳng đứng','Khép kín']),
 ('Thân bình có hoa văn khắc chìm.','Thân bình có loại hoa văn gì?',['Khắc chìm','In nổi','Dát vàng','Không trang trí']),
 ('Bình được làm bằng kỹ thuật bàn xoay.','Bình được làm bằng kỹ thuật gì?',['Bàn xoay','Đúc khuôn','Thổi thủy tinh','In máy']),
]
SOURCE=' '.join(item[0] for item in FACTS)


def draft(question,answer,quote):
    return {'question':question,'options':[answer,'Khác một','Khác hai','Khác ba'],'correctIndex':0,
        'explanation':quote,'evidenceQuote':quote}


class ScriptedEngine:
    def __init__(self, bad_first=False, all_bad=False, quota_after=None):
        self.lock=threading.Lock()
        self.calls=[]
        self.bad_first,self.all_bad,self.quota_after=bad_first,all_bad,quota_after

    def generate_json(self,prompt,validator,**kwargs):
        payload=json.loads(prompt.rsplit('<|im_start|>user\n',1)[1].split('<|im_end|>')[0])
        self.calls.append((payload,kwargs))
        if self.quota_after is not None and len(payload['EXCLUDED'])>=self.quota_after:
            raise ChatFailure('Quota hết.',503)
        if self.all_bad or (self.bad_first and payload['TARGET_EVIDENCE']['id']==0):
            raise CandidateFailure('grounding','Chọn lại đáp án từ đoạn mục tiêu.')
        quote=payload['TARGET_EVIDENCE']['text']
        match=next(row for row in FACTS if row[0]==quote)
        candidate={'question':match[1]} if payload.get('QUESTION_ONLY') else {'question':match[1],'options':match[2],'correctIndex':0}
        return validator(json.dumps(candidate,ensure_ascii=False))


class QualityTests(unittest.TestCase):
    def test_actual_failed_pair_is_a_paraphrase(self):
        self.assertTrue(questions_equivalent('Bình gốm DEMO được làm bằng cách nào?',
            'Bình gốm này được làm bằng cách nào?',NAME))

    def test_same_fact_with_different_quote_and_question_is_rejected(self):
        guard=DiversityGuard(NAME,[])
        guard.accept(draft('Bình gốm được làm bằng cách nào?','Bàn xoay',FACTS[4][0]))
        with self.assertRaises(CandidateFailure):
            guard.accept(draft('Phương pháp người thợ dùng là gì?','Kỹ thuật bàn xoay',
                'Người thợ dùng phương pháp bàn xoay để tạo bình.'))

    def test_distinct_shape_facts_remain_usable(self):
        guard=DiversityGuard(NAME,[])
        guard.accept(draft('Miệng bình có hình dạng gì?','Loe rộng',FACTS[2][0]))
        guard.accept(draft('Thân bình có hình dạng gì?','Hình trụ','Thân bình có hình trụ.'))
        self.assertEqual(len(guard.accepted),2)

    def test_source_answer_alone_does_not_make_wrong_topic_acceptable(self):
        with self.assertRaises(CandidateFailure) as error:
            DiversityGuard(NAME,[]).accept(draft('Bình được làm bằng cách nào?','Đựng nước',FACTS[0][0]))
        self.assertEqual(error.exception.code,'wrong_topic')

    def test_negative_question_is_not_accepted_as_positive_fact(self):
        with self.assertRaises(CandidateFailure):
            DiversityGuard(NAME,[]).accept(draft('Công dụng nào không đúng với bình?','Đựng nước',FACTS[0][0]))

    def test_actual_cpu_language_drift_is_rejected(self):
        with self.assertRaises(CandidateFailure) as error:
            DiversityGuard(NAME,[]).accept(draft('Bình gốm này được dùng để干嘛?','Đựng nước',FACTS[0][0]))
        self.assertEqual(error.exception.code,'language')

    def test_actual_cpu_english_and_nonsense_distractors_are_rejected(self):
        text=json.dumps({'question':'Chất liệu của bình là gì?',
            'options':['Đất nung','Ceramic','Nước','Sap chiên'],'correctIndex':0})
        with self.assertRaises(CandidateFailure):
            validate_indexed_question(text,FACTS[1][0],[FACTS[1][0]],0,[])

    def test_english_question_is_rejected_even_if_answer_is_vietnamese(self):
        with self.assertRaises(CandidateFailure):
            DiversityGuard(NAME,[]).accept(draft('What is this vase used for?','Đựng nước',FACTS[0][0]))

    def test_yes_no_question_with_source_grounded_options_is_rejected(self):
        with self.assertRaises(CandidateFailure) as error:
            DiversityGuard(NAME,[]).accept(draft('Miệng bình rộng không?','Loe rộng',FACTS[2][0]))
        self.assertEqual(error.exception.code,'yes_no_question')

    def test_yes_no_response_is_not_an_extractive_answer(self):
        text=json.dumps({'question':'Miệng bình rộng không?','options':['Có','Không','Rất rộng','Rất nhỏ'],'correctIndex':0})
        with self.assertRaises(CandidateFailure):
            validate_indexed_question(text,FACTS[2][0],[FACTS[2][0]],0,[])

    def test_legacy_exclusion_paraphrase_is_rejected(self):
        guard=DiversityGuard(NAME,['Bình gốm DEMO được làm bằng cách nào?'])
        with self.assertRaises(CandidateFailure):
            guard.accept(draft('Bình gốm này được làm bằng cách nào?','Bàn xoay',FACTS[4][0]))

    def test_clauses_are_original_substrings_and_metadata_is_not_a_fact(self):
        source='Chất liệu là đất nung, miệng bình loe rộng và thân bình có hoa văn khắc chìm. Bình được làm bằng kỹ thuật bàn xoay; bình được dùng để đựng nước. Đây là tư liệu giả lập để kiểm thử phần mềm.'
        parts=evidence_passages(source)
        self.assertEqual(len(parts),5)
        self.assertTrue(all(part in source for part in parts))

    def test_decimals_are_not_split_into_fake_facts(self):
        self.assertEqual(evidence_passages('Chiều cao của bình là 12,5 cm.'),['Chiều cao của bình là 12,5 cm.'])

    def test_material_answer_can_come_from_natural_source_wording(self):
        self.assertEqual(question_guidance(NAME,'Bình được làm từ gỗ.')['answer'],'gỗ')

    def test_made_since_a_year_is_not_misread_as_a_material(self):
        self.assertEqual(facet('Bình được làm từ năm 1840.'),'date')

    def test_metadata_alone_is_not_a_quiz_source(self):
        with self.assertRaises(ChatFailure):
            evidence_passages('Đây là tư liệu giả lập để kiểm thử phần mềm.')

    def test_fact_planner_prefers_distinct_topics_over_repeated_materials(self):
        parts=evidence_passages('Chất liệu là đất nung. Vật liệu làm từ đất nung. '+SOURCE)
        order=evidence_order(parts,NAME,[])
        self.assertEqual(len(order),5)
        self.assertEqual(len({facet(parts[i],NAME) for i in order[:5]}),5)

    def test_other_source_fact_can_be_a_distractor(self):
        text=json.dumps({'question':'Chất liệu của bình là gì?','options':['Đất nung','Đồng','Nhựa','Gỗ'],'correctIndex':0})
        result,_=validate_indexed_question(text,'Chất liệu là đất nung. Chuông được đúc bằng đồng.',
            ['Chất liệu là đất nung.','Chuông được đúc bằng đồng.'],0,[])
        self.assertEqual(result['options'][result['correctIndex']],'Đất nung')

    def test_generation_scans_next_fact_after_two_invalid_candidates(self):
        engine=ScriptedEngine(bad_first=True)
        result=generate_quiz_set(engine,NAME,SOURCE,'easy',[],3)
        self.assertTrue(result['complete'])
        self.assertEqual(result['generatedCount'],3)
        self.assertNotIn(FACTS[0][0],[q['evidenceQuote'] for q in result['questions']])
        self.assertTrue(engine.calls[1][0]['CORRECTION'])
        self.assertEqual([engine.calls[i][1]['temperature'] for i in (0,1)],[0.0,.35])

    def test_five_questions_cover_five_facts(self):
        result=generate_quiz_set(ScriptedEngine(),NAME,SOURCE,'easy',[],5)
        self.assertTrue(result['complete'])
        self.assertEqual(result['distinctEvidenceCount'],5)
        self.assertTrue(result['reviewRequired'])
        for item in result['questions']:
            self.assertEqual(len(item['options']),4)
            self.assertEqual(len(set(item['options'])),4)
            self.assertIn(item['options'][item['correctIndex']].casefold(),item['evidenceQuote'].casefold())

    def test_historical_prose_supplies_five_different_grounded_targets(self):
        source = """Trong thế kỷ XV–XVI, nghề sản xuất gốm tại Đại Việt phát triển mạnh mẽ, đặc biệt là dòng gốm hoa lam. Các sản phẩm gốm không chỉ phục vụ nhu cầu sinh hoạt trong nước mà còn trở thành mặt hàng xuất khẩu thông qua những tuyến thương mại hàng hải quốc tế.

Bên cạnh các loại bát, đĩa và bình truyền thống, những người thợ gốm còn sáng tạo các vật dụng mang hình dáng động vật và linh vật, trong đó có ấm hình chim phượng.

Những hiện vật cùng loại được tìm thấy trong tàu cổ Cù Lao Chàm là minh chứng cho sự phát triển của nghề gốm và vai trò của Đại Việt trong hoạt động giao thương quốc tế vào cuối thế kỷ XV.

Ngày nay, những chiếc ấm gốm hình chim phượng mang giá trị lịch sử, văn hóa và nghệ thuật, góp phần giới thiệu di sản gốm truyền thống Việt Nam đến công chúng trong nước và quốc tế."""
        class HintEngine(ScriptedEngine):
            def generate_json(self, prompt, validator, **kwargs):
                payload = json.loads(prompt.rsplit('<|im_start|>user\n',1)[1].split('<|im_end|>')[0])
                return validator(json.dumps({'question': payload['QUESTION_HINT']}))
        result = generate_quiz_set(HintEngine(), 'Ấm gốm hoa lam hình chim phượng', source, 'medium', [], 5)
        self.assertTrue(result['complete'])
        self.assertEqual(result['distinctEvidenceCount'], 5)
        answers = {q['options'][q['correctIndex']].casefold() for q in result['questions']}
        self.assertEqual(answers, {'gốm hoa lam', 'tuyến thương mại hàng hải quốc tế', 'chim phượng',
                                   'tàu cổ cù lao chàm', 'công chúng trong nước và quốc tế'})

    def test_go_cat_structured_facts_make_five_questions_without_sequential_llm_calls(self):
        source = ('Di tích khảo cổ Gò Cát nằm ở phường Bình Trưng Đông, quận 2 (nay là thành phố Thủ Đức), '
            'cách trung tâm Thành phố Hồ Chí Minh khoảng 8 km về hướng đông. '
            'Di tích được hai chuyên gia khảo cổ là ông Đặng Văn Thắng và ông Trần Hữu Mỹ phát hiện năm 1985. '
            'Di tích Gò Cát nằm trên một gò cát hay giồng cát, còn gọi là Gò Quéo hay Giồng Quéo. '
            'Gò cao hơn mặt ruộng khoảng 1m, ở độ cao khoảng 3m so với mực nước biển. '
            'Gò Cát dài khoảng 800m theo hướng Đông Tây. Diện tích khảo cổ khoảng 2ha. '
            'Tư liệu khai quật cho thấy nơi đây thuộc truyền thống văn hóa Đồng Nai, giai đoạn di tích khảo cổ Đốc Chùa.')

        class NeverCallModel:
            lock = threading.Lock()
            def generate_json(self, *args, **kwargs):
                raise AssertionError('Structured historical facts should not spend one model call per question')

        result = generate_quiz_set(NeverCallModel(), 'Di tích khảo cổ Gò Cát', source, 'easy', [], 5)
        self.assertTrue(result['complete'])
        self.assertEqual(result['generatedCount'], 5)
        self.assertEqual(result['distinctEvidenceCount'], 5)
        self.assertEqual(len({item['evidenceQuote'] for item in result['questions']}), 5)
        for item in result['questions']:
            self.assertEqual(len(item['options']), 4)
            self.assertIn(item['options'][item['correctIndex']].casefold(), item['evidenceQuote'].casefold())

    def test_no_server_question_is_filled_when_model_returns_empty_json(self):
        class EmptyModel(ScriptedEngine):
            def generate_json(self,prompt,validator,**kwargs):
                return validator('{}')
        with self.assertRaises(CandidateFailure) as error:
            generate_quiz_set(EmptyModel(),NAME,SOURCE,'easy',[],5)
        self.assertEqual(error.exception.code,'question_schema')

    def test_model_cannot_inject_uncontrolled_options_in_question_only_mode(self):
        class ExtraOptions(ScriptedEngine):
            def generate_json(self,prompt,validator,**kwargs):
                return validator(json.dumps({'question':'Bình gốm dùng để làm gì?',
                    'options':['Câu bịa'],'correctIndex':0}))
        with self.assertRaises(CandidateFailure) as error:
            generate_quiz_set(ExtraOptions(),NAME,SOURCE,'easy',[],5)
        self.assertEqual(error.exception.code,'question_schema')

    def test_insufficient_source_does_not_pad_to_five(self):
        result=generate_quiz_set(ScriptedEngine(),NAME,FACTS[0][0],'easy',[],5)
        self.assertFalse(result['complete'])
        self.assertEqual(result['generatedCount'],1)

    def test_quota_keeps_valid_questions_but_stops_generation(self):
        engine=ScriptedEngine(quota_after=2)
        result=generate_quiz_set(engine,NAME,SOURCE,'easy',[],5)
        self.assertFalse(result['complete'])
        self.assertEqual(result['generatedCount'],2)
        self.assertEqual(len(engine.calls),3)

    def test_retry_attempts_are_bounded_when_every_candidate_is_invalid(self):
        engine=ScriptedEngine(all_bad=True)
        with self.assertRaises(ChatFailure):
            generate_quiz_set(engine,NAME,SOURCE,'easy',[],5)
        self.assertLessEqual(len(engine.calls),15)

    def test_zero_budget_does_not_call_model(self):
        engine=ScriptedEngine()
        with self.assertRaises(ChatFailure) as error:
            generate_quiz_set(engine,NAME,SOURCE,'easy',[],5,budget_seconds=0)
        self.assertEqual(error.exception.status,504)
        self.assertEqual(len(engine.calls),0)

    def test_english_fast_path_batches_validated_source_questions(self):
        vi_result=generate_quiz_set(ScriptedEngine(),NAME,SOURCE,'easy',[],3)
        calls=[]
        class BatchEngEngine:
            lock=threading.Lock()
            def generate_json(self,prompt,validator,**kwargs):
                prefix=kwargs.get('prefix')
                calls.append(prefix)
                if prefix=='{"items":[':
                    return validator(json.dumps({'items':[
                        {'id':0,'question':'What was this object used for?','explanation':'The vessel was used to store water.',
                         'option0':'Storing water','option1':'Weaving','option2':'Cooking','option3':'Writing'},
                        {'id':1,'question':'What material is the object made of?','explanation':'The material of the object is terracotta.',
                         'option0':'Terracotta','option1':'Wood','option2':'Glass','option3':'Iron'},
                    ]}))
                return validator(json.dumps(
                    {'question':'How is the mouth of the object shaped?','explanation':'The mouth of the vessel is wide.',
                     'option0':'Wide flare','option1':'Narrow','option2':'Flat','option3':'Pointed'}))
        en_result=generate_quiz_set(BatchEngEngine(),NAME,SOURCE,'easy',[],3,language='en',source_questions=vi_result['questions'])
        self.assertTrue(en_result['complete'])
        self.assertEqual(en_result['generatedCount'],3)
        self.assertEqual(calls,['{"items":[','{"question":'])

    def test_english_batch_falls_back_to_single_translation(self):
        vi_result=generate_quiz_set(ScriptedEngine(),NAME,SOURCE,'easy',[],3)
        calls=[]
        singles=[
            {'question':'What was this object used for?','explanation':'The vessel was used to store water.',
             'option0':'Storing water','option1':'Weaving','option2':'Cooking','option3':'Writing'},
            {'question':'What material is the object made of?','explanation':'The material of the object is terracotta.',
             'option0':'Terracotta','option1':'Wood','option2':'Glass','option3':'Iron'},
            {'question':'How is the mouth of the object shaped?','explanation':'The mouth of the vessel is wide.',
             'option0':'Wide flare','option1':'Narrow','option2':'Flat','option3':'Pointed'},
        ]
        class FallbackEngEngine:
            lock=threading.Lock()
            def generate_json(self,prompt,validator,**kwargs):
                prefix=kwargs.get('prefix')
                calls.append(prefix)
                if prefix=='{"items":[':
                    return validator('{invalid json')
                return validator(json.dumps(singles[len(calls)-2]))
        en_result=generate_quiz_set(FallbackEngEngine(),NAME,SOURCE,'easy',[],3,language='en',source_questions=vi_result['questions'])
        self.assertTrue(en_result['complete'])
        self.assertEqual(en_result['generatedCount'],3)
        self.assertEqual(calls,['{"items":[','{"question":','{"question":','{"question":'])

    def test_dedicated_cpu_translator_translates_five_questions_with_zero_llm_calls(self):
        from vi_en_translator import ViEnTranslator
        vi_result=generate_quiz_set(ScriptedEngine(),NAME,SOURCE,'easy',[],5)
        batch_calls=[]
        class StubMT:
            def translate_batch(self,texts):
                batch_calls.append(len(texts))
                return [f'EN: {t}' for t in texts]
        translator=ViEnTranslator(loader=StubMT)
        class NeverCallLLM:
            lock=threading.Lock()
            def generate_json(self,*args,**kwargs):
                raise AssertionError('LLM should not be called when dedicated CPU translator succeeds')
        en_result=generate_quiz_set(NeverCallLLM(),NAME,SOURCE,'easy',[],5,language='en',
                                    source_questions=vi_result['questions'],translator=translator)
        self.assertTrue(en_result['complete'])
        self.assertEqual(en_result['generatedCount'],5)
        self.assertEqual(len(batch_calls),1)
        for vi_q,en_q in zip(vi_result['questions'],en_result['questions']):
            self.assertEqual(en_q['correctIndex'],vi_q['correctIndex'])
            self.assertEqual(en_q['evidenceQuote'],vi_q['evidenceQuote'])
            self.assertEqual(len(set(en_q['options'])),4)

    def test_dedicated_cpu_translator_deduplicates_collapsed_options(self):
        from vi_en_translator import ViEnTranslator
        vi_result=generate_quiz_set(ScriptedEngine(),NAME,SOURCE,'easy',[],1)
        class CollapsingMT:
            def translate_batch(self,texts):
                return ['Same translation' for _ in texts]
        translator=ViEnTranslator(loader=CollapsingMT)
        en_result=translator.translate_quiz_set(NAME,SOURCE,vi_result['questions'],[],1)
        self.assertTrue(en_result['complete'])
        self.assertEqual(len(set(en_result['questions'][0]['options'])),4)

    def test_word_boundary_prevents_da_distractor_colliding_with_danh(self):
        quote='Ngư dân thường đánh bắt dọc ven biển bằng thuyền buồm.'
        payload=json.dumps({
            'question':'Theo tư liệu, ngư dân thường đánh bắt ở khu vực nào?',
            'options':['Ven biển','Đá','Núi cao','Sa mạc'],
            'correctIndex':0,
        },ensure_ascii=False)
        result,index=validate_indexed_question(payload,quote,[quote],0,[],'Thuyền cổ')
        self.assertEqual(index,0)
        self.assertEqual(result['correctIndex'],0)
        self.assertEqual(result['options'][0],'Ven biển')

        quote_num='Tháp cổ có chiều cao khoảng 21 m nhìn ra sông.'
        payload_num=json.dumps({
            'question':'Theo tư liệu, tháp cổ có chiều cao khoảng bao nhiêu?',
            'options':['21 m','1 m','5 m','8 m'],
            'correctIndex':0,
        },ensure_ascii=False)
        result_num,_=validate_indexed_question(payload_num,quote_num,[quote_num],0,[],'Tháp cổ')
        self.assertEqual(result_num['correctIndex'],0)
        self.assertEqual(result_num['options'][0],'21 m')

    def test_unconstrained_fallback_accepts_minor_paraphrase_and_rejects_fabricated_numbers(self):
        quote='Hiện vật góp phần phản ánh tinh thần sáng tạo, sự đoàn kết và vai trò của lực lượng thanh niên trong phong trào đấu tranh cách mạng của nhân dân Sài Gòn – Gia Định.'
        good=json.dumps({
            'question':'Hiện vật phản ánh điều gì trong phong trào đấu tranh cách mạng?',
            'options':[
                'Tinh thần sáng tạo, sự đoàn kết và vai trò của lực lượng thanh niên.',
                'Kỹ thuật đúc đồng thời cổ đại',
                'Hoạt động giao thương hàng hải quốc tế',
                'Nghệ thuật điêu khắc đá thời phong kiến',
            ],
            'correctIndex':0,
        },ensure_ascii=False)
        result,_=validate_indexed_question(good,quote,[quote],0,[],'Mõ tre')
        self.assertEqual(result['correctIndex'],0)

        paraphrased=json.dumps({
            'question':'Hiện vật thể hiện vai trò của lực lượng nào tại Sài Gòn – Gia Định?',
            'options':[
                'Tinh thần sáng tạo và đoàn kết của thanh niên',
                'Kỹ thuật đúc đồng thời cổ đại',
                'Hoạt động giao thương hàng hải quốc tế',
                'Nghệ thuật điêu khắc đá thời phong kiến',
            ],
            'correctIndex':0,
        },ensure_ascii=False)
        result2,_=validate_indexed_question(paraphrased,quote,[quote],0,[],'Mõ tre')
        self.assertEqual(result2['correctIndex'],0)

        fabricated_number=json.dumps({
            'question':'Hiện vật phản ánh phong trào năm 1945 như thế nào?',
            'options':[
                'Tinh thần sáng tạo, sự đoàn kết và vai trò của lực lượng thanh niên',
                'Kỹ thuật đúc đồng thời cổ đại',
                'Hoạt động giao thương hàng hải quốc tế',
                'Nghệ thuật điêu khắc đá thời phong kiến',
            ],
            'correctIndex':0,
        },ensure_ascii=False)
        with self.assertRaises(CandidateFailure) as ctx:
            validate_indexed_question(fabricated_number,quote,[quote],0,[],'Mõ tre')
        self.assertEqual(ctx.exception.code,'grounding')

    def test_go_cat_extracts_culture_and_age_dating_facts(self):
        q1='Về niên đại, di tích Gò Cát tương đương giai đoạn di tích khảo cổ Dốc Chùa trong truyền thống văn hóa Đồng Nai, cách ngày nay khoảng 3000 năm.'
        q2='Niên đại nhiệt phát quang của gốm Gò Cát khoảng 3020 ± 604 BP và 1100 ± 220 BP.'
        g1=question_guidance('Di tích khảo cổ Gò Cát',q1)
        g2=question_guidance('Di tích khảo cổ Gò Cát',q2)
        self.assertEqual(g1['topic'],'culture')
        self.assertEqual(g1['answer'],'văn hóa Đồng Nai')
        self.assertGreaterEqual(len(g1['distractors']),3)
        self.assertEqual(g2['topic'],'age_dating')
        self.assertEqual(g2['answer'],'khoảng 3020 ± 604 BP')
        self.assertGreaterEqual(len(g2['distractors']),3)

    def test_dedicated_cpu_translator_translates_narration_preserving_paragraphs_and_quotes(self):
        class FakeBackend:
            def __init__(self):
                self.calls = 0
            def translate_batch(self, texts):
                self.calls += 1
                mapping = {
                    'Bình gốm hoa nâu': 'Brown-glazed ceramic vase',
                    'Bình gốm có hình dáng độc đáo từ thời Lý.': 'The ceramic vase features a unique shape from the Ly dynasty.',
                    'Bình được chế tác thủ công với hoa văn khắc chìm tinh tế.': 'The vase was handcrafted with delicate incised patterns.',
                }
                return [mapping.get(t, f'This is an English translation of {t}') for t in texts]

        fake = FakeBackend()
        translator = ViEnTranslator(loader=lambda: fake)
        source = 'Bình gốm hoa nâu thời Lý có dáng độc đáo. Hiện vật được chế tác thủ công với hoa văn khắc chìm.'
        vi_narration = 'Bình gốm có hình dáng độc đáo từ thời Lý.\n\nBình được chế tác thủ công với hoa văn khắc chìm tinh tế.'
        result = translator.translate_narration(
            'Bình gốm hoa nâu',
            source,
            source_title='Bình gốm hoa nâu',
            source_narration=vi_narration,
        )
        self.assertEqual(fake.calls, 1)
        self.assertEqual(result['title'], 'Brown-glazed ceramic vase')
        self.assertIn('\n\n', result['narrationText'])
        self.assertIn('Ly dynasty', result['narrationText'])
        self.assertIn('incised patterns', result['narrationText'])
        self.assertTrue(1 <= len(result['evidenceQuotes']) <= 3)
        self.assertTrue(all(q in source for q in result['evidenceQuotes']))

    def test_cpu_translator_keeps_paraphrased_and_cross_sentence_distractor_questions(self):
        source = (
            'Ấm gốm men ngọc có nắp là hiện vật gốm cổ Việt Nam có niên đại từ thế kỷ XIII đến thế kỷ XIV, '
            'thuộc giai đoạn phát triển rực rỡ của nghệ thuật gốm thời Lý – Trần. '
            'Hiện vật được chế tác từ gốm sành, trang trí hoa văn khắc chìm và phủ lớp men ngọc trong suốt. '
            'Ấm có thân tròn, chân đế thấp, quai nhỏ và nắp có núm cầm. '
            'Điểm nổi bật là vòi ấm được tạo hình đầu Makara – một linh vật thủy sinh trong thần thoại châu Á.'
        )
        vi_questions = [
            {
                # Cross-sentence distractor: 'Gốm sành' appears in sentence 2 while correct answer is in sentence 1.
                'question': 'Ấm gốm men ngọc có nắp thuộc giai đoạn nghệ thuật gốm thời nào?',
                'options': ['Thời Lý – Trần', 'Gốm sành', 'Thời nhà Nguyễn', 'Thời Đông Sơn'],
                'correctIndex': 0,
                'explanation': 'Ấm gốm men ngọc có nắp là hiện vật gốm cổ Việt Nam có niên đại từ thế kỷ XIII đến thế kỷ XIV, thuộc giai đoạn phát triển rực rỡ của nghệ thuật gốm thời Lý – Trần.',
                'evidenceQuote': 'Ấm gốm men ngọc có nắp là hiện vật gốm cổ Việt Nam có niên đại từ thế kỷ XIII đến thế kỷ XIV, thuộc giai đoạn phát triển rực rỡ của nghệ thuật gốm thời Lý – Trần.',
            },
            {
                # Paraphrased answer accepted by unconstrained fallback (token overlap >= 0.75).
                'question': 'Vòi ấm được tạo hình đặc biệt như thế nào?',
                'options': [
                    'Đầu Makara, linh vật thủy sinh trong thần thoại châu Á',
                    'Hình hoa sen nở bằng đồng nguyên khối',
                    'Hình rồng uốn lượn bằng gỗ chạm khắc',
                    'Hình chiếc lá trúc đơn giản không hoa văn',
                ],
                'correctIndex': 0,
                'explanation': 'Điểm nổi bật là vòi ấm được tạo hình đầu Makara – một linh vật thủy sinh trong thần thoại châu Á.',
                'evidenceQuote': 'Điểm nổi bật là vòi ấm được tạo hình đầu Makara – một linh vật thủy sinh trong thần thoại châu Á.',
            },
        ]

        class FakeMT:
            def translate_batch(self, texts):
                return [f'EN translation of {t}' for t in texts]

        translator = ViEnTranslator(loader=FakeMT)
        result = translator.translate_quiz_set('Ấm gốm men ngọc có nắp', source, vi_questions, [], 2)
        self.assertTrue(result['complete'])
        self.assertEqual(result['generatedCount'], 2)

    def test_cpu_translator_keeps_all_questions_when_english_stems_collide(self):
        source = (
            'Ấm có thân tròn và chân đế thấp. '
            'Quai ấm uốn cong và thân thon dài.'
        )
        vi_questions = [
            {
                'question': 'Thân ấm có hình dáng thế nào?',
                'options': ['Thân tròn', 'Thân vuông', 'Thân tam giác', 'Thân lục giác'],
                'correctIndex': 0,
                'explanation': 'Ấm có thân tròn và chân đế thấp.',
                'evidenceQuote': 'Ấm có thân tròn và chân đế thấp.',
            },
            {
                'question': 'Quai ấm có kiểu dáng ra sao?',
                'options': ['Uốn cong', 'Thẳng đứng', 'Gấp khúc', 'Bản dẹt'],
                'correctIndex': 0,
                'explanation': 'Quai ấm uốn cong và thân thon dài.',
                'evidenceQuote': 'Quai ấm uốn cong và thân thon dài.',
            },
        ]

        class FakeMT:
            def translate_batch(self, texts):
                mapping = {
                    'Thân ấm có hình dáng thế nào?': 'What shape is the body of the teapot?',
                    'Quai ấm có kiểu dáng ra sao?': 'What shape is the handle of the teapot?',
                }
                return [mapping.get(t, f'EN: {t}') for t in texts]

        translator = ViEnTranslator(loader=FakeMT)
        result = translator.translate_quiz_set('Ấm gốm', source, vi_questions, [], 2)
        self.assertTrue(result['complete'])
        self.assertEqual(result['generatedCount'], 2)
        self.assertEqual(len({q['question'] for q in result['questions']}), 2)


if __name__=='__main__':
    unittest.main()
