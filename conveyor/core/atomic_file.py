"""Reading and writing text files that others may change at the same time.

Writing: a temp file in the target directory plus ``os.replace`` keeps a reader
from seeing a half-written file. The temp name carries the pid and a random
suffix, so concurrent writers never publish each other's temp file.
"""
from __future__ import annotations

import os
import uuid
from pathlib import Path
from stat import S_ISREG


def read_text_no_link(path: Path) -> str:
    """The text of ``path``, or "" when there is no such file or it is a link.

    For a file in a project folder: a repository can bring a link of that name
    which leads to a secret.
    """
    def no_link(name: str, flags: int) -> int:
        return os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK)

    try:
        with open(path, encoding="utf-8", errors="replace", opener=no_link) as handle:
            return handle.read() if S_ISREG(os.fstat(handle.fileno()).st_mode) else ""
    except OSError:
        return ""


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
