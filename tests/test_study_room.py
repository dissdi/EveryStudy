"""Integration tests use isolated PDFs/data and explicitly mocked GPT output."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pymupdf
from fastapi.testclient import TestClient
import lecture_manager as manager
import study_site as site
import study_room as room
import study_rewrite as rewrite_engine


class ImmediatePool:
    def submit(self, fn, *args, **kwargs):
        fn(*args, **kwargs)


class StudyRoomFlow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=manager.ROOT / 'output')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.materials = self.root / 'materials'
        self.data = self.root / 'data'
        self.data.mkdir()
        self.pdf = self.materials / 'ReinforcementLearning' / 'week01' / 'lesson.pdf'
        self.pdf.parent.mkdir(parents=True)
        pdf = pymupdf.open()
        for text in ['Policy gradient definition and reward.', 'Actor critic baseline and variance.', 'Worked example: advantage.']:
            page = pdf.new_page()
            page.insert_text((50, 60), text)
        pdf.save(self.pdf)
        pdf.close()
        for week in ['week12', '2주차']:
            (self.pdf.parent.parent / week).mkdir()
        (self.materials / 'NewCourse' / '1주차').mkdir(parents=True)
        self.original = self.pdf.read_bytes()
        for owner, name, value in [(room, 'MATERIALS', self.materials), (room, 'DATA', self.data),
                                   (room, 'DB', self.data / 'room.sqlite3'), (site, 'MATERIALS', self.materials),
                                   (site, 'DATA', self.data), (site, 'pool', ImmediatePool())]:
            patcher = patch.object(owner, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(site.app)
        self.doc = next(d for d in room.inventory()[1].values() if d['title'] == 'lesson.pdf')
        self.base = '/api/room/documents/' + self.doc['id']
        self.calls = []
        self.ai = patch.object(manager, 'ask', side_effect=self.fake_ai).start()
        self.addCleanup(patch.stopall)
        patch.object(room, 'require_codex', return_value='mock-codex').start()

    def fake_ai(self, codex, folder, stage, instructions, data, **kwargs):
        self.calls.append((stage, data))
        self.assertTrue(all(Path(p).is_file() for p in kwargs.get('images', [])))
        if stage == 'question':
            page = data['current_page']
            result = {'question': 'Explain the role of a baseline.', 'answer': 'PRIVATE BASELINE ANSWER',
                    'explanation': 'PRIVATE EXPLANATION', 'hints': ['Recall variance.', 'Compare expectations.', 'Consider action independence.'],
                    'concept': 'baseline', 'difficulty': data['difficulty'], 'pages': [page]}
            kind = data.get('question_type', 'short_answer')
            result['question_type'] = kind
            if kind == 'multiple_choice':
                result.update(options=[{'id':'correct','text':'Reduces variance'}, {'id':'wrong','text':'Adds bias'},
                                       {'id':'other','text':'Changes action space'},
                                       {'id':'gradient','text':'Changes the expected policy gradient'}],
                              correct_option_ids=['correct'],
                              option_feedback={'wrong':'A baseline should not bias the expected gradient.',
                                               'other':'A baseline does not change the set of available actions.',
                                               'gradient':'An action-independent baseline leaves the expected gradient unchanged.'})
            elif kind == 'true_false':
                result.update(question='An action-independent baseline preserves the expected gradient.', correct_option_ids=['true'])
            elif kind == 'ordering':
                result.update(question='Put the policy update steps in order.',
                              options=[{'id':'a','text':'Observe state'}, {'id':'b','text':'Sample action'},
                                       {'id':'c','text':'Update policy'}], correct_order=['a','b','c'])
            return result
        if stage == 'answer':
            correct = data['student_message'] == 'baseline reduces variance'
            return {'verdict': 'correct' if correct else 'incorrect', 'correct': 'You identified a term.',
                    'missed': 'None' if correct else 'Expected policy gradient invariance.',
                    'explanation': 'A baseline reduces variance without changing the expected gradient.', 'pages': [2]}
        return {'answer': '자료 기반 설명 [PDF 2쪽]\n보충 설명: an illustrative example.', 'pages': [2]}

    def turn(self, text, action='auto', **extra):
        payload = {'text': text, 'action': action, 'request_id': uuid4().hex, 'page': 2, **extra}
        result = self.client.post(self.base + '/turn', json=payload)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def test_complete_learning_and_review_persistence(self):
        library = self.client.get('/api/room/library').json()['courses']
        self.assertIn('NewCourse', [c['id'] for c in library])
        weeks = next(c for c in library if c['id'] == 'ReinforcementLearning')['weeks']
        self.assertEqual([w['name'] for w in weeks], ['week01', '2주차', 'week12'])
        new_week = self.materials / 'NewCourse' / 'week13'
        new_week.mkdir()
        self.assertIn('week13', next(c for c in self.client.get('/api/room/library').json()['courses'] if c['id']=='NewCourse')['weeks'][-1]['name'])
        pdf = self.client.get(self.base + '/pdf?variant=original')
        self.assertEqual(pdf.status_code, 200)
        self.assertEqual(pdf.content, self.original)
        page = self.client.get(self.base + '/pages/2?variant=original')
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.content.startswith(b'\x89PNG'))
        state = self.turn('이 그림과 수식을 설명해줘')
        self.assertEqual(state['history'][-1]['pages'], [2])
        self.assertEqual(self.calls[-1][1]['current_page'], 2)
        self.assertFalse(self.doc['notes'])
        self.client.post(self.base + '/view', json={'page': 2, 'variant': 'original'})
        question = self.turn('이 페이지로만 문제 내줘')
        self.assertEqual(self.calls[-1][1]['scope'], 'page')
        serialized = json.dumps(question)
        self.assertNotIn('PRIVATE BASELINE ANSWER', serialized)
        self.assertNotIn('PRIVATE EXPLANATION', serialized)
        self.assertEqual(question['active_question']['pages'], [2])
        hint = self.turn('힌트 줘')
        self.assertIn('힌트 1', hint['history'][-1]['text'])
        hint = self.turn('힌트 줘')
        self.assertIn('힌트 2', hint['history'][-1]['text'])
        self.assertNotIn('PRIVATE', json.dumps(hint))
        feedback = self.turn('it increases variance', 'answer')
        self.assertIn('맞은 부분', feedback['history'][-1]['text'])
        self.assertIn('놓친 부분', feedback['history'][-1]['text'])
        self.assertIsNone(feedback['active_question'])
        reviews = self.client.get('/api/room/reviews').json()
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]['document']['week'], 'week01')
        self.assertNotIn('PRIVATE', json.dumps(reviews))
        other_browser = TestClient(site.app)
        restored = other_browser.get(self.base).json()['state']
        self.assertEqual(restored['history'], feedback['history'])
        self.assertEqual(restored['page'], 2)
        replay = self.turn('다시 풀기', 'replay', question_id=reviews[0]['question']['id'])
        self.assertEqual(replay['active_question']['question'], reviews[0]['question']['question'])
        self.assertEqual(replay['active_question']['attempts'], [])
        self.assertNotIn('PRIVATE', json.dumps(replay['active_question']))
        self.turn('baseline reduces variance', 'answer')
        again = self.turn('방금 틀린 개념으로 한 문제 더')
        self.assertTrue(self.calls[-1][1]['recent_mistakes'])
        self.assertEqual(again['active_question']['concept'], 'baseline')
        easier = self.turn('더 쉽게 문제 내줘', 'question')
        self.assertEqual(easier['active_question']['difficulty'], '쉬움')
        self.assertEqual(self.pdf.read_bytes(), self.original)

    def test_failure_is_atomic_idempotency_and_validation(self):
        payload = {'text': '문제 내줘', 'request_id': uuid4().hex, 'page': 2}
        first = self.client.post(self.base + '/turn', json=payload)
        second = self.client.post(self.base + '/turn', json=payload)
        self.assertEqual(first.json(), second.json())
        self.assertEqual(len(self.calls), 1)
        before = self.client.get(self.base).json()['state']
        with patch.object(room, 'ask_tutor', side_effect=RuntimeError('fixture failure')):
            failed = self.client.post(self.base + '/turn', json={'text':'test','action':'chat','page':2,'request_id':uuid4().hex})
        self.assertEqual(failed.status_code, 502)
        self.assertEqual(self.client.get(self.base).json()['state'], before)

    def test_click_questions_grade_without_another_gpt_call_and_restore(self):
        for kind in ('multiple_choice', 'true_false', 'ordering'):
            with self.subTest(kind=kind):
                state = self.turn('문제 내줘', question_type=kind)
                active = state['active_question']
                self.assertEqual(active['question_type'], kind)
                self.assertNotIn('result', active)
                self.assertNotIn('correct_option_ids', json.dumps(active))
                self.assertNotIn('correct_order', json.dumps(active))
                self.assertNotIn('PRIVATE', json.dumps(active))
                self.assertEqual(len({o['id'] for o in active['options']}), len(active['options']))
                self.assertNotIn('correct', [o['id'] for o in active['options']])
                self.assertNotIn('wrong', [o['id'] for o in active['options']])
                if kind == 'ordering':
                    self.assertNotEqual([o['text'] for o in active['options']],
                                        ['Observe state','Sample action','Update policy'])
                self.turn('힌트 줘')
                refreshed = TestClient(site.app).get(self.base).json()['state']['active_question']
                self.assertEqual(active['options'], refreshed['options'])
                self.assertNotIn('result', refreshed)
                by_text = {o['text']:o['id'] for o in active['options']}
                if kind == 'multiple_choice':
                    ids = [by_text['Reduces variance']]
                elif kind == 'true_false':
                    ids = [by_text['O · 맞다']]
                else:
                    ids = [by_text[text] for text in ('Observe state','Sample action','Update policy')]
                calls = len(self.calls)
                payload = {'text':'clicked answer','action':'answer','request_id':uuid4().hex,'page':2,
                           'question_id':active['id'],'option_ids':ids}
                with patch.object(room,'ask_tutor',side_effect=AssertionError('Click grading must not call GPT')):
                    response = self.client.post(self.base+'/turn',json=payload)
                self.assertEqual(response.status_code,200,response.text)
                answered = response.json()
                self.assertEqual(len(self.calls),calls)
                self.assertIsNone(answered['active_question'])
                last = answered['questions'][-1]
                self.assertEqual(last['verdict'],'correct')
                self.assertEqual(last['submitted_option_ids'],ids)
                self.assertIn('result',last)
                self.assertIn('정답입니다',answered['history'][-1]['text'])
                self.assertEqual(self.client.post(self.base+'/turn',json=payload).json(),answered)
                restored = TestClient(site.app).get(self.base).json()['state']
                self.assertEqual(restored['questions'][-1],last)
                replay = self.turn('다시 풀기','replay',question_id=last['id'])['active_question']
                self.assertEqual(replay['question_type'],kind)
                self.assertEqual(replay['submitted_option_ids'],[])
                self.assertNotIn('result',replay)
                self.assertNotIn('correct_option_ids',replay)

    def test_wrong_click_review_and_stale_or_invalid_clicks(self):
        state = self.turn('문제 내줘',question_type='multiple_choice')
        q = state['active_question']
        wrong = next(o['id'] for o in q['options'] if o['text']=='Adds bias')
        for ids in ([],['unknown'],[wrong,wrong],[o['id'] for o in q['options']]):
            response = self.client.post(self.base+'/turn',json={'text':'click','action':'answer','request_id':uuid4().hex,
                                       'page':2,'question_id':q['id'],'option_ids':ids})
            self.assertEqual(response.status_code,400,response.text)
            self.assertEqual(self.client.get(self.base).json()['state'],state)
        result = self.turn('selected','answer',question_id=q['id'],option_ids=[wrong])
        self.assertEqual(result['questions'][-1]['verdict'],'incorrect')
        self.assertTrue(result['questions'][-1]['review'])
        review = self.client.get('/api/room/reviews').json()
        self.assertEqual(review[0]['question']['question_type'],'multiple_choice')
        self.assertIn('A baseline should not bias',result['history'][-1]['text'])
        replay = self.turn('다시 풀기','replay',question_id=q['id'])
        stale = self.client.post(self.base+'/turn',json={'text':'click','action':'answer','request_id':uuid4().hex,
                                 'page':2,'question_id':q['id'],'option_ids':[wrong]})
        self.assertEqual(stale.status_code,409)
        self.assertEqual(self.client.get(self.base).json()['state'],replay)
        self.assertEqual(len(self.client.get('/api/room/reviews').json()),1)

    def test_interactive_contract_and_ordering_partial(self):
        state = self.turn('순서 맞추기 문제 내줘',question_type='multiple_choice')
        self.assertEqual(state['active_question']['question_type'],'ordering')
        q=state['active_question']
        by_text = {o['text']:o['id'] for o in q['options']}
        wrong_order = [by_text[t] for t in ('Observe state','Update policy','Sample action')]
        response=self.turn('order','answer',question_id=q['id'],option_ids=wrong_order)
        self.assertEqual(response['questions'][-1]['verdict'],'partial')
        self.assertTrue(response['questions'][-1]['review'])
        before=self.client.get(self.base).json()['state']
        malformed={'question':'bad','answer':'private','explanation':'private explanation','hints':['Hint'],
                   'concept':'concept','difficulty':'보통','pages':[2],
                   'options':[{'id':'a','text':'same'},{'id':'a','text':'same'}],'correct_option_ids':['a']}
        for change in ({},{'correct_option_ids':['missing']},{'correct_option_ids':[]},
                       {'question_type':'short_answer'}):
            if change:
                malformed['options']=[{'id':'a','text':'First'},{'id':'b','text':'Second'}]
            with patch.object(room,'ask_tutor',return_value={**malformed,**change}):
                bad=self.client.post(self.base+'/turn',json={'text':'문제 내줘','question_type':'multiple_choice',
                                     'request_id':uuid4().hex,'page':2})
            self.assertEqual(bad.status_code,502)
            self.assertEqual(self.client.get(self.base).json()['state'],before)
        bad = self.client.post(self.base + '/view', json={'page': 99})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.client.get(self.base + '/pdf?variant=invalid').status_code, 400)
        self.assertEqual(self.client.get(self.base + '/pages/0').status_code, 404)
        self.assertEqual(self.client.get(self.base, headers={'Origin':'https://untrusted.example'}).status_code, 403)
        self.assertEqual(self.client.get('/api/room/documents/'+'f'*32).status_code, 404)
        with patch.object(room, 'ask_tutor', return_value={'question':'bad','pages':[999]}):
            bad_ai = self.client.post(self.base + '/turn',json={'text':'문제 내줘','request_id':uuid4().hex,'page':2})
        self.assertEqual(bad_ai.status_code, 502)
        self.assertEqual(self.client.get(self.base).json()['state'], before)

    def test_new_notes_same_source_and_verified_context(self):
        audio = self.root / 'recording.wav'
        audio.write_bytes(b'fixture audio')
        transcript = self.root / 'transcript.json'
        manager.write_json(transcript, {'segments':[{'start':1.0,'end':3.0,'text':'이 개념은 꼭 기억하세요.'}]})
        self.client.get(self.base)
        conversation = self.turn('개념 설명해줘')
        def match(folder, record, pdfs):
            record.update(status='matched', message='fixture content matched',
                          match={'audio':site.file_stamp(audio),'pdf':site.file_stamp(self.pdf),
                                 'transcript':str(transcript),'segments':[1]})
            site.save(folder, record)
        with patch.object(site, 'explore_recording', side_effect=match):
            found = self.client.post('/api/matches',json={'course':'ReinforcementLearning','source_id':'week01/lesson.pdf'})
        lecture_id = found.json()['id']
        def make_notes(codex, audio_path, pdf_path, transcript_path, model, update, **kwargs):
            self.assertEqual(Path(pdf_path), self.pdf)
            folder = self.pdf.parent / 'lesson_annotated_fixture'
            folder.mkdir()
            final = folder / 'lesson_annotated.pdf'
            pdf = pymupdf.open(self.pdf)
            pdf[0].insert_text((50,100),'Professor fixture explanation.')
            pdf.save(final)
            pdf.close()
            manager.write_json(folder/'transcript.json',manager.read_json(transcript))
            evidence={'kind':'emphasis','quote':'꼭 기억하세요.','segment':1,'topic':'개념','start':1.0,'end':3.0,'page':1}
            manager.write_json(folder/'evidence.json',{'accepted':[evidence]})
            manager.write_json(folder/'page_notes.json',[{'page':1,'sections':[['강의 설명','fixture professor explanation']]}])
            manager.write_json(folder/'verification.json',{'source_pdf':str(self.pdf),'fixture':True})
            return final
        kit = {'points':[{'text':'fixture','page':1}], 'cards':[{'question':'Old question','answer':'Old answer','explanation':'Old explanation','page':1}]}
        def fake_rewrite(codex,source,reference,record,folder,update):
            final=source.with_name('lesson_gpt_notes_fixture.pdf')
            final.write_bytes(reference.read_bytes())
            stat,saved=source.stat(),final.stat()
            evidence=manager.read_json(reference.parent/'evidence.json')
            manager.write_json(rewrite_engine.sidecar(final,'page_notes'),manager.read_json(reference.parent/'page_notes.json'))
            manager.write_json(rewrite_engine.sidecar(final,'transcript'),manager.read_json(reference.parent/'transcript.json'))
            manager.write_json(rewrite_engine.sidecar(final,'verification'),{
                'workflow':'gpt_rewrite','passed':True,'source_pdf':str(source),
                'source_stat':[stat.st_size,stat.st_mtime_ns],'pdf_stat':[saved.st_size,saved.st_mtime_ns],
                'rendering':{'passed':True},'evidence':evidence})
            return final
        with patch.object(manager,'find_codex',return_value='mock-codex'),patch.object(manager,'run',return_value='Logged in using ChatGPT'),patch.object(manager,'process',side_effect=make_notes),patch.object(site,'study_kit',return_value=kit),patch.object(site,'rewrite_generated',side_effect=fake_rewrite):
            result = self.client.post('/api/matches/'+lecture_id+'/notes')
        self.assertEqual(result.status_code,202,result.text)
        detail = self.client.get(self.base).json()
        self.assertTrue(detail['document']['has_notes'])
        self.assertEqual(detail['state']['history'],conversation['history'])
        self.assertEqual(detail['document']['id'],self.doc['id'])
        self.assertEqual(len(detail['verified_evidence']),1)
        self.assertEqual(self.client.get(self.base+'/pdf').status_code,200)
        self.assertEqual(self.client.get(self.base+'/pdf?variant=original').content,self.original)
        with pymupdf.open(stream=self.client.get(self.base+'/pdf').content) as pdf:
            self.assertIn('Professor fixture explanation.',pdf[0].get_text())
        state = self.turn('교수 설명을 알려줘',variant='original')
        data=self.calls[-1][1]
        self.assertTrue(data['lecture_notes'])
        self.assertTrue(data['verified_evidence'])
        self.assertTrue(data['annotated_pages'])
        legacy=self.client.post('/api/room/import-legacy',json={'progress':{lecture_id:{'0':'again'}}})
        self.assertEqual(legacy.json()['imported'],1)
        self.assertEqual(self.client.post('/api/room/import-legacy',json={'progress':{lecture_id:{'0':'again'}}}).json()['imported'],0)
        self.assertEqual(len(self.client.get('/api/room/reviews').json()),1)


if __name__ == '__main__':
    unittest.main(verbosity=2)
