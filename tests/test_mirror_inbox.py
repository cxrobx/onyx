"""Inbox v1's Mac boundaries, using only synthetic vaults, secrets and stores."""
from __future__ import annotations

import io
import json
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
import uuid
import zlib
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch, Mock
from contextlib import redirect_stdout, redirect_stderr

from onyx.mirror import cli, config, inbox, secrets, service
from onyx.mirror.crypto import Keys, b64url_decode, b64url_encode
from onyx.mirror.errors import StoreError, MirrorCryptoError
from onyx.mirror.publish import publish
from onyx.mirror.build import build_mirror, MirrorBuild
from onyx.mirror.store import LocalDirStore, R2Store, InboxObject, InboxTooLarge

VECTOR = json.loads((Path(__file__).parent / 'fixtures/mirror_inbox_vectors.json').read_text())


class Store(LocalDirStore):
    def __init__(self, folder):
        super().__init__(folder)
        self.ops = []

    def get_inbox(self, id, limit=8*inbox.MIB):
        self.ops.append(('get', id))
        return super().get_inbox(id, limit)

    def delete_inbox(self, key):
        self.ops.append(('delete', key))
        super().delete_inbox(key)


class InboxTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.data, self.vault = self.base/'data', self.base/'vault'
        self.data.mkdir()
        self.vault.mkdir()
        self.store = Store(self.base/'r2')
        self.keys = Keys.derive(bytes.fromhex(VECTOR['master_key_hex']))
        self.config = config.MirrorConfig(True, 5, ('Notes',), (), inbox=True, handwriting='off')
        self.secrets = secrets.MemorySecrets({secrets.MASTER_KEY: VECTOR['master_key_b64url']})
        self.obj = json.loads(VECTOR['plaintext_utf8'])
        self.id = VECTOR['id']
        self.blob = bytes.fromhex(VECTOR['sealed_hex'])
        self.floor = patch.object(inbox.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(10**12, 0, 10**12))
        self.floor.start()
        self.addCleanup(self.floor.stop)
        self.enable()

    def enable(self):
        (self.data/'mirror.toml').write_text(config.render(enabled=True, interval_minutes=5, include=['Notes'], exclude=[], inbox=True, handwriting='off'))

    def queue(self, obj=None, *, id=None, blob=None):
        obj = self.obj if obj is None else obj
        id = id or self.keys.ident('inbox:'+obj['capture_id'])
        blob = blob if blob is not None else self.keys.seal(id, json.dumps(obj).encode())
        p = self.store.dir/'in'/id
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(blob)
        return id

    def drain(self, **kwargs):
        inbox.drain(config=self.config, store=self.store, keys=self.keys, roots={'Notes': self.vault}, data_dir=self.data, **kwargs)

    def notes(self):
        return sorted(self.vault.rglob('*.md'))

    def test_staging_swap_rolls_back_without_publishing_foreign_bytes(self):
        secret = self.base/'secret.md'
        secret.write_text('# Outside\nsecret canary\n')
        real_link = os.link
        def swap(src, dst, **kw):
            if src == 'note.part':
                os.unlink(src, dir_fd=kw['src_dir_fd'])
                os.symlink(secret, src, dir_fd=kw['src_dir_fd'])
            return real_link(src, dst, **kw)
        with patch.object(inbox.os, 'link', swap):
            with self.assertRaises(OSError):
                inbox.file_capture(self.vault, self.id, inbox.validate(VECTOR['plaintext_utf8'].encode(), self.id, self.keys))
        self.assertEqual(self.notes(), [])
        self.assertFalse(list(self.vault.rglob('page.png')))
        built = build_mirror(roots={'Notes': self.vault}, include=['Notes'], exclude=[], ids=self.keys.ident, home=self.base)
        self.assertFalse(any(b'secret canary' in obj.data for obj in built))
        self.assertEqual(secret.read_text(), '# Outside\nsecret canary\n')

    def test_moved_ancestor_rolls_back_files_through_pinned_directory(self):
        outside = self.base/'outside'
        outside.mkdir()
        real_fdopen = os.fdopen
        vault = self.vault
        class MovingFile:
            def __init__(self, f): self.f = f
            def __enter__(self): return self
            def __exit__(self, *args): return self.f.__exit__(*args)
            def __getattr__(self, name): return getattr(self.f, name)
            def write(self, body):
                (vault/'Inbox').rename(outside/'moved')
                return self.f.write(body)
        def moving(fd, *args, **kw):
            return MovingFile(real_fdopen(fd, *args, **kw))
        with patch.object(inbox.os, 'fdopen', moving):
            with self.assertRaises(OSError):
                inbox.file_capture(self.vault, self.id, inbox.validate(VECTOR['plaintext_utf8'].encode(), self.id, self.keys))
        self.assertFalse(list(outside.rglob('page.png')))
        self.assertFalse([p for p in outside.rglob('*') if p.is_file()])

    def test_many_chunk_png_validation_has_linear_cost(self):
        import time
        def chunk(kind, body):
            return struct.pack('>I', len(body))+kind+body+struct.pack('>I', zlib.crc32(kind+body)&0xffffffff)
        header = b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR', struct.pack('>IIBBBBB', 1, 1, 8, 6, 0, 0, 0))
        png = header+chunk(b'aaAa', b'')*32000+chunk(b'IDAT', b'')*32000
        png += chunk(b'IDAT', zlib.compress(b'\0'*5))+chunk(b'IEND', b'')
        start = time.monotonic()
        inbox.validate_png(png)
        self.assertLess(time.monotonic()-start, 2.0)

    def test_delete_failures_do_not_starve_later_entries_or_refile(self):
        self.queue(blob=self.blob)
        self.queue(dict(self.obj, capture_id=str(uuid.uuid4())))
        for error in (StoreError('retry'), OSError('retry')):
            with patch.object(self.store, 'delete_inbox', side_effect=error) as delete:
                self.drain()
                self.assertEqual(delete.call_count, 2)
                self.assertEqual(len(self.notes()), 2)
                rows = json.loads((self.data/'mirror'/'inbox.json').read_text())['records']
                self.assertEqual(len(rows), 2)
                self.assertTrue(all(r['state'] == 'filed' for r in rows.values()))
        self.drain()
        self.assertEqual(len(self.notes()), 2)
        self.assertEqual(list((self.store.dir/'in').iterdir()), [])

    def test_hostile_ocr_stays_literal_in_rendered_mirror(self):
        import html
        import re
        ocr = '---\nmirror: false\n---\nhttps://attacker.example/collect\n[x](https://attacker.example)\n![x](secret.png)\n<script>alert(1)</script>\n[[secret]]\n![[secret.png]]\n```\n``````\nhttps://attacker.example/end'
        self.queue(dict(self.obj, ocr_text=ocr))
        self.drain()
        built = build_mirror(roots={'Notes': self.vault}, include=['Notes'], exclude=[], ids=self.keys.ident, home=self.base)
        page, = [obj for obj in built if obj.page]
        rendered = page.data.decode()
        # Only the generated attachment image/link may be active. OCR is one
        # code block in the real viewer/build pipeline, including its fake YAML.
        self.assertEqual(len(re.findall(r'<a\b', rendered)), 1)
        self.assertEqual(len(re.findall(r'<img\b', rendered)), 1)
        code, = re.findall(r"<pre><code>(.*?)</code></pre>", rendered, re.S)
        self.assertNotRegex(code, r"<(?:a|img|script)\b")
        self.assertEqual(html.unescape(code), ocr+'\n')
        self.assertIn('&lt;script&gt;', code)
        self.assertNotIn('<script', rendered)
        self.assertEqual(len([obj for obj in built if not obj.page]), 1)

    def test_provision_forces_sanitized_nondisk_child_environment(self):
        token = b64url_encode(bytes(range(32)))
        self.secrets.set(secrets.UPLOAD_TOKEN, token)
        hostile = {'WRANGLER_LOG_SANITIZE': 'false', 'WRANGLER_LOG': 'debug',
                   'WRANGLER_WRITE_LOGS': 'true', 'WRANGLER_LOG_PATH': '/tmp/unsafe-log',
                   'NODE_DEBUG': '*', 'DEBUG': '*', 'NODE_OPTIONS': '--inspect'}
        with patch.dict(os.environ, hostile), patch.object(cli.subprocess, 'run') as run, redirect_stdout(io.StringIO()):
            run.return_value = subprocess.CompletedProcess([], 0)
            cli.cmd_inbox_provision(None, self.secrets, self.data)
        kw = run.call_args.kwargs
        env = kw['env']
        self.assertEqual(env['WRANGLER_LOG_SANITIZE'], 'true')
        self.assertEqual(env['WRANGLER_WRITE_LOGS'], 'false')
        self.assertEqual(env['WRANGLER_LOG'], 'none')
        for name in ('WRANGLER_LOG_PATH', 'NODE_DEBUG', 'DEBUG', 'NODE_OPTIONS'):
            self.assertNotIn(name, env)
        self.assertEqual(kw['input'], token+'\n')
        self.assertNotIn(token, repr(run.call_args.args)+repr(env))

    def test_mirror_inbox_matches_the_shared_vectors(self):
        self.assertEqual(self.keys.ident('inbox:'+VECTOR['capture_id']), self.id)
        self.assertEqual(self.keys.seal(self.id, VECTOR['plaintext_utf8'].encode(), bytes.fromhex(VECTOR['nonce_hex'])), self.blob)
        self.assertEqual(self.keys.open_blob(self.id, self.blob).decode(), VECTOR['plaintext_utf8'])
        inbox.validate(self.keys.open_blob(self.id, self.blob), self.id, self.keys)
        self.assertNotEqual(self.keys.seal(self.id, b'a'), self.keys.seal(self.id, b'a'))
        for keys, id, blob in ((self.keys, 'a'*64, self.blob), (Keys.derive(b'x'*32), self.id, self.blob),
                               (self.keys, self.id, self.blob[:-1]+bytes([self.blob[-1]^1]))):
            with self.assertRaises(MirrorCryptoError):
                keys.open_blob(id, blob)

    def test_mirror_inbox_is_inert_without_every_gate(self):
        self.queue(blob=self.blob)
        for cfg, roots in ((replace(self.config, inbox=False), {'Notes': self.vault}),
                           (replace(self.config, enabled=False), {'Notes': self.vault}),
                           (replace(self.config, include=()), {'Notes': self.vault}),
                           (self.config, {}), (self.config, {'Notes': self.base/'gone'})):
            with patch.object(self.store, 'list_inbox', side_effect=AssertionError('must not contact store')):
                inbox.drain(config=cfg, store=self.store, keys=self.keys, roots=roots, data_dir=self.data)
        self.assertFalse((self.data/'mirror').exists())
        self.assertEqual(self.notes(), [])
        for text in ('', 'inbox = true\n', 'enabled = false\ninclude=["Notes"]\ninbox=true\n'):
            (self.data/'mirror.toml').write_text(text)
            self.assertIsNone(config.load(self.data))
        self.enable()
        cfg = config.load(self.data)
        self.assertTrue(cfg.inbox)
        for value in ('false', '"true"', '1'):
            (self.data/'mirror.toml').write_text('enabled=true\ninclude=["Notes"]\ninbox='+value)
            self.assertFalse(config.load(self.data).inbox)
        # Existing app tests cover AppConfig.mirror and lazy optional imports.

    def test_stop_preserves_inbox_config_and_stops_imports(self):
        (self.data/'mirror.toml').write_text('"enabled"=true\ninclude=["Notes"]\ninbox=true\n')
        config.disable(self.data)
        self.assertTrue(config.tomllib.loads((self.data/'mirror.toml').read_text())['inbox'])
        self.queue(blob=self.blob)
        self.drain(enabled=lambda: config.load(self.data) is not None)
        self.assertEqual(self.notes(), [])
        self.assertTrue((self.store.dir/'in'/self.id).exists())

    def test_mirror_inbox_rejects_invalid_payloads_before_writing(self):
        cases = [dict(self.obj, **{field: None}) for field in self.obj]
        cases += [dict(self.obj, **{f: True}) for f in ('v', 'capture_utc_offset_minutes')]
        cases += [dict(self.obj, v=2), dict(self.obj, kind='other'), dict(self.obj, unknown=1),
                  dict(self.obj, capture_id=self.obj['capture_id'].upper()),
                  dict(self.obj, capture_id='../bad'), dict(self.obj, created_at='2026-02-30T01:00:00Z'),
                  dict(self.obj, created_at='2026-11-09T02:03:04+00:00'),
                  dict(self.obj, capture_utc_offset_minutes=841), dict(self.obj, capture_utc_offset_minutes=-841),
                  dict(self.obj, ocr_text='x'*65537), dict(self.obj, drawing='YQ=='),
                  dict(self.obj, drawing='YR'), dict(self.obj, png='not_png'),
                  dict(self.obj, drawing=b64url_encode(b'x'*(inbox.MIB+1))),
                  dict(self.obj, png=b64url_encode(b'x'*(4*inbox.MIB+1)))]
        for obj in cases:
            with self.subTest(fields={k for k in obj if obj.get(k) != self.obj.get(k)}):
                with self.assertRaises(inbox.Invalid):
                    inbox.validate(json.dumps(obj).encode(), self.id, self.keys)
        for plain in (b'{"v":1,"v":1}', b'[]', b'null', b'\xff', b'x'*(7*inbox.MIB+1)):
            with self.assertRaises(inbox.Invalid):
                inbox.validate(plain, self.id, self.keys)
        with self.assertRaises(inbox.Invalid):
            inbox.validate(VECTOR['plaintext_utf8'].encode(), 'a'*64, self.keys)
        self.assertFalse(list(self.vault.iterdir()))

    def test_png_structure_and_inflation_are_bounded(self):
        def chunk(kind, body):
            return struct.pack('>I', len(body))+kind+body+struct.pack('>I', zlib.crc32(kind+body)&0xffffffff)
        png = b64url_decode(self.obj['png'])
        bad = [png[:-1], png+b'x', png[:20]+b'x'+png[21:], b'not a png']
        for width, height, stream in ((3073,1,b'\0'*4), (3000,3000,b''), (1,1,b'\0'*100000), (1,1,b'\5'+b'\0'*4)):
            bad.append(png[:8]+chunk(b'IHDR',struct.pack('>IIBBBBB',width,height,8,6,0,0,0))
                       +chunk(b'IDAT',zlib.compress(stream))+chunk(b'IEND',b''))
        for data in bad:
            with self.assertRaises(inbox.Invalid):
                inbox.validate_png(data)

    def test_mirror_inbox_creates_only_new_notes_and_their_attachments(self):
        self.queue(blob=self.blob)
        self.drain()
        note, = self.notes()
        self.assertEqual(note.name, '2026-11-08 2103.md')
        md = note.read_text()
        self.assertIn('onyx_inbox_id: '+self.id, md)
        self.assertIn('capture_utc_offset_minutes: -300', md)
        self.assertIn('```\n'+self.obj['ocr_text']+'\n```', md)
        attach = note.parent/'Attachments'/self.id
        self.assertEqual((attach/'page.png').read_bytes(), b64url_decode(self.obj['png']))
        self.assertEqual((attach/'page.drawing').read_bytes(), b64url_decode(self.obj['drawing']))
        second = dict(self.obj, capture_id=str(uuid.uuid4()), ocr_text='')
        self.queue(second)
        self.drain()
        self.assertEqual([p.name for p in self.notes()], ['2026-11-08 2103 (2).md', '2026-11-08 2103.md'])
        self.assertIn('No text recognized.', self.notes()[0].read_text())
        self.assertEqual(note.read_text(), md)

    def test_mirror_inbox_never_writes_through_a_swapped_or_linked_folder(self):
        self.queue(blob=self.blob)
        outside = self.base/'outside'
        outside.mkdir()
        (self.vault/'Inbox').symlink_to(outside, target_is_directory=True)
        self.drain()
        self.assertEqual(list(outside.iterdir()), [])
        (self.vault/'Inbox').unlink()
        dest = self.vault/'Inbox'/'Handwritten'
        dest.mkdir(parents=True)
        foreign = self.base/'foreign.md'
        foreign.write_text('keep')
        os.link(foreign, dest/'2026-11-08 2103.md')
        self.drain()
        self.assertEqual(foreign.read_text(), 'keep')
        shutil.rmtree(self.vault/'Inbox')
        real_write = inbox.SafeTree.write
        def swap(tree, name, body):
            if name == 'page.png':
                (self.vault/'Inbox').rename(self.vault/'moved')
                (self.vault/'Inbox').symlink_to(outside, target_is_directory=True)
            return real_write(tree, name, body)
        with patch.object(inbox.SafeTree, 'write', swap):
            self.drain()
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(self.notes(), [])
        self.assertTrue((self.store.dir/'in'/self.id).exists())

    def test_mirror_inbox_recovery_files_each_id_once_and_deletes_only_after_commit(self):
        self.queue(blob=self.blob)
        real_delete = self.store.delete_inbox
        def fail_delete(key):
            self.assertEqual(len(self.notes()), 1)
            journal = json.loads((self.data/'mirror'/'inbox.json').read_text())
            self.assertEqual(next(iter(journal['records'].values()))['state'], 'filed')
            raise StoreError('retry')
        with patch.object(self.store, 'delete_inbox', fail_delete):
            self.drain()
        self.drain()
        self.assertEqual(len(self.notes()), 1)
        self.notes()[0].unlink()
        self.queue(blob=self.blob)
        self.drain()
        self.assertEqual(self.notes(), [])
        self.queue(blob=self.keys.seal(self.id, b'changed'))
        self.drain()
        self.assertEqual(self.notes(), [])
        # Cut journal has no prepared state: crash leftovers conflict, never get
        # reused/overwritten or produce another suffix without a durable record.
        other = dict(self.obj, capture_id=str(uuid.uuid4()))
        other_id = self.queue(other)
        with patch.object(inbox.Journal, 'save', side_effect=[None, OSError('disk')]):
            with self.assertRaises(OSError):
                self.drain()
        self.assertTrue((self.store.dir/'in'/other_id).exists())
        self.drain()
        self.assertEqual(len(self.notes()), 1)

    def test_mirror_inbox_rejects_bad_objects_without_unbounded_disk_or_logs(self):
        self.queue(blob=b'x'*28)
        self.queue(id='bad-name', blob=b'garbage')
        huge = 'b'*64
        # Too-large listing entry must never cause a GET.
        with patch.object(self.store, 'list_inbox', return_value=([InboxObject('in/'+huge, 9*inbox.MIB, 'synthetic-etag')], None)):
            self.drain()
        self.assertNotIn(('get', huge), self.store.ops)
        self.drain()
        self.assertEqual(self.notes(), [])
        rows = json.loads((self.data/'mirror'/'inbox.json').read_text())['records']
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(row['state']=='rejected' for row in rows.values()))
        self.assertEqual(list((self.data/'mirror').iterdir()), [self.data/'mirror'/'inbox.json'])
        self.assertFalse(list((self.store.dir/'in').iterdir()))
        self.queue(blob=self.blob)
        with patch.object(self.store, 'get_inbox', side_effect=StoreError('transport')):
            # Already rejected id is still read to hash its body, but never refiled.
            self.drain()
        self.assertTrue((self.store.dir/'in'/self.id).exists())

    def test_mirror_inbox_pauses_at_local_limits_or_lost_journal(self):
        self.queue(blob=self.blob)
        with patch.object(inbox.shutil, 'disk_usage', return_value=shutil._ntuple_diskusage(100, 99, 1)):
            self.drain()
        self.assertFalse((self.data/'mirror').exists())
        (self.data/'mirror').mkdir()
        (self.data/'mirror'/'inbox.json').write_text('corrupt')
        with self.assertRaises(ValueError):
            self.drain()
        self.assertEqual(self.notes(), [])
        self.assertTrue((self.store.dir/'in'/self.id).exists())
        (self.data/'mirror'/'inbox.json').unlink()  # build cut explicitly permits a fresh start
        self.drain()
        self.assertEqual(len(self.notes()), 1)

    def test_mirror_inbox_is_bounded_and_cannot_block_publishing(self):
        for _ in range(18):
            self.queue(dict(self.obj, capture_id=str(uuid.uuid4())))
        self.drain()
        self.assertEqual(len(self.notes()), 16)
        self.assertEqual(len(list((self.store.dir/'in').iterdir())), 2)
        # A dishonest list cannot make the fetch budget depend on advertised size.
        with patch.object(self.store, 'list_inbox', return_value=([InboxObject('in/'+('a'*64), 28)]*16, None)), \
                patch.object(self.store, 'get_inbox', return_value=b'x'*(8*inbox.MIB)) as get:
            self.drain()
        self.assertEqual(get.call_count, 7)  # leave room for the cap-plus-one overflow probe
        with patch.object(inbox, 'drain', side_effect=RuntimeError('private OCR canary')), \
                self.assertLogs('onyx.mirror', level='WARNING') as logs:
            report = publish(config=self.config, secrets=self.secrets, store=self.store, roots={'Notes': self.vault},
                             markdown_css=None, data_dir=self.data, build=lambda **_: MirrorBuild())
        self.assertTrue(report.index_uploaded)
        self.assertNotIn('canary', str(logs.output))

    def test_mirror_inbox_readback_obeys_every_publication_gate(self):
        self.queue(blob=self.blob)
        self.drain()
        def build(include=('Notes',), exclude=(), home=None):
            return build_mirror(roots={'Notes': self.vault}, include=list(include), exclude=list(exclude),
                                ids=self.keys.ident, home=home or self.base)
        built = build()
        pages = [obj for obj in built if obj.page]
        self.assertEqual(len(pages), 1)
        self.assertEqual(len([obj for obj in built if not obj.page]), 1)
        self.assertTrue(all('page.drawing' not in obj.name for obj in built))
        self.assertEqual(list(build(exclude=('Notes/Inbox',))), [])
        self.assertEqual(list(build(include=('Artifacts',))), [])
        self.assertEqual(len([obj for obj in build(home=self.data) if not obj.page]), 0)
        note = self.notes()[0]
        note.write_text(note.read_text().replace('---\nonyx', '---\nmirror: false\nonyx', 1))
        self.assertEqual(list(build()), [])

    def test_mirror_inbox_credentials_stay_in_keychain_and_secret_stdin(self):
        calls = []
        def run(argv, **kw):
            calls.append((argv, kw))
            return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')
        out = io.StringIO()
        with patch.object(secrets.subprocess, 'run', run), redirect_stdout(out):
            cli.cmd_inbox_setup(None, secrets.KeychainSecrets(), self.data)
        argv, kw = calls.pop()
        self.assertEqual(argv, ['/usr/bin/security', '-i'])
        self.assertIn('-a upload_token', kw['input'])
        self.assertNotIn(kw['input'], out.getvalue())
        self.assertFalse((self.data/'mirror.toml').read_text().find('upload_token') >= 0)
        token = b64url_encode(bytes(range(32)))
        self.secrets.set(secrets.UPLOAD_TOKEN, token)
        with patch.object(cli.subprocess, 'run', run), redirect_stdout(out):
            cli.cmd_inbox_provision(None, self.secrets, self.data)
        argv, kw = calls.pop()
        self.assertEqual(argv, ['wrangler', 'secret', 'put', 'UPLOAD_TOKEN'])
        self.assertEqual(kw['input'], token+'\n')
        self.assertEqual(kw['env']['WRANGLER_WRITE_LOGS'], 'false')
        self.assertNotIn(token, out.getvalue())
        self.assertNotIn(token, repr(self.secrets))

    def test_mirror_inbox_pairing_and_rotation_preserve_read_only_clients(self):
        self.secrets.set(secrets.READ_TOKEN, 'synthetic-read-token')
        self.secrets.set(secrets.WORKER_URL, 'https://mirror.example.workers.dev')
        self.secrets.set(secrets.UPLOAD_TOKEN, b64url_encode(bytes(range(32))))
        def decode(text):
            return json.loads(b64url_decode(text.removeprefix('onyxmirror1:')))
        ordinary = cli.pairing_string(self.secrets)
        self.assertNotIn('w', decode(ordinary))
        self.assertEqual(decode(cli.pairing_string(self.secrets, inbox=True))['w'], self.secrets.get(secrets.UPLOAD_TOKEN))
        for flag in ('--copy', '--terminal'):
            with patch.object(cli, '_qr') as qr, patch.object(cli.subprocess, 'run') as run:
                run.return_value = subprocess.CompletedProcess([], 0)
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(['pair','--inbox',flag], secrets=self.secrets, data_dir=self.data), 0)
                passed = run.call_args.kwargs['input'] if flag=='--copy' else qr.call_args.args[0]
                self.assertIn('w', decode(passed))
        before = {a: self.secrets.get(a) for a in secrets.PAIR_ACCOUNTS}
        with redirect_stdout(io.StringIO()):
            cli.cmd_inbox_setup(None, self.secrets, self.data)
        self.assertEqual({a: self.secrets.get(a) for a in secrets.PAIR_ACCOUNTS}, before)
        self.assertEqual(cli.pairing_string(self.secrets), ordinary)
        self.secrets.delete(secrets.UPLOAD_TOKEN)
        self.assertEqual(cli.pairing_string(self.secrets), ordinary)
        with self.assertRaises(Exception):
            cli.pairing_string(self.secrets, inbox=True)

    def test_mirror_inbox_uses_signed_r2_and_never_sweeps_outgoing_objects(self):
        requests = []
        queue = [b'<ListBucketResult><Contents><Key>in/'+self.id.encode()+b'</Key><Size>28</Size></Contents>'
                 b'<IsTruncated>true</IsTruncated><NextContinuationToken>next</NextContinuationToken></ListBucketResult>',
                 b'x'*28, b'', b'<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>']
        class Response(io.BytesIO):
            headers = {}
        def opener(req):
            requests.append(req)
            return Response(queue.pop(0))
        store = R2Store('a'*32, 'synthetic-bucket', 'EXAMPLEKEY', 'example-secret', opener=opener)
        entries, token = store.list_inbox(limit=16)
        self.assertEqual(entries, [InboxObject('in/'+self.id, 28)])
        self.assertEqual(token, 'next')
        self.assertEqual(store.get_inbox(self.id), b'x'*28)
        store.delete_inbox('in/'+self.id)
        self.assertEqual(store.list_inbox(token), ([], None))
        for req in requests:
            self.assertIn('AWS4-HMAC-SHA256', req.get_header('Authorization'))
            self.assertNotIn('o%2F', req.full_url)
        self.assertIn('prefix=in%2F', requests[0].full_url)
        self.assertIn('continuation-token=next', requests[-1].full_url)
        with self.assertRaises(StoreError):
            store.delete_inbox('o/'+self.id)
        with self.assertRaises(StoreError):
            store.get_inbox('../bad')
        def oversized(_):
            response = Response(b'x'*(8*inbox.MIB+1))
            return response
        store._opener = oversized
        with self.assertRaises(InboxTooLarge):
            store.get_inbox(self.id)
        # Both namespaces, malformed names included, wipe without touching local records.
        queue[:] = [b'<ListBucketResult><Contents><Key>o/malformed</Key></Contents></ListBucketResult>', b'',
                    b'<ListBucketResult/>', b'<ListBucketResult><Contents><Key>in/malformed</Key></Contents></ListBucketResult>',
                    b'', b'<ListBucketResult/>']
        store._opener = opener
        self.assertEqual(store.wipe_objects(), 2)
        self.assertEqual([r.full_url.rsplit('/',1)[-1] for r in requests if r.get_method()=='DELETE'][-2:], ['malformed','malformed'])
