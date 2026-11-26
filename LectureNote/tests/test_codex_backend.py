import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from app.ai import client
from app.codex_backend import AccountClient, AccountResponses, LocalTranscriptions
from app.harness import QualityError


class TestAccountBackend(unittest.TestCase):
    def test_no_api_key_uses_signed_in_account_and_local_speech_client(self):
        with patch.dict(os.environ, {'OPENAI_API_KEY': ''}):
            self.assertIsInstance(client(), AccountClient)

    def test_account_json_request_is_isolated_and_never_receives_api_key(self):
        schema = {'type': 'object', 'properties': {'ok': {'type': 'boolean'}},
                  'required': ['ok'], 'additionalProperties': False}
        def request(command, **kwargs):
            self.assertIn('--ephemeral', command)
            self.assertIn('--ignore-user-config', command)
            self.assertEqual(command[command.index('--sandbox') + 1], 'read-only')
            self.assertNotIn('OPENAI_API_KEY', kwargs['env'])
            output = Path(command[command.index('--output-last-message') + 1])
            self.assertEqual(output.parent, kwargs['cwd'])
            output.write_text('{"ok":true}', encoding='utf-8')
            return SimpleNamespace(returncode=0)
        with patch('app.codex_backend.account_ready', return_value=True), \
                patch('app.codex_backend.executable', return_value='codex.exe'), \
                patch('app.codex_backend.subprocess.run', side_effect=request), \
                patch.dict(os.environ, {'OPENAI_API_KEY': 'test-never-forward'}):
            result = AccountResponses().create(text={'format': {'schema': schema}},
                instructions='JSON only', input='test input')
        self.assertEqual(json.loads(result.output_text), {'ok': True})

    def test_missing_login_does_not_request_an_api_key(self):
        with patch('app.codex_backend.account_ready', return_value=False):
            with self.assertRaisesRegex(QualityError, '로그인'):
                AccountResponses().create(text={}, instructions='', input='')

    def test_local_speech_does_not_upload_audio(self):
        model = Mock()
        model.transcribe.return_value = ([SimpleNamespace(text='교수님 실제 발언')], None)
        with patch('app.codex_backend.whisper_model', return_value=model):
            result = LocalTranscriptions().create(file=SimpleNamespace(name='normalized.m4a'), language='ko')
        self.assertEqual(result.text, '교수님 실제 발언')
        self.assertEqual(model.transcribe.call_args.args[0], 'normalized.m4a')
