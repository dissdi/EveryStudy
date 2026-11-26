"""Compare saved LectureNote outputs with manually verified transcript/slide cases."""

from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3

import pymupdf as fitz

from app.page_notes import normalized, read_transcript, timestamp
from app.speech_evidence import index_speech


TIME = r'\d+:\d{2}:\d{2}'
PANEL_HEADING = re.compile(
    rf'(교수님 설명|교수님 (?:직접 )?강조|시험 관련 직접 발언|슬라이드 보충)'
    rf'(?:\s*·\s*({TIME})\s*[~–—-]\s*({TIME}))?'
)
EXAM_HEADING = re.compile(r'^#{1,6}\s+시험 관련 직접 언급\s*$', re.M)


def seconds(stamp):
    hours, minutes, sec = map(int, stamp.split(':'))
    return (hours * 60 + minutes) * 60 + sec


def contains_topics(text, terms):
    compact = ''.join(normalized(text).split())
    return all(re.search(term, compact, re.I) for term in terms)


def read_panel(text):
    flat = normalized(text)
    headings = list(PANEL_HEADING.finditer(flat))
    for index, heading in enumerate(headings):
        label, start, end = heading.groups()
        cut = headings[index + 1].start() if index + 1 < len(headings) else len(flat)
        yield {'label': label, 'window': (seconds(start), seconds(end)) if start and end else None,
               'body': flat[heading.end():cut].strip()}


def inside(window, reference):
    return bool(window and reference[0] <= window[0] < window[1] <= reference[1])


def compare_pdf(check, panels):
    allowed = {'교수님 설명', '교수님 강조', '교수님 직접 강조'}
    matches = []
    for page in check['pages']:
        for entry in panels.get(page, []):
            if entry['label'] in allowed and contains_topics(entry['body'], check['terms']):
                matches.append((page, entry))
    if not matches:
        return '연결된 설명 누락', []
    correct = [(page, entry) for page, entry in matches if inside(entry['window'], check['window'])]
    if not correct:
        return '녹음 구간 불일치', sorted({page for page, _ in matches})
    pages = sorted({page for page, _ in correct})
    if check.get('emphasis') and not any('강조' in entry['label'] for _, entry in correct):
        return '직접 강조 표시 누락', pages
    return '통과', pages


def compare_plan(check, plan, segments):
    """Report which part of a saved pre-export response blocks a reference case."""
    fields = ('comment', 'emphasis_summary', 'emphasis_quote') if check.get('emphasis') else ('comment',)
    matches = [item for item in plan if item.get('page') in check['pages']
               and contains_topics(' '.join(item.get(field) or '' for field in fields), check['terms'])]
    if not matches:
        return '페이지별 제안 누락'
    in_window = []
    for item in matches:
        number = item.get('segment')
        if type(number) is int and 1 <= number <= len(segments):
            segment = segments[number - 1]
            if inside((int(segment['start_seconds']), int(segment['end_seconds'])), check['window']):
                in_window.append((item, segment))
    if not in_window:
        return '제안의 전사 구간 불일치'
    quote_found = False
    reference_quote = normalized(check['quote'])
    for item, segment in in_window:
        evidence = normalized(item.get('evidence') or '')
        if len(evidence) >= 12 and evidence in normalized(segment['text']):
            quote_found = True
            emphasis = normalized(item.get('emphasis_quote') or '')
            if not check.get('emphasis') or (
                len(emphasis) >= 12 and emphasis in normalized(segment['text'])
                and (emphasis in reference_quote or reference_quote in emphasis)
            ):
                return '통과'
    return '직접 강조 인용 확인 필요' if quote_found else '제안의 인용을 전사에서 찾을 수 없음'


def compare_topics(check, topics, evidence):
    quote = normalized(check['quote'])
    located = False
    for topic in topics:
        text = ' '.join(evidence[key].quote for key in topic['evidence_ids'] if key in evidence)
        if quote not in normalized(text):
            continue
        located = True
        if any(topic['first_page'] <= page <= topic['last_page'] for page in check['pages']):
            return '통과'
    return '관련 슬라이드 범위 누락' if located else '주제에서 전사 근거 누락'


def open_pdf_inputs(source, result):
    """Read the margins produced by LectureNote's same-slide PDF layout."""
    panels = {}
    with fitz.open(source) as original:
        slide_text = {n: page.get_text() for n, page in enumerate(original, 1)}
        if result and result.is_file():
            with fitz.open(result) as annotated:
                if len(annotated) != len(original):
                    raise ValueError(f'원본 {len(original)}쪽, 결과 {len(annotated)}쪽으로 페이지 수가 다릅니다.')
                for n, (slide, output) in enumerate(zip(original, annotated), 1):
                    if output.rect.width > slide.rect.width:
                        panel = output.get_text(clip=fitz.Rect(
                            slide.rect.width, 0, output.rect.width, output.rect.height,
                        ))
                        if panel.strip():
                            panels[n] = list(read_panel(panel))
    return slide_text, panels


def no_exam_markdown(notes):
    if re.search(r'^\*\*시험 관련 직접 발언\s*·', notes, re.M):
        return False
    heading = EXAM_HEADING.search(notes)
    if not heading:
        return True
    section = re.split(r'^#{1,6}\s', notes[heading.end():], maxsplit=1, flags=re.M)[0].strip()
    statement = re.sub(r'(?:\n\s*)?---\s*$', '', section).strip()
    return not statement or bool(re.fullmatch(
        r'(?:녹음에서\s*)?(?:시험(?:\s*관련)?\s*)?(?:명시적\s*|직접\s*)?언급\s*없음[.。]?',
        statement,
    ))


def read_saved_run(database, record_id):
    with closing(sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)) as con:
        con.row_factory = sqlite3.Row
        row = con.execute(
            'SELECT state, duration_sec, selected_pdf, transcript_path, note_path, annotation_path '
            'FROM recordings WHERE id = ?', (record_id,),
        ).fetchone()
    if not row:
        raise ValueError(f'녹음 ID {record_id}를 찾지 못했습니다.')
    if row['state'] not in ('completed', 'error'):
        raise ValueError(f'녹음 ID {record_id}의 현재 상태는 {row["state"]}입니다. 처리 후 검사하세요.')
    return row


def evaluate(case, paths, duration, plan=None, topics=None):
    segments = read_transcript(paths['transcript'], duration)
    evidence = index_speech(segments) if topics is not None else None
    slides, panels = open_pdf_inputs(paths['slides'], paths['annotated'])
    notes = paths['notes'].read_text(encoding='utf-8-sig') if paths['notes'] and paths['notes'].is_file() else ''
    checks = []
    for check in case['checks']:
        if not any(normalized(check['slide_anchor']) in normalized(slides.get(p, '')) for p in check['pages']):
            raise ValueError(f"{check['id']} · 기준 문구가 원본 슬라이드에 없습니다.")
        if not any(
            inside((int(segment['start_seconds']), int(segment['end_seconds'])), check['window'])
            and normalized(check['quote']) in normalized(segment['text']) for segment in segments
        ):
            raise ValueError(f"{check['id']} · 기준 구절을 지정한 전사 구간에서 찾을 수 없습니다.")
        status, found = compare_pdf(check, panels)
        result = {
            'id': check['id'], 'label': check['label'],
            'expected_pages': check['pages'],
            'window': ' ~ '.join(map(timestamp, check['window'])),
            'kind': '직접 강조' if check.get('emphasis') else '설명',
            'note_topic_present': contains_topics(notes, check['terms']),
            'pdf_result': status, 'found_pages': found,
        }
        if plan is not None:
            result['plan_result'] = compare_plan(check, plan, segments)
        if topics is not None:
            result['topic_result'] = compare_topics(check, topics, evidence)
        checks.append(result)

    exam_ok = None
    if case.get('expect_no_exam_statement'):
        exam_ok = no_exam_markdown(notes) and not any(
            entry['label'] == '시험 관련 직접 발언' for entries in panels.values() for entry in entries
        )
    annotated = paths['annotated']
    verification = annotated.with_name(annotated.stem + '_verification.json') if annotated else None
    warnings = json.loads(verification.read_text(encoding='utf-8-sig')).get('warnings', []) if verification and verification.is_file() else []
    by_kind = {}
    for kind in ('설명', '직접 강조'):
        values = [item for item in checks if item['kind'] == kind]
        by_kind[kind] = {'passed': sum(item['pdf_result'] == '통과' for item in values),
                         'total': len(values)}
    return {
        'case': case['name'], 'inputs': {
            name: {'path': str(path), 'sha256': sha256(path.read_bytes()).hexdigest()} if path and path.is_file() else None
            for name, path in paths.items()
        },
        'transcript': {'segments': len(segments), 'segments_with_speech': sum(bool(item['text']) for item in segments)},
        'pdf': {'source_pages': len(slides), 'pages_with_margin_text': list(panels),
                'results': dict(Counter(item['pdf_result'] for item in checks))},
        'by_kind': by_kind, 'no_unsupported_exam': exam_ok, 'checks': checks,
        'export_warnings': warnings, 'plan_available': plan is not None,
        'passed': all(item['pdf_result'] == '통과' and item.get('plan_result', '통과') == '통과'
                      and item.get('topic_result', '통과') == '통과'
                      for item in checks) and exam_ok is not False,
    }


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--case', type=Path, default=Path(__file__).with_name('ds_week12.json'))
    parser.add_argument('--database', type=Path, default=Path(r'C:\LectureNote\outputs\lectures.db'))
    parser.add_argument('--record-id', type=int)
    parser.add_argument('--plan', type=Path, help='Optional raw page-model response for stage diagnostics')
    parser.add_argument('--topics', type=Path, help='Optional topics.json for first-stage diagnostics')
    parser.add_argument('--report', type=Path, help='Write JSON to a new file')
    args = parser.parse_args()
    try:
        case = json.loads(args.case.read_text(encoding='utf-8-sig'))
        row = read_saved_run(args.database, args.record_id or case['record_id'])
        fields = {'slides': 'selected_pdf', 'transcript': 'transcript_path',
                  'notes': 'note_path', 'annotated': 'annotation_path'}
        paths = {name: Path(row[field]) if row[field] else None for name, field in fields.items()}
        if any(not paths[key] or not paths[key].is_file() for key in ('slides', 'transcript')):
            raise ValueError('이 실행의 원본 PDF와 전사본이 필요합니다.')
        plan = json.loads(args.plan.read_text(encoding='utf-8-sig')) if args.plan else None
        if isinstance(plan, dict):
            plan = plan.get('notes')
        if args.plan and (not isinstance(plan, list) or not all(isinstance(item, dict) for item in plan)):
            raise ValueError('페이지별 제안 JSON은 배열 또는 notes 키를 가진 객체여야 합니다.')
        topics = json.loads(args.topics.read_text(encoding='utf-8-sig')) if args.topics else None
        if args.topics and (not isinstance(topics, list) or not all(isinstance(item, dict) for item in topics)):
            raise ValueError('주제 JSON은 배열이어야 합니다.')
        report = evaluate(case, paths, row['duration_sec'], plan, topics)
        if args.report:
            with args.report.open('x', encoding='utf-8') as output:
                json.dump(report, output, ensure_ascii=False, indent=2)
    except (KeyError, OSError, ValueError, sqlite3.Error) as error:
        parser.exit(2, f'하네스 실행 오류 · {error}\n')
    for item in report['checks']:
        topic_result = f" · 주제 연결 {item['topic_result']}" if 'topic_result' in item else ''
        plan_result = f" · 제안 {item['plan_result']}" if 'plan_result' in item else ''
        print(f"{item['pdf_result']} · {item['label']} · {item['window']}{topic_result}{plan_result}")
    print('결과', '통과' if report['passed'] else '실패')
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
