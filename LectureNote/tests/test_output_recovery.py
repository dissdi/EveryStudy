import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.output_recovery import repair_suggestions
from app.lecture_rewrite import ModelResponseError


class TestOutputRecovery(unittest.TestCase):
    def test_gpt_receives_only_failed_page_and_cannot_change_provenance(self):
        notes = [{'page': p, 'segment': p, 'exact_quote': 'source slide', 'evidence': '실제 교수님 발언',
                  'comment': '설명 😀', 'supplement': '', 'exam_quote': '시험에 나옵니다.'} for p in (1, 2)]
        api = Mock()
        api.responses.create.return_value = SimpleNamespace(output_text=json.dumps(
            {'topics': [{'id': 1, 'comment': '설명', 'supplement': ''}]}))
        with TemporaryDirectory() as temp, patch('app.output_recovery.client', return_value=api):
            result = repair_suggestions(notes, '2쪽 출력 실패', Path(temp))
        self.assertEqual(result[0], notes[0])
        self.assertEqual(result[1], {**notes[1], 'comment': '설명'})
        self.assertEqual(notes[1]['comment'], '설명 😀')
        payload = json.loads(api.responses.create.call_args.kwargs['input'])
        self.assertEqual([n['page'] for n in payload['notes']], [2])
        props = api.responses.create.call_args.kwargs['text']['format']['schema']['properties']['topics']['items']['properties']
        self.assertEqual(set(props), {'id', 'comment', 'supplement'})

    def test_gpt_cannot_drop_existing_explanation_or_invent_a_supplement(self):
        notes = [{'page': 1, 'exact_quote': 'source', 'comment': '교수님 설명', 'supplement': ''}]
        api = Mock()
        api.responses.create.return_value = SimpleNamespace(output_text=json.dumps(
            {'topics': [{'id': 0, 'comment': '', 'supplement': '새 설명'}]}))
        with TemporaryDirectory() as temp, patch('app.output_recovery.client', return_value=api):
            with self.assertRaises(ModelResponseError):
                repair_suggestions(notes, '1쪽 오류', Path(temp))
        self.assertEqual(api.responses.create.call_count, 2)


if __name__ == '__main__':
    unittest.main()
