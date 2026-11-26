"""Local audio browser and explicit, content-verified PDF connections."""
from datetime import datetime
from hashlib import sha256
import mimetypes
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from select_lecture import recording_time, timetable_blocks
import study_links
import study_matching

class Connection(BaseModel):
    document_id: str
    recording_id: str
    allow_timetable_override: bool = False


class RecordingSelection(BaseModel):
    recording_id: str


def inventory(site):
    files = {}
    roots = [('recorder', site.RECORDINGS), ('imported', site.DATA / 'recordings_uploads')]
    for origin, root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob('*'):
            if path.suffix.lower() not in site.RECORDING_TYPES or not path.is_file():
                continue
            try:
                if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()):
                    continue
                stamp = site.file_stamp(path)
                started, time_source = site.recording_time(path)
                blocks = timetable_blocks(started) if origin != 'imported' or time_source == 'media_container' else []
            except (OSError, ValueError):
                continue
            key = sha256(str(path.resolve()).encode()).hexdigest()[:32]
            files[key] = {'id': key, 'name': path.name, 'relative_path': str(path.relative_to(root)),
                          'origin': origin, 'size': stamp[1], 'started': started.isoformat(),
                          'time_source': time_source,
                          'suggested_course': blocks[0][4] if len(blocks) == 1 else None,
                          'suggested_title': blocks[0][3] if len(blocks) == 1 else None,
                          '_path': path}
    return files


def public(row):
    return {key: value for key, value in row.items() if not key.startswith('_')}


def install(app, site):
    @app.get('/api/recordings')
    def recordings():
        files = inventory(site)
        jobs = site.lectures()
        # Existing automatic connections predate recording IDs; retain their associations.
        for job in jobs:
            if not job.get('recording_id'):
                original = site.record_for(job['id'])
                audio = (original.get('match') or {}).get('audio')
                if audio:
                    job['recording_id'] = sha256(str(Path(audio[0]).resolve()).encode()).hexdigest()[:32]
        for row in files.values():
            related = [job for job in jobs if job.get('recording_id') == row['id']]
            has_resolved_target = any(job.get('source_id') and job.get('status') in {'matched', 'done'}
                                      for job in related)
            row['connections'] = [job for job in related if not (
                # Keep old records on disk for audit, but don't keep unrelated
                # cancelled course attempts on the recording's active card.
                job.get('status') == 'cancelled' and row.get('suggested_course')
                and job.get('course') != row['suggested_course'] and not job.get('timetable_override')
            ) and not (
                # A failed course-wide search without a selected PDF is stale
                # once this same recording already has a resolved PDF link.
                not job.get('source_id') and job.get('status') in {'error', 'cancelled'}
                and has_resolved_target
            )]
        return {'workflow_version': 3, 'root': str(site.RECORDINGS), 'root_exists': site.RECORDINGS.is_dir(),
                'recordings': [public(row) for row in sorted(files.values(),
                              key=lambda row: (row['started'], row['name']), reverse=True)]}

    @app.get('/api/recordings/{recording_id}/audio')
    def audio(recording_id: str):
        row = inventory(site).get(recording_id)
        if not row:
            raise HTTPException(404, '녹음 파일이 이동했거나 삭제됐어요. 목록을 새로고침해 주세요.')
        path = row['_path']
        return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or 'application/octet-stream',
                            filename=path.name, content_disposition_type='inline')

    @app.post('/api/recordings/upload', status_code=201)
    async def upload(request: Request, name: str):
        # Raw streaming avoids buffering an entire lecture or requiring multipart dependencies.
        if (not name or len(name) > 180 or any(c in name for c in '/\\\x00<>:"|?*')
                or any(ord(c) < 32 for c in name) or name.endswith((' ', '.'))
                or name.split('.')[0].rstrip().upper() in {'CON', 'PRN', 'AUX', 'NUL',
                    *(f'COM{n}' for n in range(1, 10)), *(f'LPT{n}' for n in range(1, 10))}
                or Path(name).suffix.lower() not in site.RECORDING_TYPES):
            raise HTTPException(400, 'm4a, mp3, wav, mp4, mov 녹음 파일을 선택해 주세요.')
        limit = 2 * 1024 ** 3
        folder = site.DATA / 'recordings_uploads' / uuid4().hex
        folder.mkdir(parents=True)
        temporary = folder / 'upload.part'
        destination = folder / name
        try:
            size = 0
            with temporary.open('wb') as stream:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, '녹음은 파일당 2GB까지 가져올 수 있어요.')
                    stream.write(chunk)
            if not size:
                raise HTTPException(400, '빈 녹음 파일은 가져올 수 없어요.')
            temporary.replace(destination)
            row = next(row for row in inventory(site).values() if row['_path'] == destination)
            return public(row)
        except BaseException:
            temporary.unlink(missing_ok=True)
            destination.unlink(missing_ok=True)
            folder.rmdir()
            raise

    @app.post('/api/recordings/connect', status_code=202)
    def connect(value: Connection):
        with site.match_lock:
            return connect_locked(value)

    def connect_locked(value):
        from study_room import inventory as material_inventory
        doc = material_inventory()[1].get(value.document_id)
        row = inventory(site).get(value.recording_id)
        if not doc or not row:
            raise HTTPException(404, 'PDF 또는 녹음 파일을 찾지 못했어요. 목록을 새로고침해 주세요.')
        if (row['suggested_course'] and row['suggested_course'] != doc['course']
                and not value.allow_timetable_override):
            raise HTTPException(409, f"이 녹음은 {row['started'][:16].replace('T', ' ')} 시간표상 {row['suggested_title']}입니다. "
                                '시간표 과목에서 자료 찾기를 사용하거나, 다른 과목 직접 지정을 명시해 주세요.')
        reused = study_links.reusable(site, row['_path'], site.course_pdfs(doc['course']))
        if reused and reused.get('source_id') == doc['source_id']:
            return reused
        for job in site.lectures():
            if (job.get('course'), job.get('source_id')) != (doc['course'], doc['source_id']):
                continue
            if job['status'] in {'searching', 'queued', 'running'}:
                raise HTTPException(409, '이 PDF의 작업이 진행 중이에요. 완료 후 다시 연결해 주세요.')
        lecture_id = uuid4().hex
        folder = site.DATA / lecture_id
        folder.mkdir(parents=True)
        record = {'id': lecture_id, 'course': doc['course'], 'source_id': doc['source_id'],
                  'title': doc['source'].stem, 'week': doc['week'], 'recording_id': row['id'],
                  'recording_name': row['name'], 'selection': 'manual',
                  'timetable_override': value.allow_timetable_override,
                  'status': 'searching', 'created': datetime.now().isoformat(),
                  'message': '선택한 녹음을 전사하고 PDF와 내용을 대조하는 중'}
        site.save(folder, record)
        site.pool.submit(site.explore_recording, folder, record.copy(),
                         site.course_pdfs(doc['course']), row['_path'])
        return record

    @app.post('/api/recordings/resolve', status_code=202)
    def resolve(value: RecordingSelection):
        with site.match_lock:
            row = inventory(site).get(value.recording_id)
            if not row:
                raise HTTPException(404, '녹음 파일을 찾지 못했어요.')
            course = row['suggested_course']
            if not course:
                raise HTTPException(409, '녹음 시각에 맞는 시간표 과목이 없습니다. PDF를 직접 선택해 주세요.')
            pdfs = site.course_pdfs(course)
            if not pdfs:
                raise HTTPException(404, f"{row['suggested_title']} 폴더에 대조할 원본 PDF가 없습니다.")
            reused = study_links.reusable(site, row['_path'], pdfs)
            if reused:
                return reused
            for job in site.lectures():
                if job.get('recording_id') == row['id'] and job['status'] in {'searching', 'queued', 'running'}:
                    if job.get('course') != course:
                        raise HTTPException(409, '이 녹음의 다른 과목 작업을 먼저 취소해 주세요.')
                    return job
            lecture_id = uuid4().hex
            folder = site.DATA / lecture_id
            folder.mkdir(parents=True)
            record = {'id': lecture_id, 'course': course, 'course_title': row['suggested_title'],
                      'source_id': '', 'title': row['suggested_title'] + ' · 자료 찾는 중', 'week': '',
                      'recording_id': row['id'], 'recording_name': row['name'], 'selection': 'timetable',
                      'started_kst': row['started'], 'time_source': row['time_source'],
                      'status': 'searching', 'created': datetime.now().isoformat(),
                      'message': f"녹음 시각 {row['started'][:16].replace('T', ' ')} → {row['suggested_title']} · PDF {len(pdfs)}개 내용 확인 대기"}
            site.save(folder, record)
            candidates, reason = study_matching.download_candidates(pdfs, site.recording_time(row['_path'])[0])
            record['download_candidates'] = candidates
            record['download_reason'] = reason
            if len(candidates) == 1:
                return study_matching.connect_by_time(site, folder, record, pdfs, row['_path'], candidates[0],
                                                      site.recording_time(row['_path'])[0], reason)
            site.save(folder, record)
            site.pool.submit(site.explore_recording, folder, record.copy(), pdfs, row['_path'])
            return record

    @app.get('/api/recordings/{recording_id}/plan')
    def plan(recording_id: str):
        row = inventory(site).get(recording_id)
        if not row:
            raise HTTPException(404, '녹음 파일을 찾지 못했어요.')
        pdfs = site.course_pdfs(row['suggested_course']) if row['suggested_course'] else {}
        candidates, reason = study_matching.download_candidates(pdfs, site.recording_time(row['_path'])[0])
        return {'recording': public(row), 'course': row['suggested_course'], 'course_title': row['suggested_title'],
                'candidate_pdfs': [{'source_id': name, 'path': str(path)} for name, (_, path) in pdfs.items()],
                'download_candidates': candidates, 'download_reason': reason,
                'previous_connections': study_links.context_for(site, pdfs)}

    @app.get('/api/recordings/jobs/{lecture_id}/log')
    def connection_text(lecture_id: str):
        record = site.record_for(lecture_id)
        path = (record.get('connection_log') or {}).get('project_text')
        if not path or not Path(path).is_file() or not Path(path).resolve().is_relative_to((site.DATA / 'connections').resolve()):
            raise HTTPException(404, '저장된 연결 기록이 없습니다.')
        return FileResponse(path, media_type='text/plain; charset=utf-8')

    @app.post('/api/recordings/jobs/{lecture_id}/cancel')
    def cancel(lecture_id: str):
        with site.match_lock:
            record = site.record_for(lecture_id)
            if record['status'] == 'cancelled':
                return record
            if record['status'] != 'searching':
                raise HTTPException(409, '자료 대조가 진행 중인 작업만 취소할 수 있습니다.')
            record.update(status='cancelled', message='녹음과 자료의 연결 대조를 취소했습니다.')
            site.save(site.DATA / lecture_id, record)
            record.pop('match', None)
            return record
