"""Rebuild a missing registry from verified published receipts, without API calls."""
from contextlib import closing
from pathlib import Path
import json

from .audio import audio_info
from .config import load_settings
from .db import connect, insert_or_get, update
from .export import verify_rendered_pdf
from .harness import QualityError, artifact, file_hash
from .timetable import match_recording


def restore_empty_registry(settings):
    with closing(connect(settings.db_path)) as con:
        if con.execute('SELECT count(*) FROM recordings').fetchone()[0]:
            return []  # Never replace an existing registry or queue.
        candidates = {}
        for receipt in settings.source_dir('materials_dir').rglob('*_receipt.json'):
            data = json.loads(receipt.read_text(encoding='utf-8'))
            if data.get('status') != 'completed' or 'recording' not in data.get('identity', {}):
                continue
            recording = data['identity']['recording']
            if not Path(recording['path']).is_file() or file_hash(recording['path']) != recording['sha256']:
                continue
            prior = candidates.get(recording['sha256'])
            if not prior or receipt.stat().st_mtime_ns > prior[0]:
                candidates[recording['sha256']] = (receipt.stat().st_mtime_ns, receipt, data)
        results = []
        # Validate the entire recovery plan before touching rows.
        plan = []
        for _, receipt, data in candidates.values():
            files = data['files']
            report_item = next(f for f in files if Path(f['path']).name.endswith('_verification.json'))
            report = json.loads(Path(report_item['path']).read_text(encoding='utf-8'))
            if artifact(report_item['path']) != report_item:
                raise QualityError('완료 기록의 검증 보고서가 변경되어 자동 복원할 수 없습니다.')
            if file_hash(report['source']) != report['source_sha256']:
                raise QualityError('완료 기록의 원본 자료가 변경되었습니다.')
            for item in files:
                if Path(item['path']).suffix.lower() != '.pdf' and artifact(item['path']) != item:
                    raise QualityError('완료 기록의 전사 또는 필기가 변경되었습니다.')
            baseline = report.get('render_source', {}).get('path', report['source'])
            verify_rendered_pdf(baseline, report['annotated_pdf'], report)
            recording = Path(data['identity']['recording']['path'])
            info = audio_info(recording, settings.raw.get('timezone', 'Asia/Seoul'))
            matched = match_recording(info['start'], info['duration_seconds'], settings.raw)
            if not matched:
                raise QualityError('완료 기록의 녹음을 현재 시간표와 대조할 수 없습니다.')
            markdown = next(f['path'] for f in files if Path(f['path']).suffix.lower() == '.md')
            plan.append((recording, info, matched, markdown, report_item['path'], report, receipt))
        for recording, info, matched, markdown, report_path, report, receipt in plan:
            record_id = insert_or_get(con, recording)
            update(con, record_id, state='completed', recorded_at=info['start'].isoformat(),
                   duration_sec=info['duration_seconds'], timestamp_source=info['time_source'],
                   subject_id=matched.subject_id, subject_name=matched.subject_name,
                   selected_pdf=report['source'], annotation_path=report['annotated_pdf'],
                   transcript_path=report['transcript'], note_path=markdown,
                   verification_path=str(report_path), manifest_path=str(receipt), error='')
            results.append({'id': record_id, 'recording': str(recording), 'pdf': report['annotated_pdf']})
        return results


if __name__ == '__main__':
    print(json.dumps(restore_empty_registry(load_settings()), ensure_ascii=False, indent=2))
