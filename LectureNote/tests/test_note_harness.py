import unittest

from harness.check_notes import compare_pdf, compare_plan, no_exam_markdown, read_panel


class TestNoteHarness(unittest.TestCase):
    def setUp(self):
        self.quote = '외우는 것보다 작동 방식을 이해하시면 됩니다.'
        self.check = {'pages': [33, 34], 'window': [2400, 2700],
                      'terms': [r'A\*', '작동', '이해'], 'emphasis': True, 'quote': self.quote}
        self.segment = {'start_seconds': 2400, 'end_seconds': 2700, 'text': self.quote}
        self.comment = 'A* 작동 방식을 이해하는 것을 강조했다.'

    def test_pdf_reports_omission_wrong_window_and_missing_emphasis(self):
        plain = f'교수님 설명 · 00:40:00 ~ 00:45:00\n{self.comment}'
        wrong = plain.replace('교수님 설명', '교수님 직접 강조').replace('00:40:00', '00:35:00')
        correct = plain.replace('교수님 설명', '교수님 직접 강조')
        self.assertEqual(compare_pdf(self.check, {31: list(read_panel(correct))})[0], '연결된 설명 누락')
        self.assertEqual(compare_pdf(self.check, {33: list(read_panel(wrong))})[0], '녹음 구간 불일치')
        self.assertEqual(compare_pdf(self.check, {33: list(read_panel(plain))})[0], '직접 강조 표시 누락')
        self.assertEqual(compare_pdf(self.check, {34: list(read_panel(correct))}), ('통과', [34]))

    def test_plan_requires_verbatim_evidence_in_the_right_segment(self):
        item = {'page': 34, 'segment': 1, 'evidence': '암기와 상관없는 문장입니다.', 'comment': self.comment}
        self.assertEqual(compare_plan(self.check, [item], [self.segment]), '제안의 인용을 전사에서 찾을 수 없음')
        item['evidence'] = self.quote
        self.assertEqual(compare_plan(self.check, [item], [self.segment]), '직접 강조 인용 확인 필요')
        item['emphasis_quote'] = self.quote
        self.assertEqual(compare_plan(self.check, [item], [self.segment]), '통과')

    def test_exam_placeholder_is_allowed_without_accepting_invented_claims(self):
        self.assertTrue(no_exam_markdown('## 시험 관련 직접 언급\n\n녹음에서 명시적 언급 없음.\n\n---\n\n## 다음'))
        self.assertFalse(no_exam_markdown('## 시험 관련 직접 언급\n\nA*는 시험에 나온다.'))
