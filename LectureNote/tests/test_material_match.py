import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pymupdf as fitz

from app.harness import QualityError
from app.material_match import semantic_pdf_match


class TestSemanticMaterialMatch(unittest.TestCase):
    def test_korean_speech_english_slides_grounding_and_request_checkpoint(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            pdf = folder / 'slides.pdf'
            with fitz.open() as doc:
                doc.new_page().insert_text((30, 50), 'Policy Gradient Actor Critic')
                doc.save(pdf)
            inventory = [{'path': str(pdf), 'downloaded_at': '2026-11-19T14:08:57+09:00'}]
            segments = [{'start_seconds': 0, 'end_seconds': 300,
                         'text': '행동을 고르는 정책과 가치를 평가하는 신경망을 따로 학습합니다.'},
                        {'start_seconds': 300, 'end_seconds': 600,
                         'text': '정책 기울기를 가치 함수의 평가로 보정하여 분산을 줄이는 것입니다.'}]
            proofs = [{'evidence_id': f'{i}-1', 'page': 1,
                       'slide_anchor': 'Actor Critic'} for i, s in enumerate(segments, 1)]
            result = {'candidate_id': 1, 'decision': 'matched',
                      'explanation': '행동 선택과 가치 평가가 같은 개념입니다.', 'proofs': proofs}
            api = Mock()
            api.responses.create.return_value = SimpleNamespace(output_text=json.dumps({'topics': [result]}))
            with patch('app.material_match.client', return_value=api), \
                    patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only-api-cache'}):
                selected, _ = semantic_pdf_match(inventory, segments, folder / 'audit')
                self.assertEqual(selected, pdf)
                semantic_pdf_match(inventory, segments, folder / 'audit')
                self.assertEqual(api.responses.create.call_count, 1)
                with patch.dict(os.environ, {'NOTES_MODEL': 'different-model'}):
                    semantic_pdf_match(inventory, segments, folder / 'audit')
                self.assertEqual(api.responses.create.call_count, 2)
            bad = {**result, 'proofs': [{**proofs[0], 'evidence_id': 'invented-id'}]}
            with patch('app.material_match.structured_request', return_value=[bad]), \
                    patch('app.material_match.client', return_value=api), self.assertRaises(QualityError):
                semantic_pdf_match(inventory, segments, folder / 'bad')
            with patch('app.material_match.structured_request', return_value=[{**result, 'decision': 'unresolved'}]), \
                    patch('app.material_match.client', return_value=api), self.assertRaises(QualityError):
                semantic_pdf_match(inventory, segments, folder / 'unresolved')
