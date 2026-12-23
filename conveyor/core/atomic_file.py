"""Atomic text writes for shared state files.

A temp file in the target directory plus ``os.replace`` keeps a reader from
seeing a half-written file. The temp name carries the pid and a random suffix,
so concurrent writers never publish each other's temp file.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path


def write_text_atomic(
    path: Path,
    text: str,
    *,
    mode: int | None = None,
    fsync: bool = False,
) -> None:
    """Write ``text`` to ``path`` atomically. The caller creates the directory."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    # Let the umask narrow a new file; mkstemp's fixed 0600 would not.
    fd = os.open(tmp, flags, 0o666 if mode is None else mode)
    try:
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1  # fdopen owns the descriptor from here
            handle.write(text)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd != -1:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
