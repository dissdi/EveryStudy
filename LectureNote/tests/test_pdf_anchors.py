import unittest

from app.pdf_anchors import anchor_choices, anchor_matches, anchor_on_page


class TestPdfAnchors(unittest.TestCase):
    def test_anchor_needs_real_geometry_on_its_own_page(self):
        page = {'page': 7, 'text': 'Critic minimizes loss min L(phi)', 'anchors': ['min L(phi)']}
        self.assertFalse(anchor_on_page('Critic', page))
        self.assertTrue(anchor_on_page('min L(phi)', page))

    def test_layout_whitespace_does_not_change_literal_anchor(self):
        self.assertTrue(anchor_matches('Actor-Critic Method', 'Actor\n-Critic Method'))
        self.assertTrue(anchor_matches('두 네트워크로 구성됨', '두네트워크로\n구성됨'))
        self.assertFalse(anchor_matches('ActorCritic Method', 'Actor\n-Critic Method'))
        self.assertFalse(anchor_matches('두 신경망을 사용합니다', '두네트워크로 구성됨'))

    def test_choices_are_original_lines_and_bounded(self):
        pages = [{'page': i, 'text': '\n'.join(f'Original phrase {i}-{n}' for n in range(40))}
                 for i in range(30)]
        choices = anchor_choices(pages)
        self.assertLessEqual(len(choices), 241)
        self.assertLessEqual(sum(map(len, choices)), 10000)
        for phrase in choices[:-1]:
            self.assertTrue(any(phrase in page['text'].splitlines() for page in pages))
