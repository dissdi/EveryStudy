"""Find local lecture inputs for the subscription-based note-taking workflow."""

import argparse
import json
import struct
import re
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path


KST = timezone(timedelta(hours=9))
MP4_EPOCH = datetime(1904, 1, 1, tzinfo=timezone.utc)
RECORDINGS = Path.home() / 'Documents' / '소리 녹음'
MATERIALS = Path.home() / 'Desktop' / '3-2'
RECORDING_TYPES = {'.m4a', '.mp3', '.wav', '.mp4', '.mov'}
TIMETABLE = (
    (0, '10:00', '13:00', '심화프로젝트랩', 'AdvancedProjectLab'),
    (0, '17:00', '18:00', '강화학습', 'ReinforcementLearning'),
    (1, '10:00', '11:00', '데이터과학', 'DataScience'),
    (1, '15:00', '17:00', '생성학습', 'GenerativeLearning'),
    (2, '10:00', '12:00', '데이터과학', 'DataScience'),
    (2, '13:00', '15:00', '생성학습', 'GenerativeLearning'),
    (3, '14:00', '16:00', '강화학습', 'ReinforcementLearning'),
    (3, '19:00', '22:00', '심화프로젝트랩', 'AdvancedProjectLab'),
    (4, '09:00', '12:00', '심리학개론', 'Psychology'),
    (4, '15:00', '18:00', '신뢰가능AI', 'TrustworthyAI'),
)


def children(stream, start, end):
    while start + 8 <= end:
        stream.seek(start)
        size, kind = struct.unpack('>I4s', stream.read(8))
        header = 8
        if size == 1:
            if start + 16 > end:
                return
            size, = struct.unpack('>Q', stream.read(8))
            header = 16
        elif size == 0:
            size = end - start
        if size < header or start + size > end:
            return
        yield kind, start + header, start + size
        start += size


def container_created(path):
    if path.suffix.lower() not in {'.m4a', '.mp4', '.mov'}:
        return None
    with path.open('rb') as stream:
        for kind, start, end in children(stream, 0, path.stat().st_size):
            if kind != b'moov':
                continue
            for atom, body, stop in children(stream, start, end):
                if atom != b'mvhd' or stop - body < 8:
                    continue
                stream.seek(body)
                version = stream.read(4)[0]
                if version not in (0, 1):
                    continue
                width = 8 if version == 1 else 4
                if stop - body < 4 + width:
                    continue
                seconds = int.from_bytes(stream.read(width), 'big')
                try:
                    if seconds:
                        return (MP4_EPOCH + timedelta(seconds=seconds)).astimezone(KST)
                except OverflowError:
                    continue
    return None


def filesystem_created(path):
    stat = path.stat()
    return datetime.fromtimestamp(getattr(stat, 'st_birthtime', stat.st_ctime), KST)


def recording_time(path):
    embedded = container_created(path)
    if embedded is not None:
        return embedded, 'media_container'
    return filesystem_created(path), 'windows_file_creation'


def week_number(name):
    match = re.fullmatch(r'week\s*(\d+)|(\d+)\s*주차', name, re.I)
    return int(match.group(1) or match.group(2)) if match else None


def timetable_blocks(started):
    return [row for row in TIMETABLE if row[0] == started.weekday()
            and time.fromisoformat(row[1]) <= started.time() < time.fromisoformat(row[2])]


def latest_recording(directory, course=None):
    available = []
    for path in directory.iterdir():
        if not path.is_file() or path.suffix.lower() not in RECORDING_TYPES:
            continue
        started, source = recording_time(path)
        if course:
            blocks = timetable_blocks(started)
            if len(blocks) != 1 or blocks[0][4] != course:
                continue
        available.append((path, started, source))
    return max(available, key=lambda item: (item[1], str(item[0])), default=None)


def material_entries(folder, lecture_date):
    entries = []
    for path in folder.rglob('*'):
        if path.suffix.lower() not in {'.pdf', '.pptx'} or not path.is_file():
            continue
        if re.search(r'(?:^|[ _.-])(?:annotated|lecture[ _-]notes|주석|필기)(?=$|[ _.(\d-])', path.stem, re.I):
            continue
        if any(part.casefold() == 'hw' for part in path.relative_to(folder).parts[:-1]):
            continue
        created = filesystem_created(path)
        if created.date() <= lecture_date:
            entries.append((created, path))
    return sorted(entries, key=lambda entry: (entry[0], str(entry[1])), reverse=True)


def select(recording, started, time_source, root, *, course_only=False):
    result = {'recording': str(recording), 'started_kst': started.isoformat(),
              'time_source': time_source}
    blocks = timetable_blocks(started)
    if len(blocks) != 1:
        return {**result, 'status': 'timetable_unresolved'}

    _, start, end, subject, folder = blocks[0]
    entries = material_entries(root / folder, started.date())
    if course_only:
        entries = [(created, path) for created, path in entries
                   if len(path.relative_to(root / folder).parts) == 2
                   and week_number(path.parent.name) is not None]
    result.update(subject=subject, scheduled_time_kst=f'{start}-{end}')
    if not entries:
        return {**result, 'status': 'materials_pending'}

    newest = entries[0][0].date()
    candidates, older = [], []
    for created, path in entries:
        item = {'material': str(path), 'created_kst': created.isoformat(),
                'output_folder': str(path.parent)}
        (candidates if created.date() == newest else older).append(item)
    return {**result, 'status': 'needs_content_match', 'candidates': candidates,
            'earlier_materials': older}


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('recording', nargs='?', type=Path, help='Recording path. Defaults to the newest recording.')
    parser.add_argument('--course', choices=sorted({row[4] for row in TIMETABLE}),
                        help='Find the newest recording that matches this course by timestamp')
    args = parser.parse_args()
    if args.recording:
        path = args.recording.resolve()
        if not path.is_file() or path.suffix.lower() not in RECORDING_TYPES:
            parser.error('recording must be a supported existing audio or video file')
        started, source = recording_time(path)
        if args.course and not any(row[4] == args.course for row in timetable_blocks(started)):
            parser.error('recording timestamp does not match the selected course')
    else:
        latest = latest_recording(RECORDINGS, args.course) if RECORDINGS.is_dir() else None
        if latest is None:
            print(json.dumps({'status': 'no_recordings', 'folder': str(RECORDINGS)}, ensure_ascii=False))
            return
        path, started, source = latest

    print(json.dumps(select(path, started, source, MATERIALS, course_only=bool(args.course)),
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
