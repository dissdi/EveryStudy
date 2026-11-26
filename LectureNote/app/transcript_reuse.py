"""Reuse only a full published transcript tied to the same recording hash."""
from pathlib import Path
import json

from .harness import artifact, file_hash
from .page_notes import reusable_transcript


def verified_transcript(recording, materials_root, duration, *, allow_skipped=True):
    identity = file_hash(recording)
    receipts = sorted(Path(materials_root).rglob('*_receipt.json'),
                      key=lambda p: p.stat().st_mtime_ns, reverse=True)
    for receipt in receipts:
        try:
            data = json.loads(receipt.read_text(encoding='utf-8'))
            if data.get('status') != 'completed' or data['identity']['recording']['sha256'] != identity:
                continue
            item = next(f for f in data['files'] if Path(f['path']).suffix.lower() == '.txt')
            if artifact(item['path']) != item:
                continue
            segments = reusable_transcript(Path(item['path']), duration, allow_skipped=allow_skipped)
            if segments:
                return segments, Path(item['path'])
        except (OSError, ValueError, KeyError, StopIteration):
            continue
    return None
