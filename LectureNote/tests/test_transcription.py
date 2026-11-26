from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import os

from app.ai import TRANSCRIPTION_DIR, transcribe, repair_transcription
from app.page_notes import TRANSCRIPTION_PROMPT, reusable_transcript, SKIP_MARKER
from app.asr_quality import repetition_reason
from app.harness import QualityError, NoUsableSpeech


class TestTranscription(unittest.TestCase):
    def test_skip_bad_piece_keep_next_piece_and_reuse_decision(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'audio.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            good = '가치 함수의 오차를 학습하며 현재 상태의 가치를 추정하고 다음 상태의 가치와 보상을 이용하여 갱신하는 과정입니다.'
            api.audio.transcriptions.create.side_effect = [SimpleNamespace(text='의미 불분명'), SimpleNamespace(text=good)]
            with patch('app.ai.split_audio', return_value=[(audio, 0), (audio, 60)]):
                pieces = repair_transcription(api, audio, 0, 120, root / 'repair', 'source', skip_unusable=True)
                self.assertTrue(pieces[0]['skipped'])
                self.assertFalse(pieces[0]['silent'])
                self.assertEqual(pieces[0]['text'], '')
                self.assertEqual(pieces[1]['text'], good)
                again = repair_transcription(api, audio, 0, 120, root / 'repair', 'source', skip_unusable=True)
                self.assertEqual(again, pieces)
                self.assertEqual(api.audio.transcriptions.create.call_count, 2)
                with self.assertRaises(QualityError):
                    repair_transcription(api, audio, 0, 120, root / 'repair', 'source', skip_unusable=False)

    def test_skip_marker_accounts_for_time_without_becoming_speech(self):
        from app.quality import transcript_gate
        from app.speech_evidence import index_speech
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'audio.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            speech = '교수님이 현재 상태의 가치와 다음 상태의 보상을 설명합니다.'
            api.audio.transcriptions.create.side_effect = [SimpleNamespace(text=speech), SimpleNamespace(text='')]
            skipped = [{'start_seconds': 300, 'end_seconds': 360, 'text': '', 'silent': False,
                        'skipped': True, 'skip_reason': '발언 확인 불가'}]
            with patch('app.ai.split_audio', return_value=[(audio, 0), (audio, 300)]), \
                    patch('app.ai.client', return_value=api), patch('app.ai.is_silent_audio', return_value=False), \
                    patch('app.ai.repair_transcription', return_value=skipped):
                segments, path = transcribe(audio, root, duration=360)
            self.assertIn(SKIP_MARKER, path.read_text(encoding='utf-8'))
            self.assertIsNone(reusable_transcript(path, 360))
            self.assertIsNotNone(reusable_transcript(path, 360, allow_skipped=True))
            transcript_gate({'path': str(path), 'segments': segments}, 360)
            with self.assertRaises(QualityError):
                transcript_gate({'path': str(path), 'segments': segments}, 360, allow_skipped=False)
            self.assertTrue(all(entry.segment == 1 for entry in index_speech(segments).values()))

    def test_whole_unusable_recording_has_no_lecture_notes(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'audio.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='')
            skipped = [{'start_seconds': 0, 'end_seconds': 60, 'text': '', 'silent': False,
                        'skipped': True, 'skip_reason': '발언 확인 불가'}]
            with patch('app.ai.split_audio', return_value=[(audio, 0)]), \
                    patch('app.ai.client', return_value=api), patch('app.ai.is_silent_audio', return_value=False), \
                    patch('app.ai.repair_transcription', return_value=skipped), self.assertRaises(NoUsableSpeech):
                transcribe(audio, root, duration=60)
    def test_repair_skips_aac_padding_after_real_end(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'chunk.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='가치 함수의 오차를 학습하며 현재 상태의 가치를 추정하고 다음 상태의 가치와 보상을 이용하여 갱신하는 과정입니다.')
            pieces = [(audio, offset) for offset in range(0, 301, 60)]
            with patch('app.ai.split_audio', return_value=pieces):
                result = repair_transcription(api, audio, 1200, 1500, root / 'repair', 'source')
            self.assertEqual(len(result), 5)
            self.assertEqual(result[-1]['end_seconds'], 1500)
            self.assertEqual(api.audio.transcriptions.create.call_count, 5)

    def test_empty_primary_can_publish_verified_repair_text(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'audio.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='')
            repaired = [{'start_seconds': 0, 'end_seconds': 60, 'silent': False,
                         'text': '정책의 기울기를 가치 함수의 오차로 보정하는 학습 방법을 설명합니다.'}]
            with patch('app.ai.split_audio', return_value=[(audio, 0)]), \
                    patch('app.ai.client', return_value=api), patch('app.ai.is_silent_audio', return_value=False), \
                    patch('app.ai.repair_transcription', return_value=repaired):
                segments, transcript = transcribe(audio, root, duration=60)
            self.assertEqual(segments, repaired)
            self.assertIn(repaired[0]['text'], transcript.read_text(encoding='utf-8'))

    def test_sparse_repaired_speech_is_not_a_complete_minute(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'audio.m4a'
            audio.write_bytes(b'audio')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='나는 고양이로소이다는 일본의 소설이다.')
            with patch('app.ai.split_audio', return_value=[(audio, 0)]), self.assertRaisesRegex(QualityError, '너무 짧아'):
                repair_transcription(api, audio, 4500, 4560, root / 'repair', 'input')

    def test_hallucination_loop_is_repaired_with_short_chunks(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            audio = root / 'lecture.m4a'
            audio.write_bytes(b'audio')
            repeated = '다음 주에 이 수식을 다시 살펴보겠습니다. ' * 40
            self.assertTrue(repetition_reason(repeated))
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text=repeated)
            repaired = [{'start_seconds': 0, 'end_seconds': 300,
                         'text': '가치 함수의 오차로 정책의 갱신 방향을 결정하는 과정입니다.', 'silent': False}]
            with patch('app.ai.split_audio', return_value=[(audio, 0)]), \
                    patch('app.ai.client', return_value=api), \
                    patch('app.ai.repair_transcription', return_value=repaired) as fix:
                segments, path = transcribe(audio, root, duration=300)
                self.assertEqual(fix.call_count, 1)
                self.assertEqual(segments, repaired)
                self.assertNotIn('다음 주', path.read_text(encoding='utf-8'))
                transcribe(audio, root, duration=300)
                self.assertEqual(api.audio.transcriptions.create.call_count, 1)

    def test_source_model_and_revision_invalidate_chunk_cache(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'recording.m4a'
            source.write_bytes(b'original')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='알고리즘이 작동하는 원리를 교수님이 설명하고 계십니다.')
            with patch('app.ai.split_audio', return_value=[(source, 0)]), \
                    patch('app.ai.client', return_value=api), \
                    patch.dict(os.environ, {'OPENAI_API_KEY': 'test-only-api-cache'}):
                _, first = transcribe(source, root, duration=300)
                transcribe(source, root, duration=300)
                self.assertEqual(api.audio.transcriptions.create.call_count, 1)
                source.write_bytes(b'changed-recording')
                _, second = transcribe(source, root, duration=300)
                self.assertNotEqual(first, second)
                with patch.dict(os.environ, {'TRANSCRIBE_MODEL': 'other-model'}):
                    transcribe(source, root, duration=300)
                transcribe(source, root, duration=300, revision='retry-manually')
            self.assertEqual(api.audio.transcriptions.create.call_count, 4)

    def test_local_model_change_invalidates_chunk_cache_without_api_key(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / 'recording.m4a'
            source.write_bytes(b'original')
            api = Mock()
            api.audio.transcriptions.create.return_value = SimpleNamespace(text='정책과 가치 함수를 갱신하는 과정을 교수님이 설명합니다.')
            with patch('app.ai.split_audio', return_value=[(source, 0)]), \
                    patch('app.ai.client', return_value=api), \
                    patch.dict(os.environ, {'OPENAI_API_KEY': '', 'LOCAL_WHISPER_MODEL': 'small'}):
                _, first = transcribe(source, root, duration=300)
                transcribe(source, root, duration=300)
                self.assertEqual(api.audio.transcriptions.create.call_count, 1)
                with patch.dict(os.environ, {'LOCAL_WHISPER_MODEL': 'medium'}):
                    _, second = transcribe(source, root, duration=300)
            self.assertNotEqual(first, second)
            self.assertEqual(api.audio.transcriptions.create.call_count, 2)

    def test_legacy_guide_text_requires_transcription(self):
        with TemporaryDirectory() as temp:
            transcript = Path(temp) / 'transcript.txt'
            transcript.write_text(
                f'[00:00:00 ~ 00:15:00]\n{TRANSCRIPTION_PROMPT}\n\n'
                '[00:15:00 ~ 00:30:00]\n교수님이 알고리즘을 설명합니다.',
                encoding='utf-8',
            )
            self.assertIsNone(reusable_transcript(transcript, 1800))

    def test_failed_audio_is_retried_and_only_complete_transcript_is_published(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            work = folder / TRANSCRIPTION_DIR
            work.mkdir()
            chunk = folder / 'part.m4a'
            chunk.write_bytes(b'audio')
            api = Mock()
            speech = '교수님이 알고리즘을 설명합니다.'
            api.audio.transcriptions.create.side_effect = [
                SimpleNamespace(text=speech), SimpleNamespace(text=TRANSCRIPTION_PROMPT),
                SimpleNamespace(text='두 번째 구간입니다.'),
            ]
            with patch('app.ai.split_audio', return_value=[(chunk, 0), (chunk, 300)]) as split, \
                    patch('app.ai.is_silent_audio', return_value=False), \
                    patch('app.ai.repair_transcription', side_effect=QualityError('전사 확인 실패 · 00:05:00 ~ 00:09:58')), \
                    patch('app.ai.client', return_value=api):
                progress = Mock()
                with self.assertRaisesRegex(ValueError, '00:05:00 ~ 00:09:58'):
                    transcribe(chunk, folder, duration=598.4, progress=progress, skip_unusable=False)
                self.assertEqual([call.args for call in progress.call_args_list], [(0, 2), (1, 2)])
                self.assertFalse((work / 'transcript.txt').exists())
                partials = list(work.glob('*/partial_transcript.txt'))
                self.assertEqual(len(partials), 1)
                self.assertIn('부분 전사', partials[0].read_text(encoding='utf-8'))
                self.assertIn(speech, partials[0].read_text(encoding='utf-8'))
                self.assertIsNone(reusable_transcript(partials[0], 598.4))
                progress.reset_mock()
                segments, transcript = transcribe(chunk, folder, duration=598.4, progress=progress, skip_unusable=False)
                self.assertEqual([call.args for call in progress.call_args_list], [(0, 2), (1, 2), (2, 2)])
            self.assertEqual(split.call_args.kwargs['chunk_seconds'], 300)
            self.assertEqual(api.audio.transcriptions.create.call_count, 3)
            self.assertNotIn('prompt', api.audio.transcriptions.create.call_args.kwargs)
            self.assertEqual(segments[0]['text'], speech)
            self.assertIsNotNone(reusable_transcript(transcript, 598.4))
