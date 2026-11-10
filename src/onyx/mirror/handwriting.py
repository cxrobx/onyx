"""Bounded, optional handwriting readers; failures never prevent filing."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import time
import tempfile
import unicodedata

from ..providers import find_claude, subscription_environment

TIMEOUT = 60
CLAUDE_TIMEOUT = 90
CLAUDE_MODEL = "claude-haiku-5-5"
PROMPT = ("Transcribe the handwriting exactly, line by line. Keep the writer's own words "
          "even if they look misspelled or unusual. Mark an unreadable word as [?]. "
          "Output only the text.")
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
    try:
        helper = helper_path()
        if helper is None or not png or len(png) > 8 * 1024 * 1024:
            return None
        output = _run([str(helper)], png, TIMEOUT)
        return clean_text(output) if output is not None else None
    except Exception:
        return None


def clean_text(text: str) -> str | None:
    # Also reject unpaired JSON surrogate escapes, which cannot be saved as UTF-8.
    text.encode("utf-8")
    text = "".join(c for c in text if c in "\n\t" or not unicodedata.category(c).startswith("C")).strip()
    return text or None


def claude_command(binary: str) -> list[str]:
    return [binary, "-p", "--model", CLAUDE_MODEL,
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--tools", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--no-session-persistence", "--safe-mode", "--disable-slash-commands",
            "--no-chrome"]


def transcribe_claude(png: bytes) -> str | None:
    try:
        if not png or len(png) > 8 * 1024 * 1024:
            return None
        binary = find_claude()
        if binary is None:
            return None
        message = {"type": "user", "message": {"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png",
             "data": base64.b64encode(png).decode("ascii")}},
            {"type": "text", "text": PROMPT}]}}
        payload = (json.dumps(message) + "\n").encode("utf-8")
        with tempfile.TemporaryDirectory(prefix="onyx-handwriting-") as cwd:
            output = _run(claude_command(binary), payload, CLAUDE_TIMEOUT,
                          cwd=cwd, env=subscription_environment("claude"))
        if output is None:
            return None
        result = None
        for line in output.splitlines():
            event = json.loads(line)
            if not isinstance(event, dict):
                return None
            if event.get("is_error"):
                return None
            if event.get("type") == "result":
                if result is not None:
                    return None
                result = event
        if result is None or not isinstance(result.get("result"), str):
            return None
        return clean_text(result["result"])
    except Exception:
        return None


def _run(command, payload, timeout, **kwargs) -> str | None:
    process = None
    try:
        process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL, **kwargs)
        deadline = time.monotonic() + timeout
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
                            sent += os.write(key.fd, payload[sent:sent + 65536])
                        except BrokenPipeError:
                            return None
                        if sent == len(payload):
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
        return output.decode("utf-8")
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
