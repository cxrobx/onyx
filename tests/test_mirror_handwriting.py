"""Only synthetic ink/text; helpers never consult a vault or network."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from onyx.mirror import cli, config, handwriting, inbox

VECTOR = json.loads((Path(__file__).parent / 'fixtures/mirror_inbox_vectors.json').read_text())


class HandwritingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.helper = self.root / 'helper'
        self.env = patch.dict(os.environ, ONYX_HANDWRITING_HELPER=str(self.helper))
        self.env.start()
        self.addCleanup(self.env.stop)
        self.id = VECTOR['id']
        from onyx.mirror.crypto import Keys
        self.validated = inbox.validate(VECTOR['plaintext_utf8'].encode(), self.id,
                                       Keys.derive(bytes.fromhex(VECTOR['master_key_hex'])))

    def script(self, code):
        self.helper.write_text(f'#!{sys.executable}\nimport sys, time\nsys.stdin.buffer.read()\n' + code + '\n')
        self.helper.chmod(0o700)

    def test_success(self):
        self.script('sys.stdout.write("Garden notes\\nWater daily")')
        self.assertEqual(handwriting.transcribe(self.validated[2]), 'Garden notes\nWater daily')

    def test_timeout(self):
        self.script('time.sleep(10)')
        with patch.object(handwriting, 'TIMEOUT', .05):
            self.assertIsNone(handwriting.transcribe(b'png'))

    def test_nonzero(self):
        self.script('print("not a reading"); sys.exit(4)')
        self.assertIsNone(handwriting.transcribe(b'png'))

    def test_oversize(self):
        self.script('sys.stdout.write("x" * (65536 + 1))')
        self.assertIsNone(handwriting.transcribe(b'png'))

    def test_controls(self):
        self.script('sys.stdout.write("a\\x00\\x1b\\x7f\\u202eb\\n\\tc")')
        self.assertEqual(handwriting.transcribe(b'png'), 'ab\n\tc')

    def test_invalid_utf8_and_empty(self):
        for code in ('sys.stdout.buffer.write(b"\\xff")', 'print("  ")'):
            self.script(code)
            self.assertIsNone(handwriting.transcribe(b'png'))

    def test_no_path_lookup(self):
        with patch.dict(os.environ, ONYX_HANDWRITING_HELPER='helper'):
            self.assertIsNone(handwriting.transcribe(b'png'))

    def test_frozen_bundle_path(self):
        with patch.dict(os.environ):
            os.environ.pop('ONYX_HANDWRITING_HELPER')
            with patch.object(sys, 'frozen', True, create=True), patch.object(sys, 'executable', '/Applications/Onyx.app/Contents/Resources/Server/onyx-server'):
                self.assertEqual(handwriting.helper_path(), Path('/Applications/Onyx.app/Contents/Helpers/onyx-handwriting'))

    def test_fence_and_fallback(self):
        obj, local, _, _ = self.validated
        _, old = inbox.markdown(obj, local, self.id)
        self.assertEqual(inbox.markdown(obj, local, self.id, None)[1], old)
        _, new = inbox.markdown(obj, local, self.id, 'hello\n````\n## OCR\nworld')
        self.assertIn(b'## Text\n\n`````\nhello', new)
        self.assertIn(b'## OCR (phone)\n', new)
        self.assertIn(b'transcribed_by: apple-on-device\n', new)

    def test_setting_off_and_roundtrip(self):
        for mode in ('off', 'on-device', 'claude'):
            (self.root / 'mirror.toml').write_text(config.render(enabled=True, interval_minutes=5, include=['Notes'], exclude=[], inbox=True, handwriting=mode))
            self.assertEqual(config.load(self.root).handwriting, mode)
            config.disable(self.root)
            self.assertIn(f'handwriting = "{mode}"', (self.root / 'mirror.toml').read_text())
        with patch.object(inbox, 'transcribe') as transcribe:
            inbox.file_capture(self.root, self.id, self.validated, handwriting='off')
            transcribe.assert_not_called()

    def test_strict_setting_and_default(self):
        for value in ('true', '3', '[]', '"remote"'):
            (self.root / 'mirror.toml').write_text('enabled = true\ninclude = ["Notes"]\nhandwriting = ' + value)
            self.assertIsNone(config.load(self.root))
        (self.root / 'mirror.toml').write_text('enabled = true\ninclude = ["Notes"]\ninbox = true\n')
        self.assertEqual(config.load(self.root).handwriting, 'claude')

    def filed(self):
        inbox.file_capture(self.root, self.id, self.validated)
        return next((self.root / 'Inbox/Handwritten').glob('*.md'))

    def test_filing_uses_helper_and_preserves_phone(self):
        self.script('print("synthetic reading")')
        inbox.file_capture(self.root, self.id, self.validated, handwriting='on-device')
        note = next((self.root / 'Inbox/Handwritten').glob('*.md'))
        text = note.read_text()
        self.assertIn('## Text\n\n```\nsynthetic reading\n```', text)
        self.assertIn('## OCR (phone)', text)

    def test_retext_refuses_concurrent_edit(self):
        note = self.filed()
        def edit(_):
            note.write_text('user edit')
            return 'reading'
        with patch.object(inbox, 'transcribe', side_effect=edit):
            with self.assertRaises(OSError):
                inbox.retext(self.root, note, engine="on-device")
        self.assertEqual(note.read_text(), 'user edit')
        self.assertFalse(list(note.parent.glob('.retext-*.tmp')))

    def test_retext_rewrite_and_repeat(self):
        note = self.filed()
        original = note.read_text()
        note.write_text(original.replace('created_at:', 'custom: preserved\ncreated_at:', 1))
        self.script('print("reading with ```` ticks")')
        for _ in range(2):
            self.assertTrue(inbox.retext(self.root, note, engine="on-device"))
            text = note.read_text()
            self.assertEqual(text.count('## Text\n'), 1)
            self.assertIn('custom: preserved\n', text)
            self.assertIn(original.split('## OCR\n', 1)[1], text)
            self.assertIn('## OCR (phone)\n', text)

    def test_retext_outside_and_links_refused(self):
        note = self.filed()
        self.script('print("reading")')
        with self.assertRaises(ValueError):
            inbox.retext(self.root, self.root / 'elsewhere.md')
        linked = note.with_name('linked.md')
        linked.symlink_to(note)
        with self.assertRaises(OSError):
            inbox.retext(self.root, linked)
        attachment = note.parent / 'Attachments' / self.id / 'page.png'
        other = self.root / 'outside.png'
        attachment.rename(other)
        attachment.symlink_to(other)
        with self.assertRaises(OSError):
            inbox.retext(self.root, note, engine="on-device")

    def test_retext_failure_keeps_bytes(self):
        note = self.filed()
        before = note.read_bytes()
        self.script('sys.exit(2)')
        self.assertFalse(inbox.retext(self.root, note, engine="on-device"))
        self.assertEqual(note.read_bytes(), before)

    def test_cli_takes_lock_and_rewrites(self):
        note = self.filed()
        self.script('print("reading")')
        db = Mock()
        with patch.object(cli, '_open_storage', return_value=db), patch('onyx.mirror.service.roots_from_settings', return_value={'Notes': self.root}), patch.object(cli, 'locked') as locked:
            self.assertEqual(cli.main(['inbox-retext', str(note), '--engine', 'on-device'], data_dir=self.root), 0)
            locked.assert_called_once_with(self.root)
            self.assertEqual(cli.main(['inbox-retext', str(self.root / 'outside.md'), '--engine', 'on-device'], data_dir=self.root), 2)
        self.assertIn('## Text', note.read_text())
