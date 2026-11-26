"""Range persistence, source boundaries, citation viewing and review integration."""
import json
from pathlib import Path
import unittest
from uuid import uuid4
from unittest.mock import patch
from fastapi.testclient import TestClient
import pymupdf
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import study_room as room
import test_study_room as previous_tests


class ExamFlow(unittest.TestCase):
    turn = previous_tests.StudyRoomFlow.turn

    def setUp(self):
        previous_tests.StudyRoomFlow.setUp(self)
        self.course='ReinforcementLearning'
        for relative,text in [('2주차/second.pdf','INSIDE_SECOND_BASELINE'),('week12/outside.pdf','OUTSIDE_PDF_SECRET')]:
            target=self.materials/self.course/relative
            with pymupdf.open() as pdf:
                for _ in range(3):
                    page=pdf.new_page()
                    page.insert_text((50,60),text)
                pdf.save(target)
        foreign=self.materials/'NewCourse'/'1주차'/'foreign.pdf'
        foreign.write_bytes(self.original)
        docs=room.inventory()[1]
        self.second=next(d for d in docs.values() if d['title']=='second.pdf')
        self.outside=next(d for d in docs.values() if d['title']=='outside.pdf')
        self.foreign=next(d for d in docs.values() if d['title']=='foreign.pdf')
        self.scope_url='/api/room/courses/'+self.course+'/exam'
        self.desired=None

    def fake_ai(self,codex,folder,stage,instructions,data,**kwargs):
        result=previous_tests.StudyRoomFlow.fake_ai(self,codex,folder,stage,instructions,data,**kwargs)
        if self.desired is not None:
            result['citations']=self.desired
        return result

    def save(self,a,b):
        response=self.client.post(self.scope_url,json={'start_week':a,'end_week':b})
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def test_range_saved_per_course_and_updates_from_real_folders(self):
        config=self.save(1,2)
        self.assertEqual(config['pdf_count'],2)
        self.assertEqual(config['document_ids'],[self.doc['id'],self.second['id']])
        self.assertEqual(TestClient(room_app()).get(self.scope_url).json()['start_week'],1)
        foreign_url='/api/room/courses/NewCourse/exam'
        self.assertEqual(self.client.get(foreign_url).json()['enabled'],False)
        self.assertEqual(self.client.post(foreign_url,json={'start_week':1,'end_week':1}).status_code,200)
        self.assertEqual(self.client.get(self.scope_url).json()['end_week'],2)
        for a,b in [(2,1),(1,3),(99,99)]:
            response=self.client.post(self.scope_url,json={'start_week':a,'end_week':b})
            self.assertEqual(response.status_code,400)
            self.assertEqual(self.client.get(self.scope_url).json()['end_week'],2)
        empty=self.materials/self.course/'week07'
        empty.mkdir()
        self.assertEqual(self.client.post(self.scope_url,json={'start_week':7,'end_week':7}).status_code,400)
        new_pdf=self.materials/self.course/'2주차'/'new.pdf'
        new_pdf.write_bytes(self.original)
        self.assertEqual(self.client.get(self.scope_url).json()['pdf_count'],3)
        self.assertEqual(self.client.post(self.scope_url+'/mode',json={'mode':'exam'}).json()['mode'],'exam')
        cleared=self.client.post(self.scope_url,json={'clear':True}).json()
        self.assertFalse(cleared['enabled'])
        self.assertEqual(cleared['mode'],'pdf')

    def test_exam_context_excludes_outside_history_mistakes_and_pdf(self):
        self.save(1,2)
        with room.database() as conn:
            state=room.read_state(conn,self.doc['id'])
            state['history']=[{'role':'user','text':'OUTSIDE_HISTORY_SECRET'},
                              {'role':'assistant','text':'OUTSIDE_ANSWER_SECRET','citations':[{'document_id':self.outside['id'],'page':1}]}]
            state['questions']=[{'id':'old','question':'OUTSIDE_QUESTION_SECRET','answer':'OUTSIDE_ANSWER',
                                  'concept':'OUTSIDE_MISTAKE','status':'answered','review':True,'verdict':'incorrect',
                                  'citations':[{'document_id':self.outside['id'],'page':1}], 'pages':[], 'attempts':[]}]
            room.write_state(conn,self.doc['id'],state)
        self.desired=[{'document_id':self.second['id'],'page':2}]
        result=self.turn('시험 범위에서 객관식 문제 내줘',question_type='multiple_choice')
        payload=self.calls[-1][1]
        serialized=json.dumps(payload)
        self.assertNotIn('OUTSIDE_',serialized)
        self.assertNotIn(self.outside['id'],serialized)
        self.assertEqual({d['id'] for d in payload['documents']},{self.doc['id'],self.second['id']})
        self.assertEqual(payload['study_mode'],'exam')
        self.assertEqual(payload['user_exam_range'],{'start_week':1,'end_week':2})
        self.assertEqual(result['active_question']['citations'],self.desired)
        self.assertEqual(result['history'][-1]['citations'][0]['title'],'second.pdf')
        self.assertIn('OUTSIDE_HISTORY_SECRET',json.dumps(result))
        self.assertEqual(self.client.get(self.scope_url).json()['mode'],'exam')

    def test_invalid_sources_and_current_page_scope_fail_without_mutation(self):
        self.save(1,2)
        before=self.client.get(self.base).json()['state']
        for citation in [{'document_id':self.outside['id'],'page':1},{'document_id':self.foreign['id'],'page':1},
                         {'document_id':self.second['id'],'page':999}]:
            self.desired=[citation]
            response=self.client.post(self.base+'/turn',json={'text':'문제 내줘','mode':'exam','page':2,'request_id':uuid4().hex})
            self.assertEqual(response.status_code,502,response.text)
            self.assertEqual(self.client.get(self.base).json()['state'],before)
        self.desired=[{'document_id':self.second['id'],'page':2}]
        response=self.client.post(self.base+'/turn',json={'text':'이 페이지로만 문제 내줘','mode':'exam','page':2,'request_id':uuid4().hex})
        self.assertEqual(response.status_code,502)
        self.desired=[{'document_id':self.doc['id'],'page':2}]
        self.turn('이 페이지로만 문제 내줘',mode='exam')
        self.assertEqual({(p['document_id'],p['page']) for p in self.calls[-1][1]['pages']},{(self.doc['id'],2)})
        for context,status in [(self.outside['id'],409),(self.foreign['id'],400)]:
            response=self.client.post(self.base+'/turn',json={'text':'설명해줘','mode':'exam','context_document_id':context,'page':1,'request_id':uuid4().hex})
            self.assertEqual(response.status_code,status,response.text)

    def test_no_in_range_mistake_does_not_invent_another_concept(self):
        self.save(1,2)
        before=len(self.calls)
        state=self.turn('방금 틀린 개념으로 한 문제 더',mode='exam')
        self.assertEqual(len(self.calls),before)
        self.assertIsNone(state['active_question'])
        self.assertIn('오답이 아직 없습니다',state['history'][-1]['text'])

    def test_exam_answer_requires_unambiguous_pdf_citations(self):
        self.save(1,2)
        before=self.client.get(self.base).json()['state']
        response=self.client.post(self.base+'/turn',json={'text':'설명해줘','mode':'exam','page':2,'request_id':uuid4().hex})
        self.assertEqual(response.status_code,502)
        self.assertEqual(self.client.get(self.base).json()['state'],before)

    def test_reopening_pdf_does_not_wait_for_slow_gpt_response(self):
        started,release=Event(),Event()
        def delayed(*args,**kwargs):
            started.set()
            release.wait(10)
            return {'answer':'Finished','pages':[2]}
        with patch.object(room,'ask_tutor',side_effect=delayed),ThreadPoolExecutor(max_workers=2) as workers:
            pending=workers.submit(self.client.post,self.base+'/turn',json={'text':'설명해줘','page':2,'request_id':uuid4().hex})
            try:
                self.assertTrue(started.wait(3))
                reopened=workers.submit(self.client.get,self.base).result(timeout=3)
                self.assertEqual(reopened.status_code,200)
                self.assertEqual(reopened.json()['state']['history'],[])
            finally:
                release.set()
            self.assertEqual(pending.result(timeout=3).status_code,200)

    def test_citation_view_retains_conversation_and_changes_question_page_context(self):
        self.save(1,2)
        self.desired=[{'document_id':self.second['id'],'page':2}]
        original=self.turn('문제 내줘',mode='exam',question_type='multiple_choice')
        before=self.client.get('/api/room/documents/'+self.second['id']).json()['state']['history']
        view=self.client.post(self.base+'/view',json={'page':2,'variant':'original','context_document_id':self.second['id']})
        self.assertEqual(view.status_code,200)
        restored=self.client.get(self.base).json()['state']
        self.assertEqual(restored['history'],original['history'])
        self.assertEqual(restored['active_question']['id'],original['active_question']['id'])
        self.assertEqual(restored['context']['document_id'],self.second['id'])
        self.turn('지금 그림 설명해줘',mode='exam',context_document_id=self.second['id'])
        self.assertEqual(self.calls[-1][1]['document']['id'],self.second['id'])
        self.assertEqual(self.calls[-1][1]['current_page'],2)
        self.assertEqual(self.client.get('/api/room/documents/'+self.second['id']).json()['state']['history'],before)
        self.client.post(self.base+'/view',json={'page':1,'variant':'original'})
        self.assertIsNone(self.client.get(self.base).json()['state']['context'])

    def test_review_filter_uses_actual_cited_pdf_and_keeps_outside_records(self):
        self.save(2,2)
        self.desired=[{'document_id':self.second['id'],'page':2}]
        question=self.turn('문제 내줘',mode='exam',context_document_id=self.second['id'],question_type='multiple_choice')['active_question']
        wrong=next(o['id'] for o in question['options'] if o['text']=='Adds bias')
        self.turn('clicked','answer',mode='exam',context_document_id=self.second['id'],question_id=question['id'],option_ids=[wrong])
        inside=self.client.get('/api/room/reviews?course='+self.course+'&scope=exam').json()
        self.assertEqual(len(inside),1)
        self.assertTrue(inside[0]['in_exam'])
        history=self.client.get(self.base).json()['state']['history']
        self.save(12,12)
        self.assertEqual(self.client.get('/api/room/reviews?scope=exam').json(),[])
        self.assertEqual(len(self.client.get('/api/room/reviews').json()),1)
        self.assertEqual(self.client.get(self.base).json()['state']['history'],history)
        self.client.post(self.scope_url,json={'clear':True})
        replay=self.turn('다시 풀기','replay',question_id=question['id'],context_document_id=self.second['id'])
        self.assertNotIn('result',replay['active_question'])


def room_app():
    import study_site
    return study_site.app


if __name__=='__main__':
    unittest.main(verbosity=2)
