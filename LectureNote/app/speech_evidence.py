"""Turn transcripts into stable references for the page-note model."""

from dataclasses import dataclass
import re

from .page_notes import EMPHASIS_CUE, EXAM_CUE, normalized, usable_text
from .pdf_anchors import anchor_on_page


@dataclass(frozen=True)
class Evidence:
    segment: int
    quote: str
    emphasis_quote: str = ''
    exam_quote: str = ''


def index_speech(segments):
    index = {}
    for number, segment in enumerate(segments, 1):
        text = ' '.join(usable_text(segment['text']).split())
        sentences = re.split(r'(?<=[.!?。！？])\s+', text) if text else []
        for offset, sentence in enumerate(sentences):
            following = sentences[offset + 1] if offset + 1 < len(sentences) else ''
            quote = sentence if len(sentence) >= 12 else f'{sentence} {following}'.strip()
            if len(quote) < 12:
                continue
            emphasis = ''
            if EMPHASIS_CUE.search(sentence):
                emphasis = ' '.join(part for part in (sentence, following) if part)
            exam = sentence if EXAM_CUE.search(sentence) and len(sentence) >= 12 else ''
            index[f'{number}-{offset + 1}'] = Evidence(number, quote, emphasis, exam)
    return index


def resolve_page_notes(items, evidence, pages, *, require_anchor=False):
    slide_text = {page['page']: normalized(page['text']) for page in pages}
    source_pages = {page['page']: page for page in pages}
    resolved, warnings = [], []
    for item in items:
        page = item['page']
        if page not in slide_text:
            warnings.append(f'{page}쪽 제안 생략 · 원본에 없는 페이지')
            continue
        speech = evidence.get(item['evidence_id'])
        entry = {'page': page, 'segment': 0, 'evidence': '', 'comment': '',
                 'exact_quote': '', 'supplement': ''}
        anchor = item['slide_anchor'].strip()
        if anchor and anchor_on_page(anchor, source_pages[page]):
            entry['exact_quote'] = anchor
        if require_anchor and not entry['exact_quote']:
            warnings.append(f'{page}쪽 PDF 필기 생략 · 해당 슬라이드의 근거 문구를 찾지 못함')
            continue
        if speech and item['comment'].strip():
            entry.update(segment=speech.segment, evidence=speech.quote, comment=item['comment'].strip())
        elif item['evidence_id'] or item['comment'].strip():
            warnings.append(f'{page}쪽 설명 생략 · 유효한 전사 번호 또는 설명 없음')

        if entry['comment']:
            for id_key, quote_key in [('emphasis_id', 'emphasis_quote'), ('exam_id', 'exam_quote')]:
                if not item[id_key]:
                    continue
                cited = evidence.get(item[id_key])
                quote = getattr(cited, quote_key, '') if cited and cited.segment == speech.segment else ''
                if quote:
                    entry[quote_key] = quote
                else:
                    warnings.append(f'{page}쪽 {id_key} 생략 · 동일 구간의 해당 발언 번호 아님')
            if entry.get('emphasis_quote'):
                entry['emphasis_summary'] = item['emphasis_summary'].strip()

        if entry['comment'] or entry['exact_quote']:
            entry['supplement'] = item['supplement'].strip()
        if entry['comment'] or entry['supplement']:
            resolved.append(entry)
    return resolved, warnings
