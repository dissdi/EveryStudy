from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo

@dataclass
class Match:
    subject_id: str
    subject_name: str
    class_start: datetime
    class_end: datetime
    overlap_minutes: float
    difference_start_minutes: float


def clock(s: str) -> time:
    return time.fromisoformat(s)


def match_recording(start: datetime, duration_seconds: float, cfg: dict) -> Match | None:
    """Use recording start timestamp, date, and overlap. No filename/topic guessing."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=ZoneInfo(cfg.get('timezone', 'Asia/Seoul')))
    start = start.astimezone(ZoneInfo(cfg.get('timezone', 'Asia/Seoul')))
    end = start + timedelta(seconds=max(duration_seconds, 0))
    tolerance = float(cfg.get('start_time_tolerance_minutes', 18))
    min_overlap = float(cfg.get('minimum_overlap_minutes', 15))
    required_overlap = min(min_overlap, max(duration_seconds, 0) / 120)
    candidates = []
    for d in sorted({start.date() - timedelta(days=1), start.date(), end.date()}):
        for subj in cfg['subjects']:
            for period in subj['classes']:
                if d.weekday() != int(period['weekday']):
                    continue
                cs = datetime.combine(d, clock(str(period['start'])), tzinfo=start.tzinfo)
                ce = datetime.combine(d, clock(str(period['end'])), tzinfo=start.tzinfo)
                if ce <= cs:
                    ce += timedelta(days=1)
                overlap = max(0., (min(end, ce) - max(start, cs)).total_seconds()/60)
                delta = abs((start - cs).total_seconds()/60)
                # A recording can begin somewhat late/early; overlap must still be meaningful.
                if overlap > 0 and overlap >= required_overlap and (delta <= tolerance or overlap >= 0.5*(ce-cs).total_seconds()/60):
                    candidates.append(Match(subj['id'], subj['name'], cs, ce, overlap, delta))
    if not candidates:
        return None
    candidates.sort(key=lambda m: (-m.overlap_minutes, m.difference_start_minutes))
    if (len(candidates) > 1 and candidates[0].subject_id != candidates[1].subject_id
            and abs(candidates[0].overlap_minutes - candidates[1].overlap_minutes) < 1
            and abs(candidates[0].difference_start_minutes - candidates[1].difference_start_minutes) < 1):
        from .harness import QualityError
        raise QualityError('동시에 겹치는 시간표 후보가 있어 과목 자동 선택을 중단했습니다.')
    return candidates[0]
