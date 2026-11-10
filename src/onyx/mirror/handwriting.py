"""Bounded, optional access to the bundled Apple on-device transcriber."""
from __future__ import annotations

import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
import unicodedata

TIMEOUT = 60
MAX_OUTPUT = 64 * 1024


def helper_path() -> Path | None:
    override = os.environ.get("ONYX_HANDWRITING_HELPER")
    if override is not None:
        path = Path(override)
        return path if path.is_absolute() else None
    if getattr(sys, "frozen", False):
        # Frozen service: Contents/Resources/Server/onyx-server.
        for parent in Path(sys.executable).parents:
            if parent.name == "Contents":
                return parent / "Helpers" / "onyx-handwriting"
    return None


def transcribe(png: bytes) -> str | None:
    """Failure is always a missing reading, never a failed inbox import."""
    process = None
    try:
        helper = helper_path()
        if helper is None or not png or len(png) > 8 * 1024 * 1024:
            return None
        process = subprocess.Popen([str(helper)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + TIMEOUT
        output = bytearray()
        sent = 0
        with selectors.DefaultSelector() as selector:
            for stream, event in ((process.stdin, selectors.EVENT_WRITE), (process.stdout, selectors.EVENT_READ)):
                os.set_blocking(stream.fileno(), False)
                selector.register(stream, event)
            while selector.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                for key, _ in selector.select(remaining):
                    if key.fileobj is process.stdin:
                        try:
                            sent += os.write(key.fd, png[sent:sent + 65536])
                        except BrokenPipeError:
                            return None
                        if sent == len(png):
                            selector.unregister(process.stdin)
                            process.stdin.close()
                    else:
                        chunk = os.read(key.fd, min(65536, MAX_OUTPUT + 1 - len(output)))
                        output.extend(chunk)
                        if len(output) > MAX_OUTPUT:
                            return None
                        if not chunk:
                            selector.unregister(process.stdout)
            if process.wait(timeout=max(0, deadline - time.monotonic())) != 0:
                return None
        text = output.decode("utf-8")
        text = "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C")).strip()
        return text or None
    except Exception:
        return None
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()
