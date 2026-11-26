from __future__ import annotations
from contextlib import asynccontextmanager, closing
from pathlib import Path
from threading import Thread,Event
from fastapi import FastAPI,HTTPException
from fastapi.responses import HTMLResponse,FileResponse
from fastapi.staticfiles import StaticFiles
from .config import load_settings,ROOT
from .db import connect,list_recent,monthly_total
from .pipeline import Processor, RUNNING
from .export import notes_html
import html,logging,os,json

logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s')
settings=load_settings()
processor=Processor(settings)
stop=Event()
RESULT_FIELDS = {'note': 'note_path', 'transcript': 'transcript_path', 'annotated': 'annotation_path',
                 'manifest': 'manifest_path', 'verification': 'verification_path'}
PROGRAM_VERSION = '2026.11.23-cumulative-account.2'


@asynccontextmanager
async def lifespan(app:FastAPI):
    stop.clear()
    worker=Thread(target=processor.loop,args=(stop,),daemon=True,name='LectureNoteWatcher')
    worker.start()
    yield
    stop.set()
    processor.wake.set()
    worker.join(timeout=5)

app=FastAPI(title='LectureNote',lifespan=lifespan)
app.mount('/assets',StaticFiles(directory=ROOT/'web'),name='assets')

@app.get('/api/health')
def health():
    return {'version': PROGRAM_VERSION, 'gpt_configured': settings.has_notes_backend,
            'notes_backend': settings.notes_backend,
            'transcription_backend': 'openai_api' if settings.has_api_key else 'local_whisper',
            'cumulative_notes': True, 'automatic_pdf_recovery': True}

@app.get('/')
def home():return FileResponse(ROOT/'web'/'index.html')

@app.get('/api/status')
def status():
    previously_active = processor.active_id
    with closing(connect(settings.db_path)) as con:
        records=list_recent(con)
        total=monthly_total(con)
    active_ids = (previously_active, processor.active_id)
    active = processor.progress
    for record in records:
        if record['state'] == 'completed' and (
                record['error'] or not record['annotation_path']
                or not Path(record['annotation_path']).is_file()):
            record['state'] = 'error'
            record['error'] = record['error'] or '이전 처리에서 주석 PDF가 저장되지 않았습니다. 다시 처리하세요.'
        if record['state'] in RUNNING and record['id'] not in active_ids:
            record['state'] = 'interrupted'
            record['error'] = '처리가 중단됐습니다. 다시 처리하면 저장된 작업부터 이어서 진행합니다.'
        record['progress'] = active[2] if active and active[:2] == (record['id'], record['state']) else None
        record['outputs'] = [kind for kind, field in RESULT_FIELDS.items()
                             if record[field] and Path(record[field]).is_file()]
        record['notice'] = ''
        if record['state'] == 'completed' and record.get('verification_path'):
            try:
                report = json.loads(Path(record['verification_path']).read_text(encoding='utf-8'))
                skipped = report.get('skipped_audio', [])
                if skipped:
                    seconds = report.get('skipped_audio_seconds', 0)
                    record['notice'] = f'인식 불가 {len(skipped)}개 구간(약 {seconds / 60:.1f}분)을 건너뛰고 완료했습니다.'
                prior = report.get('preservation', {}).get('prior_notes', 0)
                if prior:
                    record['notice'] += f' 이전 필기 {prior}개를 보존하고 새 설명을 추가했습니다.'
                if report.get('gpt_format_repair', {}).get('applied'):
                    record['notice'] += ' GPT로 출력 표기를 자동 복구했습니다.'
            except (OSError, ValueError):
                pass
    return {'has_api_key': settings.has_api_key, 'has_notes_backend': settings.has_notes_backend,
            'notes_backend': settings.notes_backend,
            'recordings_dir': str(settings.source_dir('recordings_dir')),
            'recordings_dir_exists': settings.source_dir('recordings_dir').exists(),
            'materials_dir': str(settings.source_dir('materials_dir')),
            'materials_dir_exists': settings.source_dir('materials_dir').exists(),
            'subjects': settings.subjects, 'records': records,
            'monthly_estimated_usd': round(total, 4),
            'monthly_budget_usd': float(os.getenv('MONTHLY_BUDGET_USD', '20'))}

@app.post('/api/scan')
def scan():
    new = processor.scan()
    processor.wake.set()
    return {'new': new}

@app.post('/api/retry/{record_id}')
def retry(record_id:int):
    try:processor.retry(record_id)
    except ValueError:raise HTTPException(404,'녹음을 찾을 수 없습니다')
    except RuntimeError as error:raise HTTPException(409, str(error))
    return {'ok':True}

@app.get('/api/lecture/{record_id}')
def lecture(record_id:int):
    return preview(record_id, 'note')

def result_path(record_id: int, kind: str) -> Path:
    if kind not in RESULT_FIELDS:raise HTTPException(404,'알 수 없는 파일 유형')
    with closing(connect(settings.db_path)) as con:
        row=con.execute('SELECT * FROM recordings WHERE id=?',(record_id,)).fetchone()
        if not row:raise HTTPException(404,'녹음이 없습니다')
        file=row[RESULT_FIELDS[kind]]
    if not file or not Path(file).is_file():raise HTTPException(404,'파일이 생성되지 않았습니다')
    # No user-supplied paths; download targets are stored in the database.
    return Path(file)


@app.get('/api/download/{record_id}/{kind}')
def download(record_id: int, kind: str):
    path = result_path(record_id, kind)
    return FileResponse(path, filename=path.name)


@app.get('/api/preview/{record_id}/{kind}')
def preview(record_id: int, kind: str):
    path = result_path(record_id, kind)
    if kind == 'annotated':
        return FileResponse(path, filename=path.name, media_type='application/pdf',
                            content_disposition_type='inline')
    headers = {
        'Content-Security-Policy': "default-src 'none'; style-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'",
        'X-Content-Type-Options': 'nosniff',
    }
    content = html.escape(path.read_text(encoding='utf-8-sig'), quote=False)
    body = notes_html(content) if kind == 'note' else f'<pre class="transcript-text">{content}</pre>'
    return HTMLResponse(
        '<!doctype html><html lang="ko"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<link rel="stylesheet" href="/assets/style.css?v=preview"></head>'
        f'<body><main class="note preview-content">{body}</main></body></html>',
        headers=headers,
    )
