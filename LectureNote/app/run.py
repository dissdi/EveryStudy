"""Run or inspect one recording without starting the automatic watcher."""
from argparse import ArgumentParser
import json
from pathlib import Path
import sys
import time

from .audio import audio_info
from .config import load_settings
from .materials import candidates
from .pipeline import Processor
from .timetable import match_recording
from .db import connect
from contextlib import closing


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('recording', nargs='?', type=Path)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--record-id', type=int, help='Resume an existing run')
    parser.add_argument('--preflight', action='store_true', help='Read inputs only; no API calls')
    args = parser.parse_args()
    settings = load_settings(args.config)
    try:
        if args.record_id is not None:
            if args.recording or args.preflight:
                parser.error('--record-id cannot be combined with recording or --preflight')
            worker = Processor(settings)
            worker.retry(args.record_id)
            record_id = args.record_id
        else:
            zone = settings.raw.get('timezone', 'Asia/Seoul')
            path = args.recording
            if path is None:
                extensions = settings.raw.get('allowed_extensions', ['.m4a'])
                paths = [p for p in settings.source_dir('recordings_dir').rglob('*')
                         if p.is_file() and p.suffix.lower() in extensions]
                if not paths:
                    raise ValueError('녹음 파일이 없습니다.')
                infos = [(p, audio_info(p, zone)) for p in paths]
                path, info = max(infos, key=lambda item: item[1]['start'])
            else:
                path = path.resolve(strict=True)
                info = audio_info(path, zone)
            if args.preflight:
                match = match_recording(info['start'], info['duration_seconds'], settings.raw)
                subject = next((s for s in settings.subjects if match and s['id'] == match.subject_id), None)
                docs = candidates(settings.source_dir('materials_dir'), subject, info['start']) if subject else []
                print(json.dumps({'recording': str(path), 'started_kst': info['start'].isoformat(),
                    'duration_seconds': info['duration_seconds'], 'timestamp_source': info['time_source'],
                    'subject': subject['name'] if subject else None, 'pdf_candidates': docs,
                    'file_stable': time.time() - path.stat().st_mtime >= settings.raw.get('stable_seconds', 90),
                    'api_key_configured': settings.has_api_key, 'notes_backend': settings.notes_backend,
                    'gpt_connected': settings.has_notes_backend, 'api_called': False},
                    default=str, ensure_ascii=False, indent=2))
                return
            worker = Processor(settings)
            record_id = worker.enqueue(path)
            worker.retry(record_id)
        success = worker.process_one(record_id)
        with closing(connect(settings.db_path)) as con:
            row = dict(con.execute('SELECT * FROM recordings WHERE id=?', (record_id,)).fetchone())
        print(json.dumps(row, ensure_ascii=False, indent=2))
        if not success or row['state'] != 'completed':
            raise SystemExit(1)
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, str(error) + '\n')


if __name__ == '__main__':
    main()
