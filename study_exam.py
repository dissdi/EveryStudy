"""Course-specific exam settings and strictly bounded source references."""
import json


def read(conn, course):
    row = conn.execute('SELECT settings FROM course_settings WHERE course=?', (course,)).fetchone()
    return json.loads(row[0]) if row else {'start_week': None, 'end_week': None, 'mode': 'pdf'}


def write(conn, course, settings):
    conn.execute('INSERT OR REPLACE INTO course_settings VALUES (?,?)', (course, json.dumps(settings)))


def describe(settings, course):
    start, end = settings.get('start_week'), settings.get('end_week')
    enabled = type(start) is int and type(end) is int
    weeks = [week for week in course['weeks'] if enabled and week.get('number') is not None
             and start <= week['number'] <= end]
    docs = [doc for week in weeks for doc in week['pdfs']]
    numbers = {week.get('number') for week in course['weeks']}
    valid = bool(enabled and start <= end and start in numbers and end in numbers and docs)
    return {**settings, 'enabled': enabled, 'valid': valid,
            'weeks': [{'name': w['name'], 'number': w['number'], 'pdf_count': len(w['pdfs'])} for w in weeks],
            'documents': docs, 'document_ids': [doc['id'] for doc in docs], 'pdf_count': len(docs)}


def question_refs(question, owner):
    citations = question.get('citations')
    if citations is not None:
        return citations
    return [{'document_id': owner, 'page': page} for page in question.get('pages', [])]


def contained(question, owner, allowed):
    citations = question_refs(question, owner)
    return bool(citations) and all(c.get('document_id') in allowed for c in citations)


def bounded_history(history, owner, allowed):
    """Keep complete turns grounded inside the current range; retain full history on disk."""
    result, pending = [], None
    for message in history:
        if message['role'] == 'user':
            pending = message
        elif contained(message, owner, allowed):
            if pending:
                result.append(pending)
            result.append(message)
            pending = None
    return result


def citations(result, counts, default_doc, page_only=None):
    raw = result.get('citations')
    if raw is None:
        raw = [{'document_id': default_doc, 'page': page} for page in result.get('pages', [])]
    if not isinstance(raw, list):
        raise ValueError('PDF 출처 형식이 올바르지 않습니다.')
    clean, seen = [], set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError('PDF 출처 형식이 올바르지 않습니다.')
        doc, page = item.get('document_id'), item.get('page')
        if (not isinstance(doc, str) or doc not in counts or type(page) is not int
                or not 1 <= page <= counts[doc]
                or (page_only is not None and (doc, page) != (default_doc, page_only))):
            raise ValueError('응답에 학습 범위를 벗어난 PDF 또는 쪽수가 포함됐습니다.')
        if (doc, page) not in seen:
            clean.append({'document_id': doc, 'page': page})
            seen.add((doc, page))
    return clean
