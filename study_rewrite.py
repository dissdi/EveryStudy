"""Rewrite from original slides and speech; LectureNote output is reference only."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import RLock, Event, Thread
from time import time
from uuid import uuid4
import os
import time as time_module
import json
import re
import sys
import unicodedata

import lecture_manager as manager

PAGE_BATCH_SIZE = 10

pool = ThreadPoolExecutor(max_workers=1)
_active = set()
_guard = RLock()


def sidecar(pdf, kind):
    return pdf.with_name(pdf.stem + '_' + kind + '.json')


def fingerprint(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def valid_rewrite(pdf, source):
    try:
        report = manager.read_json(sidecar(pdf, 'verification'))
        stat, saved = source.stat(), pdf.stat()
        return (report.get('workflow') == 'gpt_rewrite' and report.get('passed') is True
                and Path(report['source_pdf']).resolve() == source.resolve()
                and report['source_stat'] == [stat.st_size, stat.st_mtime_ns]
                and report['pdf_stat'] == [saved.st_size, saved.st_mtime_ns]
                and report.get('rendering', {}).get('passed') is True)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def parse_transcript(path):
    """Retain segment timing; text exports have coarse, explicitly retained intervals."""
    text = path.read_text(encoding='utf-8-sig')
    if path.suffix.lower() == '.json':
        raw = json.loads(text)
        rows = raw['segments']
    else:
        pattern = re.compile(r'\[(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)\s*[~\-–]\s*(\d{1,2}:\d{2}:\d{2}(?:\.\d+)?)\]')
        matches = list(pattern.finditer(text))
        def seconds(value):
            h, m, s = map(float, value.split(':'))
            return h * 3600 + m * 60 + s
        rows = [{'start': seconds(match[1]), 'end': seconds(match[2]),
                 'text': text[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(text)]}
                for index, match in enumerate(matches)]
    result = []
    for number, row in enumerate(rows, 1):
        start, end, body = float(row['start']), float(row['end']), row['text'].strip()
        if not 0 <= start <= end < float('inf'):
            raise ValueError('전사 구간 시각이 올바르지 않습니다: ' + path.name)
        if body:
            result.append({'source_segment': number, 'start': start, 'end': end, 'text': body})
    if not result:
        raise ValueError('시각이 있는 전사 구간이 없습니다: ' + path.name)
    return result


def inputs_for(doc):
    source = doc['source']
    reference = doc.get('reference') or doc.get('notes')
    candidates = []
    for record in (doc.get('transcript_record'), doc.get('legacy')):
        if record:
            candidate = record.get('transcript') or record.get('match', {}).get('transcript')
            if candidate:
                candidates.append(Path(candidate))
    if reference:
        reports = [reference.parent / 'verification.json', sidecar(reference, 'verification')]
        # Cumulative LectureNote editions may point at several recordings of the same PDF.
        reports.extend(source.parent.glob(source.stem + '*_verification.json'))
        for report_path in reports:
            try:
                report = manager.read_json(report_path)
                origin = report.get('source_pdf') or report.get('source')
                if not origin or Path(origin).resolve() != source.resolve():
                    continue
                if report.get('workflow') == 'gpt_rewrite':
                    continue
                if report.get('source_sha256') and report['source_sha256'] != fingerprint(source):
                    continue
                transcript = report.get('transcript')
                if transcript:
                    candidates.append(Path(transcript))
                adjacent = report_path.parent / 'transcript.json'
                if adjacent.is_file():
                    candidates.append(adjacent)
            except (OSError, ValueError, TypeError):
                continue
    transcripts, seen, warnings = [], set(), []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            digest = fingerprint(path)
            if digest in seen:
                continue
            segments = parse_transcript(path)
            seen.add(digest)
            transcripts.append({'path': str(path.resolve()), 'sha256': digest, 'segments': segments})
        except (ValueError, KeyError, TypeError, OSError) as error:
            warnings.append(str(error))
    return {'source': source, 'reference': reference, 'transcripts': transcripts,
            'warnings': warnings, 'mode': 'lecture' if transcripts else 'reference'}


def speech_chunks(rows, limit=22000):
    chunks, start = [], 0
    while start < len(rows):
        end, size = start, 0
        while end < len(rows) and (size < limit or end == start):
            size += len(rows[end]['text'])
            end += 1
        chunks.append(rows[start:end])
        if end == len(rows):
            break
        start = max(start + 1, end - 2)
    return chunks


def slide_quote_key(text):
    """Compare visible slide wording while ignoring math formatting lost by PDF extraction."""
    text = unicodedata.normalize('NFKC', text).casefold()
    return ''.join(char for char in text if char.isalnum())


def slide_quote_is_present(quote, page_text):
    key = slide_quote_key(quote)
    return bool(key and key in slide_quote_key(page_text))


def checked_range(result, chunk):
    if result.get('reviewed_range') != [chunk[0]['id'], chunk[-1]['id']]:
        raise ValueError('전체 전사 검토 범위가 응답과 일치하지 않습니다.')


def write_json(path, value):
    path = Path(path)
    # State is updated by the worker, progress callbacks, and cancel endpoint.
    # Serialize writes and use a private temp name so Windows never has two
    # writers replacing the same state.tmp file.
    with _guard:
        temporary = path.with_name(path.name + f'.{uuid4().hex}.tmp')
        try:
            manager.write_json(temporary, value)
            for attempt in range(5):
                try:
                    os.replace(temporary, path)
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time_module.sleep(.04 * (2 ** attempt))
        finally:
            temporary.unlink(missing_ok=True)


def rewrite(codex, bundle, audit_dir, announce=lambda _: None, check_cancel=lambda: None, on_publish=None,
            on_batch_verified=None):
    import pymupdf
    if str(manager.LEGACY) not in sys.path:
        sys.path.insert(0, str(manager.LEGACY))
    from app.export import annotate_pdf

    audit_dir.mkdir(parents=True, exist_ok=True)

    def ask_cached(stage, instructions, data, *, images=(), valid=None):
        cached_path = audit_dir / f'{stage}.json'
        if cached_path.is_file():
            try:
                cached = manager.read_json(cached_path)
                if isinstance(cached, dict) and (valid is None or valid(cached)):
                    return cached
            except (OSError, ValueError, KeyError, TypeError):
                pass
        return manager.ask(codex, audit_dir, stage, instructions, data, images=images)

    source, reference = bundle['source'], bundle['reference']
    if reference and (not reference.is_file() or reference.resolve() == source.resolve()):
        raise ValueError('참고할 LectureNote 필기본을 찾지 못했습니다.')
    if not reference and not bundle['transcripts']:
        raise ValueError('재필기에 사용할 연결된 녹음 전사가 없습니다.')
    check_cancel()
    source_hash, reference_hash = fingerprint(source), fingerprint(reference) if reference else None
    if bundle.get('source_sha256') and bundle['source_sha256'] != source_hash:
        raise ValueError('실행 전 원본 PDF가 변경되었습니다. 자료를 다시 확인해 주세요.')
    pages = manager.pdf_pages(source, pymupdf)
    reference_pages = manager.pdf_pages(reference, pymupdf) if reference else []
    if reference and len(pages) != len(reference_pages):
        raise ValueError('원본과 참고 필기본의 쪽수가 달라 페이지 대응을 확인할 수 없습니다.')
    rows = []
    for recording, transcript in enumerate(bundle['transcripts'], 1):
        for segment in transcript['segments']:
            rows.append({**segment, 'id': len(rows) + 1, 'recording': recording,
                         'recording_name': transcript.get('recording_name') or Path(transcript['path']).name})
    chunks = speech_chunks(rows)
    coverage, mapping = [], {page['page']: set() for page in pages}
    announce('페이지 대조 · 원본과 연결된 모든 녹음의 전체 전사 확인 중')
    # Preparation and both scanners receive originals, never LectureNote annotations.
    for index, chunk in enumerate(chunks, 1):
        check_cancel()
        stage = f'prepare_{index:03d}'
        def valid_prepare(result):
            try:
                checked_range(result, chunk)
                if not isinstance(result.get('mapping'), list):
                    return False
                allowed, page_numbers = {row['id'] for row in chunk}, set(mapping)
                return all(isinstance(item, dict) and isinstance(item.get('segments'), list)
                           and item['segments'] and all(type(n) is int and n in allowed for n in item['segments'])
                           and isinstance(item.get('pages'), list) and item['pages']
                           and all(type(p) is int and p in page_numbers for p in item['pages'])
                           for item in result['mapping'])
            except (ValueError, KeyError, TypeError):
                return False
        prepared = ask_cached(stage,
            '전체 전사 범위를 읽고 원본 PDF와 실제 내용이 대응하는 구간을 페이지에 연결하라. '
            '매칭이 불명확한 발언을 추측해서 연결하지 마라. 한 구간을 여러 페이지에 연결할 수 있다. '
            '형식 {"reviewed_range":[첫구간번호,끝구간번호],"mapping":[{"segments":[번호],"pages":[쪽수]}]}',
            {'speech': chunk, 'original_pages': pages, 'saved_connections': bundle.get('connections', [])},
            valid=valid_prepare)
        checked_range(prepared, chunk)
        allowed = {row['id'] for row in chunk}
        for item in prepared['mapping']:
            ids, numbers = item['segments'], item['pages']
            if (not ids or any(type(n) is not int or n not in allowed for n in ids)
                    or not numbers or any(type(p) is not int or p not in mapping for p in numbers)):
                raise ValueError('전사와 원본 PDF의 매칭 근거가 올바르지 않습니다.')
            for number in numbers:
                mapping[number].update(ids)
        coverage.append({'stage': 'prepare', 'range': [chunk[0]['id'], chunk[-1]['id']]})
    if rows and not any(mapping.values()):
        raise ValueError('전사 내용과 원본 PDF의 대응을 확인하지 못해 재필기를 중단했습니다.')

    def scan(kind):
        findings, scopes, rejected = [], [], []
        criterion = ('교수님이 시험에 출제된다고 직접 확언한 발언만 찾는다. 출제 제외·가정·연습·학생 질문은 제외한다.'
                     if kind == 'exam' else '교수님이 중요하다고 명시하거나 꼭 기억하라고 지시한 발언을 찾는다. 단순 반복·학습 순서 조언은 제외한다.')
        for index, chunk in enumerate(chunks, 1):
            check_cancel()
            stage = f'{kind}_{index:03d}'
            def valid_scan(result):
                try:
                    checked_range(result, chunk)
                    return isinstance(result.get('items'), list)
                except (ValueError, KeyError, TypeError):
                    return False
            result = ask_cached(stage, criterion +
                ' 모든 구간을 앞뒤 문맥과 함께 검토하고 원문을 연속 그대로 인용한다. '
                '형식 {"reviewed_range":[첫번호,끝번호],"items":[{"segment":번호,"quote":"원문","topic":"대상"}]}',
                {'speech': chunk, 'original_pages': pages}, valid=valid_scan)
            checked_range(result, chunk)
            verified = manager.evidence_for(kind, result['items'], chunk)
            findings.extend(verified)
            valid = {(v['segment'], v['quote']) for v in verified}
            rejected.extend({'kind': kind, 'candidate': item, 'reason': '원전사 구간에서 연속 원문 인용을 확인하지 못함'}
                            for item in result['items'] if (item.get('segment'), item.get('quote')) not in valid)
            scopes.append({'stage': kind, 'range': [chunk[0]['id'], chunk[-1]['id']]})
        return findings, scopes, rejected

    announce('전체 전사에서 직접 시험 언급·강조를 독립 탐색 중' if rows
             else '원본 PDF와 LectureNote 참고본으로 새 보충 필기 작성 중')
    with ThreadPoolExecutor(max_workers=2) as workers:
        tasks = [workers.submit(scan, kind) for kind in ('exam', 'emphasis')]
        scans = [task.result() for task in tasks]
    candidates, seen, rejected_scan_items = [], set(), []
    for findings, scopes, rejected in scans:
        coverage.extend(scopes)
        rejected_scan_items.extend(rejected)
        for item in findings:
            key = (item['kind'], item['segment'], item['quote'])
            if key in seen:
                continue
            seen.add(key)
            origin = rows[item['segment'] - 1]
            candidates.append({**item, 'id': len(candidates) + 1, 'recording': origin['recording'],
                               'recording_name': origin['recording_name']})
    decisions, accepted = [], []
    if candidates:
        announce('직접 발언의 화자·부정·대상·쪽수 독립 검증 중')
        candidate_ids = {item['id'] for item in candidates}
        def valid_decisions(result):
            items = result.get('items')
            return isinstance(items, list) and {item.get('id') for item in items if isinstance(item, dict)} == candidate_ids
        decisions = ask_cached('evidence_audit',
            '후보별로 교수 본인의 직접 발언인지 앞뒤 원전사와 원본 PDF로 독립 검증하라. '
            '기존 필기나 스캐너 판단을 사실로 가정하지 마라. 의미가 뒤집힐 여지·원음 필요·화자 불명은 hold. '
            '페이지 미확인은 hold이며 PDF에는 표시하지 않는다. 모든 후보에 한 번씩 판정한다. '
            '형식 {"items":[{"id":후보번호,"status":"accept/reject/hold","page":쪽수또는0,"reason":"근거"}]}',
            {'candidates': candidates, 'speech': rows, 'original_pages': pages}, valid=valid_decisions)['items']
        indexed = {item['id']: item for item in decisions}
        if len(indexed) != len(decisions) or set(indexed) != {item['id'] for item in candidates}:
            raise ValueError('직접 발언 검증에서 후보 판정이 빠졌거나 중복되었습니다.')
        for item in candidates:
            decision = indexed[item['id']]
            if decision['status'] not in {'accept', 'reject', 'hold'} or not str(decision.get('reason', '')).strip():
                raise ValueError('직접 발언 검증 결과가 올바르지 않습니다.')
            if decision['status'] == 'accept':
                number = decision['page']
                if type(number) is not int or not 1 <= number <= len(pages):
                    raise ValueError('채택 발언의 PDF 쪽수를 확인할 수 없습니다.')
                accepted.append({**item, 'page': number})
    write_json(audit_dir / 'evidence.json', {'candidates': candidates, 'decisions': decisions, 'accepted': accepted})

    written, note_audits = [], []
    for offset in range(0, len(pages), PAGE_BATCH_SIZE):
        check_cancel()
        batch = pages[offset:offset + PAGE_BATCH_SIZE]
        numbers = {page['page'] for page in batch}
        selected_ids = set().union(*(mapping[number] for number in numbers))
        # Preserve nearby speech as context, without crossing recording boundaries.
        neighbors = {index for number in selected_ids for index in range(max(1, number - 2), min(len(rows), number + 2) + 1)
                     if rows[index - 1]['recording'] == rows[number - 1]['recording']}
        local_rows = [row for row in rows if row['id'] in neighbors]
        announce(f'GPT 재필기 {offset + 1}–{offset + len(batch)}/{len(pages)}쪽 · 원본과 전사에서 새로 작성')
        images = []
        with pymupdf.open(source) as pdf:
            for number in sorted(numbers):
                image = audit_dir / f'source_page_{number:03d}.png'
                pdf[number - 1].get_pixmap(matrix=pymupdf.Matrix(1.1, 1.1)).save(image)
                images.append(image)
        def valid_rewrite_result(result):
            values = result.get('notes')
            return isinstance(values, list) and len(values) == len(numbers) \
                and {item.get('page') for item in values if isinstance(item, dict)} == numbers
        result = ask_cached(f'rewrite_{offset:03d}',
            '원본 PDF·이미지와 연결된 원전사에서 페이지별 필기를 새로 작성하라. '
            'LectureNote 필기 내용은 참고일 뿐 정답·근거·최종 문장으로 재사용하지 마라. '
            '슬라이드 요약에 그치지 말고 전사에서 확인된 교수님의 개념 설명, 구두 예시, 수식 유도와 풀이 흐름을 읽기 좋게 다시 쓴다. '
            '기호의 뜻과 계산 순서, 그림의 축·화살표·구성 요소와 의미, 예제의 조건·접근·풀이·결과를 필요한 페이지에 설명한다. '
            '같은 PDF를 여러 수업에 이어 설명했다면 녹음별 맥락을 합쳐 논리적인 흐름으로 정리한다. '
            'AI가 만든 직관·추가 예시·개념 비교는 보충 설명으로 구분하고 불필요한 빈 항목을 나열하지 마라. '
            'body는 실제 원전사로 뒷받침되는 교수 설명만, segments는 그 근거 구간 번호만 넣는다. '
            '전사가 없거나 해당 쪽과 연결되지 않으면 body는 빈 문자열, segments는 빈 배열로 하고 '
            '원본을 근거로 보충 설명을 supplement에 쓴다. 기존 필기만 보고 교수님 발언이라고 주장하지 마라. '
            '직접 시험/강조 표시는 프로그램이 검증 결과로만 삽입하므로 본문에 쓰지 마라. '
            '슬라이드의 질문은 원문 question_quote와 직접 답변 answer를 questions에 넣으며 모두 보충 설명으로 구분한다. '
            '각 원본 페이지에 정확히 한 항목을 반환하고 빈 안내문은 넣지 마라. '
            '형식 {"notes":[{"page":쪽수,"body":"새 설명","segments":[구간번호],"anchor":"실제 슬라이드 짧은 문구",'
            '"supplement":"보충 설명","questions":[{"question_quote":"슬라이드 질문 원문","answer":"답변"}]}]}'
            ' Write learner-facing content in Korean, preserving technical notation. Return each page as an '
            'actual study sheet with page_type chosen from concept/formula/diagram/example/comparison/summary; '
            'learning_goal (one sentence); core_concept (one or two concise sentences); keywords (3 to 6 objects '
            'with term and meaning); steps (only where useful, objects with title and text); important_points (0 to 3 objects with point and reason, explicitly AI learning priority); takeaways (2 or 3 '
            'short strings); recall_questions (1 or 2 objects with question and answer). Keep professor-sourced '
            'body and AI-sourced supplement distinct. Label AI importance as a learning priority, never as an '
            'instructor or exam claim. Include only verified slide questions. Do not fill every field mechanically. '
            'Keep the existing fields page, body, supplement, segments, anchor, questions. Add page_type, learning_goal, '
            'core_concept, keywords=[{"term":"...","meaning":"..."}], steps=[{"title":"...","text":"..."}], '
            'important_points=[{"point":"...","reason":"..."}], takeaways=["..."], and '
            'recall_questions=[{"question":"...","answer":"..."}]. '
            'For older cached prose, a separate formatting stage may add these fields while preserving the prose. ',
            {'original_pages': batch, 'speech': local_rows, 'page_mapping': {str(n): sorted(mapping[n]) for n in numbers},
             'lecturenote_reference_only': [p for p in reference_pages if p['page'] in numbers],
             'previous_rewrite_reference_only': [p for p in bundle.get('previous_pages', []) if p['page'] in numbers],
             'verified': [item for item in accepted if item['page'] in numbers]},
            images=images, valid=valid_rewrite_result)
        notes = result['notes']

        def valid_study_sheet(result):
            values = result.get('notes')
            if not isinstance(values, list) or len(values) != len(numbers) \
                    or {item.get('page') for item in values if isinstance(item, dict)} != numbers:
                return False
            for item in values:
                # `steps` is explicitly optional in the prompt; normalize an omitted
                # section to an empty list instead of failing the whole 10-page batch.
                if item.get('steps') is None:
                    item['steps'] = []
                if (not isinstance(item.get('learning_goal'), str)
                        or not isinstance(item.get('core_concept'), str)
                        or not isinstance(item.get('page_type'), str)
                        or not isinstance(item.get('keywords'), list)
                        or not isinstance(item.get('steps'), list)
                        or not isinstance(item.get('important_points'), list)
                        or not isinstance(item.get('takeaways'), list)
                        or not isinstance(item.get('recall_questions'), list)):
                    return False
                if any(not isinstance(row, dict) or not isinstance(row.get('term'), str)
                       or not isinstance(row.get('meaning'), str) for row in item['keywords']):
                    return False
                if any(not isinstance(row, dict) or not isinstance(row.get('title'), str)
                       or not isinstance(row.get('text'), str) for row in item['steps']):
                    return False
                if any(not isinstance(row, dict) or not isinstance(row.get('point'), str)
                       or not isinstance(row.get('reason'), str) for row in item['important_points']):
                    return False
                if any(not isinstance(value, str) for value in item['takeaways']):
                    return False
                if any(not isinstance(row, dict) or not isinstance(row.get('question'), str)
                       or not isinstance(row.get('answer'), str) for row in item['recall_questions']):
                    return False
            return True

        if not valid_study_sheet({'notes': notes}):
            formatted = ask_cached(f'study_sheet_{offset:03d}',
                '기존 페이지별 필기를 실제 학습지 구조로 재편집한다. 내용의 근거를 새로 만들지 말고 '
                '기존 필기, 원본 페이지 이미지·텍스트, 연결 전사만 사용한다. 기존 body, supplement, '
                'segments, anchor, questions는 의미를 유지하며 그대로 포함한다. body는 교수님 설명, '
                'supplement는 AI 보충 설명으로 유지한다. 슬라이드에 없는 질문은 새로 만들지 않는다. '
                '페이지마다 page_type(concept/formula/diagram/example/comparison/summary), '
                'learning_goal(한 문장), core_concept(핵심 개념 한두 문장), '
                'keywords(3~6개, 각 term과 meaning), steps(해당할 때만, title과 text), '
                'important_points(0~3개 point와 reason, AI 학습 우선순위로 명시), '
                'takeaways(2~3개 짧은 문장), recall_questions(1~2개 question과 answer)을 작성한다. '
                '녹음에서 직접 검증되지 않은 시험·강조 발언을 중요 표시하지 않는다. '
                'JSON 형식은 기존 notes 필드에 위 학습지 필드를 추가한다.',
                {'original_pages': batch, 'speech': local_rows,
                 'existing_notes': notes,
                 'page_mapping': {str(n): sorted(mapping[n]) for n in numbers},
                 'verified': [item for item in accepted if item['page'] in numbers]},
                images=images, valid=valid_study_sheet)
            notes = formatted['notes']
            if not valid_study_sheet({'notes': notes}):
                raise ValueError('학습지 형식 응답에 필수 필드나 올바른 항목 구조가 없습니다. 이어하기로 다시 보완할 수 있습니다.')
        def validate_notes(candidate_notes):
            if (len(candidate_notes) != len(numbers) or {item['page'] for item in candidate_notes} != numbers
                    or any(type(item['page']) is not int for item in candidate_notes)):
                raise ValueError('재필기 페이지가 누락되었거나 중복되었습니다.')
            for item in candidate_notes:
                if any(not isinstance(item.get(field), str) for field in ('body', 'supplement', 'anchor')):
                    raise ValueError('재필기 문장 형식이 올바르지 않습니다.')
                page_text = pages[item['page'] - 1]['text']
                verified_questions, unverified_questions = [], []
                for question in item.get('questions', []):
                    quote = question.get('question_quote', '').strip()
                    answer = question.get('answer', '').strip()
                    if not quote or not answer or not slide_quote_is_present(quote, page_text):
                        unverified_questions.append({'question_quote': quote,
                                                     'reason': 'PDF text did not verify the source wording'})
                        continue
                    verified_questions.append({'question_quote': quote, 'answer': answer})
                item['questions'] = verified_questions
                if unverified_questions:
                    item['unverified_questions'] = unverified_questions
                if (not isinstance(item.get('learning_goal'), str)
                        or not isinstance(item.get('core_concept'), str)
                        or not isinstance(item.get('keywords'), list)
                        or not isinstance(item.get('steps'), list)
                        or not isinstance(item.get('important_points'), list)
                        or not isinstance(item.get('takeaways'), list)
                        or not isinstance(item.get('recall_questions'), list)):
                    raise ValueError(f"Page {item['page']} has an invalid study-sheet structure.")
                if not any((item['body'].strip(), item['supplement'].strip(), item['core_concept'].strip(),
                            item['keywords'], item['steps'], item['important_points'],
                            item['takeaways'], item['recall_questions'])):
                    raise ValueError('내용이 없는 재필기 페이지가 있습니다.')

        def has_valid_page_grounding(item):
            ids = item.get('segments')
            return (isinstance(ids, list)
                    and all(type(n) is int and n in neighbors for n in ids)
                    and (not item['body'].strip() or bool(ids and set(ids) & mapping[item['page']])))

        invalid_grounding = [item for item in notes if not has_valid_page_grounding(item)]
        if invalid_grounding:
            repair_pages = {item['page'] for item in invalid_grounding}
            selected_images = [image for image in images
                               if int(Path(image).stem.rsplit('_', 1)[-1]) in repair_pages]

            def valid_grounding_repair(result):
                values = result.get('notes')
                if (not isinstance(values, list) or len(values) != len(repair_pages)
                        or {item.get('page') for item in values if isinstance(item, dict)} != repair_pages):
                    return False
                return all(isinstance(item.get('body'), str)
                           and isinstance(item.get('segments'), list)
                           and all(type(n) is int and n in neighbors for n in item['segments'])
                           and (not item['body'].strip()
                                or bool(item['segments'] and set(item['segments']) & mapping[item['page']]))
                           for item in values)

            repair_result = ask_cached(f'rewrite_grounding_repair_{offset:03d}',
                'Repair only the professor-explanation transcript references for the listed pages. '
                'Use only transcript segment IDs listed in that page mapping. Every nonempty body must cite '
                'at least one mapped segment that directly supports it. If no supplied transcript segment '
                'supports a professor statement on that page, return an empty body and an empty segments list. '
                'Do not invent segment IDs, do not move unsupported professor claims into the AI supplement, '
                'and do not change any other page-note fields. Return JSON as '
                '{"notes":[{"page":1,"body":"...","segments":[1]}]}.',
                {'pages_to_repair': [item for item in notes if item['page'] in repair_pages],
                 'speech': local_rows,
                 'page_mapping': {str(number): sorted(mapping[number]) for number in repair_pages}},
                images=selected_images, valid=valid_grounding_repair)
            repaired = repair_result.get('notes')
            if not valid_grounding_repair({'notes': repaired}):
                repaired = []
            corrected = {item['page']: item for item in repaired}
            for item in notes:
                if item['page'] in corrected:
                    item['body'] = corrected[item['page']]['body']
                    item['segments'] = corrected[item['page']]['segments']
            # Fail closed without discarding the completed batches: an invalid
            # citation is removed rather than attached to the wrong lecture page.
            for item in notes:
                if not has_valid_page_grounding(item):
                    item['body'], item['segments'] = '', []

        validate_notes(notes)
        announce(f'페이지 필기 검증 {offset + 1}–{offset + len(batch)}/{len(pages)}쪽 · 원전사 근거와 설명을 재확인')

        def audit_batch(stage):
            def valid_audit(result):
                items = result.get('items')
                return isinstance(items, list) and len(items) == len(numbers) \
                    and {item.get('page') for item in items if isinstance(item, dict)} == numbers \
                    and all(item.get('status') in {'accept', 'reject', 'hold'} and str(item.get('reason', '')).strip()
                            for item in items if isinstance(item, dict))
            return ask_cached(stage,
                '재필기 결과를 원본 슬라이드 이미지·원문·원전사와 독립 대조한다. 반드시 제공된 원본 페이지 이미지를 함께 살펴 그림·도형·색상·화살표를 확인하라. '
                'LectureNote 필기를 근거로 삼지 마라. '
                'body의 설명·예시·풀이가 인용된 전사에 실제 있는지, 교수 본인의 발언인지, 긍정/부정 의미, 페이지 대응, 수식, 질문 답변, 보충 구분을 검증한다. '
                '근거 없거나 의미가 달라진 설명은 hold/reject. 모든 페이지에 한 판정. '
                '형식 {"items":[{"page":쪽수,"status":"accept/reject/hold","reason":"근거"}]}'
                ' Also verify each study-sheet learning_goal, core_concept, keywords, steps, important_points, takeaways, and recall_questions '
                'against the original page image and transcript. Reject filler, duplicated prose, unsupported teacher claims, '
                'and questions that do not help retrieve the page concept. ',
                {'original_pages': batch, 'speech': local_rows, 'rewritten_notes': notes},
                images=images, valid=valid_audit)['items']

        def persist_accepted_pages(items):
            if not on_batch_verified:
                return
            counts = {}
            for item in items:
                if isinstance(item, dict) and type(item.get('page')) is int:
                    counts[item['page']] = counts.get(item['page'], 0) + 1
            accepted_pages = sorted({item['page'] for item in items if isinstance(item, dict)
                                     and item.get('page') in numbers and counts.get(item['page']) == 1
                                     and item.get('status') == 'accept' and isinstance(item.get('reason'), str)
                                     and item['reason'].strip()})
            on_batch_verified(sorted(numbers), mapping, rows, accepted_pages)

        repair_audits = []
        repair_answers = []
        for cached_path in audit_dir.glob(f'rewrite_repair_{offset:03d}_*.json'):
            match = re.fullmatch(rf'rewrite_repair_{offset:03d}_(\d+)\.json', cached_path.name)
            if match:
                repair_answers.append(int(match.group(1)))
        for cached_path in audit_dir.glob(f'rewrite_audit_{offset:03d}_repair_*.json'):
            match = re.fullmatch(rf'rewrite_audit_{offset:03d}_repair_(\d+)\.json', cached_path.name)
            if match:
                repair_audits.append(int(match.group(1)))
        latest_repair_audit = max(repair_audits, default=0)
        audited = audit_batch(f'rewrite_audit_{offset:03d}' if latest_repair_audit == 0 else
                              f'rewrite_audit_{offset:03d}_repair_{latest_repair_audit:02d}')
        persist_accepted_pages(audited)
        pending_repairs = sorted(number for number in repair_answers if number not in repair_audits)
        next_round = pending_repairs[0] if pending_repairs else latest_repair_audit + 1
        for repair_round in range(next_round, next_round + 2):
            indexed = {item.get('page'): item for item in audited if isinstance(item, dict)}
            needs_repair = [page for page in sorted(numbers)
                            if page not in indexed or indexed[page].get('status') != 'accept' or not indexed[page].get('reason')]
            if not needs_repair:
                break
            if len(indexed) == len(numbers) and all(indexed[p].get('status') == 'accept' for p in numbers):
                break
            announce(f'독립 검수 보완 · {len(needs_repair)}쪽 설명을 근거에 맞게 다시 정리')
            selected_images = [image for image in images if int(Path(image).stem.rsplit('_', 1)[-1]) in needs_repair]
            repair_stage = f'rewrite_repair_{offset:03d}_{repair_round:02d}'
            def valid_repair(result):
                values = result.get('notes')
                return isinstance(values, list) and len(values) == len(needs_repair) \
                    and {item.get('page') for item in values if isinstance(item, dict)} == set(needs_repair)
            repaired = ask_cached(repair_stage,
                '독립 검수에서 보류·반려된 페이지만 수정하라. 판정 사유를 반영하고 통과한 다른 쪽은 변경하지 마라. '
                '불명확하거나 훼손된 전사는 교수님 발언으로 단정하지 말고 body와 segments에서 제거한다. '
                '슬라이드 이미지와 원문에서 직접 확인되는 개념 설명은 보충 설명으로 명확히 표시한다. '
                '확실히 전사로 뒷받침되는 교수 설명만 body에 남긴다. 각 요청 페이지에 정확히 한 항목을 반환한다. '
                '형식은 기존 필기와 같은 JSON notes 목록이다.',
                {'original_pages': [p for p in batch if p['page'] in needs_repair], 'speech': local_rows,
                 'page_mapping': {str(n): sorted(mapping[n]) for n in needs_repair},
                 'notes_to_revise': [item for item in notes if item['page'] in needs_repair],
                 'audit_findings': [{'page': p, 'reason': indexed[p].get('reason', '판정 누락')} for p in needs_repair]},
                images=selected_images, valid=valid_repair)['notes']
            if not all(isinstance(item.get('learning_goal'), str)
                       and isinstance(item.get('important_points'), list)
                       and isinstance(item.get('takeaways'), list) for item in repaired):
                formatted_repair = ask_cached(f'study_sheet_repair_{offset:03d}_{repair_round:02d}',
                    'Reformat these repaired page notes into the same structured study-sheet fields as the original draft. '
                    'Preserve page, body, supplement, segments, anchor, and verified questions. Add page_type, '
                    'learning_goal, core_concept, keywords, steps, important_points, takeaways, and recall_questions. '
                    'Do not invent new professor statements or exam claims.',
                    {'original_pages': [p for p in batch if p['page'] in needs_repair],
                     'notes_to_revise': repaired, 'speech': local_rows,
                     'page_mapping': {str(n): sorted(mapping[n]) for n in needs_repair}},
                    images=selected_images,
                    valid=lambda result: isinstance(result.get('notes'), list)
                    and len(result['notes']) == len(needs_repair)
                    and {item.get('page') for item in result['notes'] if isinstance(item, dict)} == set(needs_repair)
                    and all(isinstance(item.get('learning_goal'), str)
                            and isinstance(item.get('important_points'), list)
                            and isinstance(item.get('takeaways'), list) for item in result['notes']))
                repaired = formatted_repair['notes']
            if len(repaired) != len(needs_repair) or {item.get('page') for item in repaired} != set(needs_repair):
                raise ValueError('독립 검수 보완 응답의 쪽수가 맞지 않습니다.')
            by_page = {item['page']: item for item in notes}
            by_page.update({item['page']: item for item in repaired})
            notes = [by_page[page['page']] for page in batch]
            validate_notes(notes)
            write_json(audit_dir / f'rewrite_{offset:03d}.json', {'notes': notes})
            audited = audit_batch(f'rewrite_audit_{offset:03d}_repair_{repair_round:02d}')
            persist_accepted_pages(audited)
        indexed = {item.get('page'): item for item in audited if isinstance(item, dict)}
        needs_repair = [page for page in sorted(numbers)
                        if page not in indexed or indexed[page].get('status') != 'accept' or not indexed[page].get('reason')]
        if needs_repair:
            detail = '; '.join(f'{page}쪽: {indexed[page].get("reason", "검수 결과 누락")}' if page in indexed else f'{page}쪽: 검수 결과 누락'
                               for page in needs_repair)
            raise ValueError('재필기 독립 검증을 통과하지 못했습니다. ' + detail)
        write_json(audit_dir / f'rewrite_audit_{offset:03d}.json', {'items': audited})
        if on_batch_verified:
            on_batch_verified(sorted(numbers), mapping, rows,
                              [item['page'] for item in audited if item.get('status') == 'accept'])
        written.extend(notes)
        note_audits.extend(audited)
        announce(f'페이지 검수 완료 {offset + len(batch)}/{len(pages)}쪽')
    assembled = manager.assemble_notes(written, accepted, rows, len(pages))
    assembled_by_page = {note['page']: note for note in assembled}
    for page in pages:
        assembled_by_page.setdefault(page['page'],
                                     {'page': page['page'], 'sections': [], 'exact_quote': ''})
    assembled = [assembled_by_page[number] for number in range(1, len(pages) + 1)]
    written_by_page = {item['page']: item for item in written}
    verified_by_page = {}
    for item in accepted:
        verified_by_page.setdefault(item['page'], []).append(item)
    for note in assembled:
        item = written_by_page.get(note['page'], {})
        note['worksheet'] = {
            'page_type': item.get('page_type', 'concept'),
            'title': item.get('title', ''),
            'learning_goal': item.get('learning_goal', ''),
            'core_concept': item.get('core_concept', ''),
            'keywords': item.get('keywords', []),
            'steps': item.get('steps', []),
            'important_points': item.get('important_points', []),
            'professor_explanation': item.get('body', '').strip(),
            'supplement': item.get('supplement', '').strip(),
            'takeaways': item.get('takeaways', []),
            'recall_questions': item.get('recall_questions', []),
            'slide_questions': item.get('questions', []),
            'unverified_slide_questions': item.get('unverified_questions', []),
            'verified_importance': [
                {**item, 'time_label': f"{manager.clock(item['start'])} ~ {manager.clock(item['end'])}"}
                for item in verified_by_page.get(note['page'], [])],
        }
    if bundle['transcripts']:
        for note in assembled:
            for index, (title, body) in enumerate(note['sections']):
                if title.startswith('강의 설명'):
                    item = next(item for item in written if item['page'] == note['page'])
                    times = sorted({(rows[n - 1]['recording_name'], rows[n - 1]['start']) for n in item['segments']})
                    note['sections'][index] = ('강의 설명 · ' + ', '.join(f'{name} {manager.clock(start)}' for name, start in times), body)
                elif title in manager.LABELS.values():
                    origin = next((item for item in accepted if item['page'] == note['page'] and item['quote'] in body), None)
                    if origin:
                        note['sections'][index] = (title, origin['recording_name'] + ' · ' + body)
    if len(assembled) != len(pages):
        raise ValueError('PDF에 반영할 재필기가 모든 페이지를 포함하지 않습니다.')
    if fingerprint(source) != source_hash or (reference and fingerprint(reference) != reference_hash):
        raise ValueError('재필기 도중 원본 또는 참고 필기본이 변경되었습니다.')

    name = f'{source.stem}_gpt_notes_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:6]}'
    final = source.parent / (name + '.pdf')
    pending = source.parent / (name + '.partial.pdf')
    announce('PDF 반영 · 원본 슬라이드를 보존하고 새 필기 영역을 삽입하는 중')
    try:
        rendering = annotate_pdf(source, pending, assembled)
        announce('검증 · 페이지 수·렌더링·한글·수식·필기 위치 확인 중')
        if not rendering.get('rendering', {}).get('passed'):
            raise ValueError('재필기 PDF의 렌더링 검증을 통과하지 못했습니다.')
        stat = source.stat()
        if (fingerprint(source) != source_hash or (reference and fingerprint(reference) != reference_hash)
                or any(fingerprint(Path(t['path'])) != t['sha256'] for t in bundle['transcripts'])):
            raise ValueError('PDF 출력 중 원본·참고 필기·전사가 변경되어 결과를 저장하지 않았습니다.')
        report = {'workflow': 'gpt_rewrite', 'passed': True, 'source_pdf': str(source.resolve()),
                  'source_sha256': source_hash, 'source_stat': [stat.st_size, stat.st_mtime_ns],
                  'reference_pdf': str(reference.resolve()) if reference else None, 'reference_sha256': reference_hash,
                  'reference_policy': 'LectureNote is reference only; generated on original PDF',
                  'pdf_sha256': fingerprint(pending),
                  'pdf_stat': [pending.stat().st_size, pending.stat().st_mtime_ns],
                  'mode': bundle['mode'], 'transcript_sources': [{k: v for k, v in t.items() if k != 'segments'} for t in bundle['transcripts']],
                  'input_signature': bundle.get('input_signature'), 'connections': bundle.get('connections', []),
                  'transcript': str(sidecar(final, 'transcript')), 'coverage': coverage,
                  'mapping': {str(n): sorted(ids) for n, ids in mapping.items()},
                  'unmapped_segments': [r['id'] for r in rows if not any(r['id'] in ids for ids in mapping.values())],
                  'study_sheet_schema': 'structured_v1',
                  'unverified_slide_questions': [
                      {'page': item['page'], 'questions': item.get('unverified_questions', [])}
                      for item in written if item.get('unverified_questions')],
                  'evidence': {'candidates': candidates, 'decisions': decisions, 'accepted': accepted,
                               'excluded_scan_items': rejected_scan_items},
                  'execution': {'provider': 'ChatGPT account via independent Codex CLI sessions',
                                'stage_calls': {'source_prepare': len(chunks), 'independent_exam_scan': len(chunks),
                                                'independent_emphasis_scan': len(chunks), 'evidence_audit': int(bool(candidates)),
                                                'page_rewrite': (len(pages) + PAGE_BATCH_SIZE - 1) // PAGE_BATCH_SIZE,
                                                'study_sheet_format': len(list(audit_dir.glob('study_sheet_*.json'))),
                                                'independent_note_audit': (len(pages) + PAGE_BATCH_SIZE - 1) // PAGE_BATCH_SIZE, 'pdf_render_check': 1}},
                  'note_audits': note_audits, 'warnings': bundle['warnings'],
                  'audit_directory': str(audit_dir.resolve()), **rendering}
        with _guard:
            check_cancel()
            write_json(sidecar(final, 'page_notes'), assembled)
            write_json(sidecar(final, 'transcript'), {'segments': rows})
            write_json(sidecar(final, 'verification'), report)
            pending.replace(final)
            if on_publish:
                on_publish(final)
        if not final.is_file():
            raise OSError('재필기 PDF의 실제 저장 위치를 확인하지 못했습니다.')
    finally:
        pending.unlink(missing_ok=True)
    return final


def job_root(data):
    return data / 'rewrites'


def public_job(job):
    return {key: job.get(key) for key in ('id', 'document', 'status', 'message', 'created', 'mode', 'pdf',
                                         'workflow', 'stage', 'progress', 'input_signature', 'recordings')}


def latest_jobs(data):
    records = {}
    for path in job_root(data).glob('*/state.json'):
        try:
            record = manager.read_json(path)
            doc_id = record.get('document')
            if doc_id:
                heartbeat = path.parent / 'heartbeat'
                alive = heartbeat.is_file() and time() - heartbeat.stat().st_mtime < 60
                if record['status'] in {'queued', 'running'} and record['id'] not in _active and not alive:
                    record.update(status='interrupted', message='재필기 서버가 종료되었습니다. 다시 재필기를 시작해 주세요.')
                if doc_id not in records or record['created'] > records[doc_id]['created']:
                    records[doc_id] = record
        except (OSError, ValueError, KeyError):
            continue
    return records


def latest_job(data, doc_id):
    return latest_jobs(data).get(doc_id)


def start(data, doc, codex):
    with _guard:
        existing = latest_job(data, doc['id'])
        if existing and existing['status'] in {'queued', 'running'}:
            return public_job(existing)
        job_id = uuid4().hex
        folder = job_root(data) / job_id
        folder.mkdir(parents=True)
        state = {'id': job_id, 'document': doc['id'], 'status': 'queued',
                 'created': datetime.now().isoformat(), 'message': 'LectureNote 참고 후 GPT 재필기 준비 중'}
        _active.add(job_id)
        (folder / 'heartbeat').touch()
        write_json(folder / 'state.json', state)
    def worker():
        stop = Event()
        def heartbeat():
            while not stop.wait(10):
                try:
                    (folder / 'heartbeat').touch()
                except OSError:
                    return
        Thread(target=heartbeat, daemon=True).start()
        try:
            bundle = inputs_for(doc)
            state['mode'] = bundle['mode']
            def update(message):
                state.update(status='running', message=message)
                write_json(folder / 'state.json', state)
            final = rewrite(codex, bundle, folder / 'audit', update)
            state.update(status='done', message='GPT 재필기본 저장 및 검증 완료', pdf=str(final))
        except Exception as error:
            detail = str(error)
            message = ('ChatGPT 로그인은 확인됐지만 Codex 응답 프로세스를 시작할 Windows 권한이 없습니다. 기존 PDF는 보존했습니다.'
                       if 'initialize in-process app-server' in detail else detail)
            state.update(status='error', message=message, error_detail=detail)
        finally:
            stop.set()
            try:
                write_json(folder / 'state.json', state)
            finally:
                with _guard:
                    _active.discard(job_id)
    pool.submit(worker)
    return public_job(state)
