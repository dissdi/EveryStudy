import unittest,tempfile
from contextlib import closing
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo
from app.config import load_settings
from app.timetable import match_recording
from app.audio import audio_info
from app.db import connect,insert_or_get,update,list_recent

class TestLectureNote(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.cfg=load_settings().raw

    def test_data_science_recording(self):
        dt=datetime(2026,11,17,10,2,57,tzinfo=ZoneInfo('Asia/Seoul'))
        m=match_recording(dt,2991.440667,self.cfg)
        self.assertIsNotNone(m)
        self.assertEqual(m.subject_id,'ds')

    def test_3_subjects(self):
        items=[(2026,11,16,17,2,3600,'rl'),(2026,11,19,14,1,7200,'rl'),(2026,11,18,10,2,7200,'ds'),(2026,11,20,9,3,10800,'psy')]
        for y,mo,d,h,mi,sec,subject in items:
            with self.subTest(subject=subject,d=d):
                dt=datetime(y,mo,d,h,mi,tzinfo=ZoneInfo('Asia/Seoul'))
                m=match_recording(dt,sec,self.cfg)
                self.assertIsNotNone(m)
                self.assertEqual(m.subject_id,subject)

    def test_unknown_class_not_processed(self):
        dt=datetime(2026,11,17,13,0,tzinfo=ZoneInfo('Asia/Seoul'))
        self.assertIsNone(match_recording(dt,3000,self.cfg))

    def test_db(self):
        with tempfile.TemporaryDirectory() as d:
            db=Path(d)/'x.db'; recording=Path(d)/'x.m4a';recording.write_bytes(b'test')
            with closing(connect(db)) as c:
                id1=insert_or_get(c,recording)
                self.assertEqual(id1,insert_or_get(c,recording))
                update(c,id1,state='completed',subject_id='ds')
                self.assertEqual(list_recent(c)[0]['state'],'completed')

    def test_recordings_sort_by_actual_start_time(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with closing(connect(root / 'db.sqlite')) as con:
                ids = []
                for index, started in enumerate(('2026-11-17T10:00:00+09:00', '2026-11-16T17:00:00+09:00',
                                                 '2026-11-17T01:00:00+00:00', None)):
                    file = root / f'{index}.m4a'
                    file.touch()
                    id = insert_or_get(con, file)
                    update(con, id, recorded_at=started)
                    ids.append(id)
                self.assertEqual([r['id'] for r in list_recent(con)], [ids[2], ids[0], ids[1], ids[3]])

    def test_real_recording_if_available(self):
        file=Path('/mnt/data/녹음 (2).m4a')
        if not file.exists():self.skipTest('Only available in original development environment')
        info=audio_info(file)
        self.assertEqual(info['start'].strftime('%Y-%m-%d %H:%M:%S'),'2026-11-17 10:02:57')
        self.assertEqual(match_recording(info['start'],info['duration_seconds'],self.cfg).subject_id,'ds')

if __name__=='__main__':unittest.main()
