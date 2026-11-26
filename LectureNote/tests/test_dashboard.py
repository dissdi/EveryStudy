from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from app import main
from app.config import Settings
from app.db import connect, insert_or_get, update
from app.pipeline import Processor


class TestDashboard(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.folder = Path(work.name)
        settings = Settings({**main.settings.raw, 'output_dir': work.name}, self.folder / 'timetable.yaml')
        self.processor = Processor(settings)
        self.enterContext(patch.object(main, 'settings', settings))
        self.enterContext(patch.object(main, 'processor', self.processor))
        recording = self.folder / 'recording.m4a'
        recording.touch()
        self.note = self.folder / 'lecture.md'
        self.note.write_text('# 강의 필기\n\n<script>bad()</script>', encoding='utf-8')
        self.transcript = self.folder / 'lecture.txt'
        self.transcript.write_text('[00:00:00 ~ 00:05:00]\n실제 교수님 발언', encoding='utf-8')
        self.pdf = self.folder / 'lecture.pdf'
        self.pdf.touch()
        with closing(connect(settings.db_path)) as con:
            self.id = insert_or_get(con, recording)
            update(con, self.id, state='transcribing', note_path=str(self.note),
                   transcript_path=str(self.transcript), annotation_path=str(self.pdf))

    def test_status_shows_count_only_for_active_stage(self):
        self.processor.active_id = self.id
        self.processor.progress = (self.id, 'transcribing', {'done': 3, 'total': 10})
        self.assertEqual(main.status()['records'][0]['progress'], {'done': 3, 'total': 10})
        self.processor.progress = (self.id, 'writing_notes', {'done': 1, 'total': 4})
        self.assertIsNone(main.status()['records'][0]['progress'])
        self.processor.active_id = None
        self.assertEqual(main.status()['records'][0]['state'], 'interrupted')
        self.pdf.unlink()
        self.assertEqual(main.status()['records'][0]['outputs'], ['note', 'transcript'])

    def test_health_identifies_gpt_and_cumulative_recovery_build(self):
        health = main.health()
        self.assertTrue(health['cumulative_notes'])
        self.assertTrue(health['automatic_pdf_recovery'])
        self.assertEqual(health['version'], main.PROGRAM_VERSION)

    def test_previews_and_downloads(self):
        note = main.preview(self.id, 'note')
        self.assertIn('<h1>강의 필기</h1>'.encode(), note.body)
        self.assertIn(b'&lt;script&gt;', note.body)
        self.assertIn("default-src 'none'", note.headers['content-security-policy'])
        self.assertIn('실제 교수님 발언'.encode(), main.preview(self.id, 'transcript').body)
        pdf = main.preview(self.id, 'annotated')
        self.assertEqual(pdf.media_type, 'application/pdf')
        self.assertTrue(pdf.headers['content-disposition'].startswith('inline'))
        self.assertTrue(main.download(self.id, 'annotated').headers['content-disposition'].startswith('attachment'))

    def test_legacy_completed_without_pdf_is_not_displayed_as_success(self):
        with closing(connect(main.settings.db_path)) as con:
            update(con, self.id, state='completed', annotation_path=None,
                   error='강의자료 매칭을 보류했습니다.')
        row = main.status()['records'][0]
        self.assertEqual(row['state'], 'error')
        self.assertNotIn('annotated', row['outputs'])

    def test_completed_record_shows_skipped_audio_notice(self):
        report = self.folder / 'verification.json'
        report.write_text('{"skipped_audio":[{"start_seconds":4500,"end_seconds":4560}],"skipped_audio_seconds":60}', encoding='utf-8')
        with closing(connect(main.settings.db_path)) as con:
            update(con, self.id, state='completed', verification_path=str(report), error='')
        row = main.status()['records'][0]
        self.assertEqual(row['state'], 'completed')
        self.assertIn('1개 구간', row['notice'])
        self.assertIn('1.0분', row['notice'])
