from __future__ import annotations
from pathlib import Path
import re
import hashlib
import json
from collections import defaultdict
from html import escape as escape_html
from unicodedata import category, name, normalize
from tempfile import TemporaryDirectory
from .harness import QualityError, atomic_json, error_message
import pymupdf as fitz
import markdown
from reportlab.platypus import SimpleDocTemplate,Paragraph,Spacer,Preformatted
from reportlab.lib.styles import getSampleStyleSheet,ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from xml.sax.saxutils import escape


PANEL_CSS = """
body { margin: 0; font-family: sans-serif; font-size: 13pt; color: #17273b; }
h2 { margin: 0 0 14pt; font-size: 20pt; color: #13315c; }
h3 { margin: 0 0 4pt; font-size: 11pt; color: #315b80; }
h3.emphasis { color: #894415; }
p { margin: 0 0 13pt; line-height: 1.55; }
table.worksheet-grid { width: 100%; border-collapse: separate; border-spacing: 9pt 0; }
td { vertical-align: top; }
.ws-title { font-size: 19pt; color: #13315c; margin: 0 0 8pt; }
.ws-meta { color: #526780; font-size: 9.5pt; }
.ws-goal { background: #eaf1ff; border-left: 4pt solid #3155ca; padding: 10pt 13pt; margin: 8pt 0 11pt; }
.ws-core { background: #fff; border: 1pt solid #c9d7ee; padding: 12pt 14pt; margin: 0 0 10pt; }
.ws-card { background: #fff; border: 1pt solid #d7e0ed; padding: 10pt 12pt; margin: 0 0 9pt; }
.ws-keywords { background: #f0f5fc; border: 1pt solid #d7e0ed; padding: 10pt 11pt; }
.ws-key { color: #2145a5; font-weight: bold; }
.ws-steps { border-left: 3pt solid #8da5dc; padding-left: 10pt; margin: 4pt 0 8pt; }
.ws-professor { border-left: 3pt solid #3e70c2; padding-left: 10pt; }
.ws-supplement { background: #f5f1ff; border-left: 3pt solid #7b61b2; padding: 8pt 10pt; }
.ws-verified { background: #fff7e5; border-left: 3pt solid #d89125; padding: 8pt 10pt; }
.ws-priority { background: #fffaf0; border-left: 3pt solid #bf8a31; padding: 8pt 10pt; }
.ws-summary { background: #eaf5ee; border: 1pt solid #c1dfcb; padding: 10pt 13pt; margin-top: 6pt; }
.ws-recall { color: #364c68; background: #f5f7fa; padding: 8pt 10pt; margin: 5pt 0; }
.ws-label { font-size: 9pt; color: #526780; font-weight: bold; margin-bottom: 4pt; }
"""
LATIN_LIGATURES = str.maketrans({letter: normalize('NFKC', letter) for letter in 'ﬀﬁﬂﬃﬄﬅﬆ'})


def comparable_text(text):
    return ''.join(text.translate(LATIN_LIGATURES).split())


def normalize_note_text(text):
    """Normalize math notation whose glyph coverage varies across PDF fonts.

    MuPDF's HTML font fallback can mis-encode supplementary-plane math letters
    (e.g. U+1D461) in the generated font's ToUnicode map. Normalize before drawing,
    Map math minus and combining marks to readable plain-text notation so one
    missing glyph cannot block publication. Unknown combining marks are rendered
    as their Unicode name in brackets instead of silently disappearing. Source
    slide text and evidence remain untouched.
    """
    combining_fallback = {
        '\u0300': '`', '\u0301': "'", '\u0302': '^', '\u0303': '~',
        '\u0304': '-', '\u0307': '.', '\u0308': '"', '\u030a': 'o',
        '\u0327': ',', '\u0328': ',', '\u0332': '_', '\u20d7': '->',
    }
    result = []
    for char in text:
        if char == '\u2016':
            # Preserve norm delimiters while avoiding missing-glyph failures.
            result.append('||')
        elif char == '\u2212':
            result.append('-')
        elif normalize('NFKC', char) != char:
            compatible = normalize('NFKC', char)
            result.append(compatible)
        elif ord(char) > 0xFFFF:
            label = name(char, f'UNICODE U+{ord(char):X}').replace('MATHEMATICAL ', '')
            result.append('<' + label.lower() + '>')
        elif category(char).startswith('M'):
            fallback = combining_fallback.get(char)
            if fallback is None:
                label = name(char, 'COMBINING MARK').replace('COMBINING ', '').lower()
                result.append('<' + label + '>')
            else:
                result.append(fallback)
        else:
            result.append(char)
    return ''.join(result)


def normalize_for_font(text, font):
    """Return visible text for an embedded font without dropping unsupported glyphs."""
    result = []
    for char in normalize_note_text(str(text or '')):
        if category(char) == 'Cc':
            # Preserve invalid control bytes so the normal output gate rejects them.
            result.append(char)
        elif char.isspace() or font.has_glyph(ord(char), fallback=False):
            result.append(char)
        else:
            label = name(char, f'UNICODE U+{ord(char):04X}')
            label = label.replace('MATHEMATICAL ', '').lower()
            result.append(f'[{label}]')
    return ''.join(result)


def normalize_worksheet_for_font(value, font):
    """Sanitize every worksheet string so fallback layout and verification agree."""
    if isinstance(value, str):
        return normalize_for_font(value, font)
    if isinstance(value, list):
        return [normalize_worksheet_for_font(item, font) for item in value]
    if isinstance(value, dict):
        return {key: normalize_worksheet_for_font(item, font) for key, item in value.items()}
    return value


def locate_slide_quote(page, quote):
    matches = [rect for rect in page.search_for(quote) if rect.width > .5 and rect.height > .5]
    if matches:
        return matches
    # Some equation fonts have valid glyph-span geometry but broken search boxes.
    key = comparable_text(normalize('NFKC', quote).casefold())
    for block in page.get_text('dict')['blocks']:
        for line in block.get('lines', []):
            for span in line['spans']:
                rect = fitz.Rect(span['bbox'])
                if (rect.width > .5 and rect.height > .5
                        and comparable_text(normalize('NFKC', span['text']).casefold()) == key):
                    matches.append(rect)
    return matches


def set_page_boxes(page, media, crop):
    doc = page.parent
    for key, box in [('MediaBox', media), ('CropBox', crop)]:
        doc.xref_set_key(page.xref, key, '[' + ' '.join(f'{v:.8f}' for v in box) + ']')
    return doc.reload_page(page)


def extend_page(page, width, height):
    """Keep the original page objects and clip slide artwork to its old viewport."""
    doc = page.parent
    matrix = ~page.transformation_matrix
    visible = page.rect * matrix
    expanded = fitz.Rect(0, 0, width, height) * matrix
    media = page.mediabox | expanded
    page.wrap_contents()
    before, after = doc.get_new_xref(), doc.get_new_xref()
    for xref in (before, after):
        doc.update_object(xref, '<<>>')
    doc.update_stream(before, (
        f'q {visible.x0:.8f} {visible.y0:.8f} '
        f'{visible.width:.8f} {visible.height:.8f} re W n\n'
    ).encode('ascii'))
    doc.update_stream(after, b'\nQ\n')
    contents = [before, *page.get_contents(), after]
    doc.xref_set_key(page.xref, 'Contents', '[' + ' '.join(f'{n} 0 R' for n in contents) + ']')
    return set_page_boxes(page, media, expanded)


class PdfRenderError(QualityError):
    """Only an output failure may trigger alternate rendering / GPT format repair."""


def native_font():
    for path in ('C:/Windows/Fonts/malgun.ttf',
                 '/usr/share/fonts/truetype/nanum/NanumGothic.ttf'):
        if Path(path).is_file():
            return path, fitz.Font(fontfile=path)
    raise PdfRenderError('필기 출력용 한글 글꼴이 없습니다.')


def native_lines(sections, width):
    path, font = native_font()
    lines = []
    for text, size, gap in [('강의 필기', 18, 15), *[
            part for title, body in sections
            for part in ((title, 10.5, 4), (body, 11.5, 13))]]:
        text = normalize_for_font(text, font)
        controls = sorted({c for c in text if category(c) == 'Cc' and not c.isspace()})
        if controls:
            raise PdfRenderError('PDF note contains control characters: '
                                 + ' '.join(f'U+{ord(c):04X}' for c in controls))
        missing = sorted({c for c in text if not c.isspace() and not font.has_glyph(ord(c), fallback=False)})
        if missing:
            raise PdfRenderError('출력 글꼴에 없는 문자: ' + ' '.join(f'U+{ord(c):04X}' for c in missing))
        for paragraph in text.expandtabs(4).split('\n'):
            line = ''
            for char in paragraph:
                if line and font.text_length(line + char, fontsize=size) > width:
                    lines.append((line, size, size * 1.65))
                    line = ''
                line += char
            lines.append((line, size, size * 1.65))
        lines.append(('', size, gap))
    return path, font, lines


def worksheet_markup(data):
    """Build a Cornell-inspired, page-specific study sheet below the intact slide."""
    html, visible = [], []
    def clean(value):
        value = normalize_note_text(str(value or '')).strip()
        return value
    def paragraph(value, cls=''):
        value = clean(value)
        if not value:
            return ''
        visible.append(value)
        class_attr = f' class="{cls}"' if cls else ''
        return f'<p{class_attr}>{escape_html(value)}</p>'
    def heading(label, body=''):
        body = clean(body)
        if not body:
            return ''
        visible.append(body)
        return (f'<div class="ws-card"><div class="ws-label">{escape_html(label)}</div>'
                f'<p>{escape_html(body)}</p></div>')

    title = clean(data.get('title'))
    page_type = clean(data.get('page_type'))
    if title:
        visible.append(title)
    html.append('<div class="ws-title">학습지' + (f' · {escape_html(title)}' if title else '') + '</div>')
    if page_type:
        visible.append(page_type)
        html.append(f'<div class="ws-meta">페이지 유형: {escape_html(page_type)}</div>')
    goal = clean(data.get('learning_goal'))
    if goal:
        visible.append(goal)
        html.append(f'<div class="ws-goal"><div class="ws-label">이 페이지에서 이해할 것</div><p>{escape_html(goal)}</p></div>')
    core = clean(data.get('core_concept'))
    if core:
        visible.append(core)
        html.append(f'<div class="ws-core"><div class="ws-label">핵심 개념</div><p>{escape_html(core)}</p></div>')

    keywords = []
    for row in data.get('keywords', []):
        if isinstance(row, dict) and clean(row.get('term')) and clean(row.get('meaning')):
            term, meaning = clean(row['term']), clean(row['meaning'])
            visible.extend((term, meaning))
            keywords.append(f'<p><span class="ws-key">{escape_html(term)}</span><br>{escape_html(meaning)}</p>')
    professor = paragraph(data.get('professor_explanation'), 'ws-professor')
    steps_markup = []
    for row in data.get('steps', []):
        if not isinstance(row, dict):
            continue
        label, body = clean(row.get('title')), clean(row.get('text'))
        if body:
            visible.append(body)
            steps_markup.append(f'<p><b>{escape_html(label)}</b><br>{escape_html(body)}</p>')
    if professor:
        professor = '<div class="ws-card"><div class="ws-label">교수님 설명 · 녹음 근거</div>' + professor + '</div>'
    if steps_markup:
        professor += '<div class="ws-card"><div class="ws-label">풀이 흐름</div><div class="ws-steps">' + ''.join(steps_markup) + '</div></div>'

    if keywords:
        left = '<div class="ws-keywords"><div class="ws-label">키워드</div>' + ''.join(keywords) + '</div>'
        right = professor or '<div class="ws-card"><div class="ws-label">핵심 설명</div></div>'
        html.append('<table class="worksheet-grid"><tr><td width="29%">' + left + '</td><td width="71%">' + right + '</td></tr></table>')
    elif professor:
        html.append(professor)

    supplement = paragraph(data.get('supplement'))
    if supplement:
        html.append('<div class="ws-card"><div class="ws-label">보충 설명 · AI</div>' + supplement + '</div>')
    priorities = []
    for row in data.get('important_points', []):
        if isinstance(row, dict):
            point, reason = clean(row.get('point')), clean(row.get('reason'))
            if point:
                visible.append(point)
                if reason:
                    visible.append(reason)
                priorities.append(f'<p><b>{escape_html(point)}</b>'
                                  + (f'<br>{escape_html(reason)}' if reason else '') + '</p>')
    if priorities:
        html.append('<div class="ws-card ws-priority"><div class="ws-label">학습 우선순위 · AI 판단</div>'
                    + ''.join(priorities) + '</div>')
    for item in data.get('verified_importance', []):
        if not isinstance(item, dict):
            continue
        kind = item.get('kind')
        label = '교수님 직접 시험 언급' if kind == 'exam' else '교수님 직접 강조'
        quote = clean(item.get('quote'))
        source = ' · '.join(filter(None, [clean(item.get('recording_name')),
                                         clean(item.get('time_label'))]))
        block = '“' + quote + '”' if quote else ''
        if source:
            block = (block + ' — ' if block else '') + source
        if block:
            visible.append(quote or source)
            html.append(f'<div class="ws-card ws-verified"><div class="ws-label">{label} · 검증된 녹음 발언</div><p>{escape_html(block)}</p></div>')
    slide_questions = data.get('slide_questions', [])
    if slide_questions:
        entries = []
        for row in slide_questions:
            quote, answer = clean(row.get('question_quote')), clean(row.get('answer'))
            if quote and answer:
                visible.extend((quote, answer))
                entries.append(f'<p><b>슬라이드 질문:</b> {escape_html(quote)}<br><b>풀이:</b> {escape_html(answer)}</p>')
        if entries:
            html.append('<div class="ws-card"><div class="ws-label">슬라이드 질문과 풀이</div>' + ''.join(entries) + '</div>')
    takeaways = [clean(value) for value in data.get('takeaways', []) if clean(value)]
    if takeaways:
        visible.extend(takeaways)
        html.append('<div class="ws-summary"><div class="ws-label">페이지 요약</div>'
                    + ''.join(f'<p>- {escape_html(value)}</p>' for value in takeaways) + '</div>')
    recall = []
    for row in data.get('recall_questions', []):
        question, answer = clean(row.get('question')), clean(row.get('answer'))
        if question and answer:
            visible.extend((question, answer))
            recall.append(f'<p><b>질문:</b> {escape_html(question)}<br><b>답:</b> {escape_html(answer)}</p>')
    if recall:
        html.append('<div class="ws-card"><div class="ws-label">스스로 확인</div>'
                    + ''.join(f'<div class="ws-recall">{entry}</div>' for entry in recall) + '</div>')
    return ''.join(html), visible


def worksheet_sections(data):
    """Readable, hierarchic fallback for viewers where HTML raster checks fail."""
    result = []
    def add(title, text):
        title = normalize_note_text(str(title or '')).strip()
        text = normalize_note_text(str(text or '')).strip()
        if text:
            result.append((title, text))
    add('학습지', data.get('title'))
    add('페이지 유형', data.get('page_type'))
    add('이 페이지에서 이해할 것', data.get('learning_goal'))
    add('핵심 개념', data.get('core_concept'))
    keywords = [f"{row.get('term', '').strip()} - {row.get('meaning', '').strip()}"
                for row in data.get('keywords', []) if isinstance(row, dict)
                and row.get('term', '').strip() and row.get('meaning', '').strip()]
    add('키워드', '\n'.join(keywords))
    add('교수님 설명 · 녹음 근거', data.get('professor_explanation'))
    steps = [f"{row.get('title', '').strip()}\n{row.get('text', '').strip()}"
             for row in data.get('steps', []) if isinstance(row, dict) and row.get('text', '').strip()]
    add('풀이 흐름', '\n'.join(steps))
    add('보충 설명 · AI', data.get('supplement'))
    priorities = [f"{row.get('point', '').strip()}\n{row.get('reason', '').strip()}"
                  for row in data.get('important_points', []) if isinstance(row, dict)
                  and row.get('point', '').strip()]
    add('학습 우선순위 · AI 판단', '\n'.join(priorities))
    for row in data.get('verified_importance', []):
        if isinstance(row, dict):
            label = '교수님 직접 시험 언급' if row.get('kind') == 'exam' else '교수님 직접 강조'
            add(label + ' · 검증된 녹음 발언', '"' + row.get('quote', '') + '"\n'
                + row.get('recording_name', '') + ' ' + row.get('time_label', ''))
    qa = [f"슬라이드 질문: {row.get('question_quote', '').strip()}\n풀이: {row.get('answer', '').strip()}"
          for row in data.get('slide_questions', []) if isinstance(row, dict)
          and row.get('question_quote', '').strip() and row.get('answer', '').strip()]
    add('슬라이드 질문과 풀이', '\n\n'.join(qa))
    add('페이지 요약', '\n'.join('- ' + value for value in data.get('takeaways', []) if value))
    recall = [f"질문: {row.get('question', '').strip()}\n답: {row.get('answer', '').strip()}"
              for row in data.get('recall_questions', []) if isinstance(row, dict)
              and row.get('question', '').strip() and row.get('answer', '').strip()]
    add('스스로 확인', '\n\n'.join(recall))
    return result


def annotate_pdf(source: Path, destination: Path, notes: list[dict], *, slide_boxes=None) -> dict:
    """Bounded local recovery; publish only a reopened, raster-verified candidate."""
    source, destination = Path(source), Path(destination)
    if destination.exists() or destination.resolve() == source.resolve():
        raise FileExistsError(destination)
    if not notes:
        raise QualityError('강의자료에 연결된 녹음 필기가 없습니다.')
    journal = destination.with_suffix('.render_attempts.json')
    try:
        attempts = json.loads(journal.read_text(encoding='utf-8')) if journal.exists() else []
        if not isinstance(attempts, list):
            attempts = []
    except (ValueError, OSError):
        attempts = []
    with TemporaryDirectory(prefix='.render-', dir=destination.parent) as temp:
        for renderer in ('html', 'embedded_truetype'):
            candidate = Path(temp) / f'{renderer}.pdf'
            try:
                report = _annotate_pdf(source, candidate, notes, renderer=renderer,
                                       slide_boxes=slide_boxes)
            except (ValueError, RuntimeError) as error:
                attempts.append({'renderer': renderer, 'status': 'failed', 'error': error_message(error)})
                atomic_json(journal, attempts)
                continue
            attempts.append({'renderer': renderer, 'status': 'passed'})
            report.update(renderer=renderer, render_attempts=attempts)
            candidate.rename(destination)
            atomic_json(journal, attempts)
            return report
    raise PdfRenderError('PDF 출력 자동 복구 실패 · ' + ' · '.join(a['error'] for a in attempts[-2:]))


def _annotate_pdf(source: Path, destination: Path, notes: list[dict], *, renderer='html', slide_boxes=None) -> dict:
    """Write and verify the note text as part of each slide's page content."""
    grouped = defaultdict(list)
    for note in notes:
        grouped[note['page']].append(note)
    if not grouped:
        raise ValueError('강의자료에 연결된 녹음 필기가 없습니다.')
    if destination.exists() or destination.resolve() == source.resolve():
        raise FileExistsError(destination)

    warnings = []
    expected = {}
    marks = 0
    locations = []
    normalized_symbols = {}
    with fitz.open(source) as doc:
        for number, entries in sorted(grouped.items()):
            page = doc[number - 1]
            if page.rotation:
                # Rotation normalization may reset CropBox or leave it in the old coordinates.
                crop = page.cropbox
                top = page.mediabox.y1
                old_view = fitz.Rect(crop.x0, top - crop.y1, crop.x1, top - crop.y0)
                new_view = old_view * ~page.remove_rotation()
                page = set_page_boxes(page, page.mediabox | new_view, new_view)
            slide = page.rect
            worksheet = next((item.get('worksheet') for item in entries if item.get('worksheet')), None)
            if worksheet and renderer == 'embedded_truetype':
                worksheet = normalize_worksheet_for_font(worksheet, native_font()[1])
            html = []
            visible_text = []
            sections = []
            if worksheet:
                html_markup, visible_text = worksheet_markup(worksheet)
                html = [html_markup]
                sections = worksheet_sections(worksheet)
            else:
                html = ['<h2>\uD559\uC2B5\uC9C0</h2>']
            if not worksheet:
                for item in entries:
                    for title, body in item['sections']:
                        for char in title + body:
                            replacement = normalize_note_text(char)
                            if replacement != char:
                                normalized_symbols[char] = replacement
                        if renderer == 'embedded_truetype':
                            _, fallback_font = native_font()
                            title, body = (normalize_for_font(title, fallback_font),
                                           normalize_for_font(body, fallback_font))
                        else:
                            title, body = normalize_note_text(title), normalize_note_text(body)
                        if any(ord(c) < 32 and c not in '\n\r\t' for c in title + body):
                            raise PdfRenderError(f'{number} page contains a control character.')
                        unsupported = {c for c in title + body if ord(c) > 0xFFFF}
                        if unsupported:
                            raise PdfRenderError(f'{number} page contains unsupported supplementary characters: '
                                                 + ', '.join(f'U+{ord(c):X}' for c in sorted(unsupported)))
                        sections.append((title, body))
                        html.append(f'<h3>{escape_html(title)}</h3><p>{escape_html(body)}</p>')
                        visible_text.extend((title, body))
            for item in entries:
                quote = item['exact_quote']
                if quote:
                    matches = locate_slide_quote(page, quote)
                    if slide_boxes:
                        slide_box = fitz.Rect(slide_boxes[str(number)])
                        matches = [r for r in matches if slide_box.contains(r)]
                    if not matches:
                        warnings.append(f'{number} page anchor not found: {quote}')
                    for rect in matches[:2]:
                        page.draw_rect(rect, color=None, fill=(1, .82, .2), fill_opacity=.18)
                        page.draw_line(rect.bl, rect.br, color=(.18, .42, .76), width=1.4)
                        locations.append({'page': number, 'quote': quote, 'rect': list(rect),
                                          'kind': 'highlight_and_underline'})
                        marks += 1
            html = ''.join(html)
            padding = 28
            if worksheet:
                content_width = max(240, slide.width - padding * 2)
                if renderer == 'html':
                    story = fitz.Story(html, user_css=PANEL_CSS)
                    more, filled = story.place(fitz.Rect(0, 0, content_width, 50000))
                    if more:
                        raise PdfRenderError(f'{number} page study sheet could not be measured.')
                    content_height = filled[3] + 18
                else:
                    font_path, font, lines = native_lines(sections, content_width)
                    content_height = sum(line[2] for line in lines) + 20
                height = slide.height + content_height + padding * 2 + 12
                page = extend_page(page, slide.width, height)
                page.draw_rect(fitz.Rect(0, slide.height, slide.width, height),
                               width=0, fill=(.965, .973, .988))
                page.draw_line(fitz.Point(padding, slide.height + 8),
                               fitz.Point(slide.width - padding, slide.height + 8),
                               color=(.72, .78, .88), width=1.1)
                box = fitz.Rect(padding, slide.height + padding + 8,
                                slide.width - padding, height - padding)
                if renderer == 'html':
                    spare, _ = page.insert_htmlbox(box, html, css=PANEL_CSS, scale_low=1)
                    if spare < 0:
                        raise PdfRenderError(f'{number} page study sheet does not fit.')
                else:
                    page.insert_font(fontname='LectureNative', fontfile=font_path)
                    y = box.y0
                    for line, size, advance in lines:
                        if line.strip():
                            page.insert_text((box.x0, y + font.ascender * size), line,
                                             fontname='LectureNative', fontsize=size, color=(.09, .15, .23))
                        y += advance
            else:
                panel_width = max(320, min(420, slide.width * .42))
                content_width = panel_width - padding * 2
                if renderer == 'html':
                    story = fitz.Story(html, user_css=PANEL_CSS)
                    more, filled = story.place(fitz.Rect(0, 0, content_width, 10000))
                    if more:
                        raise PdfRenderError(f'{number} page notes could not be measured.')
                    content_height = filled[3] + 12
                else:
                    try:
                        font_path, font, lines = native_lines(sections, content_width)
                    except PdfRenderError as error:
                        raise PdfRenderError(f'{number} page {error}') from error
                    content_height = sum(line[2] for line in lines) + 20
                height = max(slide.height, content_height + padding * 2)
                page = extend_page(page, slide.width + panel_width, height)
                page.draw_rect(fitz.Rect(slide.width, 0, page.rect.width, height),
                               width=0, fill=(.945, .969, .992))
                box = fitz.Rect(slide.width + padding, padding, page.rect.width - padding, height - padding)
                if renderer == 'html':
                    spare, _ = page.insert_htmlbox(box, html, css=PANEL_CSS, scale_low=1)
                    if spare < 0:
                        raise PdfRenderError(f'{number} page notes do not fit.')
                else:
                    page.insert_font(fontname='LectureNative', fontfile=font_path)
                    y = box.y0
                    for line, size, advance in lines:
                        if line.strip():
                            page.insert_text((box.x0, y + font.ascender * size), line,
                                             fontname='LectureNative', fontsize=size, color=(.09, .15, .23))
                        y += advance
            expected[number] = (box, visible_text)
        doc.save(destination, garbage=4, deflate=True)

    with fitz.open(destination) as saved:
        for number, (box, strings) in expected.items():
            # The layout engine draws standard Latin ligatures such as ﬂ in “Influence”.
            extracted = comparable_text(saved[number - 1].get_text(clip=box))
            if any(comparable_text(value) not in extracted for value in strings):
                raise PdfRenderError(f'{number}쪽 PDF 본문에서 저장한 필기 문장을 확인하지 못했습니다.')
    report = {'pages': sorted(grouped), 'notes': len(notes), 'underlines': marks,
              'highlights': marks, 'locations': locations, 'warnings': warnings,
              'normalized_math_symbols': normalized_symbols,
              'expected': {str(n): {'box': list(box), 'text': strings}
                           for n, (box, strings) in expected.items()}}
    report['rendering'] = verify_rendered_pdf(source, destination, report)
    return report


def verify_rendered_pdf(source, destination, report, preview_dir=None):
    """Reopen and rasterize every modified page, checking each inserted text span."""
    from .harness import QualityError
    if not report.get('expected') or report.get('notes', 0) < 1:
        raise QualityError('PDF에 검증할 필기 본문이 없습니다.')
    renders = []
    if preview_dir:
        Path(preview_dir).mkdir(parents=True, exist_ok=True)
    with fitz.open(source) as original, fitz.open(destination) as saved:
        if len(original) != len(saved):
            raise QualityError('저장한 PDF의 쪽 수가 원본과 다릅니다.')
        for number, expectation in report['expected'].items():
            page = saved[int(number) - 1]
            box = fitz.Rect(expectation['box'])
            if box.is_empty or not page.rect.contains(box):
                raise QualityError(f'{number}쪽 필기 영역이 페이지 밖에 있습니다.')
            extracted = comparable_text(page.get_text(clip=box))
            if any(comparable_text(value) not in extracted for value in expectation['text']):
                raise QualityError(f'{number}쪽 필기 본문이 누락되었습니다.')
            spans = [span for block in page.get_text('dict', clip=box)['blocks']
                     for line in block.get('lines', []) for span in line['spans']
                     if span['text'].strip()]
            if not spans:
                raise QualityError(f'{number}쪽 필기가 렌더링되지 않았습니다.')
            for span in spans:
                text = span['text'].strip()
                if not text or '\ufffd' in text:
                    continue
                # Span boxes from PDF text extraction are often tight to the
                # glyph ascent/descent and can clip anti-aliased edge pixels.
                # Give the raster probe a small margin and accept any clearly
                # non-white ink; a two-pixel/180 threshold rejected visible
                # punctuation and compact math glyphs on otherwise valid pages.
                ink_box = (fitz.Rect(span['bbox']) + 1) & box
                span_pixels = page.get_pixmap(clip=ink_box, colorspace=fitz.csGRAY, alpha=False)
                if sum(value < 245 for value in span_pixels.samples) < 1:
                    excerpt = text[:40].replace('\n', ' ')
                    raise QualityError(f'{number}\ucabd \ubcf4\uc774\uc9c0 \uc54a\ub294 \ud544\uae30 \uae00\uc790\uac00 \uc788\uc2b5\ub2c8\ub2e4: '
                                       f'"{excerpt}" bbox={tuple(round(v, 2) for v in span["bbox"])}')
            pixels = page.get_pixmap(clip=box, matrix=fitz.Matrix(.8, .8),
                                     colorspace=fitz.csGRAY, alpha=False)
            visible_ink = sum(value < 180 for value in pixels.samples)
            minimum_ink = max(24, min(len(extracted), 120) // 2)
            if visible_ink < minimum_ink:
                raise QualityError(f'{number}\ucabd \ubcf4\uc774\uc9c0 \uc54a\ub294 \ud544\uae30 \uc601\uc5ed\uc785\ub2c8\ub2e4.')
            # A bounded preview keeps unusually tall note pages from exhausting memory.
            scale = min(1., (12_000_000 / (page.rect.width * page.rect.height)) ** .5)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            item = {'page': int(number), 'width': pix.width, 'height': pix.height,
                    'sha256_pixels': hashlib.sha256(pix.samples).hexdigest(),
                    'visible_spans': len(spans)}
            if preview_dir:
                path = Path(preview_dir) / f'page_{int(number):03d}.png'
                pix.save(path)
                item['preview'] = str(path.resolve())
            renders.append(item)
        for location in report.get('locations', []):
            number = location['page'] - 1
            rect = fitz.Rect(location['rect'])
            if rect.width <= .5 or rect.height <= .5:
                raise QualityError(f'{number + 1}쪽 강조 표시의 실제 영역이 없습니다.')
            region = fitz.Rect(rect.x0 - 2, rect.y0 - 2, rect.x1 + 2, rect.y1 + 3) & original[number].rect
            before = original[number].get_pixmap(clip=region, alpha=False)
            after = saved[number].get_pixmap(clip=region, alpha=False)
            if before.width != after.width or before.height != after.height:
                raise QualityError(f'{number + 1}쪽 강조 표시의 좌표를 대조할 수 없습니다.')
            changed = sum(abs(a - b) > 8 for a, b in zip(before.samples, after.samples))
            if changed < 4:
                raise QualityError(f'{number + 1}쪽 밑줄/강조가 실제 화면에 나타나지 않았습니다.')
    return {'passed': True, 'pages': renders}


def korean_font():
    paths=[Path('C:/Windows/Fonts/malgun.ttf'),Path('C:/Windows/Fonts/malgunbd.ttf'),Path('/usr/share/fonts/truetype/nanum/NanumGothic.ttf')]
    for f in paths:
        if f.exists():
            try:
                pdfmetrics.registerFont(TTFont('LectureKorean',str(f)))
                return 'LectureKorean'
            except Exception:continue
    return None


def notes_pdf(md_text:str,dest:Path):
    font=korean_font()
    if not font:
        # Never silently generate garbled Korean text.
        raise RuntimeError('한글 PDF용 글꼴이 없습니다. Windows 맑은 고딕(malgun.ttf) 설치 상태를 확인하세요. Markdown 필기는 이미 저장되었습니다.')
    styles=getSampleStyleSheet()
    styles.add(ParagraphStyle(name='KRText',fontName=font,fontSize=9.5,leading=16,spaceAfter=5,wordWrap='CJK'))
    styles.add(ParagraphStyle(name='KRHeading',parent=styles['KRText'],fontSize=14,leading=22,spaceBefore=14,spaceAfter=7,textColor=colors.HexColor('#13315C')))
    styles.add(ParagraphStyle(name='KRTitle',parent=styles['KRText'],fontSize=19,leading=27,spaceAfter=12))
    story=[]
    for line in md_text.splitlines():
        if not line.strip():
            story.append(Spacer(1,5));continue
        level=len(line)-len(line.lstrip('#'))
        if level in (1,2,3) and line[level:level+1]==' ':
            sty='KRTitle' if level==1 else 'KRHeading'
            line=line[level:].strip()
        else:sty='KRText'
        # minimal Markdown to ReportLab markup, strip HTML tags to avoid markup parser errors
        clean=escape(line)
        clean=re.sub(r'\*\*(.*?)\*\*',r'<b>\1</b>',clean)
        clean=re.sub(r'`([^`]+)`',r'\1',clean)
        story.append(Paragraph(clean,styles[sty]))
    doc=SimpleDocTemplate(str(dest),pagesize=(595,842),leftMargin=48,rightMargin=48,topMargin=48,bottomMargin=48,title='LectureNote 강의 필기')
    doc.build(story)


def notes_html(md_text:str):
    return markdown.markdown(md_text,extensions=['tables','fenced_code'])
