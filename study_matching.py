"""Use download time to narrow matches before involving transcription or GPT."""
from datetime import timedelta
from hashlib import sha256


def transcript_cache(site, audio):
    return site.DATA / 'transcripts' / (sha256(repr(site.file_stamp(audio)).encode()).hexdigest() + '.json')


def download_candidates(pdfs, started):
    from datetime import datetime, time
    from select_lecture import timetable_blocks
    deadline = started + timedelta(minutes=15)
    blocks = timetable_blocks(started)
    if len(blocks) == 1:
        deadline = min(deadline, datetime.combine(started.date(), time.fromisoformat(blocks[0][2]), started.tzinfo))
    eligible = [(created, name, path) for name, (created, path) in pdfs.items() if created <= deadline]
    if not eligible:
        return [], '녹음 이전 다운로드 시각의 PDF가 없어 내용 대조가 필요합니다.'
    newest = max(row[0] for row in eligible)
    # Files downloaded together should not be split by a few seconds.
    group = sorted([row for row in eligible if newest - row[0] <= timedelta(minutes=10)], reverse=True)
    return [name for _, name, _ in group], f'수업 시작 직후 15분까지 포함한 최근 다운로드 {newest:%Y-%m-%d %H:%M} · 10분 이내 자료 {len(group)}개'


def connect_by_time(site, folder, record, pdfs, audio, source_id, started, reason):
    import study_links
    source = pdfs[source_id][1]
    record.update(source_id=source_id, title=source.stem, week=source.parent.name,
                  status='matched', match_method='download_time',
                  message='시간표·PDF 다운로드 시각으로 연결했습니다. 녹음 내용과 페이지는 재필기에서 확인합니다.',
                  time_evidence={'recorded_at': started.isoformat(), 'pdf_downloaded_at': pdfs[source_id][0].isoformat(),
                                 'reason': reason},
                  match={'audio': site.file_stamp(audio), 'pdf': site.file_stamp(source),
                         'transcript': str(transcript_cache(site, audio)), 'segments': [], 'method': 'download_time'})
    record['connection_log'] = study_links.store(site, record, source, audio, started, [],
        '시간표와 다운로드 시각에 따른 연결입니다. 녹음 내용·페이지는 아직 검증하지 않았습니다.')
    if any(not mirror['written'] for mirror in record['connection_log']['mirrors']):
        record['message'] += ' · 원본 폴더 기록 저장 실패(프로젝트 사본 보관)'
    site.save(folder, record)
    return record


def connect_pdf_recordings(site, course, source_id, pdfs, recordings):
    """The PDF's auto-find action applies the same rule and can attach continuations."""
    from datetime import datetime
    from uuid import uuid4
    import study_links
    from select_lecture import TIMETABLE
    results = []
    jobs = site.lectures()
    for started, audio in recordings:
        names, reason = download_candidates(pdfs, started)
        if names != [source_id]:
            continue
        recording_id = sha256(str(audio.resolve()).encode()).hexdigest()[:32]
        busy = next((job for job in jobs if job.get('recording_id') == recording_id
                     and job['status'] in {'searching', 'queued', 'running'}), None)
        if busy:
            results.append(busy)
            continue
        previous = study_links.reusable(site, audio, pdfs)
        if previous and previous.get('source_id') == source_id:
            results.append(previous)
            continue
        job_id = uuid4().hex
        folder = site.DATA / job_id
        folder.mkdir(parents=True)
        record = {'id': job_id, 'course': course, 'source_id': source_id, 'recording_id': recording_id,
                  'recording_name': audio.name, 'selection': 'download_time',
                  'course_title': next((r[3] for r in TIMETABLE if r[4] == course), course),
                  'started_kst': started.isoformat(), 'created': datetime.now().isoformat()}
        results.append(connect_by_time(site, folder, record, pdfs, audio, source_id, started, reason))
    return results
