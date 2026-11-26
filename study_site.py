"""Local study website. Lecture Manager handles recordings as a subordinate job."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
import sys
from threading import RLock
from tempfile import TemporaryDirectory
from uuid import uuid4
import webbrowser

import lecture_manager as manager
from select_lecture import (MATERIALS, RECORDINGS, RECORDING_TYPES, TIMETABLE,
                            material_entries, recording_time, timetable_blocks, week_number)

sys.path.insert(0, str(manager.LEGACY))

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel


WEB = manager.ROOT / 'study_web'
DATA = manager.ROOT / 'output' / 'study_site'
PORTS = (8770, 8771, 8772, 8773, 8774)
app = FastAPI()
pool = ThreadPoolExecutor(max_workers=1)
match_lock = RLock()


class Submission(BaseModel):
    title: str = ''
    audio: str = ''
    pdf: str = ''
    transcript: str = ''
    mode: str = 'recording'
    course: str = ''
    source_id: str = ''


def course_pdfs(course):
    from study_room import inventory
    from select_lecture import filesystem_created
    return {doc['source_id']: (filesystem_created(doc['source']), doc['source'])
            for doc in inventory()[1].values() if doc['course'] == course}


class TutorTurn(BaseModel):
    history: list[dict[str, str]]


def course_folders():
    names = {row[4]: row[3] for row in TIMETABLE}
    courses = []
    for name, title in sorted(names.items()):
        folder = MATERIALS / name
        if not folder.is_dir():
            continue
        weeks = sorted((path for path in folder.iterdir() if path.is_dir()
                        and week_number(path.name) is not None),
                       key=lambda path: (week_number(path.name), path.name))
        pdfs = [{'id': key, 'title': path.name, 'week': path.parent.name}
                for key, (_, path) in sorted(course_pdfs(name).items())]
        courses.append({'id': name, 'title': title, 'weeks': [path.name for path in weeks], 'pdfs': pdfs})
    return courses


def save(folder, record):
    temporary = folder / 'state.tmp'
    manager.write_json(temporary, record)
    temporary.replace(folder / 'state.json')


def recording_candidates(course, available_since):
    if not RECORDINGS.is_dir():
        return []
    matches = []
    for path in RECORDINGS.iterdir():
        if not path.is_file() or path.suffix.lower() not in RECORDING_TYPES:
            continue
        started, _ = recording_time(path)
        blocks = timetable_blocks(started)
        if started.date() >= available_since and len(blocks) == 1 and blocks[0][4] == course:
            matches.append((started, path))
    return sorted(matches, reverse=True)


def file_stamp(path):
    stat = path.stat()
    return [str(path.resolve()), stat.st_size, stat.st_mtime_ns]


def explore_recording(folder, record, pdfs, selected_audio=None):
    import study_links
    resolving = record.get('selection') == 'timetable'
    created, target = (None, None) if resolving else pdfs[record['source_id']]

    def progress():
        # A cancelled job must never restore its old state after a slow transcription.
        with match_lock:
            current = manager.read_json(folder / 'state.json')
            if current.get('status') == 'cancelled':
                return False
            save(folder, record)
            return True

    try:
        recordings = ([(recording_time(selected_audio)[0], selected_audio)] if selected_audio
                      else recording_candidates(record['course'], created.date()))
        codex = manager.find_codex()
        if recordings and not codex:
            raise RuntimeError('ChatGPT 계정으로 로그인한 Codex CLI가 필요합니다.')
        cache = DATA / 'transcripts'
        for number, (started, audio) in enumerate(recordings, 1):
            record.update(status='searching', message=(
                f"{record.get('course_title', record['course'])} 자료 {len(pdfs)}개와 녹음 내용 대조 중"
                if resolving else f'녹음 후보 {number}/{len(recordings)} 대조 중'))
            if not progress():
                return
            stamp = file_stamp(audio)
            key = sha256(repr(stamp).encode()).hexdigest()
            transcript = cache / f'{key}.json'
            with TemporaryDirectory(prefix='study-match-') as temporary:
                scratch = Path(temporary)
                if not transcript.is_file():
                    pending = scratch / 'transcript.json'
                    manager.transcribe(audio, 'small', pending, lambda _: None)
                    manager.source_segments(pending)
                    cache.mkdir(parents=True, exist_ok=True)
                    manager.write_json(transcript, manager.read_json(pending))
                if not progress():
                    return
                candidates = [path for available, path in pdfs.values()
                              if selected_audio or available.date() <= started.date()]
                prior = study_links.context_for(sys.modules[__name__], pdfs)
                recent = [pdfs[key][1] for key in record.get('download_candidates', []) if key in pdfs]
                first = recent or candidates
                matched, segments = manager.match_material(
                    codex, scratch, manager.source_segments(transcript), first, prior_connections=prior,
                    download_context=record.get('download_reason', ''))
                if matched is None and recent and set(first) != set(candidates):
                    matched, segments = manager.match_material(
                        codex, scratch, manager.source_segments(transcript), candidates, prior_connections=prior,
                        download_context=record.get('download_reason', ''))
            if matched in candidates and segments and (resolving or matched == target):
                if file_stamp(audio) != stamp:
                    raise ValueError('대조 중 녹음 파일이 변경됐어요. 다시 선택해 주세요.')
                if resolving:
                    target = matched
                    source_id = next(key for key, (_, path) in pdfs.items() if path == target)
                    record.update(source_id=source_id, title=target.stem, week=target.parent.name)
                target_stamp = file_stamp(target)
                record.update(message='녹음과 PDF의 페이지별 연결 범위를 확인하고 기록하는 중')
                if not progress():
                    return
                coverage_error = ''
                try:
                    with TemporaryDirectory(prefix='study-coverage-') as coverage_folder:
                        page_evidence = study_links.map_pages(codex, Path(coverage_folder), target, transcript, prior)
                except Exception as error:
                    page_evidence, coverage_error = [], str(error)
                if file_stamp(audio) != stamp or file_stamp(target) != target_stamp:
                    raise ValueError('페이지 확인 중 녹음 또는 PDF가 변경됐어요. 다시 대조해 주세요.')
                with match_lock:
                    if not progress():
                        return
                    connection_log = study_links.store(sys.modules[__name__], record, target, audio,
                                                       started, page_evidence, coverage_error)
                record.update(status='matched', message=f'{started:%Y-%m-%d %H:%M} 녹음 연결 확인',
                              recording_id=sha256(str(audio.resolve()).encode()).hexdigest()[:32],
                              recording_name=audio.name,
                              match={'audio': stamp, 'pdf': target_stamp, 'transcript': str(transcript),
                                     'segments': segments}, connection_log=connection_log)
                if not connection_log['confirmed_pages']:
                    record['message'] += ' · 페이지 범위 미확인'
                if any(not mirror['written'] for mirror in connection_log['mirrors']):
                    record['message'] += ' · 원본 폴더 기록 저장 실패(프로젝트 사본 보관)'
                break
        else:
            record.update(status='unmatched', message=(
                f"{record.get('course_title', record['course'])} 자료에서 내용이 일치하는 PDF를 확인하지 못했어요. 직접 연결할 자료를 선택할 수 있습니다."
                if resolving else '선택한 녹음의 전사 내용과 이 PDF의 일치를 확인하지 못했어요. 다른 자료나 녹음을 선택해 주세요.'
                if selected_audio else '내용까지 일치하는 녹음을 찾지 못했어요.'))
    except Exception as error:
        record.update(status='error', message=str(error))
    progress()


def study_kit(codex, pages, notes):
    with TemporaryDirectory(prefix='study-kit-') as temporary:
        result = manager.ask(
            codex, Path(temporary), 'study',
            '강의 복습 자료를 만드세요. 입력에 근거한 내용만 쓰세요. 페이지 번호는 PDF의 실제 번호입니다. '
            '강의 포인트 3~8개와 단답형 문제 5~12개를 만들되 자료가 짧으면 개수를 줄이세요. '
            '문제에는 답과 해설을 넣으세요. 시험에 나온다는 추정을 만들지 마세요. '
            '{"points":[{"text":"설명","page":1}],"cards":[{"question":"질문","answer":"답","explanation":"해설","page":1}]}',
            {'pages': pages, 'lecture_notes': notes},
        )
    count = len(pages)
    for field, keys in (('points', ('text',)), ('cards', ('question', 'answer', 'explanation'))):
        if not isinstance(result[field], list) or not result[field]:
            raise ValueError('비어 있는 복습 자료가 생성되었습니다.')
        for item in result[field]:
            if type(item['page']) is not int or not 1 <= item['page'] <= count:
                raise ValueError('복습 자료의 페이지 번호가 원본 범위를 벗어났습니다.')
            if any(not isinstance(item[key], str) or not item[key].strip() for key in keys):
                raise ValueError('복습 자료의 내용이 비어 있습니다.')
    return result


def rewrite_generated(codex, source, reference, record, folder, update):
    import study_rewrite
    bundle = study_rewrite.inputs_for({'source': source, 'reference': reference,
                                      'legacy': record, 'notes': reference})
    return study_rewrite.rewrite(codex, bundle, folder / 'gpt_rewrite_audit', update)


def build(folder, record, submission):
    import pymupdf
    from app.export import annotate_pdf

    def update(message):
        record.update(status='running', message=message)
        save(folder, record)

    try:
        codex = manager.find_codex()
        if not codex or 'chatgpt' not in manager.run(
            [codex, 'login', 'status'], timeout=30, include_stderr=True
        ).lower():
            raise RuntimeError('ChatGPT 계정으로 로그인한 Codex CLI가 필요합니다.')
        notes = []
        if submission.mode == 'recording':
            reference = manager.process(codex, submission.audio, submission.pdf, submission.transcript, 'small', update,
                                  course=submission.course or None)
            record['reference_pdf'] = str(reference)
            record['transcript'] = str(reference.parent / 'transcript.json')
            source = Path(manager.read_json(reference.parent / 'verification.json')['source_pdf'])
            record['title'] = submission.title.strip() or source.stem
            record['week'] = source.parent.name
            update('LectureNote 결과를 참고하여 GPT가 원본과 전사에서 다시 필기하는 중')
            pdf = rewrite_generated(codex, source, reference, record, folder, update)
            import study_rewrite
            if pdf.resolve() == reference.resolve() or not study_rewrite.valid_rewrite(pdf, source):
                raise ValueError('원본과 대조하여 새로 작성·검증한 GPT 재필기본이 아닙니다.')
            record.update(pdf=str(pdf), workflow='gpt_rewrite')
            notes = manager.read_json(study_rewrite.sidecar(pdf, 'page_notes'))
            record['evidence'] = manager.read_json(study_rewrite.sidecar(pdf, 'verification'))['evidence']['accepted']
        else:
            source = Path(submission.pdf).resolve(strict=True)
            record['title'] = submission.title.strip() or source.stem
        update('PDF에서 복습 포인트와 퀴즈 만드는 중')
        pages = manager.pdf_pages(source, pymupdf)
        kit = study_kit(codex, pages, notes)
        if submission.mode == 'pdf':
            update('PDF 페이지 본문에 학습 포인트 삽입 중')
            annotations = [{'page': point['page'], 'exact_quote': '',
                            'sections': [('AI 학습 포인트', point['text'])]} for point in kit['points']]
            annotated = folder / 'study_notes.pdf'
            report = annotate_pdf(source, annotated, annotations)
            manager.write_json(folder / 'verification.json', report)
            record['pdf'] = str(annotated)
        record.update(kit, status='done', message='학습 자료 준비 완료')
    except Exception as error:
        record.update(status='error', message=str(error))
    save(folder, record)


@app.middleware('http')
async def local_requests(request: Request, call_next):
    from fastapi.responses import JSONResponse

    allowed = {f'{name}:{port}' for name in ('127.0.0.1', 'localhost') for port in PORTS}
    allowed.add('testserver')
    origin = request.headers.get('origin')
    host = request.headers.get('host')
    if host not in allowed or (origin and origin != f'http://{host}'):
        return JSONResponse({'detail': '로컬 사이트에서만 실행할 수 있습니다.'}, status_code=403)
    return await call_next(request)


@app.get('/')
def home():
    return FileResponse(WEB / 'index.html', headers={'Cache-Control': 'no-store'})


@app.get('/site.js')
def script():
    return FileResponse(WEB / 'site.js', media_type='text/javascript',
                        headers={'Cache-Control': 'no-store'})


@app.get('/site.css')
def styles():
    return FileResponse(WEB / 'site.css', media_type='text/css', headers={'Cache-Control': 'no-store'})


@app.get('/quiz.js')
def quiz_script():
    return FileResponse(WEB / 'quiz.js', media_type='text/javascript', headers={'Cache-Control': 'no-store'})


@app.get('/recordings.js')
def recordings_script():
    return FileResponse(WEB / 'recordings.js', media_type='text/javascript',
                        headers={'Cache-Control': 'no-store'})


@app.get('/audio-rewrite.js')
def audio_rewrite_script():
    return FileResponse(WEB / 'audio-rewrite.js', media_type='text/javascript',
                        headers={'Cache-Control': 'no-store'})


@app.get('/api/lectures')
def lectures():
    records = [manager.read_json(path) for path in DATA.glob('*/state.json')]
    for record in records:
        record['pdf'] = bool(record.get('pdf'))
        record['transcript'] = bool(record.get('transcript'))
        record.pop('match', None)
    return sorted(records, key=lambda row: row['created'], reverse=True)


@app.get('/api/courses')
def courses():
    return course_folders()


@app.post('/api/matches', status_code=202)
def search_match(submission: Submission):
    if submission.course not in {row[4] for row in TIMETABLE}:
        raise HTTPException(400, '이 과목은 기존 시간표에 없어 녹음 시각을 자동 대조할 수 없습니다. PDF 학습과 채팅은 바로 사용할 수 있습니다.')
    pdfs = course_pdfs(submission.course)
    if submission.source_id not in pdfs:
        raise HTTPException(404, '과목 폴더에서 PDF를 찾지 못했어요.')
    import study_matching
    with match_lock:
        timed = study_matching.connect_pdf_recordings(sys.modules[__name__], submission.course, submission.source_id,
                    pdfs, recording_candidates(submission.course, date.min))
        if timed:
            return timed[0]
    for record in lectures():
        if (record.get('course'), record.get('source_id')) == (submission.course, submission.source_id):
            if record['status'] in {'searching', 'matched', 'queued', 'running', 'done'}:
                return record
    target = pdfs[submission.source_id][1]
    lecture_id = uuid4().hex
    folder = DATA / lecture_id
    folder.mkdir(parents=True)
    record = {'id': lecture_id, 'course': submission.course, 'source_id': submission.source_id,
              'title': target.stem, 'week': target.parent.name, 'status': 'searching',
              'created': datetime.now().isoformat(), 'message': '시간표와 녹음 후보 확인 중'}
    save(folder, record)
    pool.submit(explore_recording, folder, record.copy(), pdfs)
    return record


@app.post('/api/matches/{lecture_id}/notes', status_code=202)
def start_matched_notes(lecture_id: str):
    record = record_for(lecture_id)
    if record['status'] != 'matched':
        raise HTTPException(409, '먼저 PDF와 녹음의 연결을 확인해 주세요.')
    import study_rewrite
    doc_id = sha256((record.get('course', '') + '/' + record.get('source_id', '')).encode()).hexdigest()[:32]
    active_rewrite = study_rewrite.latest_job(DATA, doc_id)
    if active_rewrite and active_rewrite['status'] in {'queued', 'running'}:
        raise HTTPException(409, '이 PDF의 재필기가 진행 중입니다. 완료 후 실행해 주세요.')
    match = record['match']
    if match.get('method') == 'download_time':
        raise HTTPException(409, '시간 기준으로 연결된 자료입니다. 녹음 기반 재필기로 최초 전사와 페이지 검증을 함께 실행해 주세요.')
    audio, pdf = match['audio'][0], match['pdf'][0]
    try:
        current = file_stamp(Path(audio)) == match['audio'] and file_stamp(Path(pdf)) == match['pdf']
    except OSError:
        current = False
    folder = DATA / lecture_id
    if not current or not Path(match['transcript']).is_file():
        record.update(status='unmatched', message='자료가 변경됐어요. 녹음 연결을 다시 확인해 주세요.')
        save(folder, record)
        raise HTTPException(409, record['message'])
    record.update(status='queued', message='연결된 녹음으로 필기 준비 중')
    save(folder, record)
    pool.submit(build, folder, record.copy(), Submission(
        course=record['course'], audio=audio, pdf=pdf, transcript=match['transcript'], title=record['title']))
    record.pop('match')
    return record


def record_for(lecture_id: str):
    if len(lecture_id) != 32 or any(char not in '0123456789abcdef' for char in lecture_id):
        raise HTTPException(404)
    path = DATA / lecture_id / 'state.json'
    if not path.is_file():
        raise HTTPException(404)
    return manager.read_json(path)


@app.get('/api/lectures/{lecture_id}/pdf')
def pdf_file(lecture_id: str):
    path = record_for(lecture_id).get('pdf')
    if not path or not Path(path).is_file():
        raise HTTPException(404, 'PDF 파일을 찾을 수 없습니다.')
    return FileResponse(path, media_type='application/pdf')


@app.get('/api/lectures/{lecture_id}/transcript')
def transcript_file(lecture_id: str):
    path = record_for(lecture_id).get('transcript')
    if not path or not Path(path).is_file():
        raise HTTPException(404, '전사 파일을 찾을 수 없습니다.')
    return manager.source_segments(Path(path))


@app.post('/api/lectures/{lecture_id}/tutor')
def tutor(lecture_id: str, turn: TutorTurn):
    import pymupdf

    record = record_for(lecture_id)
    if not record.get('pdf'):
        raise HTTPException(409, 'PDF 노트가 준비되면 튜터를 시작할 수 있어요.')
    history = turn.history
    if (not 1 <= len(history) <= 15 or history[-1].get('role') != 'user'
            or any(row.get('role') not in {'user', 'assistant'}
                   or not 1 <= len(row.get('text', '').strip()) <= 6000 for row in history)):
        raise HTTPException(400, '대화 내용을 확인해 주세요.')
    codex = manager.find_codex()
    if not codex:
        raise HTTPException(503, 'Codex CLI 실행 파일을 찾지 못했어요.')
    try:
        pages = manager.pdf_pages(Path(record['pdf']), pymupdf)
        with TemporaryDirectory(prefix='study-tutor-') as temporary:
            result = manager.ask(
                codex, Path(temporary), 'tutor',
                '이 강의의 대화형 튜터로 최근 대화의 마지막 학생 발언에 답하라. '
                '문제를 요청하면 한 번에 한 문제만 내고 학생의 답을 기다려라. 학생이 답하면 '
                '맞은 부분과 고칠 부분을 설명하고, 어려워하면 정답 공개 전에 힌트를 줘라. '
                '추가 학습 질문에는 예시와 단계별 설명을 제공하라. 자료에 근거한 설명과 보충을 '
                '명확히 표시하고 출제 여부를 추측하지 마라. 페이지는 실제 근거 페이지 번호만 반환. '
                'answer는 평문으로 작성하라. 형식 {"answer":"응답","pages":[1]}',
                {'pages': pages, 'verified_evidence': record.get('evidence', []), 'history': history},
            )
        answer = result['answer'].strip()
        if not answer:
            raise ValueError('빈 응답')
        return {'answer': answer, 'pages': sorted({page for page in result['pages']
                                                   if type(page) is int and 1 <= page <= len(pages)})}
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as error:
        raise HTTPException(502, '튜터 응답을 받지 못했어요. Codex 로그인 상태를 확인해 주세요.') from error


@app.post('/api/lectures', status_code=202)
def submit(submission: Submission):
    if submission.mode not in {'recording', 'pdf'}:
        raise HTTPException(400, '자료 종류를 확인해 주세요.')
    if submission.course:
        raise HTTPException(400, '과목의 주차별 PDF에서 먼저 녹음을 찾아 주세요.')
    for name in ('audio', 'pdf', 'transcript'):
        value = getattr(submission, name).strip().strip('"')
        if value and not Path(value).is_file():
            raise HTTPException(400, f'파일을 찾을 수 없습니다. {name}')
        setattr(submission, name, value)
    if submission.pdf and Path(submission.pdf).suffix.lower() != '.pdf':
        raise HTTPException(400, '강의 자료는 PDF를 선택해 주세요.')
    if (submission.mode == 'pdf' or submission.transcript) and not submission.pdf:
        raise HTTPException(400, '원본 PDF 경로를 입력해 주세요.')
    lecture_id = uuid4().hex
    folder = DATA / lecture_id
    folder.mkdir(parents=True)
    record = {'id': lecture_id, 'title': submission.title.strip() or '최근 강의',
              'course': submission.course,
              'created': datetime.now().isoformat(), 'status': 'queued', 'message': '처리 대기 중'}
    save(folder, record)
    pool.submit(build, folder, record, submission)
    return record


import study_room
study_room.install(app)
import study_recordings
study_recordings.install(app, sys.modules[__name__])


if __name__ == '__main__':
    import socket
    import uvicorn

    listener = socket.socket()
    for port in PORTS:
        try:
            listener.bind(('127.0.0.1', port))
            break
        except OSError as error:
            bind_error = str(error)
    else:
        listener.close()
        print(f'강의 학습실을 시작할 수 없어요. 실행 중인 강의 학습실 창을 닫고 다시 시작해 주세요. {bind_error}')
        raise SystemExit(1)
    if port == PORTS[0]:
        for state in DATA.glob('*/state.json'):
            record = manager.read_json(state)
            if record['status'] in {'queued', 'running', 'searching'}:
                record.update(status='error', message='사이트가 종료되어 작업이 중단됐어요. 해당 PDF에서 다시 시작해 주세요.')
                save(state.parent, record)
    class StudyServer(uvicorn.Server):
        async def startup(self, sockets=None):
            await super().startup(sockets=sockets)
            if self.started:
                print(f'통합 학습실: http://127.0.0.1:{port}/', flush=True)
            if self.started and '--no-browser' not in sys.argv:
                from threading import Thread
                Thread(target=webbrowser.open, args=(f'http://127.0.0.1:{port}/',), daemon=True).start()

    with listener:
        StudyServer(uvicorn.Config(app, host='127.0.0.1', port=port)).run(sockets=[listener])
