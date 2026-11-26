"""Timestamp shortcut is explicit; close download times remain a candidate group."""
from datetime import timedelta
import unittest
from unittest.mock import patch
import test_study_links as previous
import lecture_manager as manager
import study_matching as matching
import study_room as room
import study_site as site


class DownloadMatching(unittest.TestCase):
    fake_ai = previous.ConnectionJournalFlow.fake_ai
    reason = previous.ConnectionJournalFlow.reason
    fake_transcribe = previous.ConnectionJournalFlow.fake_transcribe

    def setUp(self):
        previous.ConnectionJournalFlow.setUp(self)

    def test_unique_recent_pdf_is_connected_without_transcription_or_gpt(self):
        pdfs = {'week01/DS_W1.pdf': (self.started - timedelta(days=30), self.ds_old),
                'week12/DS_W12.pdf': (self.started - timedelta(minutes=20), self.ds)}
        with patch.object(site, 'course_pdfs', return_value=pdfs):
            job, _ = previous.ConnectionJournalFlow.resolve(self)
            self.assertEqual(job['status'], 'matched')
            self.assertEqual(job['source_id'], 'week12/DS_W12.pdf')
            self.assertEqual(job['match']['method'], 'download_time')
            self.assertEqual(job['connection_log']['confirmed_pages'], [])
            self.assertIn('녹음 내용과 페이지는 재필기', job['message'])
            again, response = previous.ConnectionJournalFlow.resolve(self)
            self.assertEqual(again['id'], job['id'])
            self.assertTrue(response['reused_connection'])
        self.transcribe.assert_not_called()
        self.match.assert_not_called()
        self.assertFalse(self.coverage_calls)
        doc = room.document(self.ds_doc['id'])
        self.assertEqual(doc['audio_rewrite']['count'], 1)
        self.assertTrue(self.client.get('/api/room/documents/' + doc['id'] + '/audio-rewrite').json()['can_start'])

    def test_batch_downloads_and_future_files_do_not_become_arbitrary_single_match(self):
        pdfs = {'a': (self.started - timedelta(hours=1), self.ds_old),
                'b': (self.started - timedelta(minutes=59), self.ds),
                'future': (self.started + timedelta(hours=2), self.pdf)}
        candidates, _ = matching.download_candidates(pdfs, self.started)
        self.assertEqual(set(candidates), {'a', 'b'})
        only_future, _ = matching.download_candidates({'future': pdfs['future']}, self.started)
        self.assertEqual(only_future, [])

    def test_recent_group_is_compared_before_old_materials(self):
        pdfs = {'a': (self.started - timedelta(days=30), self.pdf),
                'week01/DS_W1.pdf': (self.started - timedelta(hours=1), self.ds_old),
                'week12/DS_W12.pdf': (self.started - timedelta(minutes=59), self.ds)}
        with patch.object(site, 'course_pdfs', return_value=pdfs):
            job, _ = previous.ConnectionJournalFlow.resolve(self)
        self.assertEqual(job['status'], 'matched')
        self.assertEqual(set(self.match.call_args.args[3]), {self.ds, self.ds_old})
        self.assertIn('다운로드', self.match.call_args.kwargs['download_context'])

    def test_pdf_downloaded_just_after_recording_start_is_same_lecture_candidate(self):
        pdfs = {'week12': (self.started - timedelta(days=7), self.ds_old),
                'week13': (self.started + timedelta(seconds=72), self.ds)}
        candidates, reason = matching.download_candidates(pdfs, self.started)
        self.assertEqual(candidates, ['week13'])
        self.assertIn('15분', reason)

    def test_pdf_auto_find_attaches_multiple_recordings_using_same_time_rule(self):
        second = self.audio.with_name('continuation.wav')
        second.write_bytes(self.audio.read_bytes())
        pdfs = {'week01/DS_W1.pdf': (self.started - timedelta(days=30), self.ds_old),
                'week12/DS_W12.pdf': (self.started - timedelta(hours=1), self.ds)}
        with patch.object(site, 'course_pdfs', return_value=pdfs), \
             patch.object(site, 'recording_candidates', return_value=[(self.started + timedelta(days=7), second), (self.started, self.audio)]):
            response = self.client.post('/api/matches', json={'course': 'DataScience', 'source_id': 'week12/DS_W12.pdf'})
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json()['match_method'], 'download_time')
        self.assertEqual(room.document(self.ds_doc['id'])['audio_rewrite']['count'], 2)
        self.transcribe.assert_not_called()
        self.match.assert_not_called()


if __name__ == '__main__':
    unittest.main()
