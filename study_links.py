"""Reusable audio/PDF connection journals, including evidenced page coverage."""
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from threading import RLock
from fastapi import HTTPException

import lecture_manager as manager

MARKER = '\n--- 연결 기록 데이터 v1 ---\n'
LOCK = RLock()


def key(path):
    return sha256(str(Path(path).resolve()).encode()).hexdigest()[:32]


def journal_path(path, kind):
    path = Path(path)
    return path.with_name(path.name + ('.녹음연결기록.txt' if kind == 'pdf' else '.PDF연결기록.txt'))


def cached_path(site, path, kind):
    return site.DATA / 'connections' / f'{kind}_{key(path)}.json'


def read_entries(path):
    try:
        text = Path(path).read_text(encoding='utf-8-sig')
        data = json.loads(text.split(MARKER, 1)[1] if MARKER in text else text)
        return [row for row in data.get('entries', []) if isinstance(row, dict)
                and row.get('version') == 1 and isinstance(row.get('pdf_stamp'), list)
                and len(row['pdf_stamp']) == 3 and isinstance(row.get('audio_stamp'), list)
                and len(row['audio_stamp']) == 3 and isinstance(row.get('id'), str)]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def entries_for(site, path, kind='pdf'):
    combined = {}
    for origin in [cached_path(site, path, kind), journal_path(path, kind)]:
        for row in read_entries(origin):
            if row.get('confirmed_at', '') >= combined.get(row['id'], {}).get('confirmed_at', ''):
                combined[row['id']] = row
    return sorted(combined.values(), key=lambda row: (row.get('started_kst', ''), row.get('confirmed_at', '')))


def context_for(site, pdfs):
    """Only unchanged PDF/audio pairs inform the next match; gaps stay unconfirmed."""
    context = []
    for _, pdf in pdfs.values():
        stamp = site.file_stamp(pdf)
        entries = []
        for row in entries_for(site, pdf):
            if row['pdf_stamp'] != stamp:
                continue
            try:
                if site.file_stamp(Path(row['audio_stamp'][0])) != row['audio_stamp']:
                    continue
            except OSError:
                continue
            entries.append({k: row.get(k) for k in ('recording_name', 'started_kst', 'confirmed_pages',
                                                   'last_confirmed_page', 'coverage_status', 'page_evidence')})
        if entries:
            pages = sorted({p for row in entries for p in row.get('confirmed_pages', [])})
            context.append({'pdf': str(pdf), 'previous_recordings': entries,
                            'confirmed_pages': pages, 'last_confirmed_page': max(pages, default=None),
                            'guidance': '확인된 페이지만 연결됨. 중간 빈 페이지는 미확인. 이어지는 수업이나 겹치는 설명도 가능.'})
    return context


def reusable(site, audio, pdfs):
    """Return an existing confirmed job without transcription/GPT when files agree."""
    audio_stamp = site.file_stamp(audio)
    for _, pdf in pdfs.values():
        pdf_stamp = site.file_stamp(pdf)
        for row in reversed(entries_for(site, pdf)):
            if row['pdf_stamp'] != pdf_stamp or row['audio_stamp'] != audio_stamp:
                continue
            try:
                job = site.record_for(row['job_id'])
                match = job.get('match') or {}
                if (job['status'] in {'matched', 'done', 'queued', 'running', 'error'}
                        and match.get('audio') == audio_stamp and match.get('pdf') == pdf_stamp
                        and (Path(match.get('transcript', '')).is_file() or match.get('method') == 'download_time')):
                    if job['status'] == 'error':
                        job['last_note_error'] = job.get('message', '')
                        job.update(status='matched', message='확인된 녹음 연결을 재사용합니다. 이전 필기 오류: ' + job['last_note_error'])
                        site.save(site.DATA / job['id'], job)
                    if (job['status'] in {'matched', 'done'} and
                            (not journal_path(pdf, 'pdf').is_file() or not journal_path(audio, 'audio').is_file()
                             or any(not mirror['written'] for mirror in job.get('connection_log', {}).get('mirrors', [])))):
                        started = datetime.fromisoformat(row['started_kst'])
                        job['connection_log'] = store(site, job, pdf, audio, started,
                                                       row.get('page_evidence', []), row.get('coverage_error', ''))
                        site.save(site.DATA / job['id'], job)
                    job.pop('match', None)
                    job['reused_connection'] = True
                    return job
            except (OSError, KeyError, ValueError, HTTPException):
                continue
    # Older saved connections have stamps and transcripts but no text journals yet.
    # Reuse the established PDF association; do not invent missing page boundaries.
    allowed = {str(path.resolve()): (source_id, path) for source_id, (_, path) in pdfs.items()}
    for public_job in site.lectures():
        if public_job.get('status') not in {'matched', 'done', 'queued', 'running', 'error'}:
            continue
        job = site.record_for(public_job['id'])
        match = job.get('match') or {}
        pdf_stamp = match.get('pdf') or []
        if match.get('audio') != audio_stamp or len(pdf_stamp) != 3 or pdf_stamp[0] not in allowed:
            continue
        source_id, pdf = allowed[pdf_stamp[0]]
        if site.file_stamp(pdf) != pdf_stamp or not (Path(match.get('transcript', '')).is_file() or match.get('method') == 'download_time'):
            continue
        if job['status'] == 'error':
            job['last_note_error'] = job.get('message', '')
            job.update(status='matched', message='확인된 녹음 연결을 재사용합니다. 이전 필기 오류: ' + job['last_note_error'])
        if job['status'] in {'matched', 'done'}:
            from select_lecture import recording_time
            job['source_id'] = source_id
            job['connection_log'] = store(site, job, pdf, audio, recording_time(audio)[0], [],
                '이전 확인된 PDF 연결은 재사용합니다. 과거 기록에 페이지별 전사 근거가 없어 범위는 미확인입니다.')
            site.save(site.DATA / job['id'], job)
        job.pop('match', None)
        job['reused_connection'] = True
        return job
    return None


def map_pages(codex, scratch, source, transcript, prior):
    import pymupdf
    pages = manager.pdf_pages(source, pymupdf)
    speech = manager.source_segments(transcript)
    result = manager.ask(codex, scratch, 'recording_coverage',
        '녹음의 전체 전사와 원본 PDF를 대조해 실제 설명이 확인되는 페이지와 전사 구간 번호를 연결하라. '
        '이전 연결 기록은 이어지는 수업의 맥락 참고일 뿐 이번 녹음의 증거로 쓰지 말라. '
        '첫 페이지부터 설명했다고 가정하거나 마지막 페이지 앞의 빈 페이지를 채우지 말라. '
        '근거가 없으면 pages는 빈 목록. 각 페이지에 구체적인 대응 이유를 적어라. '
        '{"pages":[{"page":1,"segments":[1,2],"reason":"이 페이지와 전사 내용의 구체적 대응"}]}',
        {'original_pages': pages, 'full_transcript': speech, 'previous_connections': prior})
    evidence, known = [], {row['id']: row for row in speech}
    items = result.get('pages')
    if not isinstance(items, list):
        raise ValueError('페이지 연결 결과가 목록이 아닙니다.')
    seen = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError('페이지 연결 근거가 없습니다.')
        page, ids, reason = item.get('page'), item.get('segments'), item.get('reason')
        if (type(page) is not int or not 1 <= page <= len(pages) or page in seen
                or not isinstance(ids, list) or not ids or any(type(n) is not int or n not in known for n in ids)
                or not isinstance(reason, str) or not reason.strip()):
            raise ValueError('페이지·전사 구간·연결 이유를 검증하지 못했습니다.')
        seen.add(page)
        evidence.append({'page': page, 'reason': reason.strip(),
                         'segments': [{'id': n, 'start': known[n]['start'], 'end': known[n]['end'],
                                       'text': known[n]['text']} for n in sorted(set(ids))]})
    return sorted(evidence, key=lambda row: row['page'])


def render(entries):
    lines = ['녹음 ↔ PDF 연결 기록', '확인된 페이지만 기록합니다. 마지막 페이지 앞의 미기록 구간은 연결 완료로 간주하지 않습니다.', '']
    if entries and len({row['pdf_stamp'][0] for row in entries}) == 1:
        current_stamp = max(entries, key=lambda row: row.get('confirmed_at', ''))['pdf_stamp']
        current = [row for row in entries if row['pdf_stamp'] == current_stamp]
        pages = sorted({page for row in current for page in row.get('confirmed_pages', [])})
        count = max((row.get('page_count', 0) for row in current), default=0)
        lines.extend([f'현재 PDF에 연결된 녹음 수: {len(current)}',
                      '누적 확인 페이지: ' + (', '.join(map(str, pages)) or '미확인'),
                      f'누적 마지막 확인 페이지: {max(pages, default=None) or "미확인"}',
                      '아직 확인되지 않은 페이지: ' + (', '.join(str(p) for p in range(1, count + 1) if p not in pages) or '없음'), ''])
    for row in entries:
        lines.extend([f"PDF: {row['pdf_stamp'][0]}", f"녹음: {row['audio_stamp'][0]}",
                      f"녹음 시각: {row.get('started_kst', '')}", f"확인 일시: {row.get('confirmed_at', '')}",
                      '확인된 PDF 페이지: ' + (', '.join(map(str, row.get('confirmed_pages', []))) or '아직 확인되지 않음'),
                      f"마지막 확인 페이지: {row.get('last_confirmed_page') or '미확인'}",
                      f"페이지 연결 상태: {row.get('coverage_status', 'unknown')}"])
        if row.get('coverage_error'):
            lines.append('페이지 확인 제한: ' + row['coverage_error'])
        for rewrite in row.get('rewrites', []):
            lines.extend([f"재필기 일시: {rewrite.get('created', '')}", f"재필기 결과: {rewrite.get('pdf', '')}",
                          '재필기 검증: ' + ('통과' if rewrite.get('passed') else '확인 필요')])
        for item in row.get('page_evidence', []):
            lines.append(f"  PDF {item['page']}쪽: {item['reason']}")
            for segment in item['segments']:
                lines.append(f"    녹음 {segment['start']:.1f}~{segment['end']:.1f}초 / 구간 {segment['id']}: {segment['text']}")
        lines.append('')
    return '\n'.join(lines) + MARKER + json.dumps({'version': 1, 'entries': entries}, ensure_ascii=False, indent=2) + '\n'


def atomic_text(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + '.tmp')
    try:
        temporary.write_text(content, encoding='utf-8')
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def store(site, record, pdf, audio, started, page_evidence, coverage_error=''):
    """Keep a durable project copy and mirror human-readable journals beside both files."""
    pdf_stamp, audio_stamp = site.file_stamp(pdf), site.file_stamp(audio)
    identity = sha256(repr([pdf_stamp, audio_stamp]).encode()).hexdigest()
    confirmed = sorted(item['page'] for item in page_evidence)
    import pymupdf
    with pymupdf.open(pdf) as document:
        page_count = document.page_count
    row = {'version': 1, 'id': identity, 'job_id': record['id'], 'course': record['course'],
           'source_id': record['source_id'], 'pdf_stamp': pdf_stamp, 'audio_stamp': audio_stamp,
           'recording_name': audio.name, 'started_kst': started.isoformat(),
           'confirmed_at': datetime.now().isoformat(), 'confirmed_pages': confirmed,
           'page_count': page_count,
           'last_confirmed_page': max(confirmed, default=None), 'page_evidence': page_evidence,
           'coverage_status': 'verified' if confirmed else 'unconfirmed', 'coverage_error': coverage_error}
    mirrors = []
    with LOCK:
        for kind, path in [('pdf', pdf), ('audio', audio)]:
            previous = {entry['id']: entry for entry in entries_for(site, path, kind)}
            existing = previous.get(identity, {})
            combined = {item['page']: item for item in existing.get('page_evidence', [])}
            combined.update({item['page']: item for item in page_evidence})
            merged_evidence = [combined[page] for page in sorted(combined)]
            confirmed = sorted(combined)
            row.update(confirmed_pages=confirmed, page_evidence=merged_evidence,
                       last_confirmed_page=max(confirmed, default=None),
                       coverage_status='verified' if confirmed else existing.get('coverage_status', 'unconfirmed'))
            previous[identity] = {**existing, **row}
            entries = sorted(previous.values(), key=lambda item: item.get('started_kst', ''))
            cache = cached_path(site, path, kind)
            atomic_text(cache, json.dumps({'version': 1, 'entries': entries}, ensure_ascii=False, indent=2))
            text = render(entries)
            atomic_text(cache.with_suffix('.txt'), text)
            destination = journal_path(path, kind)
            try:
                atomic_text(destination, text)
                mirrors.append({'kind': kind, 'path': str(destination), 'written': True})
            except OSError as error:
                mirrors.append({'kind': kind, 'path': str(destination), 'written': False, 'error': str(error)})
    return {'record_id': identity, 'confirmed_pages': confirmed, 'last_confirmed_page': row['last_confirmed_page'],
            'coverage_status': row['coverage_status'], 'mirrors': mirrors,
            'project_text': str(cached_path(site, pdf, 'pdf').with_suffix('.txt'))}


def record_rewrite(data, doc, recordings, final, rewrite_job):
    from types import SimpleNamespace
    import study_rewrite
    from select_lecture import recording_time
    report = manager.read_json(study_rewrite.sidecar(final, 'verification'))
    speech = manager.read_json(study_rewrite.sidecar(final, 'transcript'))['segments']
    by_id = {row['id']: row for row in speech}
    def file_stamp(path):
        stat = Path(path).stat()
        return [str(Path(path).resolve()), stat.st_size, stat.st_mtime_ns]
    site = SimpleNamespace(DATA=data, file_stamp=file_stamp)
    outputs = []
    for number, recording in enumerate(recordings, 1):
        evidence = []
        for page, ids in report['mapping'].items():
            rows = [by_id[n] for n in ids if by_id[n]['recording'] == number]
            if rows:
                evidence.append({'page': int(page), 'reason': '재필기 원본·전체 전사 페이지 대조 및 독립 검증 통과',
                                 'segments': [{'id': row['source_segment'], 'start': row['start'], 'end': row['end'],
                                               'text': row['text']} for row in rows]})
        job_path = data / recording['job_id'] / 'state.json'
        job = manager.read_json(job_path)
        started = datetime.fromisoformat(recording['started']) if recording.get('started') else recording_time(recording['audio'])[0]
        log = store(site, job, doc['source'], recording['audio'], started, evidence)
        rewrite = {'job_id': rewrite_job, 'created': datetime.now().isoformat(), 'pdf': str(final),
                   'input_signature': report.get('input_signature'), 'passed': report.get('passed') is True,
                   'confirmed_pages': log['confirmed_pages']}
        with LOCK:
            for kind, path in [('pdf', doc['source']), ('audio', recording['audio'])]:
                rows = entries_for(site, path, kind)
                for row in rows:
                    if row['id'] == log['record_id']:
                        row['rewrites'] = [r for r in row.get('rewrites', []) if r.get('job_id') != rewrite_job] + [rewrite]
                cache = cached_path(site, path, kind)
                atomic_text(cache, json.dumps({'version': 1, 'entries': rows}, ensure_ascii=False, indent=2))
                atomic_text(cache.with_suffix('.txt'), render(rows))
                try:
                    atomic_text(journal_path(path, kind), render(rows))
                except OSError:
                    pass  # The first mirror attempt already reports this folder's write failure.
        job['connection_log'] = log
        job['last_rewrite'] = rewrite
        job['match']['segments'] = sorted({s['id'] for item in evidence for s in item['segments']})
        if evidence:
            job['match']['method'] = 'content_verified'
        atomic_text(job_path, json.dumps(job, ensure_ascii=False, indent=2))
        outputs.append(log)
    return outputs
