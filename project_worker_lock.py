"""Exclusive project lock shared by OCR workers and document initialization."""

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


@contextmanager
def project_worker_lock(project: Path) -> Iterator[None]:
    with (project / ".ocr-worker.lock").open("a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"\0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("The project's OCR or spelling worker is still running, "
                                   f"or its lock could not be acquired: {exc}") from exc
            try:
                yield
            finally:
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            try:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("The project's OCR or spelling worker is still running.") from exc
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
