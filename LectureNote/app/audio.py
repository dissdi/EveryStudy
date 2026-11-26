from __future__ import annotations
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import json, re, subprocess, shutil


def require_ffmpeg() -> None:
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        raise RuntimeError('FFmpeg/ffprobe가 필요합니다. winget install Gyan.FFmpeg 후 재시작하세요.')


def probe(path: Path) -> dict:
    require_ffmpeg()
    p = subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
    if p.returncode != 0:
        raise RuntimeError(f'ffprobe 실패: {p.stderr[:600]}')
    return json.loads(p.stdout)


def parse_creation_time(data: dict, path: Path, zone='Asia/Seoul') -> tuple[datetime, str]:
    """Container metadata before filesystem timestamps. UTC ISO Z is normalized."""
    tags = [data.get('format', {}).get('tags', {})] + [s.get('tags', {}) for s in data.get('streams', [])]
    assumed = None
    for tag in tags:
        for key, value in tag.items():
            if key.lower() in ('creation_time', 'date', 'com.apple.quicktime.creationdate') and value:
                try:
                    v = str(value).replace('Z', '+00:00')
                    dt = datetime.fromisoformat(v)
                    if dt.tzinfo is None:
                        # QuickTime unzoned timestamps are ambiguous; preserve explicit warning in method
                        dt = dt.replace(tzinfo=ZoneInfo(zone))
                        assumed = assumed or dt
                        continue
                    return dt.astimezone(ZoneInfo(zone)), 'metadata'
                except ValueError:
                    pass
    if assumed is not None:
        return assumed, 'metadata_assumed_local'
    stat = path.stat()
    # Windows st_ctime is file creation time. Other OS: use mtime to avoid inode-change time.
    import os
    ts = getattr(stat, 'st_birthtime', stat.st_ctime) if os.name == 'nt' else stat.st_mtime
    return datetime.fromtimestamp(ts, tz=ZoneInfo(zone)), ('windows_file_created' if os.name == 'nt' else 'file_modified_fallback')


def audio_info(path: Path, zone='Asia/Seoul') -> dict:
    data = probe(path)
    duration = float(data.get('format', {}).get('duration', 0))
    start, origin = parse_creation_time(data, path, zone)
    return {'duration_seconds': duration, 'start': start, 'time_source': origin}


def is_silent_audio(path: Path) -> bool:
    result = subprocess.run(
        ['ffmpeg', '-nostdin', '-hide_banner', '-i', str(path), '-af', 'volumedetect',
         '-f', 'null', '-'],
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120,
    )
    peak = re.search(r'max_volume:\s*(-?[\d.]+) dB', result.stderr or '')
    return bool(result.returncode == 0 and peak and float(peak.group(1)) <= -60)


def split_audio(path: Path, dest: Path, chunk_seconds=900, *, normalize=True) -> list[tuple[Path, float]]:
    """Mono 16 kHz compressed AAC segments to keep uploads under 25 MB."""
    dest.mkdir(parents=True, exist_ok=True)
    info = probe(path)
    duration = float(info['format']['duration'])
    result=[]
    offset=0
    index=0
    while offset < duration:
        out = dest / f'part_{index:03d}.m4a'
        filters = ['-af', 'highpass=f=150,lowpass=f=4600,dynaudnorm=f=250:g=15:p=0.9:m=12'] if normalize else []
        p = subprocess.run([
            'ffmpeg', '-nostdin', '-y', '-loglevel', 'error', '-ss', str(offset), '-i', str(path),
            '-t', str(chunk_seconds), '-vn', *filters,
            '-ac', '1', '-ar', '16000', '-c:a', 'aac', '-b:a', '48k', str(out),
        ], capture_output=True, text=True, timeout=max(120, chunk_seconds * 2))
        if p.returncode != 0:
            raise RuntimeError(f'FFmpeg 분할 실패: {p.stderr[:400]}')
        if out.stat().st_size > 24 * 1024*1024:
            raise RuntimeError('분할 음성 크기가 24MB를 초과했습니다. chunk_seconds를 줄이세요.')
        result.append((out, offset))
        offset += chunk_seconds
        index += 1
    return result
