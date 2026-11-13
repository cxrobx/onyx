"""Handwritten imports. Called only under the publisher/wipe lock.

A capture creates a new note. A later revision of the same phone note (v2) may
replace only the note and attachments this journal records filing for it, and
only while they are unchanged since; otherwise it is filed as a new note.

No phone string becomes a path except the phone folder name, and only after
`sanitize_folder` reduces it to one ordinary name (or none); otherwise only a
verified HMAC id and a parsed date do.
The build-cut journal deliberately has no prepared reservations: an interrupted
unrecorded commit leaves a conflicting attachment directory for local review.
It is never reused and can never cause a second note for that capture.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import unicodedata
import uuid
import zlib
from datetime import datetime, timedelta
from pathlib import Path

from .handwriting import transcribe, transcribe_claude, CLAUDE_MODEL
from .crypto import b64url_encode
from .errors import MirrorCryptoError, StoreError
from .store import ID_RE, MAX_INBOX_BODY, InboxTooLarge

MIB = 1024 * 1024
FREE_FLOOR = 1024 * MIB
MAX_PLAIN = 7 * MIB
FIELDS = {"v", "kind", "capture_id", "created_at", "capture_utc_offset_minutes", "ocr_text", "png", "drawing"}
# v2 is a revision of a phone library note: the same capture_id, a revision
# number and the phone folder's name. Both travel only inside the sealed payload.
FIELDS_V2 = FIELDS | {"revision", "folder"}
MAX_REVISION = 1_000_000
MAX_FOLDER_BYTES = 255
NOTE_NAME_RE = re.compile(r"\d{4}-\d\d-\d\d \d{4}(?: \(\d{1,6}\))?\.md")


def upload_name(capture, revision=1):
    """The HMAC name of one upload: revision 1 keeps Inbox v1's name."""
    return "inbox:" + capture if revision == 1 else f"inbox:{capture}:{revision}"


def sanitize_folder(name):
    """One vault folder name under Inbox/Handwritten, or "" for Handwritten itself.

    Anything that is not plainly a single ordinary name falls back to "":
    separators, control or format characters, a leading dot, dot names, a name
    that would collide with the shared Attachments folder, or an oversize name.
    """
    if not isinstance(name, str):
        return ""
    name = unicodedata.normalize("NFC", name).strip()
    if (not name or name.startswith((".", "~")) or name.casefold() == "attachments"
            or len(name.encode("utf-8")) > MAX_FOLDER_BYTES
            or any(c in "/\\:" or unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp") for c in name)):
        return ""
    return name


class Invalid(ValueError):
    """Invalid remote bytes, distinct from retryable local/transport errors."""


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Invalid("schema")
        out[k] = v
    return out


def _binary(value, maximum):
    if not isinstance(value, str) or len(value) > (maximum * 4 + 2) // 3 or not re.fullmatch(r"[A-Za-z0-9_-]*", value):
        raise Invalid("schema")
    try:
        raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except ValueError:
        raise Invalid("schema") from None
    if len(raw) > maximum or b64url_encode(raw) != value:
        raise Invalid("schema")
    return raw


def validate_png(raw):
    """Validate chunks/CRCs and the entire bounded scanline stream, including Adam7.

    At most 64 KiB is inflated at once; no pixel buffer or external image helper.
    """
    def bad():
        raise Invalid("png")
    if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        bad()
    pos, packed = 8, bytearray()
    previous = None
    saw_idat = False
    palette = None
    while pos < len(raw):
        if pos + 12 > len(raw):
            bad()
        n = int.from_bytes(raw[pos:pos+4], "big")
        kind, body = raw[pos+4:pos+8], raw[pos+8:pos+8+n]
        if pos + n + 12 > len(raw) or not re.fullmatch(b"[A-Za-z]{4}", kind) or kind[2] & 32:
            bad()
        crc = int.from_bytes(raw[pos+8+n:pos+12+n], "big")
        if zlib.crc32(kind + body) & 0xffffffff != crc:
            bad()
        if (previous is None and kind != b"IHDR"
                or kind == b"IHDR" and previous is not None
                or kind == b"PLTE" and palette is not None):
            bad()
        if kind == b"PLTE":
            if saw_idat or not n or n % 3 or n > 768:
                bad()
            palette = n // 3
        if kind == b"IDAT":
            if saw_idat and previous != b"IDAT":
                bad()
            saw_idat = True
            packed.extend(body)
        if not kind[0] & 32 and kind not in (b"IHDR", b"PLTE", b"IDAT", b"IEND"):
            bad()
        previous = kind
        pos += n + 12
        if kind == b"IHDR":
            if n != 13:
                bad()
            w, h, depth, color, comp, filt, interlace = struct.unpack(">IIBBBBB", body)
            depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if (not 0 < w <= 3072 or not 0 < h <= 3072 or w*h > 8_000_000
                    or depth not in depths.get(color, ()) or comp or filt or interlace not in (0, 1)):
                bad()
        if kind == b"IEND":
            if n or pos != len(raw):
                bad()
            break
    if previous != b"IEND" or not saw_idat:
        bad()
    if color == 3 and (palette is None or palette > 2**depth) or color in (0, 4) and palette is not None:
        bad()
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color]
    passes = [(0, 0, 1, 1)] if interlace == 0 else [(0,0,8,8),(4,0,8,8),(0,4,4,8),(2,0,4,4),(0,2,2,4),(1,0,2,2),(0,1,1,2)]
    rows = []
    for x, y, dx, dy in passes:
        pw, ph = max(0, (w-x+dx-1)//dx), max(0, (h-y+dy-1)//dy)
        if pw and ph:
            rows.extend([1 + (pw*channels*depth+7)//8] * ph)
    expected, total, row, offset = sum(rows), 0, 0, 0
    decoder = zlib.decompressobj()
    pending = bytes(packed)
    try:
        while pending:
            out = decoder.decompress(pending, 65536)
            pending = decoder.unconsumed_tail
            total += len(out)
            if total > expected:
                bad()
            i = 0
            while i < len(out):
                if row >= len(rows) or offset == 0 and out[i] > 4:
                    bad()
                step = min(len(out)-i, rows[row]-offset)
                i += step
                offset += step
                if offset == rows[row]:
                    row, offset = row+1, 0
        if total != expected or not decoder.eof or decoder.unused_data:
            bad()
    except zlib.error:
        bad()


def validate(plaintext, id, keys):
    if len(plaintext) > MAX_PLAIN:
        raise Invalid("size")
    try:
        obj = json.loads(plaintext.decode("utf-8"), object_pairs_hook=_pairs,
                         parse_constant=lambda _: (_ for _ in ()).throw(Invalid("schema")))
        if not isinstance(obj, dict) or type(obj.get("v")) is not int:
            raise Invalid("schema")
        if set(obj) != {1: FIELDS, 2: FIELDS_V2}.get(obj["v"]) or obj["kind"] != "handwritten":
            raise Invalid("schema")
        revision = 1
        if obj["v"] == 2:
            revision, folder = obj["revision"], obj["folder"]
            if (type(revision) is not int or not 1 <= revision <= MAX_REVISION
                    or not isinstance(folder, str) or len(folder.encode("utf-8")) > 4 * MAX_FOLDER_BYTES):
                raise Invalid("schema")
        capture = obj["capture_id"]
        if not isinstance(capture, str) or str(uuid.UUID(capture)) != capture:
            raise Invalid("schema")
        if keys.ident(upload_name(capture, revision)) != id:
            raise Invalid("hmac")
        when = obj["created_at"]
        if not isinstance(when, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", when):
            raise Invalid("schema")
        parsed = datetime.strptime(when, "%Y-%m-%dT%H:%M:%SZ")
        offset = obj["capture_utc_offset_minutes"]
        if type(offset) is not int or not -840 <= offset <= 840:
            raise Invalid("schema")
        local = parsed + timedelta(minutes=offset)
        ocr = obj["ocr_text"]
        if not isinstance(ocr, str) or len(ocr.encode("utf-8")) > 64*1024:
            raise Invalid("schema")
        png, drawing = _binary(obj["png"], 4*MIB), _binary(obj["drawing"], MIB)
        validate_png(png)
        return obj, local, png, drawing
    except Invalid:
        raise
    except (ValueError, TypeError, KeyError, UnicodeError, OverflowError, RecursionError):
        raise Invalid("schema") from None


class SafeTree:
    """Open directory chain; all writes use handles, with identity checks around each step.

    A renamed directory handle cannot redirect a write through a substituted link.
    Full chain checks also stop subsequent writes when a root/ancestor is moved.
    """
    def __init__(self, root):
        self.handles = []
        self.edges = []
        self.files = []
        self.outputs = []
        root = Path(os.path.abspath(root))
        try:
            self.handles.append(os.open("/", os.O_RDONLY | os.O_DIRECTORY))
            for name in root.parts[1:]:
                self.descend(name, create=False)
        except BaseException:
            self.close()
            raise

    def check(self):
        for parent, name, child in self.edges:
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
            current = os.fstat(child)
            if not stat.S_ISDIR(before.st_mode) or (before.st_dev, before.st_ino) != (current.st_dev, current.st_ino):
                raise OSError("inbox directory changed")

    @property
    def fd(self):
        return self.handles[-1]

    def descend(self, name, *, create=True, exclusive=False):
        self.check()
        if create:
            try:
                os.mkdir(name, mode=0o700, dir_fd=self.fd)
            except FileExistsError:
                if exclusive:
                    raise
        before = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        if not stat.S_ISDIR(before.st_mode):
            raise OSError("inbox linked directory refused")
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.fd)
        opened = os.fstat(child)
        if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
            os.close(child)
            raise OSError("inbox directory changed")
        self.edges.append((self.fd, name, child))
        self.handles.append(child)
        self.check()

    @staticmethod
    def identity(info):
        return info.st_dev, info.st_ino

    def remember(self, parent, name, info):
        self.outputs.append((parent, name, self.identity(info)))

    def rollback(self):
        # Pinned parents still reach our files if an ancestor has moved. Never
        # delete a replacement that no longer has the identity we created.
        for parent, name, identity in reversed(self.outputs):
            try:
                info = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if self.identity(info) == identity:
                    os.unlink(name, dir_fd=parent)
            except FileNotFoundError:
                pass
        self.outputs.clear()

    def verify_file(self, parent, name, fd, links):
        leaf = os.stat(name, dir_fd=parent, follow_symlinks=False)
        opened = os.fstat(fd)
        if (not stat.S_ISREG(leaf.st_mode) or not stat.S_ISREG(opened.st_mode)
                or leaf.st_nlink != links or opened.st_nlink != links
                or self.identity(leaf) != self.identity(opened)):
            raise OSError("inbox file changed")

    def write(self, name, body, *, retain=False):
        self.check()
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)
        self.files.append(fd)
        self.remember(self.fd, name, os.fstat(fd))
        try:
            with os.fdopen(fd, "wb", closefd=False) as f:
                self.verify_file(self.fd, name, fd, 1)
                self.check()
                f.write(body)
                f.flush()
                os.fsync(fd)
                self.check()
                self.verify_file(self.fd, name, fd, 1)
        except BaseException:
            self.rollback()
            raise
        finally:
            if not retain:
                self.files.remove(fd)
                os.close(fd)
        return fd if retain else None

    def close(self):
        for fd in self.files:
            os.close(fd)
        self.files = []
        for fd in reversed(self.handles):
            os.close(fd)
        self.handles = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


def fenced(text):
    fence = "`" * max(3, 1 + max((len(m.group()) for m in re.finditer(r"`+", text)), default=0))
    return fence + "\n" + text + "\n" + fence


def read_handwriting(png, engine):
    if engine == "claude":
        reading = transcribe_claude(png)
        if reading is not None:
            return reading, CLAUDE_MODEL
    if engine in ("claude", "on-device"):
        return transcribe(png), "apple-on-device"
    return None, None


def markdown(obj, local, id, model_text=None, transcribed_by="apple-on-device"):
    # Fenced blocks are not inline tokens: the viewer's _bare_urls and vault
    # extensions skip them. Outsize every backtick run so OCR cannot close it.
    ocr = obj["ocr_text"]
    literal = fenced(ocr)
    date = f"{local.year:04d}-{local.month:02d}-{local.day:02d} {local.hour:02d}{local.minute:02d}"
    revision = obj.get("revision", 1)
    text = (f"---\nonyx_inbox_id: {id}\n" + (f"onyx_revision: {revision}\n" if revision > 1 else "")
            + f"created_at: {obj['created_at']}\n"
            f"capture_utc_offset_minutes: {obj['capture_utc_offset_minutes']}\n---\n\n# {date}\n\n"
            f"![Handwritten page](Attachments/{id}/page.png)\n\n"
            f"[Original drawing](Attachments/{id}/page.drawing)\n\n## OCR\n\n"
            + (literal if ocr else "No text recognized.") + "\n")
    if model_text:
        text = text.replace("\n---\n", f"\ntranscribed_by: {transcribed_by}\n---\n", 1)
        text = text.replace("\n## OCR\n", "\n## Text\n\n" + fenced(model_text) + "\n\n## OCR (phone)\n", 1)
    return date, text.encode("utf-8")


def _sha(body):
    return hashlib.sha256(body).hexdigest()


class _Stale(Exception):
    """The recorded note is no longer the one the Mac wrote: never write over it."""


def _note_folder(tree, folder, *, create=True):
    tree.descend("Inbox", create=create)
    tree.descend("Handwritten", create=create)
    if folder:
        tree.descend(folder, create=create)
    return tree.fd


def file_capture(root, id, validated, *, handwriting="off", stable=None, prior=None):
    """File one validated upload; returns the journal record of where its note now lives.

    Without a usable `prior` record this creates a new note exactly as Inbox v1
    did, inside the payload's sanitized folder. With one, a newer revision
    replaces that note and its two attachments in place, and moves them together
    when the folder changed. An older or equal revision changes nothing. A note
    edited, moved or removed in the vault is kept as it is; the revision becomes
    a new note beside it.
    """
    obj, local, png, drawing = validated
    revision = obj.get("revision", 1)
    folder = sanitize_folder(obj.get("folder", ""))
    stable = stable or id
    if prior is not None and revision <= prior["rev"]:
        return prior  # a late older revision never undoes a newer one
    reading, engine = read_handwriting(png, handwriting)
    if prior is not None:
        try:
            return _update(root, validated, prior, folder, reading, engine)
        except _Stale:
            pass
    # Revision 1 keeps v1's attachment name; any other new note gets its upload's
    # own id, so it can never meet an earlier revision's directory.
    return _create(root, validated, folder, stable if revision == 1 else id, reading, engine)


def _create(root, validated, folder, attach, reading, engine):
    obj, local, png, drawing = validated
    date, md = markdown(obj, local, attach, reading, engine)
    with SafeTree(root) as tree:
        note_fd = _note_folder(tree, folder)
        tree.descend("Attachments")
        tree.descend(attach, exclusive=True)  # never appropriate a foreign/partial directory
        try:
            tree.write("page.png", png)
            tree.write("page.drawing", drawing)
            # Retain the actual staged inode until publication is verified.
            staged = tree.write("note.part", md, retain=True)
            for n in range(1, 100001):
                name = date + (f" ({n})" if n > 1 else "") + ".md"
                tree.check()
                tree.verify_file(tree.fd, "note.part", staged, 1)
                try:
                    os.link("note.part", name, src_dir_fd=tree.fd, dst_dir_fd=note_fd, follow_symlinks=False)
                except FileExistsError:
                    info = os.stat(name, dir_fd=note_fd, follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise OSError("inbox linked target refused")
                    continue
                # Even a substituted source must have its newly published link
                # removed on failure, without following a symlink to its target.
                tree.remember(note_fd, name, os.stat(name, dir_fd=note_fd, follow_symlinks=False))
                tree.verify_file(note_fd, name, staged, 2)
                tree.verify_file(tree.fd, "note.part", staged, 2)
                os.unlink("note.part", dir_fd=tree.fd)
                tree.check()
                tree.verify_file(note_fd, name, staged, 1)
                return {"folder": folder, "name": name, "attach": attach, "sha": _sha(md),
                        "rev": obj.get("revision", 1)}
            raise OSError("inbox minute exhausted")
        except BaseException:
            tree.rollback()
            raise


def _replaceable(dir_fd, name):
    """An existing target must be a plain, singly linked file; a missing one is fine."""
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise OSError("inbox linked target refused")


def _update(root, validated, prior, folder, reading, engine):
    obj, local, png, drawing = validated
    attach = prior["attach"]
    date, md = markdown(obj, local, attach, reading, engine)
    with SafeTree(root) as tree:
        try:
            note_fd = _note_folder(tree, prior["folder"], create=False)
            original, identity = _read_safe(tree, prior["name"], MIB)
            if _sha(original) != prior["sha"]:
                raise _Stale()
            tree.descend("Attachments", create=False)
            tree.descend(attach, create=False)
        except (OSError, ValueError):
            # Missing, replaced or linked: the new note is filed with every create check.
            raise _Stale() from None
        attachments_fd, attach_fd = tree.handles[-2], tree.fd
        token = uuid.uuid4().hex
        try:
            # Stage all three files first, so the replacement itself is three renames.
            staged = [(name, tree.write(f".{name}-{token}.tmp", body, retain=True))
                      for name, body in (("page.png", png), ("page.drawing", drawing), ("note.md", md))]
            current, info = _read_safe(tree, prior["name"], MIB, dir_fd=note_fd)
            if (current != original or SafeTree.identity(info) != SafeTree.identity(identity)
                    or info.st_mtime_ns != identity.st_mtime_ns):
                raise OSError("inbox note changed")
            for name, fd in staged:
                tmp = f".{name}-{token}.tmp"
                target_fd, target = (note_fd, prior["name"]) if name == "note.md" else (attach_fd, name)
                tree.check()
                tree.verify_file(attach_fd, tmp, fd, 1)
                _replaceable(target_fd, target)
                os.replace(tmp, target, src_dir_fd=attach_fd, dst_dir_fd=target_fd)
                tree.verify_file(target_fd, target, fd, 1)
            os.fsync(attach_fd)
            os.fsync(note_fd)
        except BaseException:
            tree.rollback()
            raise
        name, where = prior["name"], prior["folder"]
        if folder != where:
            try:
                name, where = _move(root, tree, note_fd, attachments_fd, attach, name, date, folder), folder
            except OSError:
                pass  # updated where it is; the next revision tries the move again
    return {"folder": where, "name": name, "attach": attach, "sha": _sha(md), "rev": obj.get("revision", 1)}


def _move(root, tree, old_fd, old_attachments_fd, attach, old_name, date, folder):
    """Carry a note and its attachment directory to another folder; never over anything."""
    with SafeTree(root) as target:
        new_fd = _note_folder(target, folder)
        target.descend("Attachments")
        new_attachments_fd = target.fd
        try:
            os.stat(attach, dir_fd=new_attachments_fd, follow_symlinks=False)
            raise OSError("inbox attachment conflict")
        except FileNotFoundError:
            pass
        tree.check()
        target.check()
        os.rename(attach, attach, src_dir_fd=old_attachments_fd, dst_dir_fd=new_attachments_fd)
        try:
            for n in range(1, 100001):
                name = date + (f" ({n})" if n > 1 else "") + ".md"
                try:
                    os.link(old_name, name, src_dir_fd=old_fd, dst_dir_fd=new_fd, follow_symlinks=False)
                except FileExistsError:
                    continue
                moved = os.stat(name, dir_fd=new_fd, follow_symlinks=False)
                left = os.stat(old_name, dir_fd=old_fd, follow_symlinks=False)
                if (not stat.S_ISREG(moved.st_mode) or moved.st_nlink != 2
                        or SafeTree.identity(moved) != SafeTree.identity(left)):
                    os.unlink(name, dir_fd=new_fd)
                    raise OSError("inbox note changed")
                os.unlink(old_name, dir_fd=old_fd)
                os.fsync(new_fd)
                os.fsync(old_fd)
                os.fsync(new_attachments_fd)
                os.fsync(old_attachments_fd)
                return name
            raise OSError("inbox minute exhausted")
        except BaseException:
            os.rename(attach, attach, src_dir_fd=new_attachments_fd, dst_dir_fd=old_attachments_fd)
            raise


class Journal:
    """One private, atomic JSON journal: ids/hashes/status and where each phone
    note was filed; never payloads."""
    def __init__(self, data_dir):
        self.tree = SafeTree(data_dir)
        try:
            self.tree.descend("mirror")
            self.state = {"v": 1, "records": {}, "cursors": {}}
            try:
                fd = os.open("inbox.json", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=self.tree.fd)
            except FileNotFoundError:
                return
            with os.fdopen(fd, "r", encoding="utf-8") as f:
                if os.fstat(f.fileno()).st_nlink != 1:
                    raise OSError("inbox journal linked")
                self.state = json.load(f, object_pairs_hook=_pairs)
            if (not isinstance(self.state, dict) or self.state.get("v") != 1
                    or set(self.state) not in ({"v", "records", "cursors"}, {"v", "records", "cursors", "notes"})
                    or not isinstance(self.state["records"], dict) or not isinstance(self.state["cursors"], dict)
                    or not isinstance(self.state.get("notes", {}), dict)):
                raise ValueError()
            for key, row in self.state.get("notes", {}).items():
                # Where each phone note was filed: local paths, never note bodies.
                if (not ID_RE.fullmatch(key) or not isinstance(row, dict)
                        or set(row) != {"folder", "name", "attach", "sha", "rev"}
                        or not isinstance(row["folder"], str) or sanitize_folder(row["folder"]) != row["folder"]
                        or not isinstance(row["name"], str) or not NOTE_NAME_RE.fullmatch(row["name"])
                        or not isinstance(row["attach"], str) or not ID_RE.fullmatch(row["attach"])
                        or not isinstance(row["sha"], str) or not ID_RE.fullmatch(row["sha"])
                        or type(row["rev"]) is not int or not 1 <= row["rev"] <= MAX_REVISION):
                    raise ValueError()
            for key, row in self.state["records"].items():
                if (not ID_RE.fullmatch(key) or not isinstance(row, dict) or set(row) != {"sha", "state", "reason"}
                        or not ID_RE.fullmatch(row["sha"]) or row["state"] not in ("filed", "rejected")
                        or row["reason"] not in ("", "schema", "size", "png", "hmac", "crypto", "key")):
                    raise ValueError()
            for key, cursor in self.state["cursors"].items():
                if not ID_RE.fullmatch(key) or cursor is not None and (not isinstance(cursor, str) or len(cursor) > 4096):
                    raise ValueError()
        except BaseException:
            self.tree.close()
            raise

    def note_replaced(self, old_sha, new_sha):
        """Follow an explicit local rewrite of a note this journal placed."""
        changed = False
        for row in self.state.get("notes", {}).values():
            if row["sha"] == old_sha:
                row["sha"], changed = new_sha, True
        if changed:
            self.save()

    def save(self):
        tree = self.tree
        tmp = "inbox-" + uuid.uuid4().hex + ".tmp"
        payload = json.dumps(self.state, separators=(",", ":")).encode()
        if os.fstatvfs(tree.fd).f_bavail * os.fstatvfs(tree.fd).f_frsize < FREE_FLOOR + len(payload):
            raise OSError("inbox journal space floor")
        tree.write(tmp, payload)
        tree.check()
        try:
            info = os.stat("inbox.json", dir_fd=tree.fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("inbox journal linked")
        except FileNotFoundError:
            pass
        os.replace(tmp, "inbox.json", src_dir_fd=tree.fd, dst_dir_fd=tree.fd)
        tree.check()


def drain(*, config, store, keys, roots, data_dir, enabled=None):
    """At most 16 objects / 64 MiB, one bounded GET at a time. No exception text logged."""
    root = roots.get("Notes")
    if not config.enabled or not config.include or not config.inbox or root is None or not root.is_dir():
        return
    if min(shutil.disk_usage(root).free, shutil.disk_usage(data_dir).free) < FREE_FLOOR:
        return
    journal = Journal(data_dir)  # corruption propagates to the isolated caller; never assume empty
    try:
        namespace = hashlib.sha256((store.destination + keys.ident("inbox-journal")).encode()).hexdigest()
        cursor = journal.state["cursors"].get(namespace)
        fetched = processed = 0
        while processed < 16:
            entries, following = store.list_inbox(cursor, limit=16-processed)
            # Advance before work so a retryable poison object cannot starve later
            # pages. The next pass wraps at the end, including unprocessed entries.
            journal.state["cursors"][namespace] = following
            journal.save()
            for entry in entries:
                if enabled is not None and not enabled():
                    return
                if min(shutil.disk_usage(root).free, shutil.disk_usage(data_dir).free) < FREE_FLOOR + 8*MIB:
                    return
                processed += 1
                id = entry.key[3:]
                record = hashlib.sha256((namespace + entry.key).encode()).hexdigest()
                reason, digest, blob = "", "", None
                if not ID_RE.fullmatch(id):
                    reason = "key"
                elif not 28 <= entry.size <= MAX_INBOX_BODY:
                    reason = "size"
                else:
                    if fetched + MAX_INBOX_BODY + 1 > 64*MIB:
                        return
                    try:
                        blob = store.get_inbox(id, limit=MAX_INBOX_BODY)
                    except InboxTooLarge:
                        fetched += MAX_INBOX_BODY + 1
                        reason = "size"
                    except (StoreError, OSError):
                        fetched += MAX_INBOX_BODY + 1  # a failed read may already have consumed its allowance
                        continue  # remote object retained; another entry may still file
                    else:
                        fetched += len(blob)
                        digest = hashlib.sha256(blob).hexdigest()
                if not digest:
                    digest = hashlib.sha256(f"{entry.size}:{entry.etag}".encode()).hexdigest()
                if record in journal.state["records"]:
                    try:
                        store.delete_inbox(entry.key)  # replay/conflicting blob never files again
                    except (StoreError, OSError):
                        pass  # keep tombstone; retry deletion next cycle
                    continue
                if not reason:
                    try:
                        if not 28 <= len(blob) <= MAX_INBOX_BODY:
                            raise Invalid("size")
                        validated = validate(keys.open_blob(id, blob), id, keys)
                    except MirrorCryptoError:
                        reason = "crypto"
                    except Invalid as exc:
                        reason = str(exc)
                    else:
                        stable = keys.ident(upload_name(validated[0]["capture_id"]))
                        notes = journal.state.setdefault("notes", {})
                        note_key = hashlib.sha256((namespace + stable).encode()).hexdigest()
                        try:
                            notes[note_key] = file_capture(root, id, validated, handwriting=config.handwriting,
                                                           stable=stable, prior=notes.get(note_key))
                        except OSError:
                            continue  # partial/foreign paths require review; never overwrite
                journal.state["records"][record] = {"sha": digest, "state": "rejected" if reason else "filed", "reason": reason}
                journal.save()  # attachments → complete md → fsynced journal → remote delete
                try:
                    store.delete_inbox(entry.key)
                except (StoreError, OSError):
                    pass  # one undeletable entry must not starve the rest
            cursor = following
            journal.state["cursors"][namespace] = cursor
            journal.save()
            if not following or not entries:
                break
    finally:
        journal.tree.close()


def _read_safe(tree, name, limit, dir_fd=None):
    dir_fd = tree.fd if dir_fd is None else dir_fd
    tree.check()
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    try:
        tree.verify_file(dir_fd, name, fd, 1)
        with os.fdopen(fd, "rb", closefd=False) as f:
            body = f.read(limit + 1)
        if len(body) > limit:
            raise ValueError("inbox file too large")
        tree.check()
        tree.verify_file(dir_fd, name, fd, 1)
        return body, os.fstat(fd)
    finally:
        os.close(fd)


def retext(root, note, *, engine="claude", on_replaced=None):
    """Explicit local rewrite. Caller holds publisher state.lock; never follows links.

    `on_replaced(old_sha, new_sha)` lets the caller keep the import journal's
    record of the note current, so a later phone revision still updates it.
    """
    folder = Path(os.path.abspath(root)) / "Inbox" / "Handwritten"
    note = Path(os.path.abspath(note))
    inside = note.parent == folder or (note.parent.parent == folder
                                       and sanitize_folder(note.parent.name) == note.parent.name)
    if not inside or note.suffix != ".md":
        raise ValueError("note must be inside Inbox/Handwritten or one of its folders")
    with SafeTree(note.parent) as tree:
        original, identity = _read_safe(tree, note.name, MIB)
        text = original.decode("utf-8")
        front = re.match(r"\A---\n(.*?)\n---\n", text, re.S)
        if front is None:
            raise ValueError("missing inbox frontmatter")
        ids = re.findall(r"^onyx_inbox_id: (.*)$", front[1], re.M)
        if len(ids) != 1 or not ID_RE.fullmatch(ids[0]):
            raise ValueError("invalid inbox id")
        id = ids[0]
        # Only headings outside literal fences delimit generated sections.
        headings, offset, fence = {}, front.end(), None
        for line in text[front.end():].splitlines(keepends=True):
            if fence is not None:
                if line.rstrip("\n") == fence:
                    fence = None
            elif re.fullmatch(r"`{3,}\n?", line):
                fence = line.rstrip("\n")
            elif line in ("## Text\n", "## OCR\n", "## OCR (phone)\n"):
                key = line.strip()
                if key in headings:
                    raise ValueError("ambiguous inbox sections")
                headings[key] = offset
            offset += len(line)
        ocr_positions = [headings[k] for k in ("## OCR", "## OCR (phone)") if k in headings]
        if len(ocr_positions) != 1 or fence is not None:
            raise ValueError("invalid inbox sections")
        ocr = ocr_positions[0]
        start = headings.get("## Text", ocr)
        if start > ocr:
            raise ValueError("invalid inbox sections")
        phone = text[ocr:].replace("## OCR\n", "## OCR (phone)\n", 1)
        note_fd = tree.fd
        tree.descend("Attachments", create=False)
        tree.descend(id, create=False)
        png, _ = _read_safe(tree, "page.png", 4 * MIB)
        validate_png(png)
        reading, transcribed_by = read_handwriting(png, engine)
        if reading is None:
            return False
        prefix = text[:start]
        # Preserve all other frontmatter, including user-added fields.
        metadata = re.sub(r"(?m)^transcribed_by:.*(?:\n|$)", "", front[1]).rstrip("\n")
        prefix = "---\n" + metadata + f"\ntranscribed_by: {transcribed_by}\n---\n" + prefix[front.end():]
        updated = (prefix + "## Text\n\n" + fenced(reading) + "\n\n" + phone).encode("utf-8")
        tree.check()
        # Return to the pinned note directory without reopening any path component.
        tree.handles.pop()
        os.close(tree.edges.pop()[2])
        tree.handles.pop()
        os.close(tree.edges.pop()[2])
        tmp = ".retext-" + uuid.uuid4().hex + ".tmp"
        try:
            staged = tree.write(tmp, updated, retain=True)
            current, info = _read_safe(tree, note.name, MIB)
            if (current != original or SafeTree.identity(info) != SafeTree.identity(identity)
                    or info.st_mtime_ns != identity.st_mtime_ns):
                raise OSError("inbox note changed")
            tree.check()
            tree.verify_file(note_fd, tmp, staged, 1)
            os.replace(tmp, note.name, src_dir_fd=note_fd, dst_dir_fd=note_fd)
            tree.verify_file(note_fd, note.name, staged, 1)
            os.fsync(note_fd)
            tree.check()
        except BaseException:
            tree.rollback()
            raise
        if on_replaced is not None:
            on_replaced(_sha(original), _sha(updated))
        return True
