"""Inbox v2: phone library revisions and folders, with synthetic vaults and keys only."""
from __future__ import annotations

import json
import shutil
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

from onyx.mirror import config, inbox
from onyx.mirror.crypto import Keys, b64url_decode, b64url_encode
from onyx.mirror.store import LocalDirStore

VECTOR = json.loads((Path(__file__).parent / 'fixtures/mirror_inbox_vectors.json').read_text())


def png(shade):
    """A valid 1x1 RGBA PNG; the shade makes each revision's bytes distinct."""
    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body) & 0xffffffff)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(bytes([0, shade, shade, shade, 255]))) + chunk(b'IEND', b''))


class LibraryInboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.data, self.vault = self.base / 'data', self.base / 'vault'
        self.data.mkdir()
        self.vault.mkdir()
        self.store = LocalDirStore(self.base / 'r2')
        self.keys = Keys.derive(bytes.fromhex(VECTOR['master_key_hex']))
        self.config = config.MirrorConfig(True, 5, ('Notes',), (), inbox=True, handwriting='off')
        self.legacy = json.loads(VECTOR['plaintext_utf8'])
        self.capture = self.legacy['capture_id']
        self.stable = self.keys.ident('inbox:' + self.capture)
        floor = patch.object(inbox.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(10**12, 0, 10**12))
        floor.start()
        self.addCleanup(floor.stop)

    def revision(self, revision, folder='', *, text=None, shade=None):
        obj = dict(self.legacy, v=2, revision=revision, folder=folder,
                   ocr_text=text if text is not None else f'revision {revision}',
                   png=b64url_encode(png(revision if shade is None else shade)),
                   drawing=b64url_encode(f'drawing {revision}'.encode()))
        return obj

    def queue(self, obj):
        name = inbox.upload_name(obj['capture_id'], obj.get('revision', 1))
        id = self.keys.ident(name)
        path = self.store.dir / 'in' / id
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.keys.seal(id, json.dumps(obj).encode()))
        return id

    def drain(self):
        inbox.drain(config=self.config, store=self.store, keys=self.keys, roots={'Notes': self.vault}, data_dir=self.data)

    def notes(self):
        return sorted(p.relative_to(self.vault / 'Inbox' / 'Handwritten').as_posix() for p in self.vault.rglob('*.md'))

    def handwritten(self, *parts):
        return self.vault.joinpath('Inbox', 'Handwritten', *parts)

    def remaining(self):
        folder = self.store.dir / 'in'
        return sorted(p.name for p in folder.iterdir()) if folder.exists() else []

    def test_a_note_in_a_folder_files_into_that_vault_folder(self):
        self.queue(self.revision(1, 'Morning Pages'))
        self.drain()
        self.assertEqual(self.notes(), ['Morning Pages/2026-11-08 2103.md'])
        note = self.handwritten('Morning Pages', '2026-11-08 2103.md').read_text()
        self.assertIn(f'onyx_inbox_id: {self.stable}\n', note)
        self.assertNotIn('onyx_revision', note)
        self.assertIn(f'![Handwritten page](Attachments/{self.stable}/page.png)', note)
        self.assertEqual(self.handwritten('Morning Pages', 'Attachments', self.stable, 'page.png').read_bytes(), png(1))
        self.assertEqual(self.remaining(), [])

    def test_folder_names_are_sanitized_to_one_ordinary_name_or_none(self):
        for bad in ('../escape', '../../..', 'a/b', '/abs', 'a\\b', 'C:', '.hidden', '..', '.', '~home', '',
                    '   ', 'Attachments', 'attachments', 'x' * 256, 'bad\x00nul', 'line\nbreak', 'rtl‮flip',
                    'zero​width', None, 3, ['a']):
            with self.subTest(name=bad):
                self.assertEqual(inbox.sanitize_folder(bad), '')
        for good, expected in (('Morning Pages', 'Morning Pages'), ('  Ideas  ', 'Ideas'),
                               ('Café – 2026', 'Café – 2026'), ('é'.encode().decode(), 'é')):
            self.assertEqual(inbox.sanitize_folder(good), expected)
        self.queue(self.revision(1, '../../../outside'))
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103.md'])
        self.assertEqual(sorted(p.name for p in self.base.iterdir()), ['data', 'r2', 'vault'])
        self.assertEqual(sorted(p.name for p in self.vault.iterdir()), ['Inbox'])

    def test_a_revision_updates_its_note_in_place_and_a_late_older_one_changes_nothing(self):
        self.queue(self.revision(1))
        self.drain()
        before = self.handwritten('2026-11-08 2103.md')
        self.assertIn('revision 1', before.read_text())
        self.queue(self.revision(3))
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103.md'])
        text = before.read_text()
        self.assertIn('onyx_revision: 3\n', text)
        self.assertIn('revision 3', text)
        self.assertNotIn('revision 1', text)
        attach = self.handwritten('Attachments', self.stable)
        self.assertEqual((attach / 'page.png').read_bytes(), png(3))
        self.assertEqual((attach / 'page.drawing').read_bytes(), b'drawing 3')
        self.assertEqual(sorted(p.name for p in attach.iterdir()), ['page.drawing', 'page.png'])
        self.queue(self.revision(2))  # delivered after 3: older ink never wins
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103.md'])
        self.assertEqual(before.read_text(), text)
        self.assertEqual((attach / 'page.png').read_bytes(), png(3))
        self.assertEqual(self.remaining(), [])

    def test_a_revision_is_transcribed_again(self):
        self.queue(self.revision(1))
        readings = iter([('first reading', 'claude-haiku-5-5'), ('second reading', 'claude-haiku-5-5')])
        with patch.object(inbox, 'read_handwriting', side_effect=lambda *_: next(readings)):
            self.drain()
            self.queue(self.revision(2))
            self.drain()
        text = self.handwritten('2026-11-08 2103.md').read_text()
        self.assertEqual(text.count('transcribed_by: claude-haiku-5-5\n'), 1)
        self.assertIn('## Text\n\n```\nsecond reading\n```', text)
        self.assertNotIn('first reading', text)
        self.assertIn('## OCR (phone)\n\n```\nrevision 2\n```', text)

    def test_moving_a_note_carries_its_file_and_attachments_without_duplicating(self):
        self.queue(self.revision(1))
        self.drain()
        self.queue(self.revision(2, 'Morning Pages'))
        self.drain()
        self.assertEqual(self.notes(), ['Morning Pages/2026-11-08 2103.md'])
        self.assertFalse(self.handwritten('Attachments', self.stable).exists())
        moved = self.handwritten('Morning Pages', 'Attachments', self.stable)
        self.assertEqual((moved / 'page.png').read_bytes(), png(2))
        # A taken name in the destination gets the next number, never a replacement.
        self.handwritten('Work').mkdir()
        self.handwritten('Work', '2026-11-08 2103.md').write_text('someone else')
        self.queue(self.revision(3, 'Work'))
        self.drain()
        self.assertEqual(self.notes(), ['Work/2026-11-08 2103 (2).md', 'Work/2026-11-08 2103.md'])
        self.assertEqual(self.handwritten('Work', '2026-11-08 2103.md').read_text(), 'someone else')
        self.assertIn('revision 3', self.handwritten('Work', '2026-11-08 2103 (2).md').read_text())
        self.assertEqual((self.handwritten('Work', 'Attachments', self.stable, 'page.png')).read_bytes(), png(3))
        self.queue(self.revision(4, ''))
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103.md', 'Work/2026-11-08 2103.md'])
        self.assertEqual(self.remaining(), [])

    def test_a_note_edited_or_removed_in_the_vault_is_kept_and_the_revision_files_beside_it(self):
        self.queue(self.revision(1))
        self.drain()
        note = self.handwritten('2026-11-08 2103.md')
        note.write_text(note.read_text() + '\nmy own words\n')
        edited = note.read_text()
        self.queue(self.revision(2))
        self.drain()
        self.assertEqual(note.read_text(), edited)
        self.assertEqual(self.notes(), ['2026-11-08 2103 (2).md', '2026-11-08 2103.md'])
        rev2_id = self.keys.ident(inbox.upload_name(self.capture, 2))
        self.assertIn(f'Attachments/{rev2_id}/page.png', self.handwritten('2026-11-08 2103 (2).md').read_text())
        self.assertEqual((self.handwritten('Attachments', self.stable, 'page.png')).read_bytes(), png(1))
        # The journal now follows the new note: the next revision updates it, not a third.
        self.queue(self.revision(3))
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103 (2).md', '2026-11-08 2103.md'])
        self.assertIn('revision 3', self.handwritten('2026-11-08 2103 (2).md').read_text())
        self.handwritten('2026-11-08 2103 (2).md').unlink()
        self.queue(self.revision(4))
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103 (2).md', '2026-11-08 2103.md'])
        self.assertEqual(note.read_text(), edited)

    def test_a_legacy_payload_drains_as_before_and_its_revisions_update_it(self):
        id = self.queue(self.legacy)
        self.assertEqual(id, VECTOR['id'])
        self.drain()
        self.assertEqual(self.notes(), ['2026-11-08 2103.md'])
        legacy_text = self.handwritten('2026-11-08 2103.md').read_text()
        self.assertTrue(legacy_text.startswith(f'---\nonyx_inbox_id: {id}\ncreated_at: '))
        self.assertIn('## OCR\n\n```\nSynthetic ink: **literal**\n<sample>\n```\n', legacy_text)
        self.queue(self.revision(2, 'Morning Pages'))
        self.drain()
        self.assertEqual(self.notes(), ['Morning Pages/2026-11-08 2103.md'])

    def test_v2_payloads_are_validated_strictly(self):
        good = self.revision(2, 'Folder')
        id = self.keys.ident(inbox.upload_name(self.capture, 2))
        inbox.validate(json.dumps(good).encode(), id, self.keys)
        for obj in (dict(good, revision=0), dict(good, revision=True), dict(good, revision='2'),
                    dict(good, revision=inbox.MAX_REVISION + 1), dict(good, folder=None), dict(good, folder=['a']),
                    dict(good, folder='x' * 1021), dict(good, v=1), {k: v for k, v in good.items() if k != 'folder'},
                    dict(good, extra=1)):
            with self.subTest(obj={k: v for k, v in obj.items() if good.get(k) != v}):
                with self.assertRaises(inbox.Invalid):
                    inbox.validate(json.dumps(obj).encode(), id, self.keys)
        # Each revision has its own upload name: revision 2's bytes under revision 1's id fail.
        with self.assertRaises(inbox.Invalid) as raised:
            inbox.validate(json.dumps(good).encode(), self.stable, self.keys)
        self.assertEqual(str(raised.exception), 'hmac')
        inbox.validate(json.dumps(dict(good, revision=1)).encode(), self.stable, self.keys)

    def test_retext_works_in_a_folder_and_keeps_revisions_updating_in_place(self):
        self.queue(self.revision(1, 'Morning Pages'))
        self.drain()
        note = self.handwritten('Morning Pages', '2026-11-08 2103.md')
        journal = inbox.Journal(self.data)
        with patch.object(inbox, 'read_handwriting', return_value=('typed reading', 'apple-on-device')):
            self.assertTrue(inbox.retext(self.vault, note, engine='on-device', on_replaced=journal.note_replaced))
        journal.tree.close()
        self.assertIn('typed reading', note.read_text())
        self.queue(self.revision(2, 'Morning Pages'))
        self.drain()
        self.assertEqual(self.notes(), ['Morning Pages/2026-11-08 2103.md'])
        self.assertIn('revision 2', note.read_text())
        deep = self.handwritten('Morning Pages', 'Deeper')
        deep.mkdir()
        (deep / 'x.md').write_text('---\nonyx_inbox_id: ' + self.stable + '\n---\n')
        with self.assertRaises(ValueError):
            inbox.retext(self.vault, deep / 'x.md', engine='on-device')

    def test_a_corrupt_note_record_stops_the_drain_rather_than_guessing(self):
        self.queue(self.revision(1))
        self.drain()
        path = self.data / 'mirror' / 'inbox.json'
        state = json.loads(path.read_text())
        row = next(iter(state['notes'].values()))
        for field, value in (('folder', '../x'), ('name', '../escape.md'), ('attach', '../x'), ('rev', 0)):
            with self.subTest(field=field):
                path.write_text(json.dumps(dict(state, notes={k: dict(row, **{field: value}) for k in state['notes']})))
                with self.assertRaises(ValueError):
                    inbox.Journal(self.data)
        path.write_text(json.dumps(state))
        inbox.Journal(self.data).tree.close()

    def test_the_journal_keeps_where_notes_went_but_no_note_content(self):
        self.queue(self.revision(1, 'Morning Pages', text='PRIVATE CANARY'))
        self.drain()
        raw = (self.data / 'mirror' / 'inbox.json').read_text()
        self.assertNotIn('PRIVATE CANARY', raw)
        row, = json.loads(raw)['notes'].values()
        self.assertEqual(row['folder'], 'Morning Pages')
        self.assertEqual(row['name'], '2026-11-08 2103.md')
        self.assertEqual(row['rev'], 1)


if __name__ == '__main__':
    unittest.main()
