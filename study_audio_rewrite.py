"""Confirmed recording sets -> one new, audited PDF on the original slide pages."""
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import Event, Lock, Thread
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import lecture_manager as manager
import study_links as links
import study_matching as matching
import study_rewrite as engine


# Keep audio rewrites independent from the single-worker legacy rewrite queue.
# Two separate PDFs can be processed concurrently; duplicate requests for one
# PDF are still serialized/idempotent under engine._guard.
MAX_PARALLEL_REWRITES = 2
pool = ThreadPoolExecutor(max_workers=MAX_PARALLEL_REWRITES, thread_name_prefix='audio-rewrite')
TRANSCRIPTION_LOCK = Lock()


def stamp(path):
    stat = Path(path).stat()
    return [str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns]


def records(data):
    result = []
    for path in data.glob('*/state.json'):
        try:
            result.append(manager.read_json(path))
        except (OSError, ValueError):
            continue
    return sorted(result, key=lambda row: row.get('created', ''), reverse=True)


def connections(data, doc, saved=None):
    saved = records(data) if saved is None else saved
    chosen, pending, errors = {}, [], []
    pdf_stamp = stamp(doc['source'])
    journal = {row['id']: row for row in links.entries_for(SimpleNamespace(DATA=data), doc['source'])}
    for job in saved:
        if job.get('course') != doc['course']:
            continue
        target = job.get('source_id') == doc['source_id']
        if job.get('status') in {'searching', 'queued', 'running'} and (target or not job.get('source_id')):
            pending.append(job['id'])
        if not target or job.get('status') not in {'matched', 'done', 'error'}:
            continue
        match = job.get('match') or {}
        if match.get('pdf') != pdf_stamp or not match.get('audio'):
            continue
        audio = Path(match['audio'][0])
        identity = str(audio.resolve())
        if identity in chosen:
            continue
        try:
            if stamp(audio) != match['audio']:
                errors.append(audio.name + ': 연결 후 녹음이 변경되어 재연결이 필요합니다.')
                continue
            transcript = Path(match.get('transcript') or matching.transcript_cache(SimpleNamespace(DATA=data, file_stamp=stamp), audio))
            row = next((r for r in journal.values() if r['audio_stamp'] == match['audio'] and r['pdf_stamp'] == pdf_stamp), {})
            chosen[identity] = {'job_id': job['id'], 'name': audio.name, 'audio': audio,
                                'audio_stamp': match['audio'], 'transcript': transcript,
                                'pages': row.get('confirmed_pages', job.get('connection_log', {}).get('confirmed_pages', [])),
                                'page_evidence': row.get('page_evidence', []),
                                'started': row.get('started_kst') or job.get('started_kst', ''),
                                'method': match.get('method') or 'content_verified'}
        except OSError:
            errors.append(audio.name + ': 녹음 파일을 읽을 수 없습니다.')
    return sorted(chosen.values(), key=lambda row: (row['started'], row['name'])), pending, errors


def summary(data, doc, saved=None):
    found, pending, errors = connections(data, doc, saved)
    return {'count': len(found), 'pending': bool(pending), 'blocked': bool(pending or errors),
            'message': '녹음 연결 대조가 끝난 뒤 실행해 주세요.' if pending else '\n'.join(errors)}


def status(data, doc):
    """Human-readable status, including recovery of progress from older audit files."""
    job = engine.latest_job(data, doc['id'])
    if not job or job.get('workflow') != 'audio_rewrite':
        return {'document_id': doc['id'], 'title': doc['title'], 'status': 'not_started',
                'message': '아직 녹음 기반 재필기를 시작하지 않았습니다.'}
    import pymupdf
    with pymupdf.open(doc['source']) as pdf:
        total_pages = len(pdf)
    progress = dict(job.get('progress') or {})
    audit = engine.job_root(data) / job['id'] / 'audit'
    drafted, verified, batch = 0, 0, None
    if not progress and audit.is_dir():
        for path in sorted(audit.glob('rewrite_*.json')):
            match = re.fullmatch(r'rewrite_(\d+)\.json', path.name)
            if not match:
                continue
            try:
                number = int(match.group(1))
                notes = manager.read_json(path).get('notes', [])
                pages = sorted(item['page'] for item in notes if type(item.get('page')) is int)
                if pages:
                    drafted = max(drafted, pages[-1])
                    batch = [pages[0], pages[-1]]
                audit_path = audit / f'rewrite_audit_{number:03d}.json'
                if audit_path.is_file():
                    result = manager.read_json(audit_path).get('items', [])
                    if pages and len(result) == len(pages) and all(item.get('status') == 'accept' for item in result):
                        verified = max(verified, pages[-1])
            except (OSError, ValueError, KeyError, TypeError):
                continue
        if '독립 검증' in job.get('message', '') and batch:
            progress = {'phase': 5, 'phases': 6, 'label': '페이지별 근거 검수',
                        'current_batch': batch, 'total_pages': total_pages,
                        'drafted_pages': drafted, 'verified_pages': verified,
                        'remaining_pages': total_pages - verified,
                        'detail': f'{batch[0]}–{batch[1]}/{total_pages}쪽 초안 검수에서 중단'}
    if progress:
        drafted = max(drafted, int(progress.get('drafted_pages') or 0))
        verified = max(verified, int(progress.get('verified_pages') or 0))
        batch = progress.get('current_batch') or ([progress['batch_start'], progress['batch_end']]
                if progress.get('batch_start') and progress.get('batch_end') else batch)
    # Report per-page audit outcomes even when one held page stops the whole batch.
    audit_files = {}
    for path in audit.glob('rewrite_audit_*.json'):
        match = re.fullmatch(r'rewrite_audit_(\d+)(?:_repair_(\d+))?\.json', path.name)
        if not match:
            continue
        key = (int(match.group(1)), int(match.group(2) or 0))
        if key not in audit_files or path.stat().st_mtime_ns > audit_files[key].stat().st_mtime_ns:
            audit_files[key] = path
    accepted_pages = set()
    needs_revision_pages = []
    latest_audited = -1
    for (offset, _), path in sorted(audit_files.items()):
        if offset < latest_audited:
            continue
        try:
            result = manager.read_json(path).get('items', [])
            current_needs = sorted(item['page'] for item in result
                                   if type(item.get('page')) is int and item.get('status') != 'accept')
            accepted_pages.update(item['page'] for item in result
                                  if type(item.get('page')) is int and item.get('status') == 'accept')
            latest_audited = offset
            needs_revision_pages = current_needs
        except (OSError, ValueError, KeyError, TypeError):
            continue
    if audit_files:
        verified = max(verified, len(accepted_pages))
    created = None
    elapsed_minutes = None
    stopped_minutes_ago = None
    try:
        created = datetime.fromisoformat(job['created']).isoformat()
        started_at = datetime.fromisoformat(job['created'])
        now = datetime.now()
        terminal = job.get('status') in {'done', 'error', 'cancelled', 'interrupted'}
        finished_at = datetime.fromisoformat(job['finished_at']) if job.get('finished_at') else None
        if terminal and finished_at is None:
            finished_at = datetime.fromtimestamp((engine.job_root(data) / job['id'] / 'state.json').stat().st_mtime)
        if 'active_seconds' in job:
            active = float(job.get('active_seconds') or 0)
            if job.get('active_started_at') and not terminal:
                active += max(0, (now - datetime.fromisoformat(job['active_started_at'])).total_seconds())
            elapsed_minutes = max(0, int(active // 60))
        else:
            elapsed_end = finished_at if terminal else now
            elapsed_minutes = max(0, int((elapsed_end - started_at).total_seconds() // 60))
        if terminal:
            stopped_minutes_ago = max(0, int((now - finished_at).total_seconds() // 60))
    except (ValueError, TypeError, KeyError):
        pass
    phase = progress.get('phase')
    if phase is None and job.get('status') == 'done':
        phase = 6
    labels = {1: '녹음·전사 준비', 2: '전사와 PDF 페이지 대조', 3: '교수님 강조·시험 발언 확인',
              4: '페이지별 새 필기 작성', 5: '페이지별 근거 검수', 6: 'PDF 반영 및 최종 검사'}
    return {'document_id': doc['id'], 'course_title': doc['course_title'], 'week': doc['week'],
            'title': doc['title'], 'job_id': job['id'], 'status': job['status'],
            'stage': labels.get(phase, job.get('stage') or '준비'), 'phase': phase, 'phases': 6,
            'percent': None if phase == 1 else progress.get('percent'), 'detail': progress.get('detail'),
            'current_recording': progress.get('current_recording'),
            'stopped_minutes_ago': stopped_minutes_ago,
            'transcription_elapsed_minutes': (max(0, int((datetime.now() - datetime.fromisoformat(progress['transcription_started_at'])).total_seconds() // 60))
                if progress.get('transcription_started_at') else None),
            'total_pages': total_pages, 'drafted_pages': drafted, 'verified_pages': verified,
            'remaining_pages': max(0, total_pages - verified), 'current_batch': batch,
            'needs_revision_pages': needs_revision_pages,
            'recordings': job.get('recordings', []), 'created': created, 'elapsed_minutes': elapsed_minutes,
            'message': job.get('message', ''), 'result_pdf': job.get('pdf'),
            'has_previous_result': bool(doc.get('rewritten'))}


def plan(data, doc):
    found, pending, errors = connections(data, doc)
    source_hash = engine.fingerprint(doc['source'])
    reference = doc.get('reference')
    reference_hash = engine.fingerprint(reference) if reference else None
    input_rows, visible = [], []
    for row in found:
        transcript_hash = engine.fingerprint(row['transcript']) if row['transcript'].is_file() else None
        row['transcript_sha256'] = transcript_hash
        input_rows.append([row['audio_stamp'], transcript_hash])
        visible.append({'job_id': row['job_id'], 'name': row['name'], 'started': row['started'],
                        'confirmed_pages': row['pages'], 'method': row['method'],
                        'transcript_cached': transcript_hash is not None})
    signature = sha256(json.dumps([source_hash, reference_hash, sorted(input_rows, key=lambda item: item[0][0])], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    completed = None
    for file in engine.job_root(data).glob('*/state.json'):
        try:
            job = manager.read_json(file)
            if (job.get('document') == doc['id'] and job.get('workflow') == 'audio_rewrite'
                    and job.get('status') == 'done' and job.get('input_signature') == signature
                    and engine.valid_rewrite(Path(job['pdf']), doc['source'])):
                if not completed or job['created'] > completed['created']:
                    completed = job
        except (OSError, ValueError, KeyError):
            continue
    latest = engine.latest_job(data, doc['id'])
    def recording_identity(rows):
        return sorted((row.get('job_id'), row.get('name'), row.get('started'), row.get('method')) for row in rows)
    resume_available = bool(latest and latest.get('workflow') == 'audio_rewrite'
                            and latest.get('status') in {'error', 'interrupted'}
                            and latest.get('input_signature') == signature
                            and recording_identity(latest.get('recordings', [])) == recording_identity(visible))
    return {'document_id': doc['id'], 'title': doc['title'], 'course_title': doc['course_title'],
            'week': doc['week'], 'recordings': visible, 'pending_jobs': pending, 'errors': errors,
            'can_start': bool(found) and not pending and not errors, 'input_signature': signature,
            'source_sha256': source_hash, 'reference_sha256': reference_hash,
            'completed': engine.public_job(completed) if completed else None,
            'resume_available': resume_available,
            'resume_job': engine.public_job(latest) if resume_available else None}, found


class Cancelled(RuntimeError):
    pass


def start(data, doc, codex, force=False, expected_signature=''):
    preview, selected = plan(data, doc)
    if expected_signature and preview['input_signature'] != expected_signature:
        raise HTTPException(409, '선택 확인 후 자료가 변경됐습니다. 녹음 목록을 다시 확인해 주세요.')
    if not preview['can_start']:
        raise HTTPException(409, '연결된 녹음을 확인해 주세요. ' + ('대조 작업이 진행 중입니다.' if preview['pending_jobs'] else '\n'.join(preview['errors']) or '연결 완료 녹음이 없습니다.'))
    with engine._guard:
        current = engine.latest_job(data, doc['id'])
        if current and current['status'] in {'queued', 'running'}:
            return engine.public_job(current)
        resumed = bool(not force and preview['resume_available'])
        if resumed:
            job_id = current['id']
            folder = engine.job_root(data) / job_id
            state = manager.read_json(folder / 'state.json')
            if state.get('active_started_at'):
                previous_start = datetime.fromisoformat(state['active_started_at'])
                previous_end = (datetime.fromisoformat(state['finished_at']) if state.get('finished_at') else
                                datetime.fromtimestamp((folder / 'heartbeat').stat().st_mtime))
                state['active_seconds'] = float(state.get('active_seconds', 0)) + max(
                    0, (previous_end - previous_start).total_seconds())
            elif not state.get('active_seconds'):
                ended = datetime.fromisoformat(state['finished_at']) if state.get('finished_at') else datetime.fromtimestamp((folder / 'state.json').stat().st_mtime)
                state['active_seconds'] = max(0, (ended - datetime.fromisoformat(state['created'])).total_seconds())
            state['active_started_at'] = datetime.now().isoformat()
            state.update(status='queued', resumed_at=datetime.now().isoformat(),
                         resume_count=int(state.get('resume_count', 0)) + 1,
                         message='저장된 전사·페이지 대조·검수 결과를 확인하고 이어서 작업합니다.')
            state.pop('finished_at', None)
            state.pop('error_detail', None)
        elif not force and preview['completed']:
            return {**preview['completed'], 'reused': True}
        else:
            job_id = uuid4().hex
            folder = engine.job_root(data) / job_id
            folder.mkdir(parents=True)
            state = {'id': job_id, 'document': doc['id'], 'workflow': 'audio_rewrite', 'mode': 'lecture',
                     'status': 'queued', 'stage': '녹음 정리', 'progress': {
                         'phase': 1, 'phases': 6, 'percent': 5, 'label': '녹음 정리',
                         'detail': f"연결된 녹음 {len(selected)}개 준비"}, 'created': datetime.now().isoformat(),
                     'active_seconds': 0, 'active_started_at': datetime.now().isoformat(),
                     'message': '연결된 모든 녹음과 전사 캐시를 준비합니다.', 'input_signature': preview['input_signature'],
                     'recordings': preview['recordings']}
        engine._active.add(job_id)
        (folder / 'heartbeat').touch()
        engine.write_json(folder / 'state.json', state)

    def worker():
        stop = Event()
        def heartbeat():
            while not stop.wait(10):
                (folder / 'heartbeat').touch()
        Thread(target=heartbeat, daemon=True).start()

        def check():
            if manager.read_json(folder / 'state.json').get('status') == 'cancelled':
                raise Cancelled('사용자가 재필기를 취소했습니다.')
            if engine.fingerprint(doc['source']) != preview['source_sha256']:
                raise ValueError('재필기 중 원본 PDF가 변경됐습니다.')
            if doc.get('reference') and engine.fingerprint(doc['reference']) != preview['reference_sha256']:
                raise ValueError('재필기 중 참고 필기본이 변경됐습니다.')
            if any(stamp(row['audio']) != row['audio_stamp'] for row in selected):
                raise ValueError('재필기 중 연결된 녹음이 변경됐습니다.')
            current, pending, errors = connections(data, doc)
            if (pending or errors or sorted(row['audio_stamp'] for row in current) != sorted(row['audio_stamp'] for row in selected)):
                raise ValueError('재필기 중 녹음 연결 목록이 변경됐습니다. 전체 목록을 다시 확인해 주세요.')

        def update(message):
            with engine._guard:
                check()
                phase, percent, label = 1, None, '녹음 정리'
                for stage in ('녹음 정리', '페이지 대조', 'PDF 반영', '검증', '재필기'):
                    if stage in message:
                        state['stage'] = stage
                        break
                if '페이지 대조' in message:
                    phase, percent, label = 2, 18, '전체 전사와 페이지 대조'
                elif '독립 탐색' in message or '독립 검증' in message:
                    phase, percent, label = 3, 32, '교수님 강조·시험 발언 검증'
                elif '페이지 검수 완료' in message:
                    phase, label = 5, '페이지별 근거 검수'
                    values = re.search(r'(\d+)/(\d+)쪽', message)
                    total = int(values.group(2)) if values else 1
                    last = int(values.group(1)) if values else 0
                    percent = min(88, 78 + round(10 * last / max(total, 1)))
                    state.setdefault('progress', {}).update(verified_pages=last, completed_batches=(last + 9) // 10)
                elif 'GPT 재필기 ' in message:
                    phase, percent, label = 4, 40, '페이지별 새 필기 작성'
                elif '페이지 필기 검증' in message or '독립 검수 보완' in message:
                    phase, percent, label = 5, 78, '페이지별 근거 검수'
                elif 'PDF 반영' in message:
                    phase, percent, label = 6, 88, 'PDF 반영'
                elif '검증' in message:
                    phase, percent, label = 6, 94, 'PDF 렌더링·내용 검증'
                page = re.search(r'(?:GPT 재필기|페이지 필기 검증)\s+(\d+)[–-](\d+)/(\d+)쪽', message)
                detail = message
                if page:
                    first, last, total = map(int, page.groups())
                    detail = f'{first}–{last}/{total}쪽'
                    if label == '페이지별 새 필기 작성':
                        percent = min(76, 40 + round(36 * last / max(total, 1)))
                        state.setdefault('progress', {}).update(drafted_pages=last)
                    elif label == '페이지별 근거 검수':
                        percent = min(87, 78 + round(9 * last / max(total, 1)))
                old_progress = state.get('progress') or {}
                state['progress'] = {**old_progress, 'phase': phase, 'phases': 6, 'percent': percent,
                                     'label': label, 'detail': detail, 'updated_at': datetime.now().isoformat()}
                if page:
                    state['progress'].update(batch_start=first, batch_end=last, total_pages=total,
                                             remaining_pages=max(0, total - (state['progress'].get('verified_pages') or 0)))
                state.update(status='running', message=message)
                engine.write_json(folder / 'state.json', state)

        def publish(final):
            state.update(status='done', finished_at=datetime.now().isoformat(), stage='완료', progress={'phase': 6, 'phases': 6, 'percent': 100,
                         'label': '완료', 'detail': 'PDF 저장 및 검증 완료'}, pdf=str(final),
                         message='녹음 기반 재필기 저장과 PDF 검증을 마쳤습니다.')
            engine.write_json(folder / 'state.json', state)

        def save_verified_pages(page_numbers, mapping, transcript_rows, accepted_pages):
            accepted_pages = set(accepted_pages)
            saved_logs = []
            for recording_number, row in enumerate(selected, 1):
                evidence = []
                for page in page_numbers:
                    if page not in accepted_pages:
                        continue
                    segments = [segment for segment in transcript_rows
                                if segment['recording'] == recording_number and segment['id'] in mapping[page]]
                    if not segments:
                        continue
                    evidence.append({'page': page, 'reason': '재필기 페이지별 독립 검수 통과',
                                     'segments': [{'id': segment['source_segment'], 'start': segment['start'],
                                                   'end': segment['end'], 'text': segment['text']}
                                                  for segment in segments]})
                if not evidence:
                    continue
                try:
                    source_record = manager.read_json(data / row['job_id'] / 'state.json')
                    started = datetime.fromisoformat(row['started']) if row.get('started') else datetime.now()
                    saved_logs.append(links.store(SimpleNamespace(DATA=data, file_stamp=stamp), source_record,
                                                  doc['source'], row['audio'], started, evidence))
                except Exception as error:
                    saved_logs.append({'recording': row['name'], 'error': str(error)})
            confirmed = sorted({page for entry in saved_logs for page in entry.get('confirmed_pages', [])})
            with engine._guard:
                state['partial_connection_logs'] = saved_logs
                state.setdefault('progress', {})['confirmed_pages'] = confirmed
                state['progress']['verified_pages'] = max(state['progress'].get('verified_pages', 0),
                                                          len(confirmed))
                engine.write_json(folder / 'state.json', state)

        try:
            if resumed:
                state.update(status='running', message='저장된 전사·페이지 대조·검수 결과를 확인하며 이어서 진행합니다.')
                engine.write_json(folder / 'state.json', state)
            else:
                update('녹음 정리 · 연결된 모든 녹음의 전사 캐시 확인 중')
            transcripts = []
            site = SimpleNamespace(DATA=data, file_stamp=stamp)
            for row in selected:
                check()
                path = row['transcript']
                if row.get('transcript_sha256') and engine.fingerprint(path) != row['transcript_sha256']:
                    raise ValueError('실행 전 전사 캐시가 변경됐습니다. 자료를 다시 확인해 주세요.')
                if not path.is_file():
                    path = matching.transcript_cache(site, row['audio'])
                    if not path.is_file():
                        update('녹음 정리 · ' + row['name'] + ' 로컬 전사 대기 중')
                        with TRANSCRIPTION_LOCK:
                            check()
                            path = matching.transcript_cache(site, row['audio'])
                            if not path.is_file():
                                started = datetime.now().isoformat()
                                update('녹음 정리 · ' + row['name'] + ' 최초 로컬 전사 중')
                                with engine._guard:
                                    state.setdefault('progress', {}).update(current_recording=row['name'], transcription_started_at=started)
                                    engine.write_json(folder / 'state.json', state)
                                transcribe_stop = Event()
                                def report_elapsed():
                                    began = monotonic()
                                    while not transcribe_stop.wait(30):
                                        minutes = max(1, int((monotonic() - began) // 60))
                                        try:
                                            update(f'녹음 정리 · {row["name"]} 로컬 전사 중 · {minutes}분 경과')
                                        except Exception:
                                            return
                                monitor = Thread(target=report_elapsed, daemon=True)
                                monitor.start()
                                temporary = folder / (links.key(row['audio']) + '.transcribing.json')
                                try:
                                    manager.transcribe(row['audio'], 'small', temporary, update)
                                finally:
                                    transcribe_stop.set()
                                manager.source_segments(temporary)
                                check()
                                path.parent.mkdir(parents=True, exist_ok=True)
                                temporary.replace(path)
                                with engine._guard:
                                    state.setdefault('progress', {}).pop('current_recording', None)
                                    state.setdefault('progress', {}).pop('transcription_started_at', None)
                                    engine.write_json(folder / 'state.json', state)
                    row['transcript'] = path
                    with engine._guard:
                        original = manager.read_json(data / row['job_id'] / 'state.json')
                        original['match']['transcript'] = str(path)
                        engine.write_json(data / row['job_id'] / 'state.json', original)
                transcripts.append({'path': str(path.resolve()), 'sha256': engine.fingerprint(path),
                                    'recording_name': row['name'], 'audio_stamp': row['audio_stamp'],
                                    'segments': engine.parse_transcript(path)})
            fresh, _ = plan(data, doc)
            state['input_signature'] = fresh['input_signature']
            previous_pages = []
            if doc.get('rewritten'):
                import pymupdf
                previous_pages = manager.pdf_pages(doc['rewritten'], pymupdf)
            bundle = {'source': doc['source'], 'reference': doc.get('reference'), 'transcripts': transcripts,
                      'warnings': [], 'mode': 'lecture', 'source_sha256': preview['source_sha256'],
                      'input_signature': fresh['input_signature'], 'connections': fresh['recordings'],
                      'previous_pages': previous_pages}
            final = engine.rewrite(codex, bundle, folder / 'audit', update, check, publish,
                                   on_batch_verified=save_verified_pages)
            try:
                state['connection_logs'] = links.record_rewrite(data, doc, selected, final, job_id)
            except Exception as error:
                state['message'] += ' · 연결 기록 갱신 확인 필요: ' + str(error)
        except Cancelled:
            state.update(status='cancelled', finished_at=datetime.now().isoformat(), message='재필기를 취소했습니다. 이전 완성본과 학습 기록은 보존했습니다.')
        except Exception as error:
            detail = str(error)
            if manager.read_json(folder / 'state.json').get('status') == 'cancelled':
                state.update(status='cancelled', finished_at=datetime.now().isoformat(), message='재필기를 취소했습니다. 이전 완성본은 보존했습니다.')
            else:
                lower = detail.lower()
                if 'usage limit' in lower or 'hit your usage limit' in lower:
                    message = 'ChatGPT 사용량 한도에 도달해 재필기를 중단했습니다. 현재 단계와 페이지 범위를 보존했고, 이전 완성본은 유지했습니다.'
                elif 'initialize in-process app-server' in detail:
                    message = 'ChatGPT 로그인 이후 Codex 프로세스 실행이 Windows 권한으로 차단됐습니다. 이전 완성본은 보존했습니다.'
                else:
                    message = detail
                state.update(status='error', finished_at=datetime.now().isoformat(), message=message, error_detail=detail)
        finally:
            stop.set()
            with engine._guard:
                if state.get('status') in {'done', 'error', 'cancelled'} and state.get('active_started_at'):
                    try:
                        state['active_seconds'] = float(state.get('active_seconds', 0)) + max(
                            0, (datetime.now() - datetime.fromisoformat(state['active_started_at'])).total_seconds())
                    except (TypeError, ValueError):
                        pass
                    state.pop('active_started_at', None)
                engine.write_json(folder / 'state.json', state)
                engine._active.discard(job_id)
    pool.submit(worker)
    return {**engine.public_job(state), 'resumed': resumed}


def cancel(data, job_id):
    if len(job_id) != 32 or any(c not in '0123456789abcdef' for c in job_id):
        raise HTTPException(404)
    with engine._guard:
        path = engine.job_root(data) / job_id / 'state.json'
        if not path.is_file():
            raise HTTPException(404)
        job = manager.read_json(path)
        if job.get('workflow') != 'audio_rewrite' or job['status'] not in {'queued', 'running', 'cancelled'}:
            raise HTTPException(409, '진행 중인 녹음 기반 재필기만 취소할 수 있습니다.')
        job.update(status='cancelled', message='취소했습니다. 진행 중인 응답이 끝나면 PDF 출력 전에 중단합니다.')
        engine.write_json(path, job)
        return engine.public_job(job)
