"""Synthetic images and fake subscription CLI; no user data or live calls."""
import base64
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from onyx.mirror import handwriting, inbox, config, cli


class ClaudeHandwritingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.binary = self.root / 'claude'
        lookup = patch.object(handwriting, 'find_claude', return_value=str(self.binary))
        lookup.start()
        self.addCleanup(lookup.stop)

    def script(self, code):
        self.binary.write_text(f'#!{sys.executable}\nimport sys, json, time, os\n'
                               'message = json.loads(sys.stdin.read())\n' + code + '\n')
        self.binary.chmod(0o700)

    def test_success_argv_image_environment_and_empty_cwd(self):
        self.script('''assert not os.listdir('.')
assert all(k not in os.environ for k in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY'))
a = sys.argv[1:]
assert a == ['-p', '--model', 'claude-haiku-5-5', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose', '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}', '--no-session-persistence', '--safe-mode', '--disable-slash-commands', '--no-chrome']
assert message['message']['content'][0] == {'type': 'image', 'source': {'type': 'base64', 'media_type': 'image/png', 'data': 'cG5n'}}
assert message['message']['content'][1]['text'].endswith('Output only the text.')
print(json.dumps({'type': 'result', 'is_error': False, 'result': ' Garden\\u0000 notes\\nWater daily '}))''')
        with patch.dict(os.environ, {k: 'synthetic-key' for k in ('ANTHROPIC_API_KEY', 'ANTHROPIC_AUTH_TOKEN', 'CLAUDE_CODE_USE_BEDROCK', 'CLAUDE_CODE_USE_VERTEX', 'CLAUDE_CODE_USE_FOUNDRY')}):
            self.assertEqual(handwriting.transcribe_claude(b'png'), 'Garden notes\nWater daily')
        argv = handwriting.claude_command(str(self.binary))
        self.assertFalse(any('/' in arg or 'synthetic-key' in arg for arg in argv[1:]))

    def test_error_missing_and_invalid_results(self):
        for result in ({'type': 'result', 'is_error': True, 'result': 'error'},
                       {'type': 'result'}, [], {'type': 'result', 'result': 3},
                       {'type': 'result', 'result': '  '},
                       {'type': 'result', 'result': '\ud800'}):
            with self.subTest(result=repr(result)):
                self.script('print(' + repr(json.dumps(result)) + ')')
                self.assertIsNone(handwriting.transcribe_claude(b'png'))

    def test_stream_result_and_missing_final_result(self):
        self.script('print(json.dumps({"type": "system"})); print(json.dumps({"type": "result", "is_error": False, "result": "line one\\nline two"}))')
        self.assertEqual(handwriting.transcribe_claude(b'png'), 'line one\nline two')
        self.script('print(json.dumps({"type": "assistant", "message": {}}))')
        self.assertIsNone(handwriting.transcribe_claude(b'png'))

    def test_cli_configured_engine_and_override(self):
        (self.root / 'mirror.toml').write_text(config.render(enabled=False, interval_minutes=5, include=[], exclude=[], handwriting='on-device'))
        with patch.object(cli, '_open_storage', return_value=Mock()), patch('onyx.mirror.service.roots_from_settings', return_value={'Notes': self.root}), patch.object(cli, 'locked'), patch.object(inbox, 'retext', return_value=True) as rewrite:
            self.assertEqual(cli.main(['inbox-retext', 'synthetic.md'], data_dir=self.root), 0)
            self.assertEqual(rewrite.call_args.kwargs['engine'], 'on-device')
            self.assertEqual(cli.main(['inbox-retext', 'synthetic.md', '--engine', 'claude'], data_dir=self.root), 0)
            self.assertEqual(rewrite.call_args.kwargs['engine'], 'claude')

    def test_timeout(self):
        self.script('time.sleep(10)')
        with patch.object(handwriting, 'CLAUDE_TIMEOUT', .05):
            self.assertIsNone(handwriting.transcribe_claude(b'png'))

    def test_nonzero_garbage_oversize_invalid_utf8(self):
        for code in ('sys.exit(4)', 'print("not JSON")',
                     'sys.stdout.write("x" * 65537)', 'sys.stdout.buffer.write(b"\\xff")'):
            self.script(code)
            self.assertIsNone(handwriting.transcribe_claude(b'png'))

    def test_no_binary_or_invalid_input(self):
        with patch.object(handwriting, 'find_claude', return_value=None):
            self.assertIsNone(handwriting.transcribe_claude(b'png'))
        for png in (b'', b'x' * (8 * 1024 * 1024 + 1)):
            self.assertIsNone(handwriting.transcribe_claude(png))

    def test_fallback_order_and_modes(self):
        calls = []
        with patch.object(inbox, 'transcribe_claude', side_effect=lambda _: calls.append('claude')), patch.object(inbox, 'transcribe', side_effect=lambda _: calls.append('apple')):
            self.assertEqual(inbox.read_handwriting(b'png', 'claude'), (None, 'apple-on-device'))
            self.assertEqual(calls, ['claude', 'apple'])
            calls.clear()
            inbox.read_handwriting(b'png', 'on-device')
            self.assertEqual(calls, ['apple'])
            calls.clear()
            self.assertEqual(inbox.read_handwriting(b'png', 'off'), (None, None))
            self.assertEqual(calls, [])
        with patch.object(inbox, 'transcribe_claude', return_value='reading'), patch.object(inbox, 'transcribe') as apple:
            self.assertEqual(inbox.read_handwriting(b'png', 'claude'), ('reading', handwriting.CLAUDE_MODEL))
            apple.assert_not_called()

    def test_filing_and_retext_engine_metadata(self):
        from onyx.mirror.crypto import Keys
        vector = json.loads((Path(__file__).parent / 'fixtures/mirror_inbox_vectors.json').read_text())
        id = vector['id']
        validated = inbox.validate(vector['plaintext_utf8'].encode(), id, Keys.derive(bytes.fromhex(vector['master_key_hex'])))
        with patch.object(inbox, 'transcribe_claude', return_value='first'):
            inbox.file_capture(self.root, id, validated, handwriting='claude')
        note = next((self.root / 'Inbox/Handwritten').glob('*.md'))
        self.assertIn('transcribed_by: claude-haiku-5-5\n', note.read_text())
        with patch.object(inbox, 'transcribe_claude', return_value=None), patch.object(inbox, 'transcribe', return_value='fallback'):
            self.assertTrue(inbox.retext(self.root, note))
        self.assertIn('transcribed_by: apple-on-device\n', note.read_text())
        before = note.read_bytes()
        with patch.object(inbox, 'transcribe_claude', return_value=None), patch.object(inbox, 'transcribe', return_value=None):
            self.assertFalse(inbox.retext(self.root, note))
        self.assertEqual(before, note.read_bytes())

    def test_disabled_config_retains_retext_engine(self):
        for engine in ('off', 'claude', 'on-device'):
            (self.root / 'mirror.toml').write_text(config.render(enabled=False, interval_minutes=5, include=[], exclude=[], handwriting=engine))
            self.assertEqual(config.handwriting_engine(self.root), engine)
        with self.assertRaises(ValueError):
            config.render(enabled=False, interval_minutes=5, include=[], exclude=[], handwriting='remote')
