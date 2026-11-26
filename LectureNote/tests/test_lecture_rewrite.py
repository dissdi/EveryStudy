import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.lecture_rewrite import rewrite_lecture, structured_request, validate_batch, object_schema, array_schema, REWRITE_SCHEMA, ModelResponseError
from app.page_notes import validate_notes
from app.speech_evidence import index_speech
from harness.check_notes import compare_topics


class TestLectureRewrite(unittest.TestCase):
    def test_broken_pdf_control_characters_cannot_become_note_text(self):
        entry = {'id': 1, 'markdown': '페이지랭크 수렴 설명',
                 'page_notes': [{'comment': 't\x030\x03가 무한대로 갈 때 수렴합니다.'}]}
        with self.assertRaisesRegex(ModelResponseError, '제어문자'):
            validate_batch([entry], [1])
        entry['page_notes'][0]['comment'] = '시간이 무한대로 갈 때 방문 확률이 수렴합니다.\n이를 페이지랭크로 정의합니다.'
        validate_batch([entry], [1])

    def test_topic_plan_rejects_nonexistent_source_ids_before_caching(self):
        segments = [{'start_seconds': 0, 'end_seconds': 300,
                     'text': '가치 함수의 오차를 기반으로 정책을 갱신하는 방법을 설명합니다.'}]
        pages = [{'page': 1, 'text': 'Policy Gradient'}]
        topic = {'title': '정책 갱신', 'start_id': '1-1', 'end_id': '1-1', 'first_page': 1, 'last_page': 1}
        note = {'page': 1, 'evidence_id': '1-1', 'comment': '가치 함수의 오차로 정책을 갱신합니다.',
                'slide_anchor': 'Policy Gradient', 'emphasis_id': '', 'emphasis_summary': '',
                'exam_id': '', 'supplement': ''}
        api = Mock()
        api.responses.create.side_effect = [
            SimpleNamespace(output_text=json.dumps({'topics': [{**topic, 'end_id': '2-99'}]})),
            SimpleNamespace(output_text=json.dumps({'topics': [topic]})),
            SimpleNamespace(output_text=json.dumps({'topics': [{'id': 1, 'markdown': '정책 갱신 설명',
                'page_notes': [note], 'emphasis_ids': [], 'exam_ids': []}]})),
        ]
        with TemporaryDirectory() as temp, patch('app.lecture_rewrite.client', return_value=api):
            rewrite_lecture('강화학습', '2026-11-19', segments, pages, '', audit_dir=Path(temp), progress=Mock())
            stored = json.loads((Path(temp) / 'topics_proposed.checkpoint.json').read_text(encoding='utf-8'))
            self.assertEqual(stored['topics'][0]['end_id'], '1-1')
        schema = api.responses.create.call_args_list[0].kwargs['text']['format']['schema']
        props = schema['properties']['topics']['items']['properties']
        self.assertEqual(props['start_id']['enum'], ['1-1'])
        self.assertEqual(props['end_id']['enum'], ['1-1'])
        self.assertEqual(api.responses.create.call_count, 3)

    def test_failed_multi_topic_request_falls_back_to_scoped_single_topics(self):
        segments = [{'start_seconds': 0, 'end_seconds': 600,
                     'text': '정책의 기울기로 행동 확률을 갱신하는 과정입니다. 가치 함수를 이용해 상태의 가치를 추정하는 과정입니다.'}]
        pages = [{'page': 1, 'text': 'Policy Gradient'}, {'page': 2, 'text': 'Value Function'}]
        plans = [{'title': title, 'start_id': f'1-{i}', 'end_id': f'1-{i}', 'first_page': i, 'last_page': i}
                 for i, title in enumerate(('정책 갱신', '가치 추정'), 1)]
        def request(api, name, schema, instructions, prompt, path, **kwargs):
            if name == 'lecture_topics':
                return plans
            if 'batch' in path.name:
                raise ModelResponseError('한 주제 누락')
            number = int(path.stem.rsplit('_', 1)[1])
            self.assertEqual(schema['properties']['topics']['minItems'], 1)
            self.assertEqual(schema['properties']['topics']['items']['properties']['id']['enum'], [number])
            note = {'page': number, 'evidence_id': f'1-{number}', 'comment': '녹음에서 해당 개념의 갱신 과정을 설명합니다.',
                    'slide_anchor': pages[number-1]['text'], 'emphasis_id': '', 'exam_id': '',
                    'emphasis_summary': '', 'supplement': ''}
            return [{'id': number, 'markdown': '교수님의 설명입니다.', 'page_notes': [note],
                     'emphasis_ids': [], 'exam_ids': []}]
        with TemporaryDirectory() as temp, patch('app.lecture_rewrite.client'), \
                patch('app.lecture_rewrite.structured_request', side_effect=request):
            _, notes, _ = rewrite_lecture('강화학습', '2026-11-19', segments, pages, '',
                                         audit_dir=Path(temp), progress=Mock())
        self.assertEqual([n['page'] for n in notes], [1, 2])

    def test_incomplete_batch_is_repaired_before_checkpoint_and_bad_cache_is_rejected(self):
        api = Mock()
        valid = [{'id': 1, 'markdown': '첫째 설명'}, {'id': 2, 'markdown': '둘째 설명'}]
        api.responses.create.side_effect = [
            SimpleNamespace(output_text=json.dumps({'topics': valid[:1]})),
            SimpleNamespace(output_text=json.dumps({'topics': valid})),
        ]
        with TemporaryDirectory() as temp:
            path = Path(temp) / 'batch.json'
            args = (api, 'test_batch', object_schema(topics=array_schema(REWRITE_SCHEMA)), 'instruction', 'prompt', path)
            check = lambda entries: validate_batch(entries, [1, 2])
            self.assertEqual(structured_request(*args, validate=check), valid)
            self.assertEqual(api.responses.create.call_count, 2)
            self.assertEqual(structured_request(*args, validate=check), valid)
            self.assertEqual(api.responses.create.call_count, 2)
            cache = path.with_suffix('.checkpoint.json')
            stored = json.loads(cache.read_text(encoding='utf-8'))
            stored['topics'] = valid[:1]
            cache.write_text(json.dumps(stored), encoding='utf-8')
            api.responses.create.side_effect = None
            api.responses.create.return_value = SimpleNamespace(output_text=json.dumps({'topics': valid}))
            self.assertEqual(structured_request(*args, validate=check), valid)
            self.assertEqual(api.responses.create.call_count, 3)

    def test_plan_scopes_page_notes_and_unmatched_explanation_stays_in_markdown(self):
        segments = [
            {'start_seconds': 0, 'end_seconds': 300,
             'text': '양방향 탐색은 시작점과 도착점에서 경로를 탐색합니다. 다음 예는 녹음에만 있는 추가 내용입니다.'},
            {'start_seconds': 300, 'end_seconds': 600,
             'text': '이 절차를 외우실 필요 없이 A*의 작동 방식을 이해하시면 됩니다.'},
        ]
        pages = [{'page': 1, 'text': 'Bidirectional search'}, {'page': 2, 'text': 'A* search'},
                 {'page': 3, 'text': 'Independent Cascade Model'}]
        planned = [
            {'title': '양방향 탐색', 'start_id': '1-1', 'end_id': '1-1', 'first_page': 1, 'last_page': 1},
            {'title': 'A* 탐색', 'start_id': '2-1', 'end_id': '2-1', 'first_page': 2, 'last_page': 2},
        ]
        page_note = {'page': 1, 'evidence_id': '1-1', 'comment': '양 끝에서 탐색해 범위를 줄인다.',
                     'slide_anchor': 'Bidirectional search', 'emphasis_id': '', 'emphasis_summary': '',
                     'exam_id': '', 'supplement': ''}
        candidates = [page_note, {**page_note, 'page': 2, 'slide_anchor': 'A* search'},
                      {**page_note, 'slide_anchor': '음성 인용'}]
        def rewrite(number, text, items, emphasis=None):
            return {'id': number, 'markdown': text, 'page_notes': items,
                    'emphasis_ids': emphasis or [], 'exam_ids': []}
        responses = [
            planned,
            [rewrite(1, '양방향 탐색 필기', candidates), rewrite(2, '슬라이드 없는 추가 설명', [])],
            [rewrite(3, 'A*의 작동 방식을 이해한다.', [{**page_note, 'page': 2,
                'evidence_id': '2-1', 'slide_anchor': 'A* search',
                'comment': 'A*의 작동 방식을 이해하면 됩니다.'}], emphasis=['2-1'])],
        ]
        api = Mock()
        api.responses.create.side_effect = [
            SimpleNamespace(output_text=json.dumps({'topics': items})) for items in responses
        ]
        progress = Mock()
        with TemporaryDirectory() as folder, patch('app.lecture_rewrite.client', return_value=api):
            audit = Path(folder)
            md, notes, warnings = rewrite_lecture('데이터과학', '2026-11-17', segments, pages, '참고 초안',
                                                 audit_dir=audit, progress=progress)
            topics = json.loads((audit / 'topics.json').read_text(encoding='utf-8'))
            self.assertEqual(topics[1]['first_page'], 0)
            self.assertEqual(json.loads((audit / 'resolved_notes.json').read_text(encoding='utf-8')), notes)
        initial, first, second = [call.kwargs['input'] for call in api.responses.create.call_args_list]
        self.assertIn('Independent Cascade Model', initial)
        self.assertNotIn('Independent Cascade Model', first)
        self.assertNotIn('A* search', first)
        self.assertIn('참고용 기존 MD:\n참고 초안', second)
        self.assertIn('슬라이드 없는 추가 설명', md)
        self.assertIn('교수님 직접 강조 · 00:05:00 ~ 00:10:00', md)
        self.assertEqual(len(warnings), 2)
        self.assertEqual([item['page'] for item in validate_notes(notes, segments, pages)[0]], [1, 2])
        self.assertEqual(progress.call_args_list[0].args, ('planning_topics', 0, 1))
        self.assertEqual(progress.call_args_list[-1].args, ('writing_notes', 2, 2))
        case = {'quote': segments[0]['text'].split('. ')[0], 'pages': [1]}
        self.assertEqual(compare_topics(case, topics, index_speech(segments)), '통과')
        self.assertEqual(compare_topics({**case, 'pages': [2]}, topics, index_speech(segments)),
                         '관련 슬라이드 범위 누락')
