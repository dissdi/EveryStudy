import unittest

from study_rewrite import slide_quote_is_present


class SlideQuestionMatching(unittest.TestCase):
    def test_subscript_formatting_lost_by_pdf_text_extraction_does_not_block_page(self):
        self.assertTrue(slide_quote_is_present('How to set w_ij?', 'How to set wij?'))

    def test_different_math_variable_is_not_treated_as_the_same_question(self):
        self.assertFalse(slide_quote_is_present('How to set x_ij?', 'How to set wij?'))


if __name__ == '__main__':
    unittest.main()
