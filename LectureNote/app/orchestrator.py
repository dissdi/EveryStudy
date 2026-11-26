"""Explicit dataflow: ingest -> transcribe -> select -> ground -> render -> verify -> commit."""
from contextlib import closing, ExitStack
from datetime import datetime
import json
import math
import os
import time
from pathlib import Path

from .ai import transcribe
from .audio import audio_info
from .db import connect, monthly_total, update
from .export import annotate_pdf, verify_rendered_pdf, PdfRenderError
from .cumulative import select_base, validate_base, verify_preservation, check_latest_parent
from .output_recovery import repair_suggestions
from .harness import Run, QualityError, NoUsableSpeech, artifact, atomic_json, digest, file_hash, recording_lock, error_message
from .lecture_rewrite import rewrite_lecture
from .materials import candidates, choose_pdf, course_week, pdf_text
from .material_match import semantic_pdf_match
from .page_notes import save_transcript
from .publication import publish_results
from .quality import mapping_gate, transcript_gate
from .speech_evidence import index_speech
from .timetable import match_recording
from .transcript_reuse import verified_transcript
from .codex_backend import notes_model

STAGES = ('metadata', 'matching_class', 'transcribing', 'matching_pdf', 'saving_transcript',
          'selecting_base', 'extracting_evidence', 'writing_notes', 'mapping_notes', 'annotating_pdf',
          'verifying_results', 'saving_results')


def execute(processor, record_id):
    cfg = processor.settings
    folder = cfg.output_dir / 'runs' / f'{record_id:06d}'
    try:
        with recording_lock(folder), closing(connect(cfg.db_path)) as con, ExitStack() as locks:
            row = con.execute('SELECT * FROM recordings WHERE id=?', (record_id,)).fetchone()
            if not row or row['state'] != 'queued':
                return False
            path = Path(row['path'])
            run = None
            try:
                source = artifact(path)
                code = {p.name: file_hash(p) for p in Path(__file__).parent.glob('*.py')}
                identity = {'recording': source, 'config_hash': digest(cfg.raw), 'code_hash': digest(code),
                            'notes_backend': cfg.notes_backend,
                            'transcribe_model': (os.getenv('TRANSCRIBE_MODEL', 'gpt-4o-mini-transcribe')
                                if cfg.has_api_key else 'local-whisper-' + os.getenv('LOCAL_WHISPER_MODEL', 'small')),
                            'notes_model': notes_model()}
                options = cfg.raw.get('harness', {})
                run = Run(folder, identity, attempts=options.get('retry_attempts', 3),
                          delay=options.get('retry_delay_seconds', 1))
                update(con, record_id, manifest_path=str(run.path.resolve()), error='')

                def status(stage):
                    update(con, record_id, state=stage)

                def stage(name, inputs, action, **kwargs):
                    status(name)
                    return run.stage(name, inputs, action, **kwargs)

                def metadata():
                    info = audio_info(path, cfg.raw.get('timezone', 'Asia/Seoul'))
                    return {**info, 'start': info['start'].isoformat()}

                def metadata_gate(info):
                    if time.time() - path.stat().st_mtime < float(cfg.raw.get('stable_seconds', 90)):
                        raise QualityError('녹음 파일이 아직 저장 중일 수 있습니다. 파일이 안정된 뒤 다시 처리하세요.')
                    if not math.isfinite(info['duration_seconds']) or info['duration_seconds'] <= 0:
                        raise QualityError('녹음 길이가 올바르지 않습니다.')
                    if options.get('require_embedded_recording_time', True) and info['time_source'] != 'metadata':
                        raise QualityError('시간대가 포함된 녹음 내부 생성 시각이 없어 수업 자동 매칭을 중단했습니다.')

                info = stage('metadata', source, metadata, gate=metadata_gate)
                started = datetime.fromisoformat(info['start'])
                duration = info['duration_seconds']
                update(con, record_id, recorded_at=info['start'], duration_sec=duration,
                       timestamp_source=info['time_source'])

                def match_class():
                    match = match_recording(started, duration, cfg.raw)
                    return None if not match else {'subject_id': match.subject_id,
                        'subject_name': match.subject_name, 'class_start': match.class_start.isoformat(),
                        'class_end': match.class_end.isoformat(), 'overlap_minutes': match.overlap_minutes}

                matched = stage('matching_class', info, match_class)
                if not matched:
                    run.manifest['status'] = 'skipped'
                    run.save()
                    update(con, record_id, state='skipped', error='설정된 수업 시간과 일치하지 않음')
                    return True
                subject = next(s for s in cfg.subjects if s['id'] == matched['subject_id'])
                update(con, record_id, subject_id=subject['id'], subject_name=matched['subject_name'])
                if not cfg.has_notes_backend:
                    run.manifest['status'] = 'needs_api_key'
                    run.save()
                    update(con, record_id, state='needs_api_key', error='Codex에서 ChatGPT 계정에 로그인하세요.')
                    return False
                if cfg.has_api_key and monthly_total(con) >= float(os.getenv('MONTHLY_BUDGET_USD', '20')):
                    run.manifest['status'] = 'budget_paused'
                    run.save()
                    update(con, record_id, state='budget_paused', error='월 사용료 추정 한도 도달')
                    return False

                def progress(name, done, total):
                    status(name)
                    processor.progress = (record_id, name, {'done': done, 'total': total})
                    run.event(name, 'progress', done=done, total=total)

                def transcription():
                    status('preparing_audio')
                    reused = None if options.get('transcription_revision') else verified_transcript(
                        path, cfg.source_dir('materials_dir'), duration,
                        allow_skipped=options.get('skip_unusable_audio', True))
                    if reused:
                        segments, transcript = reused
                        run.event('transcribing', 'published_transcript_reused', path=str(transcript))
                    else:
                        segments, transcript = transcribe(path, folder, duration=duration,
                            revision=str(options.get('transcription_revision', '')),
                            skip_unusable=options.get('skip_unusable_audio', True),
                            on_ready=lambda: status('transcribing'),
                            progress=lambda done, total: progress('transcribing', done, total))
                    skipped = [{'start_seconds': s['start_seconds'], 'end_seconds': s['end_seconds'],
                                'reason': s.get('skip_reason', '')} for s in segments if s.get('skipped')]
                    return {'segments': segments, 'path': str(transcript.resolve()),
                            'skipped_segments': skipped}

                tx = stage('transcribing', info, transcription,
                           files=lambda r: [r['path']], gate=lambda r: transcript_gate(r, duration,
                               allow_skipped=options.get('skip_unusable_audio', True)))
                update(con, record_id, transcript_path=tx['path'])
                segments = tx['segments']
                transcript = '\n'.join(s['text'] for s in segments)
                root = cfg.source_dir('materials_dir')
                inventory = [{**item, 'path': str(item['path']), 'sha256': file_hash(item['path'])}
                             for item in candidates(root, subject, started)]

                def selection():
                    pdf, ranks, reason = choose_pdf(root, subject, started, transcript)
                    atomic_json(folder / 'pdf_candidates.json', {'reason': reason, 'candidates': ranks})
                    if not pdf and inventory and options.get('semantic_pdf_fallback', True):
                        pdf, proof = semantic_pdf_match(inventory, segments, folder / 'material_match_audit')
                        reason = 'semantic_evidence_match'
                        atomic_json(folder / 'pdf_candidates.json',
                                    {'reason': reason, 'candidates': ranks, 'semantic_proof': proof})
                    week = course_week(pdf, root, subject) if pdf else None
                    if not week:
                        raise QualityError('강의자료 선택 보류: ' + reason + ' · pdf_candidates.json 확인')
                    return {'pdf': str(pdf.resolve()), 'folder': str(week.resolve()),
                            'source_sha256': file_hash(pdf), 'reason': reason}

                selected = stage('matching_pdf', {'inventory': inventory, 'transcript': artifact(tx['path'])},
                    selection, files=lambda r: [r['pdf'], folder / 'pdf_candidates.json',
                        *sorted((folder / 'material_match_audit').glob('*.json'))])
                pdf, week = Path(selected['pdf']), Path(selected['folder'])
                # Separate recordings of one slide deck must never commit concurrently.
                locks.enter_context(recording_lock(cfg.output_dir / 'material_locks' / digest(str(pdf))))
                update(con, record_id, selected_pdf=str(pdf))
                saved_tx = stage('saving_transcript', {'transcript': artifact(tx['path']), 'selection': selected},
                    lambda: {'path': str(save_transcript(Path(tx['path']), pdf, week))},
                    files=lambda r: [r['path']])
                update(con, record_id, transcript_path=saved_tx['path'])
                base = stage('selecting_base', {'source': artifact(pdf), 'recording': source['sha256']},
                    lambda: select_base(pdf, source['sha256'], folder),
                    files=lambda r: [folder / 'cumulative_base.json', r['pdf']['path'],
                                     *([r['report']['path']] if r['report'] else [])], gate=validate_base)
                render_source = Path(base['pdf']['path'])
                import pymupdf as fitz
                with fitz.open(pdf) as original:
                    slide_boxes = {str(i + 1): list(page.rect) for i, page in enumerate(original)}
                pages, _ = pdf_text(pdf, include_anchors=True)

                def extraction():
                    evidence = {key: vars(value) for key, value in index_speech(segments).items()}
                    if not evidence:
                        raise QualityError('교수님 설명을 뒷받침할 전사 근거가 없습니다.')
                    atomic_json(folder / 'speech_evidence.json', evidence)
                    return {'evidence_count': len(evidence), 'path': str(folder / 'speech_evidence.json')}

                evidence = stage('extracting_evidence', artifact(tx['path']), extraction,
                                 files=lambda r: [r['path']])

                def writing():
                    text, suggestions, rejected = rewrite_lecture(matched['subject_name'],
                        started.date().isoformat(), segments, pages, '',
                        audit_dir=folder / 'page_note_audit', progress=progress)
                    if not text.strip():
                        raise QualityError('강의 필기 본문이 비어 있습니다.')
                    note = folder / 'lecture_notes.md'
                    temp = note.with_suffix('.md.tmp')
                    temp.write_text(text, encoding='utf-8')
                    temp.replace(note)
                    return {'markdown': str(note), 'suggestions': suggestions, 'rejected': rejected}

                written = stage('writing_notes', {'evidence': evidence, 'pages': pages}, writing,
                    files=lambda r: [r['markdown'], *sorted((folder / 'page_note_audit').glob('*.json'))])
                update(con, record_id, note_path=written['markdown'])

                def mapping():
                    topics_path = folder / 'page_note_audit' / 'topics.json'
                    topics = json.loads(topics_path.read_text(encoding='utf-8')) if topics_path.exists() else []
                    result = mapping_gate(written['suggestions'], segments, pages,
                        min_coverage=float(options.get('min_mapped_speech_ratio', .5)), topics=topics)
                    result['warnings'] = written['rejected'] + result['warnings']
                    atomic_json(folder / 'mapping.json', result)
                    return result

                mapped = stage('mapping_notes', {'written': written, 'pages': pages}, mapping,
                               files=lambda r: [folder / 'mapping.json'])

                def rendering():
                    dest = folder / 'rendered' / 'annotated.pdf'
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    # A failed attempt stays diagnostic; never overwrite a published artifact.
                    if dest.exists():
                        dest.unlink()
                    active_mapping = mapped
                    try:
                        report = annotate_pdf(render_source, dest, active_mapping['notes'], slide_boxes=slide_boxes)
                    except PdfRenderError as error:
                        # Bounded, targeted feedback to GPT. Immutable provenance
                        # stays on the host; repaired prose must pass mapping again.
                        status('repairing_pdf')
                        run.event('annotating_pdf', 'gpt_format_repair', error=error_message(error))
                        suggestions = repair_suggestions(mapped['provenance'], error, folder / 'output_recovery')
                        topics_path = folder / 'page_note_audit' / 'topics.json'
                        topics = json.loads(topics_path.read_text(encoding='utf-8')) if topics_path.exists() else []
                        active_mapping = mapping_gate(suggestions, segments, pages,
                            min_coverage=float(options.get('min_mapped_speech_ratio', .5)), topics=topics)
                        report = annotate_pdf(render_source, dest, active_mapping['notes'], slide_boxes=slide_boxes)
                        report['gpt_format_repair'] = {'applied': True, 'audit': str(folder / 'output_recovery')}
                    if report['underlines'] < 1:
                        raise QualityError('슬라이드 위치에서 실제 밑줄/강조를 확인하지 못했습니다.')
                    located = {(item['page'], item['quote']) for item in report['locations']}
                    if any((note['page'], note['exact_quote']) not in located for note in active_mapping['notes']):
                        raise QualityError('일부 필기의 슬라이드 위치에 밑줄/강조를 그리지 못했습니다.')
                    preservation = verify_preservation(base, dest, report)
                    report.update(warnings=mapped['warnings'] + report['warnings'], mapping=active_mapping,
                                  source=str(pdf), source_sha256=file_hash(pdf),
                                  render_source=base['pdf'], cumulative_base=base,
                                  preservation=preservation, preserved_panels=base['prior_panels'],
                                  added_notes=report['notes'], notes=base['prior_notes'] + report['notes'],
                                  recording_sha256=source['sha256'],
                                  recording_sha256s=sorted(set(base['recording_sha256s'] + [source['sha256']])),
                                  skipped_audio=tx['skipped_segments'],
                                  skipped_audio_seconds=sum(s['end_seconds'] - s['start_seconds']
                                                            for s in tx['skipped_segments']))
                    target = folder / 'rendered' / 'verification.json'
                    atomic_json(target, report)
                    return {'pdf': str(dest), 'report': str(target)}

                rendered = stage('annotating_pdf', {'source': artifact(pdf), 'base': base, 'mapped': mapped}, rendering,
                                 files=lambda r: [r['pdf'], r['report'],
                                     *sorted((folder / 'output_recovery').glob('*.json'))])

                def verification():
                    report = json.loads(Path(rendered['report']).read_text(encoding='utf-8'))
                    if artifact(path) != source or file_hash(pdf) != selected['source_sha256']:
                        raise QualityError('처리 중 원본 녹음 또는 강의자료가 변경되었습니다.')
                    check = verify_rendered_pdf(render_source, rendered['pdf'], report, folder / 'previews')
                    preservation = verify_preservation(base, rendered['pdf'], report)
                    atomic_json(folder / 'verification.json', {'passed': True, 'rendering': check,
                                                               'preservation': preservation})
                    return {'passed': True, 'rendering': check, 'path': str(folder / 'verification.json')}

                checked = stage('verifying_results', {'rendered': [artifact(rendered['pdf']),
                    artifact(rendered['report'])], 'source': artifact(pdf)}, verification,
                    files=lambda r: [r['path'], *[p['preview'] for p in r['rendering']['pages']]])
                # Recheck source identity even when the verification stage was reused.
                if artifact(path) != source or file_hash(pdf) != selected['source_sha256']:
                    raise QualityError('결과 저장 직전 원본 파일 변경을 확인했습니다.')
                check_latest_parent(pdf, base)
                verify_preservation(base, rendered['pdf'],
                    json.loads(Path(rendered['report']).read_text(encoding='utf-8')))
                result = stage('saving_results', {'verified': checked, 'transcript': artifact(saved_tx['path']),
                    'markdown': artifact(written['markdown']), 'pdf': artifact(rendered['pdf']),
                    'report': artifact(rendered['report'])},
                    lambda: publish_results(pdf, week, saved_tx['path'], written['markdown'],
                                            rendered['pdf'], rendered['report'], run),
                    files=lambda r: list(r.values()))
                run.complete(required=STAGES)
                minute_cost = duration / 60 * float(os.getenv('TRANSCRIBE_USD_PER_MIN', '.003'))
                input_est = len(transcript) / 2.5 + sum(len(p['text']) for p in pages) / 3
                output_est = len(Path(written['markdown']).read_text(encoding='utf-8')) / 2
                generation_cost = (input_est / 1e6 * float(os.getenv('NOTES_INPUT_USD_PER_1M', '.40'))
                    + output_est / 1e6 * float(os.getenv('NOTES_OUTPUT_USD_PER_1M', '1.60')))
                update(con, record_id, state='completed', transcript_path=result['transcript'],
                       annotation_path=result['pdf'], note_path=result['markdown'],
                       verification_path=result['report'], estimated_usd=(round(minute_cost + generation_cost, 4)
                                                                         if cfg.has_api_key else 0),
                       error='')
                return True
            except Exception as error:
                message = error_message(error)
                partial = getattr(error, 'partial_transcript', None)
                if partial and Path(partial).is_file():
                    update(con, record_id, transcript_path=partial)
                if run:
                    run.manifest['status'] = 'skipped' if isinstance(error, NoUsableSpeech) else 'failed'
                    run.manifest['error'] = message
                    run.save()
                    run.event('run', run.manifest['status'], error=message)
                skipped_recording = isinstance(error, NoUsableSpeech)
                update(con, record_id, state='skipped' if skipped_recording else 'error', error=message)
                return skipped_recording
    except OSError:
        # Another process owns the recording. Leave its DB state alone.
        return False
