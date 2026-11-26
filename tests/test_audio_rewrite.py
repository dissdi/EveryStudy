"""Mock GPT, real multi-recording inputs, PDF publication/rendering and durable journals."""
from datetime import datetime
from pathlib import Path
import shutil
import unittest
from unittest.mock import patch
from uuid import uuid4
import wave

import pymupdf
from fastapi import HTTPException
from fastapi.testclient import TestClient
import test_study_rewrite as previous
import lecture_manager as manager
import study_audio_rewrite as audio
import study_links as links
import study_rewrite as engine
import study_room as room
import study_site as site


class AudioRewriteFlow(unittest.TestCase):
    def setUp(self):
        previous.RewriteFlow.setUp(self)
        class InlineQueue:
            def submit(self, fn, *args):
                fn(*args)
        self.audio_pool_patch = patch.object(audio, 'pool', InlineQueue())
        self.audio_pool_patch.start()
        self.addCleanup(self.audio_pool_patch.stop)
        self.audios, self.connection_jobs = [], []
        self.audit_image_batches = []
        for number in range(2):
            file = self.root / ('첫수업.wav' if number == 0 else '이어수업.wav')
            with wave.open(str(file), 'wb') as stream:
                stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                stream.writeframes(b'\0\0' * 800)
            transcript = self.root / f'speech_{number}.json'
            manager.write_json(transcript, {'segments': [{'start': 10, 'end': 25,
                'text': '보상은 환경이 준 결과입니다.' if number == 0 else '베이스라인은 분산을 줄입니다. 이 식을 꼭 기억하세요.'}]})
            job_id = uuid4().hex
            folder = self.data / job_id
            folder.mkdir()
            job = {'id': job_id, 'course': self.doc['course'], 'source_id': self.doc['source_id'],
                   'title': self.source.stem, 'week': self.week.name, 'status': 'matched',
                   'recording_id': links.key(file), 'created': f'2026-11-{23 + number}T10:00:00',
                   'match': {'pdf': site.file_stamp(self.source), 'audio': site.file_stamp(file),
                             'transcript': str(transcript), 'segments': [1]}}
            job['connection_log'] = links.store(site, job, self.source, file,
                datetime.fromisoformat(f'2026-11-{23 + number}T10:00:00+09:00'), [], '페이지는 재필기에서 확인')
            site.save(folder, job)
            self.audios.append(file)
            self.connection_jobs.append(job)
        self.doc = room.document(self.doc['id'])

    def fake_ask(self, codex, folder, stage, instructions, data, **kwargs):
        self.calls.append((stage, data))
        if stage.startswith('prepare_'):
            rows = data['speech']
            return {'reviewed_range': [rows[0]['id'], rows[-1]['id']],
                    'mapping': [{'segments': [row['id']], 'pages': [2 if '베이스라인' in row['text'] else 1]} for row in rows]}
        if stage.startswith(('exam_', 'emphasis_')):
            rows = data['speech']
            matching = [row for row in rows if '꼭 기억' in row['text']]
            return {'reviewed_range': [rows[0]['id'], rows[-1]['id']],
                    'items': [{'segment': matching[0]['id'], 'quote': '이 식을 꼭 기억하세요.', 'topic': '베이스라인'}]
                    if matching and stage.startswith('emphasis_') else []}
        if stage == 'evidence_audit':
            return {'items': [{'id': row['id'], 'status': 'accept', 'page': 2, 'reason': '교수 설명과 해당 식이 일치'} for row in data['candidates']]}
        if stage.startswith('study_sheet_'):
            return {'notes': [{**item, 'page_type': 'concept', 'learning_goal': 'Explain the main idea.',
                               'core_concept': item['body'][:100],
                               'keywords': [{'term': 'Reward', 'meaning': 'Outcome signal'}],
                               'steps': [], 'important_points': [{'point': 'Reward signal', 'reason': 'Core term.'}],
                               'takeaways': ['Connect the concept to its example.'],
                               'recall_questions': [{'question': 'What is reward?', 'answer': 'An outcome signal.'}]}
                              for item in data.get('existing_notes', data.get('notes_to_revise', []))]}
        if stage.startswith('rewrite_audit_'):
            self.audit_image_batches.append(kwargs.get('images', []))
            return {'items': [{'page': page['page'], 'status': 'accept', 'reason': '원본과 녹음 근거 대조 통과'} for page in data['original_pages']]}
        if stage.startswith('rewrite_'):
            return {'notes': [{'page': page['page'], 'body': '보상은 환경의 결과입니다.' if page['page'] == 1 else '베이스라인은 분산을 줄입니다.',
                              'segments': data['page_mapping'][str(page['page'])], 'anchor': '',
                              'supplement': '보충 설명: E[R] = Σ p(r)r. 기호의 뜻과 계산 순서를 확인합니다.',
                              'questions': [{'question_quote': 'What is reward?', 'answer': '환경이 행동에 주는 결과값입니다.'}] if page['page'] == 1 else []}
                             for page in data['original_pages']]}
        raise AssertionError(stage)

    def start(self, **body):
        response = self.client.post(self.base + '/audio-rewrite', json=body)
        self.assertEqual(response.status_code, 202, response.text)
        return response.json()

    def test_preview_all_recordings_then_render_without_reference_preserving_chat(self):
        self.reference.unlink()
        self.report.unlink()
        with room.database() as conn:
            state = room.read_state(conn, self.doc['id'])
            state.update(history=[{'role': 'user', 'text': 'saved question'}], questions=[{'id': 'saved', 'status': 'answered', 'review': True}])
            room.write_state(conn, self.doc['id'], state)
        preview = self.client.get(self.base + '/audio-rewrite').json()
        self.assertEqual(len(preview['recordings']), 2)
        self.assertTrue(preview['can_start'])
        with patch.object(manager, 'transcribe') as transcribe, patch.object(manager, 'match_material') as match:
            job = self.start(input_signature=preview['input_signature'])
            transcribe.assert_not_called()
            match.assert_not_called()
        self.assertEqual(job['status'], 'done', job)
        doc = room.document(self.doc['id'])
        self.assertFalse(doc['reference'])
        self.assertTrue(doc['rewritten'])
        self.assertTrue(self.audit_image_batches)
        self.assertTrue(all(batch for batch in self.audit_image_batches), 'independent page audit receives the actual slide images')
        self.assertEqual(self.source.read_bytes(), self.original_bytes)
        saved = self.client.get(self.base).json()['state']
        self.assertEqual(saved['history'], state['history'])
        with room.database() as conn:
            self.assertEqual(room.read_state(conn, self.doc['id'])['questions'], state['questions'])

        report = manager.read_json(engine.sidecar(doc['rewritten'], 'verification'))
        self.assertEqual({row['recording_name'] for row in report['transcript_sources']}, {p.name for p in self.audios})
        self.assertTrue(report['rendering']['passed'])
        self.assertEqual(report['reference_pdf'], None)
        text = ''
        with pymupdf.open(doc['rewritten']) as output, pymupdf.open(self.source) as original:
            self.assertEqual(len(output), len(original))
            for page, source in zip(output, original):
                text += page.get_text()
                self.assertEqual(page.get_pixmap(clip=source.rect).samples, source.get_pixmap().samples)
        self.assertIn('이어수업.wav', text)
        self.assertNotIn('OUTDATED REFERENCE ONLY', text)
        self.assertIn('교수님직접강조', ''.join(text.split()))
        self.assertEqual(self.client.post(self.base + '/view', json={'page': 2, 'variant': 'rewritten'}).status_code, 200)
        self.assertEqual(TestClient(site.app).get(self.base).json()['state']['page'], 2)
        journal = links.journal_path(self.source, 'pdf').read_text(encoding='utf-8')
        self.assertIn('재필기 검증: 통과', journal)
        self.assertIn('누적 확인 페이지: 1, 2', journal)
        qa = manager.ROOT / 'output' / 'study_room_qa' / 'audio_rewrite_visual'
        qa.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(doc['rewritten'], qa / 'mock_audio_rewrite.pdf')
        with pymupdf.open(doc['rewritten']) as pdf:
            for number, page in enumerate(pdf, 1):
                page.get_pixmap(matrix=pymupdf.Matrix(1.3, 1.3)).save(qa / f'page_{number}.png')


    def test_held_page_is_rewritten_and_audited_again_before_batch_passes(self):
        original = self.fake_ask
        repair_inputs = []
        def ask(codex, folder, stage, instructions, data, **kwargs):
            if stage == 'rewrite_audit_000':
                first = original(codex, folder, stage, instructions, data, **kwargs)
                first['items'][0] = {'page': 1, 'status': 'hold', 'reason': '전사에서 설명을 확인할 수 없음'}
                return first
            if stage == 'rewrite_repair_000_01':
                repair_inputs.append(data)
                old = data['notes_to_revise'][0]
                return {'notes': [{'page': 1, 'body': '', 'segments': [], 'anchor': old['anchor'],
                                   'supplement': '보충 설명: 슬라이드 내용을 바탕으로 정리했다.', 'questions': []}]}
            return original(codex, folder, stage, instructions, data, **kwargs)
        with patch.object(manager, 'ask', side_effect=ask):
            job = self.start()
        self.assertEqual(job['status'], 'done', job)
        self.assertEqual(len(repair_inputs), 1)
        self.assertEqual([page['page'] for page in repair_inputs[0]['original_pages']], [1])
        self.assertEqual(len(repair_inputs[0]['audit_findings']), 1)
        self.assertTrue(engine.valid_rewrite(Path(job['pdf']), self.source))

    def test_resumed_job_reuses_saved_transcript_alignment_and_review_stages(self):
        calls = []
        failures = [0]
        def ask(codex, folder, stage, instructions, data, **kwargs):
            if stage == 'rewrite_audit_000':
                result = self.fake_ask(codex, folder, stage, instructions, data, **kwargs)
                result['items'][0] = {'page': 1, 'status': 'hold', 'reason': '전사 근거 보완 필요'}
            elif stage == 'rewrite_repair_000_01' and failures[0] == 0:
                failures[0] += 1
                raise RuntimeError('simulated interruption after draft and audit')
            else:
                result = self.fake_ask(codex, folder, stage, instructions, data, **kwargs)
            manager.write_json(Path(folder) / f'{stage}.json', result)
            calls.append((stage, data))
            return result
        with patch.object(manager, 'ask', side_effect=ask):
            stopped = self.start()
        self.assertEqual(stopped['status'], 'error')
        old_job_id = stopped['id']
        self.assertTrue((self.data / 'rewrites' / old_job_id / 'audit' / 'prepare_001.json').is_file())
        first_call_count = len(calls)
        with patch.object(manager, 'ask', side_effect=ask):
            resumed = self.start()
        self.assertEqual(resumed['status'], 'done', resumed)
        self.assertEqual(resumed['id'], old_job_id)
        self.assertTrue(resumed['resumed'])
        resumed_stages = [name for name, _ in calls[first_call_count:]]
        self.assertFalse(any(name.startswith(('prepare_', 'exam_', 'emphasis_', 'evidence_audit'))
                             for name in resumed_stages))
        self.assertEqual(sum(name == 'rewrite_000' for name, _ in calls), 1)
        self.assertEqual(sum(name == 'rewrite_audit_000' for name, _ in calls), 1)
    def test_completed_result_reused_and_force_creates_new_preserving_previous(self):
        first = self.start()
        self.assertEqual(first['status'], 'done', first)
        calls = len(self.calls)
        second = self.start()
        self.assertEqual(second['id'], first['id'])
        self.assertTrue(second['reused'])
        self.assertEqual(len(self.calls), calls)
        third = self.start(force=True)
        self.assertEqual(third['status'], 'done', third)
        self.assertNotEqual(third['id'], first['id'])
        self.assertTrue(Path(first['pdf']).is_file())

    def test_pending_match_and_changed_audio_block_start(self):
        pending = dict(self.connection_jobs[0], status='searching', id=uuid4().hex)
        folder = self.data / pending['id']
        folder.mkdir()
        site.save(folder, pending)
        preview = self.client.get(self.base + '/audio-rewrite').json()
        self.assertFalse(preview['can_start'])
        self.assertEqual(self.client.post(self.base + '/audio-rewrite', json={}).status_code, 409)
        pending['status'] = 'cancelled'
        site.save(folder, pending)
        self.audios[1].write_bytes(b'changed')
        preview = self.client.get(self.base + '/audio-rewrite').json()
        self.assertFalse(preview['can_start'])
        self.assertTrue(preview['errors'])

    def test_cancelled_queue_and_failed_rewrite_preserve_previous_pdf(self):
        first = self.start()
        previous_bytes = Path(first['pdf']).read_bytes()
        pending = []
        class Queue:
            def submit(self, fn, *args):
                pending.append((fn, args))
        with patch.object(audio, 'pool', Queue()):
            queued = self.start(force=True)
            again = self.start(force=True)
            self.assertEqual(queued['id'], again['id'])
            self.assertEqual(len(pending), 1)
            self.assertEqual(self.client.post('/api/room/audio-rewrites/' + queued['id'] + '/cancel').status_code, 200)
        fn, args = pending.pop()
        fn(*args)
        self.assertEqual(engine.latest_job(self.data, self.doc['id'])['status'], 'cancelled')
        with patch.object(manager, 'ask', side_effect=RuntimeError('mock GPT outage')):
            failed = self.start(force=True)
            self.assertEqual(failed['status'], 'error')
        self.assertEqual(Path(first['pdf']).read_bytes(), previous_bytes)
        self.assertEqual(room.document(self.doc['id'])['rewritten'], Path(first['pdf']))

    def test_distinct_pdfs_can_queue_two_audio_rewrites_in_parallel(self):
        second_source = self.source.parent.parent / 'week02' / 'second.pdf'
        second_source.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.source, second_source)
        second_doc = next(doc for doc in room.inventory()[1].values() if doc['source'] == second_source)
        second_transcript = self.root / 'second_transcript.json'
        shutil.copyfile(self.connection_jobs[0]['match']['transcript'], second_transcript)
        recording = self.audios[0]
        connection_id = uuid4().hex
        folder = self.data / connection_id
        folder.mkdir()
        connection = {'id': connection_id, 'course': second_doc['course'], 'source_id': second_doc['source_id'],
                      'status': 'matched', 'recording_id': links.key(recording),
                      'match': {'pdf': site.file_stamp(second_source), 'audio': site.file_stamp(recording),
                                'transcript': str(second_transcript), 'segments': [1]}}
        site.save(folder, connection)
        pending = []
        class Queue:
            def submit(self, fn, *args):
                pending.append((fn, args))
        with patch.object(audio, 'pool', Queue()):
            first_plan = self.client.get(self.base + '/audio-rewrite').json()
            first_job = self.start(input_signature=first_plan['input_signature'])
            second_base = '/api/room/documents/' + second_doc['id']
            second_plan = self.client.get(second_base + '/audio-rewrite').json()
            self.assertTrue(second_plan['can_start'])
            second_response = self.client.post(second_base + '/audio-rewrite', json={
                'input_signature': second_plan['input_signature']})
            self.assertEqual(second_response.status_code, 202, second_response.text)
            second_job = second_response.json()
        self.assertEqual(first_job['status'], 'queued')
        self.assertEqual(second_job['status'], 'queued')
        self.assertNotEqual(first_job['id'], second_job['id'])
        self.assertEqual(len(pending), 2)
        self.assertEqual(audio.MAX_PARALLEL_REWRITES, 2)

    def test_time_connected_recording_transcribed_once_then_cache_reused(self):
        job = self.connection_jobs[0]
        Path(job['match']['transcript']).unlink()
        job['match'].update(method='download_time', segments=[])
        site.save(self.data / job['id'], job)
        def transcribe(file, model, path, update):
            manager.write_json(path, {'segments': [{'start': 10, 'end': 25, 'text': '보상은 환경이 준 결과입니다.'}]})
        with patch.object(manager, 'transcribe', side_effect=transcribe) as transcribe_call:
            first = self.start()
            self.assertEqual(first['status'], 'done', first)
            second = self.start()
            self.assertTrue(second['reused'])
            self.assertEqual(transcribe_call.call_count, 1)

    def test_completed_result_can_be_opened_without_a_new_login_check(self):
        first = self.start()
        with patch.object(room, 'require_codex', side_effect=HTTPException(503, 'offline')):
            second = self.start()
            self.assertEqual(second['id'], first['id'])
            self.assertTrue(second['reused'])

    def test_cancel_during_gpt_error_stays_cancelled_and_keeps_previous(self):
        first = self.start()
        def fail(codex, folder, stage, instructions, data, **kwargs):
            job = engine.latest_job(self.data, self.doc['id'])
            self.client.post('/api/room/audio-rewrites/' + job['id'] + '/cancel').raise_for_status()
            raise RuntimeError('network closed after cancellation')
        with patch.object(manager, 'ask', side_effect=fail):
            result = self.start(force=True)
        self.assertEqual(result['status'], 'cancelled')
        self.assertEqual(room.document(self.doc['id'])['rewritten'], Path(first['pdf']))

    def test_new_connection_during_rewrite_invalidates_input_snapshot(self):
        first = self.start()
        done = []
        def change(codex, folder, stage, instructions, data, **kwargs):
            if not done:
                done.append(True)
                extra = self.root / 'new_recording.wav'
                extra.write_bytes(self.audios[0].read_bytes())
                job = dict(self.connection_jobs[0], id=uuid4().hex)
                job['match'] = {**job['match'], 'audio': site.file_stamp(extra)}
                target = self.data / job['id']
                target.mkdir()
                site.save(target, job)
            return self.fake_ask(codex, folder, stage, instructions, data, **kwargs)
        with patch.object(manager, 'ask', side_effect=change):
            result = self.start(force=True)
        self.assertEqual(result['status'], 'error')
        self.assertIn('연결 목록', result['message'])
        self.assertEqual(room.document(self.doc['id'])['rewritten'], Path(first['pdf']))

    def test_progress_status_explains_failed_batch_and_remaining_pages(self):
        previous = self.start()
        previous_bytes = Path(previous['pdf']).read_bytes()
        def hold_page_audit(codex, folder, stage, instructions, data, **kwargs):
            result = self.fake_ask(codex, folder, stage, instructions, data, **kwargs)
            if stage.startswith('rewrite_audit_'):
                for item in result['items']:
                    item['status'] = 'hold'
                    item['reason'] = '모의 검증 보류'
            return result
        with patch.object(manager, 'ask', side_effect=hold_page_audit):
            failed = self.start(force=True)
        self.assertEqual(failed['status'], 'error')
        status = self.client.get(self.base + '/audio-rewrite/status').json()
        self.assertEqual(status['status'], 'error')
        self.assertEqual(status['phase'], 5)
        self.assertEqual(status['current_batch'], [1, 2])
        self.assertEqual(status['drafted_pages'], 2)
        self.assertEqual(status['verified_pages'], 0)
        self.assertEqual(status['remaining_pages'], 2)
        self.assertTrue(status['has_previous_result'])
        self.assertEqual(Path(previous['pdf']).read_bytes(), previous_bytes)


if __name__ == '__main__':
    unittest.main()
