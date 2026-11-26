from __future__ import annotations
from contextlib import closing
from pathlib import Path
import threading,time,logging
from .config import Settings
from .db import connect,insert_or_get,update
from .harness import recording_lock

log=logging.getLogger(__name__)

RUNNING = (
    'metadata', 'preparing_audio', 'transcribing', 'matching_pdf', 'planning_topics', 'writing_notes',
    'finalizing_notes', 'mapping_notes', 'annotating_pdf', 'saving_results',
    'matching_class', 'saving_transcript', 'extracting_evidence', 'verifying_results',
    'selecting_base', 'repairing_pdf',
)

class Processor:
    def __init__(self,settings:Settings):
        self.settings=settings
        self._lock=threading.Lock()
        self.active_id = None
        self.progress = None
        self.wake = threading.Event()

    def scan(self) -> int:
        src=self.settings.source_dir('recordings_dir')
        if not src.exists():return 0
        stable=int(self.settings.raw.get('stable_seconds',90))
        max_days=int(self.settings.raw.get('max_file_age_days_on_startup',45))
        n=0
        with closing(connect(self.settings.db_path)) as con:
            for p in src.rglob('*'):
                if not p.is_file() or p.suffix.lower() not in self.settings.raw.get('allowed_extensions',['.m4a']):continue
                try:
                    st=p.stat()
                    age=time.time()-st.st_mtime
                    if age<stable or age>max_days*86400 or st.st_size<1024:continue
                    before=con.execute('SELECT count(*) FROM recordings').fetchone()[0]
                    insert_or_get(con,p)
                    n+=int(con.execute('SELECT count(*) FROM recordings').fetchone()[0]>before)
                except OSError as e:log.warning('스캔 실패 %s: %s',p,e)
        return n

    def enqueue(self,path:Path):
        with closing(connect(self.settings.db_path)) as con:
            return insert_or_get(con,path)

    def retry(self,id:int):
        if id == self.active_id:
            raise RuntimeError('이미 처리 중입니다.')
        try:
            with recording_lock(self.settings.output_dir / 'runs' / f'{id:06d}'), closing(connect(self.settings.db_path)) as con:
                row=con.execute('SELECT id FROM recordings WHERE id=?',(id,)).fetchone()
                if not row:raise ValueError('녹음 ID 없음')
                update(con,id,state='queued',error='')
        except OSError as error:
            raise RuntimeError('다른 실행에서 이미 처리 중입니다.') from error
        self.wake.set()

    def process_one(self,id:int) -> bool:
        if not self._lock.acquire(blocking=False):return False
        self.active_id = id
        try:
            return self._process(id)
        finally:
            self.progress = None
            self.active_id = None
            self._lock.release()

    def _process(self,id):
        from .orchestrator import execute
        return execute(self, id)

    def tick(self):
        self.scan()
        with closing(connect(self.settings.db_path)) as con:
            row=con.execute('SELECT id FROM recordings WHERE state=? ORDER BY id LIMIT 1',('queued',)).fetchone()
        if row:self.process_one(row['id'])

    def loop(self,stop_event):
        self.resume_interrupted()
        while not stop_event.is_set():
            self.wake.clear()
            try:self.tick()
            except Exception:log.exception('감시 루프 오류')
            if not stop_event.is_set():
                self.wake.wait(float(self.settings.raw.get('scan_interval_seconds',45)))

    def resume_interrupted(self):
        with closing(connect(self.settings.db_path)) as con:
            placeholders = ','.join('?' for _ in RUNNING)
            rows = con.execute(f'SELECT id FROM recordings WHERE state IN ({placeholders})', RUNNING).fetchall()
        for row in rows:
            try:
                self.retry(row['id'])
            except RuntimeError:
                pass  # A live process still owns this recording's OS lock.
