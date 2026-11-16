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
