import unittest

from app.page_notes import append_page_notes, validate_notes
from app.speech_evidence import index_speech, resolve_page_notes


class TestSpeechEvidence(unittest.TestCase):
    def setUp(self):
        self.segments = [
            {'start_seconds': 0, 'end_seconds': 300,
             'text': '이 절차를 외우실 필요 없습니다. A*가 어떻게 작동하는지 이해하시면 됩니다.'},
            {'start_seconds': 300, 'end_seconds': 600,
             'text': '시작점과 도착점에서 서로 역방향으로 탐색을 시작합니다.'},
            {'start_seconds': 600, 'end_seconds': 900,
             'text': '실제 그래프의 크기를 고려하는 것이 매우 중요합니다.'},
        ]
        self.pages = [
            {'page': 1, 'text': 'A* search'},
            {'page': 2, 'text': 'Bidirectional search'},
        ]
        self.item = {'page': 1, 'evidence_id': '1-2', 'comment': 'A* 작동 방식을 이해한다.',
                     'slide_anchor': 'A* search', 'emphasis_id': '1-1',
                     'emphasis_summary': '암기보다 A*의 작동 방식 이해를 강조했다.',
                     'exam_id': '', 'supplement': ''}

    def test_source_id_resolves_a_verbatim_quote_and_highlight(self):
        items, warnings = resolve_page_notes([self.item], index_speech(self.segments), self.pages)
        self.assertEqual(warnings, [])
        self.assertEqual(items[0]['emphasis_quote'], self.segments[0]['text'])
        notes, warnings = validate_notes(items, self.segments, self.pages)
        self.assertEqual(warnings, [])
        self.assertEqual(notes[0]['exact_quote'], 'A* search')
        self.assertEqual(notes[0]['sections'][1][0], '교수님 직접 강조 · 00:00:00 ~ 00:05:00')
        self.assertIn(self.segments[0]['text'], append_page_notes('# 강의', notes))

    def test_wrong_segment_and_exam_cue_are_rejected(self):
        item = {**self.item, 'emphasis_id': '3-1', 'exam_id': '1-1'}
        items, warnings = resolve_page_notes([item], index_speech(self.segments), self.pages)
        self.assertEqual(len(warnings), 2)
        self.assertNotIn('emphasis_quote', items[0])
        self.assertNotIn('exam_quote', items[0])

