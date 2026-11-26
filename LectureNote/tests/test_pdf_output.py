from datetime import datetime, timezone, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import json

import pymupdf as fitz

from app.materials import candidates, choose_pdf, course_week, pdf_text
from app.page_notes import save_annotated, save_transcript, validate_notes
from app.export import normalize_note_text, verify_rendered_pdf, annotate_pdf, PdfRenderError
from app.harness import QualityError


class TestPdfOutput(unittest.TestCase):
    def test_mathematical_minus_falls_back_to_supported_hyphen_in_pdf(self):
        note = {**self.note, 'exact_quote': '', 'comment': 'x\u0302\u2212y = 3\u22125'}
        notes, _ = validate_notes([note], self.segments, self.pages)
        output = self.root / 'minus.pdf'
        report = annotate_pdf(self.source, output, notes)
        self.assertEqual(normalize_note_text('x\u2212y'), 'x-y')
        self.assertEqual(normalize_note_text('x\u0302'), 'x^')
        with fitz.open(output) as doc:
            panel = doc[0].get_text(clip=fitz.Rect(report['expected']['1']['box']))
            self.assertIn('x^-y = 3-5', panel)
        self.assertTrue(report['rendering']['passed'])

    def test_structured_worksheet_is_full_width_below_original_slide(self):
        worksheet = {
            'page_type': 'formula', 'title': 'Weighted sum',
            'learning_goal': 'Explain how the weight changes a prediction.',
            'core_concept': 'Add weighted neighbor residuals to the baseline prediction.',
            'keywords': [{'term': 'residual', 'meaning': 'observed rating minus baseline'}],
            'steps': [{'title': 'Calculation', 'text': 'Find each residual, weight it, then sum.'}],
            'professor_explanation': 'The instructor explained the weighted sum.',
            'supplement': 'Supplement: weights control each neighbor contribution.',
            'important_points': [{'point': 'Minimize SSE', 'reason': 'This objective determines the learned weights.'}],
            'takeaways': ['Weights need not sum to one.', 'The objective is to reduce SSE.'],
            'recall_questions': [{'question': 'What do weights control?', 'answer': 'Neighbor contribution'}],
            'slide_questions': [], 'verified_importance': [],
        }
        output = self.root / 'worksheet.pdf'
        report = annotate_pdf(self.source, output, [{'page': 1, 'sections': [],
                                'exact_quote': '', 'worksheet': worksheet}])
        with fitz.open(self.source) as original, fitz.open(output) as saved:
            self.assertEqual(saved[0].rect.width, original[0].rect.width)
            self.assertGreater(saved[0].rect.height, original[0].rect.height)
            before = original[0].get_pixmap().samples
            after = saved[0].get_pixmap(clip=original[0].rect).samples
            self.assertEqual(len(before), len(after))
            self.assertLessEqual(max(abs(a - b) for a, b in zip(before, after)), 1)
            body = saved[0].get_text(clip=fitz.Rect(report['expected']['1']['box']))
            self.assertIn('Weighted sum', body)
            self.assertIn('residual', body)
            self.assertIn('The instructor', body)
            self.assertIn('Minimize SSE', body)
            self.assertIn('SSE', body)
        self.assertTrue(report['rendering']['passed'])

    def test_supplementary_modifier_letters_are_normalized(self):
        self.assertEqual(normalize_note_text('P\u1d40'), 'PT')

    def test_norm_and_subscript_math_survives_html_fallback(self):
        # Regression for worksheet text that passed GPT/page audits but failed
        # the embedded-font recovery path at final PDF raster verification.
        formula = ''.join(map(chr, [0x2016, ord('x'), 0x1d62, 0x2016,
                                    0x208c, 0x2212, ord('2'), 0x0378]))
        worksheet = {
            'page_type': 'formula', 'title': 'Norm notation',
            'learning_goal': 'Read the normalized formula.',
            'core_concept': formula,
            'keywords': [], 'steps': [], 'professor_explanation': '',
            'supplement': formula, 'important_points': [], 'takeaways': [],
            'recall_questions': [], 'slide_questions': [], 'verified_importance': [],
        }
        destination = self.root / 'math-fallback.pdf'
        with patch.object(fitz.Page, 'insert_htmlbox', return_value=(-1, 0)):
            report = annotate_pdf(self.source, destination, [{
                'page': 1, 'sections': [], 'exact_quote': '', 'worksheet': worksheet,
            }])
        self.assertEqual(report['renderer'], 'embedded_truetype')
        self.assertEqual(normalize_note_text(formula[:-1]), '||xi||=-2')
        with fitz.open(destination) as saved:
            page_text = saved[0].get_text(clip=fitz.Rect(report['expected']['1']['box']))
        self.assertIn('||xi||=-2', page_text)
        self.assertIn('[unicode u+0378]', page_text)
        self.assertTrue(report['rendering']['passed'])

    def test_html_failure_automatically_uses_embedded_true_type_and_verifies(self):
        notes, _ = validate_notes([{**self.note, 'exact_quote': 'greedy choice property'}],
                                  self.segments, self.pages)
        dest = self.root / 'fallback.pdf'
        original = self.source.read_bytes()
        with patch.object(fitz.Page, 'insert_htmlbox', return_value=(-1, 0)):
            report = annotate_pdf(self.source, dest, notes)
        self.assertEqual(report['renderer'], 'embedded_truetype')
        self.assertEqual([r['status'] for r in report['render_attempts']], ['failed', 'passed'])
        self.assertTrue(verify_rendered_pdf(self.source, dest, report)['passed'])
        with fitz.open(dest) as doc:
            self.assertIn('최적해에 도달', doc[0].get_text())
        self.assertEqual(self.source.read_bytes(), original)

    def test_invalid_text_cannot_leave_a_successful_pdf_after_both_renderers_fail(self):
        notes = [{'page': 1, 'exact_quote': '', 'sections': [('교수님 설명', '출력\x03오류')]}]
        dest = self.root / 'failed.pdf'
        with self.assertRaises(PdfRenderError):
            annotate_pdf(self.source, dest, notes)
        self.assertFalse(dest.exists())
        self.assertEqual(len(json.loads(dest.with_suffix('.render_attempts.json').read_text(encoding='utf-8'))), 2)

    def test_supplementary_math_letters_render_as_logical_variables(self):
        comment = '워커가 일정 기간(𝑡_{max}) 동안 trajectory를 쌓습니다. 𝛼와 𝜃, 𝐕, 𝔼, 𝟙을 사용합니다.'
        expected = '워커가 일정 기간(t_{max}) 동안 trajectory를 쌓습니다. α와 θ, V, E, 1을 사용합니다.'
        self.assertEqual(normalize_note_text(comment), expected)
        note = {**self.note, 'comment': comment, 'exact_quote': 'greedy choice property'}
        notes, warnings = validate_notes([note], self.segments, self.pages)
        source = self.source.read_bytes()
        output, report_file = save_annotated(self.source, self.week, notes, warnings, self.root / 'tx.txt')
        report = json.loads(report_file.read_text(encoding='utf-8'))
        self.assertEqual(report['normalized_math_symbols']['𝑡'], 't')
        with fitz.open(output) as doc:
            panel = doc[0].get_text(clip=fitz.Rect(report['expected']['1']['box']))
            self.assertIn('t_{max}', panel)
            self.assertNotIn('\u1d46', panel)
        self.assertTrue(verify_rendered_pdf(self.source, output, report)['passed'])
        self.assertEqual(self.source.read_bytes(), source)
        # Wrong mathematical variables still fail verification.
        report['expected']['1']['text'].append('존재하지 않는 변수 z_{max}')
        with self.assertRaises(QualityError):
            verify_rendered_pdf(self.source, output, report)

    def test_zero_width_search_hits_are_not_counted_as_visible_marks(self):
        original_search = fitz.Page.search_for
        def search(page, text, **kwargs):
            return [fitz.Rect(10, 10, 10, 20), fitz.Rect(30, 10, 30, 20),
                    *original_search(page, text, **kwargs)]
        note = {**self.note, 'exact_quote': 'greedy choice property'}
        notes, warnings = validate_notes([note], self.segments, self.pages)
        with patch.object(fitz.Page, 'search_for', search):
            output, report = save_annotated(self.source, self.week, notes, warnings, self.root / 'tx.txt')
        data = json.loads(report.read_text(encoding='utf-8'))
        self.assertGreater(data['underlines'], 0)
        self.assertTrue(all(item['rect'][2] - item['rect'][0] > .5 for item in data['locations']))

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.week = self.root / 'DataScience' / 'week12'
        self.week.mkdir(parents=True)
        self.source = self.week / 'DS_W12.pdf'
        self.sentence = 'greedy choice property optimal solution global algorithm selection'
        with fitz.open() as doc:
            doc.new_page(width=550, height=310).insert_text((30, 60), self.sentence)
            doc.save(self.source)
        self.pages, _ = pdf_text(self.source)
        self.segments = [{'start_seconds': 1800, 'end_seconds': 2700,
                          'text': '선택을 되돌리지 않아도 전체 최적해를 찾을 수 있다는 성질입니다.'}]
        self.note = {'page': 1, 'segment': 1, 'evidence': self.segments[0]['text'],
                     'comment': '한 번 선택한 뒤에도 최적해에 도달할 수 있다.',
                     'exact_quote': '존재하지 않는 슬라이드 문구', 'exam_quote': '시험에 나온다'}

    def test_visible_text_without_exact_slide_quote_and_no_overwrite(self):
        original = self.source.read_bytes()
        legacy = self.week / 'DS_W12_annotated.pdf'
        legacy.write_bytes(original)
        transcript = self.root / 'transcript.txt'
        transcript.write_text('전사 샘플', encoding='utf-8')
        self.week.joinpath('DS_W12_transcript.txt').write_text('이전 전사', encoding='utf-8')
        copy = save_transcript(transcript, self.source, self.week)
        self.assertEqual(copy.name, 'DS_W12_transcript_02.txt')
        self.assertEqual(copy, save_transcript(transcript, self.source, self.week))
        notes, warnings = validate_notes([self.note], self.segments, self.pages)
        out, report = save_annotated(self.source, self.week, notes, warnings, copy)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(legacy.read_bytes(), original)
        self.assertEqual(out.name, 'DS_W12_annotated_02.pdf')
        self.assertTrue(report.is_file())
        with fitz.open(out) as doc:
            self.assertEqual(len(doc), 1)
            page = doc[0]
            self.assertEqual(len(list(page.annots())), 0)
            self.assertIn(self.sentence, page.get_text())
            self.assertIn('교수님 설명 · 00:30:00 ~ 00:45:00', page.get_text())
            self.assertIn('최적해에 도달', page.get_text())
            self.assertNotIn('시험에 나온다', page.get_text())
            self.assertGreater(page.rect.width, 550)

    def test_empty_or_unfounded_notes_error(self):
        for notes in ([], [{**self.note, 'evidence': '실제 전사에 없는 설명입니다.'}]):
            with self.subTest(notes=notes), self.assertRaisesRegex(ValueError, '연결되지 않았습니다'):
                validate_notes(notes, self.segments, self.pages)

    def test_rendered_latin_ligatures_pass_text_verification(self):
        comment = 'Influence Maximization은 영향력 확산을 다룹니다. Inﬂuence로도 표시됩니다.'
        notes, warnings = validate_notes(
            [{**self.note, 'comment': comment, 'exact_quote': ''}], self.segments, self.pages,
        )
        output, _ = save_annotated(self.source, self.week, notes, warnings, self.root / 'transcript.txt')
        with fitz.open(output) as doc:
            flags = fitz.TEXTFLAGS_TEXT & ~fitz.TEXT_PRESERVE_LIGATURES
            self.assertIn('Influence Maximization', doc[0].get_text(flags=flags))

    def test_rotated_crop_and_long_notes_preserve_slide_pixels(self):
        for rotation in (90, 180, 270):
            with self.subTest(rotation=rotation):
                source = self.week / f'slide_{rotation}.pdf'
                with fitz.open() as doc:
                    page = doc.new_page(width=600, height=400)
                    page.draw_rect(fitz.Rect(1, 1, 599, 399), fill=(.7, .75, .8))
                    page.insert_text((70, 90), self.sentence)
                    page.set_cropbox(fitz.Rect(50, 60, 550, 350))
                    page.set_rotation(rotation)
                    doc.save(source)
                notes, warnings = validate_notes(
                    [{**self.note, 'exact_quote': '', 'comment': self.note['comment'] * 55}],
                    self.segments, self.pages,
                )
                output, _ = save_annotated(source, self.week, notes, warnings, self.root / 'transcript.txt')
                with fitz.open(source) as old, fitz.open(output) as new:
                    self.assertEqual(old[0].get_pixmap().samples,
                                     new[0].get_pixmap(clip=old[0].rect).samples)
                    self.assertGreater(new[0].rect.height, old[0].rect.height)

    def test_matching_filters_generated_and_abstains_on_tie(self):
        subject = {'folder_hints': ['DataScience', 'DS']}
        created = datetime.now(timezone.utc) + timedelta(minutes=1)
        self.week.joinpath('DS_W12_annotated_02.pdf').write_bytes(self.source.read_bytes())
        unrelated = self.root / 'DSResearch' / 'week12'
        unrelated.mkdir(parents=True)
        unrelated.joinpath(self.source.name).write_bytes(self.source.read_bytes())
        self.assertEqual(course_week(self.source, self.root, subject), self.week)
        self.assertEqual([item['path'] for item in candidates(self.root, subject, created)], [self.source])
        self.assertEqual(choose_pdf(self.root, subject, created, self.sentence)[0], self.source)
        other = self.root / 'DataScience' / 'week11'
        other.mkdir()
        other.joinpath('DS_W11.pdf').write_bytes(self.source.read_bytes())
        self.assertEqual(choose_pdf(self.root, subject, created, self.sentence)[::2], (None, 'ambiguous'))


if __name__ == '__main__':
    unittest.main()
