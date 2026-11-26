"""Timetable routing and persistent multi-recording page journals with mocked reasoning."""
from datetime import datetime
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import test_study_recordings as previous
import lecture_manager as manager
import study_links as links
import study_recordings as recordings
import study_room as room
import study_site as site


class ConnectionJournalFlow(unittest.TestCase):
    fake_ai = previous.RecordingFlow.fake_ai

    def setUp(self):
        previous.RecordingFlow.setUp(self)
        self.ds = self.materials / 'DataScience' / 'week12' / 'DS_W12.pdf'
        self.ds.parent.mkdir(parents=True)
        self.ds.write_bytes(self.pdf.read_bytes())
        self.ds_old = self.ds.parent.parent / 'week01' / 'DS_W1.pdf'
        self.ds_old.parent.mkdir()
        self.ds_old.write_bytes(self.pdf.read_bytes())
        self.ds_doc = next(d for d in room.inventory()[1].values() if d['source'] == self.ds)
        self.started = datetime.fromisoformat('2026-11-24T10:03:00+09:00')
        patch.object(recordings, 'recording_time', return_value=(self.started, 'media_container')).start()
        patch.object(site, 'recording_time', return_value=(self.started, 'media_container')).start()
        self.pages = [2]
        self.coverage_calls = []
        patch.object(manager, 'find_codex', return_value='mock').start()
        self.transcribe = patch.object(manager, 'transcribe', side_effect=self.fake_transcribe).start()
        self.match = patch.object(manager, 'match_material', return_value=(self.ds, [1])).start()
        patch.object(manager, 'ask', side_effect=self.reason).start()

    def reason(self, codex, scratch, stage, instructions, data, **kwargs):
        self.assertEqual(stage, 'recording_coverage')
        self.coverage_calls.append(data)
        return {'pages': [{'page': page, 'segments': [1], 'reason': 'Baseline and variance are explained.'}
                          for page in self.pages]}

    def fake_transcribe(self, audio, model, output, update):
        manager.write_json(output, {'segments': [{'start': 12.5, 'end': 25, 'text': 'Policy gradient baseline reduces variance.'}]})

    def resolve(self, audio=None):
        selected = next(row for row in recordings.inventory(site).values() if row['_path'] == (audio or self.audio))
        response = self.client.post('/api/recordings/resolve', json={'recording_id': selected['id']})
        self.assertEqual(response.status_code, 202, response.text)
        return site.record_for(response.json()['id']), response.json()

    def test_tuesday_1003_uses_only_datascience_and_selects_pdf_by_content(self):
        job, _ = self.resolve()
        self.assertEqual(job['status'], 'matched')
        self.assertEqual(job['course'], 'DataScience')
        self.assertEqual(job['source_id'], 'week12/DS_W12.pdf')
        self.assertEqual(set(self.match.call_args.args[3]), {self.ds, self.ds_old})
        self.assertNotIn(self.pdf, self.match.call_args.args[3])
        self.assertEqual(job['connection_log']['confirmed_pages'], [2])
        self.assertEqual(job['connection_log']['last_confirmed_page'], 2)
        plan = self.client.get('/api/recordings/' + job['recording_id'] + '/plan').json()
        self.assertEqual(plan['course'], 'DataScience')
        self.assertEqual(len(plan['candidate_pdfs']), 2)

    def test_manual_wrong_course_blocked_until_explicit_override(self):
        recording_id = next(iter(recordings.inventory(site)))
        body = {'recording_id': recording_id, 'document_id': self.doc['id']}
        result = self.client.post('/api/recordings/connect', json=body)
        self.assertEqual(result.status_code, 409)
        self.assertIn('데이터과학', result.json()['detail'])
        self.transcribe.assert_not_called()
        result = self.client.post('/api/recordings/connect', json={**body, 'allow_timetable_override': True})
        self.assertEqual(result.status_code, 202)

    def test_plain_text_beside_both_files_and_repeat_reuses_without_gpt(self):
        first, _ = self.resolve()
        for file in [links.journal_path(self.ds, 'pdf'), links.journal_path(self.audio, 'audio')]:
            self.assertTrue(file.is_file())
            text = file.read_text(encoding='utf-8')
            self.assertIn('마지막 확인 페이지: 2', text)
            self.assertIn('12.5~25.0초', text)
            self.assertEqual(len(links.read_entries(file)), 1)
        response = self.client.get('/api/recordings/jobs/' + first['id'] + '/log')
        self.assertEqual(response.status_code, 200)
        self.assertIn('누적 확인 페이지: 2', response.text)
        self.client = TestClient(site.app)  # No in-memory connection cache is required.
        again, response = self.resolve()
        self.assertEqual(again['id'], first['id'])
        self.assertTrue(response['reused_connection'])
        self.assertEqual(self.transcribe.call_count, 1)
        self.assertEqual(self.match.call_count, 1)
        self.assertEqual(len(self.coverage_calls), 1)

    def test_two_recordings_extend_same_pdf_and_preserve_gaps_and_previous_context(self):
        first, _ = self.resolve()
        second_audio = self.audio.with_name('continuation.wav')
        second_audio.write_bytes(self.audio.read_bytes())
        self.pages = [3]
        second, _ = self.resolve(second_audio)
        self.assertNotEqual(first['id'], second['id'])
        entries = links.entries_for(site, self.ds)
        self.assertEqual(len(entries), 2)
        self.assertEqual([row['confirmed_pages'] for row in entries], [[2], [3]])
        prior = self.match.call_args.kwargs['prior_connections']
        self.assertEqual(prior[0]['confirmed_pages'], [2])
        self.assertEqual(prior[0]['last_confirmed_page'], 2)
        self.assertEqual(self.coverage_calls[-1]['previous_connections'][0]['confirmed_pages'], [2])
        text = links.journal_path(self.ds, 'pdf').read_text(encoding='utf-8')
        self.assertIn('연결된 녹음 수: 2', text)
        self.assertIn('누적 확인 페이지: 2, 3', text)
        self.assertIn('아직 확인되지 않은 페이지: 1', text)
        self.assertEqual(len(links.entries_for(site, self.audio, 'audio')), 1)
        self.assertEqual(len(links.entries_for(site, second_audio, 'audio')), 1)

    def test_partial_verified_pages_merge_into_existing_connection_record(self):
        self.pages = []
        job, _ = self.resolve()
        page_two = [{'page': 2, 'reason': '독립 검수 통과',
                     'segments': [{'id': 1, 'start': 12.5, 'end': 25, 'text': '첫 설명'}]}]
        page_four = [{'page': 4, 'reason': '독립 검수 통과',
                      'segments': [{'id': 2, 'start': 30, 'end': 40, 'text': '이어 설명'}]}]
        links.store(site, job, self.ds, self.audio, self.started, page_two)
        links.store(site, job, self.ds, self.audio, self.started, page_four)
        entry = links.entries_for(site, self.ds)[0]
        self.assertEqual(entry['confirmed_pages'], [2, 4])
        self.assertEqual(entry['last_confirmed_page'], 4)
        self.assertEqual([item['page'] for item in entry['page_evidence']], [2, 4])
        self.assertIn('누적 확인 페이지: 2, 4', links.journal_path(self.ds, 'pdf').read_text(encoding='utf-8'))

    def test_invalid_pages_never_become_completed_coverage(self):
        self.pages = [99]
        job, _ = self.resolve()
        self.assertEqual(job['status'], 'matched')  # PDF match is distinct from page mapping.
        self.assertEqual(job['connection_log']['coverage_status'], 'unconfirmed')
        self.assertEqual(job['connection_log']['confirmed_pages'], [])
        self.assertIsNone(job['connection_log']['last_confirmed_page'])
        self.assertIn('페이지 범위 미확인', job['message'])
        self.assertIn('마지막 확인 페이지: 미확인', links.journal_path(self.ds, 'pdf').read_text(encoding='utf-8'))

    def test_changed_files_invalidate_reuse_and_old_page_context(self):
        self.resolve()
        self.audio.write_bytes(self.audio.read_bytes() + b'changed')
        self.assertIsNone(links.reusable(site, self.audio, site.course_pdfs('DataScience')))
        self.assertEqual(links.context_for(site, site.course_pdfs('DataScience')), [])

    def test_existing_confirmed_job_without_text_is_backfilled_without_reprocessing(self):
        first, _ = self.resolve()
        for path in [links.cached_path(site, self.ds, 'pdf'), links.cached_path(site, self.audio, 'audio'),
                     links.journal_path(self.ds, 'pdf'), links.journal_path(self.audio, 'audio')]:
            path.unlink()
        first.pop('connection_log')
        site.save(site.DATA / first['id'], first)
        job, response = self.resolve()
        self.assertEqual(job['id'], first['id'])
        self.assertTrue(response['reused_connection'])
        self.assertEqual(self.match.call_count, 1)
        self.assertEqual(self.transcribe.call_count, 1)
        self.assertEqual(job['connection_log']['coverage_status'], 'unconfirmed')
        self.assertTrue(links.journal_path(self.ds, 'pdf').is_file())

    def test_note_failure_does_not_repeat_the_already_confirmed_connection(self):
        first, _ = self.resolve()
        first.update(status='error', message='test note generation failure')
        site.save(site.DATA / first['id'], first)
        job, response = self.resolve()
        self.assertEqual(job['id'], first['id'])
        self.assertEqual(job['status'], 'matched')
        self.assertTrue(response['reused_connection'])
        self.assertIn('test note generation failure', job['last_note_error'])
        self.assertEqual(self.match.call_count, 1)
        self.assertEqual(self.transcribe.call_count, 1)

    def test_permission_failure_keeps_project_copy_and_reports_failed_mirrors(self):
        real = links.atomic_text
        def write(path, text):
            if path == links.journal_path(self.ds, 'pdf') or path == links.journal_path(self.audio, 'audio'):
                raise PermissionError('test read-only source folder')
            return real(path, text)
        with patch.object(links, 'atomic_text', side_effect=write):
            first, _ = self.resolve()
        log = first['connection_log']
        self.assertTrue(all(not mirror['written'] for mirror in log['mirrors']))
        self.assertTrue(Path(log['project_text']).is_file())
        self.assertIn('원본 폴더 기록 저장 실패', first['message'])
        self.assertTrue(self.resolve()[1]['reused_connection'])

    def test_cancelled_job_cannot_transcribe_match_or_restore_old_state(self):
        pending = []
        class Queue:
            def submit(self, fn, *args):
                pending.append((fn, args))
        with patch.object(site, 'pool', Queue()):
            job, _ = self.resolve()
            cancelled = self.client.post('/api/recordings/jobs/' + job['id'] + '/cancel')
            self.assertEqual(cancelled.status_code, 200)
        fn, args = pending[0]
        fn(*args)
        self.assertEqual(site.record_for(job['id'])['status'], 'cancelled')
        self.transcribe.assert_not_called()
        self.match.assert_not_called()
        self.assertFalse(links.journal_path(self.ds, 'pdf').exists())

    def test_cancel_during_transcription_does_not_start_gpt_or_write_connection(self):
        pending = []
        class Queue:
            def submit(self, fn, *args):
                pending.append((fn, args))
        def transcribe(audio, model, output, update):
            self.fake_transcribe(audio, model, output, update)
            job = next(job for job in site.lectures() if job['status'] == 'searching')
            self.client.post('/api/recordings/jobs/' + job['id'] + '/cancel').raise_for_status()
        self.transcribe.side_effect = transcribe
        with patch.object(site, 'pool', Queue()):
            queued, _ = self.resolve()
        fn, args = pending[0]
        fn(*args)
        job = site.record_for(queued['id'])
        self.assertEqual(job['status'], 'cancelled')
        self.match.assert_not_called()
        self.assertFalse(links.journal_path(self.ds, 'pdf').exists())


if __name__ == '__main__':
    unittest.main()
