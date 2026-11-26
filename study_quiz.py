"""Validated interactive question payloads and deterministic click grading."""
from random import SystemRandom
from uuid import uuid4

QUESTION_TYPES = ('short_answer', 'multiple_choice', 'true_false', 'ordering')
TYPE_LABELS = {'short_answer': '직접 쓰기', 'multiple_choice': '객관식',
               'true_false': 'O/X', 'ordering': '순서 맞추기'}


def interactive_payload(result, requested):
    if requested not in QUESTION_TYPES or result.get('question_type', requested) != requested:
        raise ValueError('요청한 문제 유형과 생성된 유형이 다릅니다.')
    payload = {'question_type': requested}
    if requested == 'short_answer':
        return payload
    if requested == 'true_false':
        options = [{'id': 'true', 'text': 'O · 맞다'}, {'id': 'false', 'text': 'X · 틀리다'}]
    else:
        options = result.get('options')
        minimum, maximum = (3, 6) if requested == 'ordering' else (4, 4)
        if not isinstance(options, list) or not minimum <= len(options) <= maximum:
            raise ValueError('문제의 보기 개수가 올바르지 않습니다.')
    seen, texts, clean = set(), set(), []
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('문제의 보기 형식이 올바르지 않습니다.')
        key, text = item.get('id'), item.get('text')
        if (not isinstance(key, str) or not 1 <= len(key) <= 50 or key in seen
                or not isinstance(text, str) or not text.strip() or len(text) > 2000):
            raise ValueError('보기의 식별자 또는 내용이 올바르지 않습니다.')
        normalized = ' '.join(text.split()).casefold()
        if normalized in texts:
            raise ValueError('같은 내용의 보기가 중복되었습니다.')
        seen.add(key)
        texts.add(normalized)
        clean.append({'id': key, 'text': text.strip()})
    answer_key = 'correct_order' if requested == 'ordering' else 'correct_option_ids'
    correct = result.get(answer_key)
    if (not isinstance(correct, list) or any(not isinstance(k, str) for k in correct)
            or len(set(correct)) != len(correct) or not set(correct) <= seen
            or (requested == 'ordering' and set(correct) != seen)
            or (requested != 'ordering' and len(correct) != 1)):
        raise ValueError('문제의 정답 보기가 올바르지 않습니다.')
    feedback = result.get('option_feedback', {})
    if not isinstance(feedback, dict):
        raise ValueError('보기 해설 형식이 올바르지 않습니다.')
    # Opaque IDs prevent answer-like model IDs from leaking the key to the client.
    keys = {item['id']: uuid4().hex[:12] for item in clean}
    payload['options'] = [{'id': keys[item['id']], 'text': item['text']} for item in clean]
    if requested != 'true_false':
        SystemRandom().shuffle(payload['options'])
    payload[answer_key] = [keys[key] for key in correct]
    if requested == 'ordering' and [o['id'] for o in payload['options']] == payload[answer_key]:
        payload['options'] = payload['options'][1:] + payload['options'][:1]
    payload['option_feedback'] = {
        keys[item['id']]: feedback.get(item['id']) if isinstance(feedback.get(item['id']), str)
        and feedback[item['id']].strip() else result['explanation'] for item in clean}
    return payload


def grade_selection(question, selected):
    options = {item['id']: item['text'] for item in question['options']}
    kind = question['question_type']
    if (not selected or len(set(selected)) != len(selected) or not set(selected) <= set(options)
            or (kind == 'ordering' and set(selected) != set(options))
            or (kind != 'ordering' and len(selected) != 1)):
        raise ValueError('보기 선택을 확인해 주세요. 순서 문제는 모든 항목을 한 번씩 선택해야 합니다.')
    expected = question['correct_order'] if kind == 'ordering' else question['correct_option_ids']
    correct = selected == expected
    if kind == 'ordering':
        aligned = sum(a == b for a, b in zip(selected, expected))
        matched = f'{len(selected)}개 중 {aligned}개 항목의 위치가 맞습니다.'
        missed = '없음' if correct else '항목 사이의 선후 관계를 다시 확인해 보세요.'
        verdict = 'correct' if correct else 'partial' if aligned else 'incorrect'
        expected_text = ' → '.join(options[key] for key in expected)
        submitted = ' → '.join(options[key] for key in selected)
    else:
        matched = '올바른 보기를 선택했습니다.' if correct else '이번 선택은 정답과 다릅니다. 선택한 답: ' + options[selected[0]]
        missed = '없음' if correct else question['option_feedback'][selected[0]]
        verdict = 'correct' if correct else 'incorrect'
        expected_text = options[expected[0]]
        submitted = options[selected[0]]
    return {'verdict': verdict, 'correct': matched, 'missed': missed,
            'explanation': '정답: ' + expected_text + '\n' + question['explanation'],
            'submitted': submitted}


def public_interaction(question):
    value = {'question_type': question.get('question_type', 'short_answer')}
    if value['question_type'] != 'short_answer':
        value['options'] = [{'id': item['id'], 'text': item['text']} for item in question.get('options', [])]
        value['submitted_option_ids'] = question.get('submitted_option_ids', [])
    if question['status'] == 'answered':
        value['verdict'] = question.get('verdict')
        value['result'] = {key: question[key] for key in
                           ('correct_option_ids', 'correct_order', 'option_feedback', 'explanation') if key in question}
        attempts = question.get('attempts') or []
        if attempts:
            latest = attempts[-1]
            value['result'].update({key: latest[key] for key in
                                    ('submitted', 'correct', 'missed') if key in latest})
    return value
