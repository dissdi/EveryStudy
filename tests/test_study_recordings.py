"""Real local audio/storage APIs; transcript/GPT reasoning explicitly mocked."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
import wave

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import test_study_room as previous
import lecture_manager as manager
import study_site as site
import study_recordings as recordings
import study_room as room


class RecordingFlow(unittest.TestCase):
    fake_ai = previous.StudyRoomFlow.fake_ai

    def setUp(self):
        previous.StudyRoomFlow.setUp(self)
        self.audio_root = self.root / 'recordings'
        self.audio = self.audio_root / 'nested' / 'lecture.wav'
        self.audio.parent.mkdir(parents=True)
        with wave.open(str(self.audio), 'wb') as stream:
            stream.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            stream.writeframes(b'\0\0' * 8000)
        patch.object(site, 'RECORDINGS', self.audio_root).start()
        # WAV file creation time is the test fixture's timestamp, not a real
        # lecture start. Keep tests independent of today's timetable slot.
        patch.object(site, 'recording_time', return_value=(
            datetime(2000, 1, 1, tzinfo=timezone(timedelta(hours=9))), 'windows_file_creation')).start()
        self.row = self.client.get('/api/recordings').json()['recordings'][0]

    def connect(self, **extra):
        return self.client.post('/api/recordings/connect', json={
            'document_id': self.doc['id'], 'recording_id': self.row['id'], **extra})

    def fake_transcribe(self, audio, model, output, update):
        self.assertEqual(audio, self.audio)
        manager.write_json(output, {'segments': [{'start': 0, 'end': 1, 'text': 'Policy gradient baseline'}]})

    def test_recursive_inventory_preview_range_and_missing(self):
        self.assertEqual(self.row['relative_path'], str(Path('nested') / 'lecture.wav'))
        self.assertNotIn('_path', self.row)
        result = self.client.get('/api/recordings/' + self.row['id'] + '/audio', headers={'Range': 'bytes=0-43'})
        self.assertEqual(result.status_code, 206)
        self.assertEqual(result.content, self.audio.read_bytes()[:44])
        self.assertIn('inline', result.headers['content-disposition'])
        self.audio.unlink()
        self.assertEqual(self.client.get('/api/recordings/' + self.row['id'] + '/audio').status_code, 404)
        self.assertEqual(self.connect().status_code, 404)

    def test_import_is_persistent_copy_and_rejects_unsafe_names(self):
        content = self.audio.read_bytes()
        response = self.client.post('/api/recordings/upload', params={'name': '다른 수업.wav'}, content=content)
        self.assertEqual(response.status_code, 201, response.text)
        imported = response.json()
        self.assertEqual(imported['origin'], 'imported')
        self.assertIsNone(imported['suggested_course'])
        self.assertEqual(self.audio.read_bytes(), content)
        self.assertEqual(self.client.get('/api/recordings/' + imported['id'] + '/audio').content, content)
        self.assertEqual(len(self.client.get('/api/recordings').json()['recordings']), 2)
        for name in ['../escape.wav', 'C:\\audio.wav', 'notes.pdf', 'CON.wav', 'control\n.wav']:
            self.assertEqual(self.client.post('/api/recordings/upload', params={'name': name}, content=content).status_code, 400)
        self.assertEqual(self.client.post('/api/recordings/upload', params={'name': 'empty.wav'}, content=b'').status_code, 400)
        self.assertFalse(list((self.data / 'recordings_uploads').rglob('*.part')))

    def test_manual_match_ignores_timetable_and_copied_pdf_date_then_notes(self):
        # User selection must work even when copied PDF creation date is after the audio.
        old = datetime(2000, 1, 1, tzinfo=timezone(timedelta(hours=9)))
        with patch.object(site, 'recording_time', return_value=(old, 'windows_file_creation')), \
             patch.object(manager, 'find_codex', return_value='mock'), \
             patch.object(manager, 'transcribe', side_effect=self.fake_transcribe) as transcribe, \
             patch.object(manager, 'match_material', return_value=(self.pdf, [1])) as match:
            response = self.connect()
            self.assertEqual(response.status_code, 202, response.text)
            job = site.record_for(response.json()['id'])
            self.assertEqual(job['status'], 'matched')
            self.assertIn(self.pdf, match.call_args.args[3])
            self.assertEqual(transcribe.call_count, 1)
            listed = self.client.get('/api/recordings').json()['recordings'][0]
            self.assertEqual(listed['connections'][0]['status'], 'matched')
            self.assertNotIn('match', listed['connections'][0])
            # Old automatic matches without the new ID still appear in the recording browser.
            del job['recording_id']
            site.save(self.data / job['id'], job)
            self.assertEqual(self.client.get('/api/recordings').json()['recordings'][0]['connections'][0]['id'], job['id'])
            public_doc = self.client.get(self.base).json()['document']
            self.assertEqual(public_doc['recording_status'], 'matched')
            with patch.object(site, 'build') as build:
                start = self.client.post('/api/matches/' + job['id'] + '/notes')
                self.assertEqual(start.status_code, 202, start.text)
                submission = build.call_args.args[2]
                self.assertEqual(Path(submission.audio), self.audio)
                self.assertEqual(Path(submission.pdf), self.pdf)
                self.assertTrue(Path(submission.transcript).is_file())

    def test_mismatch_never_enables_notes_and_cached_transcript_is_reused(self):
        with patch.object(manager, 'find_codex', return_value='mock'), \
             patch.object(manager, 'transcribe', side_effect=self.fake_transcribe) as transcribe, \
             patch.object(manager, 'match_material', return_value=(None, [])):
            for _ in range(2):
                result = self.connect()
                self.assertEqual(result.status_code, 202)
                job = site.record_for(result.json()['id'])
                self.assertEqual(job['status'], 'unmatched')
                self.assertEqual(self.client.post('/api/matches/' + job['id'] + '/notes').status_code, 409)
            self.assertEqual(transcribe.call_count, 1)

    def test_busy_missing_and_changed_files(self):
        class Queue:
            def submit(self, *args):
                pass
        with patch.object(site, 'pool', Queue()):
            first = self.connect()
            self.assertEqual(first.status_code, 202)
            self.assertEqual(self.connect().status_code, 409)
        self.assertEqual(self.connect(document_id='missing').status_code, 404)
        self.assertEqual(self.connect(recording_id='../escape').status_code, 404)
        job = site.record_for(first.json()['id'])
        job.update(status='matched', match={'audio': site.file_stamp(self.audio), 'pdf': site.file_stamp(self.pdf),
                                          'transcript': str(self.root / 'missing.json')})
        site.save(self.data / job['id'], job)
        self.audio.write_bytes(b'changed')
        self.assertEqual(self.client.post('/api/matches/' + job['id'] + '/notes').status_code, 409)

    def test_unknown_course_manual_connection_and_no_recordings(self):
        # Timetable-free courses are allowed for explicit selection.
        extra = self.materials / 'NewCourse' / '1주차' / 'new.pdf'
        extra.write_bytes(self.pdf.read_bytes())
        doc = next(d for d in room.inventory()[1].values() if d['course'] == 'NewCourse')
        with patch.object(manager, 'find_codex', return_value=None):
            result = self.connect(document_id=doc['id'])
            self.assertEqual(result.status_code, 202)
            self.assertEqual(site.record_for(result.json()['id'])['status'], 'error')
        with patch.object(site, 'RECORDINGS', self.root / 'absent'):
            listing = self.client.get('/api/recordings').json()
            self.assertFalse(listing['root_exists'])
            self.assertEqual(listing['recordings'], [])

    def test_recording_card_hides_unrelated_cancelled_and_stale_empty_searches(self):
        row = {**self.row, 'suggested_course': 'DataScience'}
        unrelated = {'id': 'old-wrong-course', 'recording_id': row['id'], 'course': 'AdvancedProjectLab',
                     'status': 'cancelled', 'source_id': 'week01/old.pdf', 'title': 'old.pdf'}
        stale = {'id': 'old-empty-search', 'recording_id': row['id'], 'course': 'DataScience',
                 'status': 'error', 'source_id': '', 'title': '자료 찾는 중'}
        linked = {'id': 'correct-link', 'recording_id': row['id'], 'course': 'DataScience',
                  'status': 'matched', 'source_id': 'week13/DS_W13.pdf', 'title': 'DS_W13.pdf'}
        with patch.object(recordings, 'inventory', return_value={row['id']: row}), \
             patch.object(site, 'lectures', return_value=[unrelated, stale, linked]):
            result = self.client.get('/api/recordings').json()['recordings'][0]
        self.assertEqual([job['id'] for job in result['connections']], ['correct-link'])


if __name__ == '__main__':
    unittest.main()
