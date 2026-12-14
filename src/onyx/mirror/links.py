"""Credential-free links to pages in the last successfully published, sealed index."""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from urllib.parse import urlsplit

from .crypto import inflate_raw
from .errors import MirrorNotConfigured


def configured_base(data_dir: Path, secrets) -> str:
    """A separate public link host can change without re-pairing the private mirror."""
    path = data_dir / "artifact-links.toml"
    if path.exists():
        try:
            base = tomllib.loads(path.read_text(encoding="utf-8"))["base_url"]
        except (OSError, ValueError, KeyError):
            raise MirrorNotConfigured("artifact-links.toml needs a valid base_url") from None
    else:
        base = secrets.get("worker_url")
    if not isinstance(base, str) or not base:
        raise MirrorNotConfigured("configure an artifact link host or the phone mirror first")
    return "https://" + link_host(base)


def link_host(base: str) -> str:
    url = urlsplit(base)
    if (url.scheme != "https" or not url.hostname or url.username or url.password or url.port
            or url.path not in ("", "/") or url.query or url.fragment
            or not re.fullmatch(r"[a-zA-Z0-9.-]+", url.hostname)):
        raise MirrorNotConfigured("artifact links need an https mirror host without a path or credentials")
    return url.hostname


def page_link(base: str, blob: bytes, keys, path: str) -> str:
    host = link_host(base)
    index = json.loads(inflate_raw(keys.open_blob(keys.ident("index"), blob)))
    if index.get("v") != 1:
        raise MirrorNotConfigured("unsupported mirror index")
    page = next((p for p in index["pages"] if p["path"] == path), None)
    if page is None or not re.fullmatch(r"[a-f0-9]{64}", page.get("id", "")):
        raise MirrorNotConfigured("page is not in the published mirror; publish it first and use its exact mirror path")
    return f"https://{host}/open/{page['id']}"


def page_path(blob: bytes, keys, page_id: str) -> str | None:
    """The mirror path ("Artifacts/guide/index.html") of the published page ``page_id`` names, or None."""
    if not re.fullmatch(r"[a-f0-9]{64}", page_id or ""):
        return None
    index = json.loads(inflate_raw(keys.open_blob(keys.ident("index"), blob)))
    if index.get("v") != 1:
        raise MirrorNotConfigured("unsupported mirror index")
    page = next((p for p in index["pages"] if p.get("id") == page_id), None)
    return page["path"] if page else None


def local_file(roots: dict[str, Path], mirror_path: str) -> Path | None:
    """The file on this Mac that a mirror path names: its root, by name, then the rest, kept inside that root."""
    name, _, rel = mirror_path.partition("/")
    root = roots.get(name)
    parts = rel.split("/")
    # Lexical, as the vault names it: an Artifacts entry is often a link to a file in a repo elsewhere.
    if root is None or not rel or any(part in ("", ".", "..") for part in parts):
        return None
    target = root.joinpath(*parts)
    return target if target.is_file() else None


def resolve_open_link(data_dir: Path, secrets, roots: dict[str, Path], page_id: str) -> Path | None:
    """What an ``onyx://artifact/<id>`` link opens on this Mac: the local file of that page in the last
    published index, or None when the mirror is off, unpublished, or the page is gone."""
    from . import secrets as keychain
    from .crypto import Keys
    from .publish import sealed_index_path
    from .store import R2Store

    master = secrets.get(keychain.MASTER_KEY)
    if not master:
        return None
    blob_path = sealed_index_path(data_dir, R2Store.from_secrets(secrets).destination)
    if not blob_path.is_file():
        return None
    path = page_path(blob_path.read_bytes(), Keys.from_b64url(master), page_id)
    return local_file(roots, path) if path else None
