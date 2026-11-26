"""Deterministic gates for transcript coverage and grounded page mapping."""
import math
from pathlib import Path

from .harness import QualityError
from .page_notes import normalized, reusable_transcript, validate_notes
from .asr_quality import repetition_reason
from .pdf_anchors import anchor_on_page


def transcript_gate(result, duration, *, allow_skipped=True):
    if not math.isfinite(duration) or duration <= 0:
        raise QualityError('녹음 길이를 확인할 수 없습니다.')
    verified = reusable_transcript(Path(result['path']), duration, allow_skipped=allow_skipped)
    if not verified:
        raise QualityError('전사본에 누락된 시간 구간 또는 비어 있는 발언이 있습니다.')
    for segment in result['segments']:
        reason = repetition_reason(segment['text'])
        if reason:
            from .page_notes import segment_label
            raise QualityError('전사 반복 오류 · ' + segment_label(segment) + ' · ' + reason)
    # Do not trust an in-memory segment list different from the persisted transcript.
    expected = [(int(s['start_seconds']), int(s['end_seconds']), normalized(s['text']),
                 bool(s.get('silent')), bool(s.get('skipped')))
                for s in result['segments']]
    actual = [(int(s['start_seconds']), int(s['end_seconds']), normalized(s['text']),
               bool(s.get('silent')), bool(s.get('skipped'))) for s in verified]
    if expected != actual:
        raise QualityError('저장된 전사본과 페이지 매핑용 전사가 다릅니다.')


def mapping_gate(suggestions, segments, pages, *, min_coverage=.5, topics=()):
    if not 0 <= min_coverage <= 1:
        raise QualityError('min_mapped_speech_ratio는 0~1이어야 합니다.')
    anchored = []
    for item in suggestions:
        page = item.get('page')
        anchor = normalized(item.get('exact_quote', ''))
        if (type(page) is int and 1 <= page <= len(pages)
                and anchor_on_page(anchor, pages[page - 1])):
            anchored.append(item)
    try:
        notes, warnings = validate_notes(anchored, segments, pages)
    except ValueError as error:
        raise QualityError(str(error)) from error
    speech = {i for i, s in enumerate(segments, 1) if s['text'].strip()}
    mapped = {n['segment'] for n in notes
              if any(title.startswith('교수님 설명') for title, _ in n['sections'])}
    # Duration weighted, rather than counting a few brief segments as a whole lecture.
    seconds = lambda ids: sum(segments[i - 1]['end_seconds'] - segments[i - 1]['start_seconds'] for i in ids)
    ratio = seconds(mapped) / max(seconds(speech), 1)
    if ratio < min_coverage:
        raise QualityError(f'녹음 설명의 슬라이드 매핑 비율 {ratio:.1%}가 기준 {min_coverage:.1%} 미만입니다.')
    expected_topics = {topic['id'] for topic in topics if topic['first_page']}
    accepted = {(n['page'], n['segment'], normalized(n['evidence'])) for n in notes
                if any(title.startswith('교수님 설명') for title, _ in n['sections'])}
    covered_topics = {item.get('topic_id') for item in anchored
                      if item.get('comment') and (item['page'], item.get('segment'),
                          normalized(item.get('evidence', ''))) in accepted}
    missing_topics = sorted(expected_topics - covered_topics)
    if missing_topics:
        raise QualityError('슬라이드가 연결된 주제의 교수님 설명이 PDF에서 누락되었습니다: '
                           + ', '.join(map(str, missing_topics)))
    return {'notes': notes, 'warnings': warnings, 'speech_segments': len(speech),
            'mapped_segments': sorted(mapped), 'mapped_speech_ratio': ratio,
            'unmapped_segments': sorted(speech - mapped),
            'planned_mapped_topics': sorted(expected_topics),
            'provenance': anchored}
