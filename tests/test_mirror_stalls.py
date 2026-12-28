"""Block a reader deterministically. No provider, network or credentials needed."""
from __future__ import annotations

import os
import threading
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from onyx import file_reads, vault
from onyx.mirror import publish as publisher
from onyx.mirror.errors import MirrorError
from tests.test_mirror import CONFIG, MirrorTestCase, RecordingStore, World, needs_extra


class ReadTests(MirrorTestCase):
    def test_stalled_reads_are_bounded_recoverable_and_private(self):
        cloud = self.base / "Library/CloudStorage/personal"
        cloud.mkdir(parents=True)
        notes = [cloud / f"private-{i}.md" for i in range(3)]
        for path in notes:
            path.write_text("# Hello\n")
        link = self.base / "via-link"
        link.symlink_to(cloud, target_is_directory=True)
        other = self.base / "local.md"
        other.write_text("Available")
        release = threading.Event()
        self.addCleanup(release.set)
        started = []

        def stall():
            started.append(True)
            release.wait(5)
            return "stale"

        with patch.object(file_reads, "READ_SECONDS", .06), self.assertLogs("onyx.file_reads") as logs:
            for path in [notes[0], link / notes[0].name, notes[1], notes[2]]:
                with self.assertRaises(file_reads.Unavailable):
                    file_reads.read(path, "document", stall)
            self.assertEqual(len(started), 2)
            self.assertEqual(file_reads.read(other, "document", other.read_text), "Available")
        self.assertNotIn("private-", str(logs.output))
        self.assertNotIn("personal", str(logs.output))
        self.assertEqual(len(logs.output), 2)
        release.set()
        deadline = time.monotonic() + 2
        while True:
            try:
                actual = file_reads.read(notes[0], "document", notes[0].read_text)
                break
            except file_reads.Unavailable:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
        self.assertEqual(actual, "# Hello\n")

    def test_unavailable_metadata_is_not_cached_as_empty(self):
        note = self.base / "note.md"
        note.write_text("# A headline\n#ready")
        with patch.object(file_reads, "read", side_effect=file_reads.Unavailable):
            self.assertEqual(vault.note_tags(note), ())
        self.assertIn("ready", vault.note_tags(note))

    def test_a_busy_publisher_does_not_trap_the_next_caller(self):
        with publisher.locked(self.data), patch.object(publisher, "LOCK_SECONDS", .03):
            with self.assertRaisesRegex(MirrorError, "still running"), publisher.locked(self.data):
                self.fail("two lock holders")
        with publisher.locked(self.data):
            pass


@needs_extra
class PublishTests(MirrorTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.base / "notes"
        self.root.mkdir()
        self.store = RecordingStore(self.base / "out")

    def sync(self, build=None, config=CONFIG):
        return publisher.publish(config=config, secrets=self.secrets, store=self.store,
                                 roots={"Notes": self.root}, markdown_css=None, data_dir=self.data, build=build)

    def pages(self):
        return {item["path"]: item for item in self.read_index(self.store)["pages"]}

    def test_one_file_stalls_while_another_publishes_and_opt_out_still_wins(self):
        slow, good = self.root / "slow.md", self.root / "good.md"
        slow.write_text("Previous")
        good.write_text("Before")
        self.sync()
        before = self.pages()
        slow.write_text("---\nmirror: false\n---\nThis must not get published.")
        good.write_text("After")
        release = threading.Event()
        self.addCleanup(release.set)
        read = Path.read_text

        def stuck(path, *args, **kwargs):
            if path == slow:
                release.wait(5)
            return read(path, *args, **kwargs)

        with patch.object(Path, "read_text", stuck), patch.object(file_reads, "READ_SECONDS", .06), \
                self.assertLogs("onyx.file_reads"):
            self.sync()
        during = self.pages()
        self.assertEqual(during["Notes/slow.md"], before["Notes/slow.md"])
        self.assertNotEqual(during["Notes/good.md"]["sha"], before["Notes/good.md"]["sha"])
        release.set()
        with patch.object(vault, "_placeholder", side_effect=lambda st: st.st_ino == slow.stat().st_ino):
            self.sync()
            self.assertEqual(self.pages()["Notes/slow.md"], before["Notes/slow.md"])
        self.sync()
        self.assertNotIn("Notes/slow.md", self.pages())

    def test_stalled_folder_retains_only_eligible_pages_and_walks_its_sibling(self):
        slow = self.root / "slow"
        slow.mkdir()
        good = self.root / "slowly"
        good.mkdir()
        for name in ("kept", "excluded"):
            (slow / f"{name}.md").write_text("Available")
        (good / "deleted.md").write_text("Delete this")
        (good / "updated.md").write_text("Before")
        self.sync()
        before = self.pages()
        (good / "updated.md").write_text("After")
        (good / "deleted.md").unlink()
        (slow / "kept.md").write_text("New content")
        release = threading.Event()
        self.addCleanup(release.set)
        scandir = os.scandir

        def stalled(path):
            if path == slow:
                release.wait(5)
            return scandir(path)

        config = replace(CONFIG, exclude=("Notes/SLOW/excluded.md",))
        with patch.object(os, "scandir", stalled), patch.object(file_reads, "READ_SECONDS", .08), \
                self.assertLogs("onyx.file_reads"):
            self.sync(config=config)
        during = self.pages()
        self.assertEqual(set(during), {"Notes/slow/kept.md", "Notes/slowly/updated.md"})
        self.assertEqual(during["Notes/slow/kept.md"], before["Notes/slow/kept.md"])
        self.assertNotEqual(during["Notes/slowly/updated.md"], before["Notes/slowly/updated.md"])
        release.set()
        self.sync(config=config)
        self.assertNotEqual(self.pages()["Notes/slow/kept.md"], before["Notes/slow/kept.md"])

    def test_offline_root_does_not_empty_an_existing_phone(self):
        (self.root / "note.md").write_text("Available")
        self.sync()
        before = self.pages()
        self.store.ops.clear()
        with patch.object(file_reads, "listing", side_effect=file_reads.Unavailable):
            with self.assertRaisesRegex(MirrorError, "nothing matched"):
                self.sync()
        self.assertEqual(self.pages(), before)
        self.assertEqual(self.store.ops, [])

    def test_unavailable_asset_keeps_the_whole_previous_page(self):
        note = self.root / "picture.md"
        note.write_text("Previous ![pic](photo.png)")
        photo = self.root / "photo.png"
        photo.write_bytes(b"Old asset")
        (self.root / "other.md").write_text("Ready")
        with patch.object(Path, "home", return_value=self.base):
            self.sync()
            before = self.read_index(self.store)
            self.assertEqual(len(before["assets"]), 1)
            note.write_text("Changed ![pic](photo.png)")
            photo.write_bytes(b"Changed asset")
            inode = photo.stat().st_ino
            with patch.object(vault, "_placeholder", side_effect=lambda st: st.st_ino == inode):
                self.sync()
                self.assertEqual(self.read_index(self.store), before)
            read = Path.read_bytes

            def unavailable(path):
                if path == photo:
                    raise file_reads.Unavailable()
                return read(path)

            with patch.object(Path, "read_bytes", unavailable):
                self.sync()
                self.assertEqual(self.read_index(self.store), before)
            self.sync()
            after = self.read_index(self.store)
            self.assertNotEqual(after["assets"], before["assets"])
            self.assertNotEqual(after["pages"], before["pages"])

    def test_expired_scan_cannot_write_after_next_publisher(self):
        (self.root / "note.md").write_text("Original")
        self.sync()
        original = self.pages()
        self.store.ops.clear()
        blocked, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)
        old = World()
        old.page("Notes/note.md", "Stale")

        def stuck(**kwargs):
            blocked.set()
            release.wait(5)
            try:
                return old.build(**kwargs)
            finally:
                finished.set()

        with patch.object(publisher, "SCAN_SECONDS", .08):
            with self.assertRaisesRegex(MirrorError, "vault scan timed out"):
                self.sync(stuck)
        self.assertTrue(blocked.is_set())
        self.assertEqual(self.store.ops, [])
        self.assertEqual(self.pages(), original)
        (self.root / "note.md").write_text("Later")
        self.sync()
        after = self.pages()
        self.assertNotEqual(original, after)
        release.set()
        self.assertTrue(finished.wait(2))
        self.assertEqual(self.pages(), after)
