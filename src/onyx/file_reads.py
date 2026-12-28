"""Bound waits for local file content, including the open itself.

A macOS file provider can leave open(2) asleep long after stat(2) succeeded. A
timeout cannot cancel the syscall. Keep only a small number of daemon workers,
never queue more work behind a stalled one, and discard late results. Only
read-only operations belong here.
"""

from __future__ import annotations

import logging
import os
import queue
import stat
import threading
from concurrent.futures import Future
from pathlib import Path
from typing import Callable, TypeVar

T = TypeVar("T")
READ_SECONDS = 3.0
_MAX_READERS = 8
_log = logging.getLogger(__name__)


class Unavailable(OSError):
    """Temporary failure. Do not cache an empty result for this file."""


def _cloud_domain(path: Path) -> tuple[str, ...] | None:
    # Several roots may link into one provider. A couple of stuck opens in
    # that provider must not exhaust the workers needed by the local vault.
    try:
        parts = path.resolve().parts
    except (OSError, RuntimeError):
        parts = path.parts
    for i, name in enumerate(parts):
        if i and parts[i-1] == "Library" and name in {"CloudStorage", "Mobile Documents"}:
            return parts[:i+2]
    return None


class _Readers:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.jobs = queue.SimpleQueue()
        self.slots = threading.BoundedSemaphore(_MAX_READERS)
        self.workers = self.active = 0
        self.listings: dict[tuple[int, int], Future] = {}
        self.stalled: dict[Future, tuple[tuple[int, int], tuple[str, ...] | None]] = {}

    def _run(self) -> None:
        while True:
            job = self.jobs.get()
            try:
                job()
            finally:
                # Do not keep the last document (or its traceback) in an idle worker.
                del job

    def read(self, path: Path, operation: str, load: Callable[[], T], *, directory: bool = False) -> T:
        info = path.stat()
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if not expected(info.st_mode):
            raise Unavailable("Unexpected file type")
        key = (info.st_dev, info.st_ino)
        with self.lock:
            delays = list(self.stalled.values())
        if any(other == key for other, _ in delays):
            raise Unavailable("Read still pending")
        if len(delays) == _MAX_READERS:
            # Once every slot is in a stalled syscall, don't pay a timeout per remaining page.
            raise Unavailable("File readers busy")
        if len(delays) >= 2:
            domain = _cloud_domain(path)
            if domain and sum(other == domain for _, other in delays) >= 2:
                raise Unavailable("File provider busy")
        if not self.slots.acquire(timeout=READ_SECONDS):
            raise Unavailable("File readers busy")
        result: Future[T] = Future()

        def run() -> None:
            try:
                result.set_result(load())
            except BaseException as exc:
                result.set_exception(exc)
            finally:
                with self.lock:
                    if directory:
                        self.listings.pop(key, None)
                    self.stalled.pop(result, None)
                    self.active -= 1
                self.slots.release()

        with self.lock:
            if directory and key in self.listings:
                # Sidebar requests and a sync can all hit the same sleeping folder
                # at launch. They share one open and prune their own copies below.
                self.slots.release()
                result = self.listings[key]
            else:
                try:
                    if self.active == self.workers:
                        threading.Thread(target=self._run, name="onyx-file-read", daemon=True).start()
                        self.workers += 1
                    self.jobs.put(run)
                    self.active += 1
                    if directory:
                        self.listings[key] = result
                except BaseException:
                    self.slots.release()
                    raise
        try:
            return result.result(timeout=READ_SECONDS)
        except TimeoutError:
            domain = _cloud_domain(path)
            with self.lock:
                if result.done():  # includes a TimeoutError raised by load itself
                    return result.result()
                if result in self.stalled:
                    raise Unavailable("Read still pending") from None
                self.stalled[result] = (key, domain)
            _log.warning("File read delayed (%s, %s, %.1fs)", operation,
                         "cloud provider" if domain else "local or mounted", READ_SECONDS)
            raise Unavailable("File read timed out") from None


_readers = _Readers()


def read(path: Path, operation: str, load: Callable[[], T]) -> T:
    return _readers.read(path, operation, load)


def listing(path: Path, operation: str) -> tuple[list[str], list[str]]:
    """One level only, with scandir and directory entry checks under the same deadline."""
    def scan() -> tuple[list[str], list[str]]:
        dirs, files = [], []
        with os.scandir(path) as entries:
            for entry in entries:
                try:
                    is_dir = entry.is_dir()
                except OSError:
                    is_dir = False  # just as os.walk handles an inaccessible link
                (dirs if is_dir else files).append(entry.name)
        return dirs, files

    dirs, files = _readers.read(path, operation, scan, directory=True)
    return dirs.copy(), files.copy()
