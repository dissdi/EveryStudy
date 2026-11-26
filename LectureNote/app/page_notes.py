from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import filecmp
import json
import os
import re
import shutil
import unicodedata

from .export import annotate_pdf


TRANSCRIPTION_PROMPT = '한국어 대학 강의입니다. 강화학습, 데이터과학, 심리학개론의 한국어 및 영어 전문용어를 정확히 표기하세요.'
RANGE = re.compile(r'^\[(\d+:\d{2}:\d{2})\s*~\s*(\d+:\d{2}:\d{2})\][ \t]*$', re.M)
SILENCE_MARKER = '[무음 확인]'
SKIP_MARKER = '[인식 불가 구간 건너뜀]'
EMPHASIS_CUE = re.compile(r'중요|강조|외우|외울|외워|암기|기억|꼭|주목|알고\s*계셔야|이해하(?:시면|셔야)')
EXAM_CUE = re.compile(r'시험|출제|퀴즈|\b(?:exam|midterm)\b', re.I)


def timestamp(seconds):
    sec = int(seconds)
    return f'{sec//3600:02d}:{sec%3600//60:02d}:{sec%60:02d}'


def segment_label(segment):
    return f"{timestamp(segment['start_seconds'])} ~ {timestamp(segment['end_seconds'])}"


def segment_text(segment):
    if segment.get('skipped'):
        return SKIP_MARKER + ' ' + segment.get('skip_reason', '음성 인식 결과 확인 불가')
    return segment['text'] or SILENCE_MARKER


def normalized(text):
    return ' '.join(unicodedata.normalize('NFKC', text).casefold().split())


def usable_text(text):
    if normalized(TRANSCRIPTION_PROMPT) in normalized(text):
        return ''
    return text.strip()


def read_transcript(path: Path, duration=None):
    text = path.read_text(encoding='utf-8-sig')
    bounds = list(RANGE.finditer(text))
    def seconds(stamp):
        hour, minute, second = map(int, stamp.split(':'))
        return hour * 3600 + minute * 60 + second
    segments = []
    for index, match in enumerate(bounds):
        stop = bounds[index + 1].start() if index + 1 < len(bounds) else len(text)
        start, end = map(seconds, match.groups())
        if duration:
            end = min(end, duration)
        body = text[match.end():stop].strip()
        skipped = body.startswith(SKIP_MARKER)
        segments.append({'start_seconds': start, 'end_seconds': max(start, end),
                         'text': '' if body == SILENCE_MARKER or skipped else usable_text(body),
                         'silent': body == SILENCE_MARKER, 'skipped': skipped,
                         'skip_reason': body[len(SKIP_MARKER):].strip() if skipped else ''})
    if not any(segment['text'] for segment in segments):
        raise ValueError('저장된 전사본에 필기의 근거로 사용할 발언이 없습니다.')
    return segments


def reusable_transcript(path: Path, duration: float, *, allow_skipped=False):
    if not path.is_file():
        return None
    try:
        segments = read_transcript(path, duration)
    except ValueError:
        return None
    cursor = 0
    for segment in segments:
        if (segment['start_seconds'] != cursor or segment['end_seconds'] < cursor
                or not (segment['text'] or segment['silent']
                        or (allow_skipped and segment.get('skipped')))):
            return None
        cursor = segment['end_seconds']
    return segments if 0 <= duration - cursor < 1 else None


def validate_notes(items, segments, pages):
    if not isinstance(items, list):
        raise ValueError('페이지별 강의 필기 형식을 확인할 수 없습니다.')
    notes, warnings = [], []
    speech_notes = 0
    for item in items:
        page = item.get('page') if isinstance(item, dict) else None
        if type(page) is not int or not (1 <= page <= len(pages)):
            warnings.append('PDF 쪽 번호가 올바르지 않은 항목을 생략했습니다.')
            continue
        number = item.get('segment')
        evidence = str(item.get('evidence', '')).strip()
        comment = str(item.get('comment', '')).strip()
        supplement = str(item.get('supplement', '')).strip()
        exam = str(item.get('exam_quote', '')).strip()
        emphasis = str(item.get('emphasis_quote', '')).strip()
        sections = []
        source = ''
        if type(number) is int and 1 <= number <= len(segments):
            source = normalized(usable_text(segments[number - 1]['text']))
        if comment and len(normalized(evidence)) >= 12 and normalized(evidence) in source:
            label = segment_label(segments[number - 1])
            sections.append((f'교수님 설명 · {label}', comment))
            speech_notes += 1
            if emphasis and EMPHASIS_CUE.search(emphasis) and normalized(emphasis) in source:
                summary = str(item.get('emphasis_summary', '')).strip()
                body = (f'{summary} 전사 인용 “{emphasis}”'
                        if summary and normalized(summary) != normalized(comment) else emphasis)
                sections.append((f'교수님 직접 강조 · {label}', body))
            elif emphasis:
                warnings.append(f'{page}쪽 직접 강조 표시를 생략했습니다. 전사 근거를 확인할 수 없습니다.')
            if exam and EXAM_CUE.search(exam) and normalized(exam) in source:
                sections.append((f'시험 관련 직접 발언 · {label}', exam))
            elif exam:
                warnings.append(f'{page}쪽 시험 관련 표시를 생략했습니다. 전사 근거를 확인할 수 없습니다.')
        elif comment or exam or emphasis:
            warnings.append(f'{page}쪽 교수님 설명을 생략했습니다. 전사 근거를 확인할 수 없습니다.')
        if supplement and (comment == '' or sections):
            sections.append(('슬라이드 보충', supplement))
        if sections:
            related = item.get('related_pages')
            if isinstance(related, (list, tuple)) and len(related) == 2:
                first, last = related
                if type(first) is int and type(last) is int and 1 <= first <= page <= last <= len(pages) and first < last:
                    sections.append(('관련 슬라이드', f'{first}~{last}쪽'))
            notes.append({'page': page, 'exact_quote': str(item.get('exact_quote', '')).strip(),
                          'segment': number, 'evidence': evidence,
                          'sections': sections})
    if not speech_notes:
        raise ValueError('녹음에서 확인한 발언이 PDF 페이지에 연결되지 않았습니다. 전사본과 상세 필기를 확인하세요.')
    return notes, warnings


def append_page_notes(markdown: str, notes: list[dict]) -> str:
    parts = [markdown.rstrip(), '## 페이지별 녹음 필기']
    for page in sorted({note['page'] for note in notes}):
        parts.append(f'### PDF {page}쪽')
        for note in notes:
            if note['page'] == page:
                parts.extend(f'- **{title}**  \n  {body}' for title, body in note['sections'])
    return '\n\n'.join(parts) + '\n'


@contextmanager
def staged_file(folder: Path, name: str):
    with TemporaryDirectory(prefix='.lecturenote-', dir=folder) as temp:
        yield Path(temp) / name


def publish(staged: Path, folder: Path, *, reuse_identical=False):
    """Publish a complete file under an unused name without a check-then-overwrite race."""
    for version in range(1, 10000):
        suffix = '' if version == 1 else f'_{version:02d}'
        dest = folder / f'{staged.stem}{suffix}{staged.suffix}'
        try:
            if os.name == 'nt':
                staged.rename(dest)
            else:
                os.link(staged, dest)
            return dest
        except FileExistsError:
            if reuse_identical and dest.is_file() and not dest.is_symlink():
                try:
                    if filecmp.cmp(staged, dest, shallow=False):
                        return dest
                except FileNotFoundError:
                    pass
    raise FileExistsError(f'사용할 수 있는 결과 파일 이름이 없습니다. {folder}')


def save_transcript(transcript: Path, source: Path, folder: Path):
    with staged_file(folder, source.stem + '_transcript.txt') as staged:
        shutil.copyfile(transcript, staged)
        return publish(staged, folder, reuse_identical=True)


def save_annotated(source, folder, notes, warnings, transcript):
    with staged_file(folder, source.stem + '_annotated.pdf') as staged:
        report = annotate_pdf(source, staged, notes)
        report['warnings'] = [*warnings, *report['warnings']]
        report['source'] = str(source)
        report['transcript'] = str(transcript)
        output = publish(staged, folder)
    try:
        report['annotated_pdf'] = str(output)
        with staged_file(folder, output.stem + '_verification.json') as staged:
            staged.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
            report_path = publish(staged, folder)
    except OSError:
        # Roll back only the PDF that this call just published.
        output.unlink(missing_ok=True)
        raise
    return output, report_path
