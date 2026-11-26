"""Mock GPT reasoning, but produce and raster-verify real PDFs on original slides."""
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pymupdf
from fastapi.testclient import TestClient
import lecture_manager as manager
import study_rewrite as engine
import study_room as room
import study_site as site


class ImmediatePool:
    def submit(self, fn, *args):
        fn(*args)


class RewriteFlow(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=manager.ROOT / 'output')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.materials = self.root / 'materials'
        self.week = self.materials / 'ReinforcementLearning' / 'week01'
        self.week.mkdir(parents=True)
        self.data = self.root / 'data'
        self.data.mkdir()
        self.source = self.week / 'lesson.pdf'
        self.reference = self.week / 'lesson_annotated.pdf'
        with pymupdf.open() as pdf:
            for title in ['Reward. What is reward?', 'Policy update and baseline.']:
                page = pdf.new_page(width=600, height=400)
                page.insert_text((40,60),title,fontsize=18)
            pdf.save(self.source)
        with pymupdf.open(self.source) as pdf:
            for page in pdf:
                page.set_mediabox(pymupdf.Rect(0,0,1000,400))
                page.insert_text((650,70),'OUTDATED REFERENCE ONLY',fontsize=13)
            pdf.save(self.reference)
        self.original_bytes = self.source.read_bytes()
        self.reference_bytes = self.reference.read_bytes()
        self.transcript = self.week / 'transcript.json'
        manager.write_json(self.transcript,{'segments':[
            {'start':10,'end':20,'text':'보상은 환경이 준 결과입니다. 기말 시험에 이 개념이 나옵니다.'},
            {'start':30,'end':45,'text':'베이스라인은 분산을 줄입니다. 이 식을 꼭 기억하세요.'}]})
        self.report = engine.sidecar(self.reference,'verification')
        manager.write_json(self.report,{'source':str(self.source),'transcript':str(self.transcript)})
        self.calls = []
        for owner,key,value in [(room,'MATERIALS',self.materials),(room,'DATA',self.data),
                                (room,'DB',self.data/'room.sqlite3'),(site,'MATERIALS',self.materials),
                                (site,'DATA',self.data),(engine,'pool',ImmediatePool())]:
            patcher=patch.object(owner,key,value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher=patch.object(room,'require_codex',return_value='mock-codex')
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher=patch.object(manager,'ask',side_effect=self.fake_ask)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client=TestClient(site.app)
        self.doc=next(iter(room.inventory()[1].values()))
        self.base='/api/room/documents/'+self.doc['id']

    def fake_ask(self,codex,folder,stage,instructions,data,**kwargs):
        self.calls.append((stage,data))
        if stage.startswith('prepare_'):
            self.assertNotIn('lecturenote_reference_only',data)
            rows=data['speech']
            return {'reviewed_range':[rows[0]['id'],rows[-1]['id']],
                    'mapping':[{'segments':[r['id']],'pages':[min(r['source_segment'],2)]} for r in rows]}
        if stage.startswith(('exam_','emphasis_')):
            self.assertNotIn('lecturenote_reference_only',data)
            rows=data['speech']
            kind='exam' if stage.startswith('exam_') else 'emphasis'
            row=rows[0] if kind=='exam' else rows[-1]
            quote='기말 시험에 이 개념이 나옵니다.' if kind=='exam' else '이 식을 꼭 기억하세요.'
            return {'reviewed_range':[rows[0]['id'],rows[-1]['id']],
                    'items':[{'segment':row['id'],'quote':quote,'topic':'보상' if kind=='exam' else '베이스라인'}]}
        if stage=='evidence_audit':
            return {'items':[{'id':c['id'],'status':'hold' if c['kind']=='exam' else 'accept',
                              'page':0 if c['kind']=='exam' else 2,
                              'reason':'발화자 원음 확인 필요' if c['kind']=='exam' else '원전사 문맥과 원본 2쪽 개념 일치'}
                             for c in data['candidates']]}
        if stage.startswith('study_sheet_'):
            return {'notes': [{**item, 'page_type': 'concept', 'learning_goal': 'Explain the main idea.',
                               'core_concept': item['body'][:100],
                               'keywords': [{'term': 'Reward', 'meaning': 'Outcome signal'}],
                               'steps': [], 'important_points': [{'point': 'Reward signal', 'reason': 'Core term.'}],
                               'takeaways': ['Connect the concept to its example.'],
                               'recall_questions': [{'question': 'What is reward?', 'answer': 'An outcome signal.'}]}
                              for item in data.get('existing_notes', data.get('notes_to_revise', []))]}
        if stage.startswith('rewrite_audit_'):
            self.assertNotIn('lecturenote_reference_only',data)
            return {'items':[{'page':p['page'],'status':'accept','reason':'원본과 전사 근거 일치, 보충 구분 확인'}
                             for p in data['original_pages']]}
        if stage.startswith('rewrite_'):
            self.assertTrue(data['lecturenote_reference_only'])
            self.assertTrue(all(Path(image).is_file() for image in kwargs['images']))
            result=[]
            for p in data['original_pages']:
                number=p['page']
                ids=data['page_mapping'][str(number)]
                result.append({'page':number,'body':('보상은 환경이 제공하는 결과값으로 행동의 결과를 평가합니다.'
                              if number==1 else '베이스라인은 기대 그래디언트를 유지하면서 추정의 분산을 줄입니다.') if ids else '',
                               'segments':ids,'anchor':'','supplement':'보충 설명: 간단한 예제를 통해 원리를 확인합니다.',
                               'questions':[{'question_quote':'What is reward?','answer':'환경이 행동 결과에 대해 주는 수치 신호입니다.'}]
                               if number==1 else []})
            return {'notes':result}
        raise AssertionError('Unexpected reasoning stage '+stage)

    def test_rewrite_job_publishes_on_original_and_preserves_reference_and_chat(self):
        with room.database() as conn:
            state=room.read_state(conn,self.doc['id'])
            state['history']=[{'role':'user','text':'saved question'},{'role':'assistant','text':'saved explanation'}]
            room.write_state(conn,self.doc['id'],state)
        result=self.client.post(self.base+'/rewrite')
        self.assertEqual(result.status_code,202,result.text)
        self.assertEqual(result.json()['status'],'done',result.text)
        detail=self.client.get(self.base).json()
        document=detail['document']
        self.assertTrue(document['has_rewrite'])
        self.assertTrue(document['has_reference'])
        self.assertEqual(detail['state']['history'],state['history'])
        fresh=room.document(self.doc['id'])
        self.assertEqual(fresh['rewritten'].parent,self.week)
        self.assertEqual(self.source.read_bytes(),self.original_bytes)
        self.assertEqual(self.reference.read_bytes(),self.reference_bytes)
        self.assertEqual(self.client.get(self.base+'/pdf?variant=original').content,self.original_bytes)
        self.assertEqual(self.client.get(self.base+'/pdf?variant=reference').content,self.reference_bytes)
        with pymupdf.open(fresh['rewritten']) as rewritten, pymupdf.open(self.source) as original:
            self.assertEqual(len(rewritten),2)
            text=''.join(p.get_text() for p in rewritten)
            self.assertNotIn('OUTDATED REFERENCE ONLY',text)
            self.assertIn('보상은환경이제공하는', ''.join(text.split()))
            self.assertIn('슬라이드질문', ''.join(text.split()))
            self.assertIn('교수님직접강조', ''.join(text.split()))
            self.assertNotIn('교수님직접시험언급', ''.join(text.split()))
            for source_page,page in zip(original,rewritten):
                self.assertEqual(source_page.get_pixmap().samples,page.get_pixmap(clip=source_page.rect).samples)
        report=self.client.get(self.base+'/rewrite-report').json()
        self.assertTrue(report['passed'])
        self.assertTrue(report['rendering']['passed'])
        self.assertEqual(report['mode'],'lecture')
        self.assertEqual(len(report['evidence']['accepted']),1)
        self.assertIn('hold',[item['status'] for item in report['evidence']['decisions']])
        self.assertEqual({c['stage'] for c in report['coverage']},{'prepare','exam','emphasis'})
        notes,evidence=room.verified_context(fresh)
        self.assertEqual(len(notes),2)
        self.assertEqual(evidence[0]['quote'],'이 식을 꼭 기억하세요.')
        self.assertEqual(len(room.inventory()[1]),1,'generated notes must not become another original PDF')
        qa=manager.ROOT/'output'/'study_room_qa'/'rewrite_visual'
        qa.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(fresh['rewritten'],qa/'mock_rewrite.pdf')
        manager.write_json(qa/'verification.json',report)
        with pymupdf.open(fresh['rewritten']) as pdf:
            for number,page in enumerate(pdf,1):
                page.get_pixmap(matrix=pymupdf.Matrix(1.2,1.2)).save(qa/f'page_{number}.png')

    def test_without_transcript_outputs_only_supplement_not_professor_claims(self):
        self.transcript.unlink()
        result=self.client.post(self.base+'/rewrite')
        self.assertEqual(result.json()['status'],'done',result.text)
        doc=room.document(self.doc['id'])
        report=manager.read_json(engine.sidecar(doc['rewritten'],'verification'))
        self.assertEqual(report['mode'],'reference')
        self.assertEqual(report['evidence']['accepted'],[])
        with pymupdf.open(doc['rewritten']) as pdf:
            text=''.join(p.get_text() for p in pdf)
            self.assertNotIn('강의 설명',text)
            self.assertNotIn('교수님 직접',text)
            self.assertIn('AI 보충',text)
        notes,evidence=room.verified_context(doc)
        self.assertEqual(len(notes),2)
        self.assertFalse(evidence)

    def test_failed_independent_review_does_not_publish_or_replace(self):
        original_fake=self.fake_ask
        def bad_audit(codex,folder,stage,instructions,data,**kwargs):
            result=original_fake(codex,folder,stage,instructions,data,**kwargs)
            if stage.startswith('rewrite_audit_'):
                result['items'][0].update(status='hold',reason='근거 부족')
            return result
        with patch.object(manager,'ask',side_effect=bad_audit):
            result=self.client.post(self.base+'/rewrite')
        self.assertEqual(result.json()['status'],'error')
        self.assertFalse(list(self.week.glob('*_gpt_notes_*.pdf')))
        self.assertEqual(self.reference.read_bytes(),self.reference_bytes)
        self.assertFalse(self.client.get(self.base).json()['document']['has_rewrite'])

    def test_coarse_timestamp_exports_and_wrong_report_are_handled(self):
        text=self.week/'export.txt'
        text.write_text('[00:05:00 ~ 00:10:00]\n첫 설명\n[00:10:00 ~ 00:10:30]\n다음 설명',encoding='utf8')
        segments=engine.parse_transcript(text)
        self.assertEqual([(s['start'],s['end']) for s in segments],[(300,600),(600,630)])
        manager.write_json(self.report,{'source':str(self.week/'other.pdf'),'transcript':str(text)})
        bundle=engine.inputs_for(self.doc)
        self.assertEqual(bundle['transcripts'],[])
        rows=[{'id':n,'text':'x'*500} for n in range(1,16)]
        chunks=engine.speech_chunks(rows,limit=2000)
        self.assertEqual(set().union(*({r['id'] for r in c} for c in chunks)),set(range(1,16)))
        self.assertTrue(set(r['id'] for r in chunks[0])&set(r['id'] for r in chunks[1]))

    def test_duplicate_rewrite_requests_reuse_running_job(self):
        pending=[]
        class QueuedPool:
            def submit(self,fn,*args):
                pending.append((fn,args))
        with patch.object(engine,'pool',QueuedPool()):
            first=self.client.post(self.base+'/rewrite').json()
            second=self.client.post(self.base+'/rewrite').json()
            self.assertEqual(first['id'],second['id'])
            self.assertEqual(len(pending),1)
        fn,args=pending.pop()
        fn(*args)
        self.assertEqual(self.client.get(self.base).json()['document']['rewrite_job']['status'],'done')

    def test_recording_build_automatically_runs_separate_gpt_rewrite(self):
        manager.write_json(self.week/'verification.json',{'source_pdf':str(self.source)})
        folder=self.data/uuid4().hex
        folder.mkdir()
        record={'id':folder.name,'course':'ReinforcementLearning','source_id':'week01/lesson.pdf',
                'created':'2026-11-24','status':'queued'}
        with patch.object(manager,'find_codex',return_value='mock-codex'),patch.object(manager,'run',return_value='Logged in using ChatGPT'),patch.object(manager,'process',return_value=self.reference),patch.object(site,'study_kit',return_value={'points':[],'cards':[]}):
            site.build(folder,record,site.Submission(pdf=str(self.source),transcript=str(self.transcript)))
        saved=manager.read_json(folder/'state.json')
        self.assertEqual(saved['status'],'done',saved)
        self.assertEqual(saved['reference_pdf'],str(self.reference))
        self.assertNotEqual(saved['pdf'],str(self.reference))
        self.assertEqual(saved['workflow'],'gpt_rewrite')
        self.assertTrue(Path(saved['pdf']).is_file())
        self.assertTrue(any(stage.startswith('rewrite_') for stage,_ in self.calls))


if __name__=='__main__':
    unittest.main(verbosity=2)
