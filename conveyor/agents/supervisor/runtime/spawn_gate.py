"""Pipe-based launcher gate that holds a child before exec until its pid is recorded."""

from __future__ import annotations

import contextlib
import os
import sys
from typing import Callable

from .spawn_io import (
    _abort_launcher_gate,
    _release_launcher_gate,
)

_LAUNCHER_CODE = (
    "import os, sys\n"
    "try:\n"
    "    fd = int(sys.argv[1])\n"
    "    tok = os.read(fd, 1)\n"
    "    try:\n"
    "        os.close(fd)\n"
    "    except OSError:\n"
    "        pass\n"
    "    if tok != b'G':\n"
    "        sys.exit(125)\n"
    "    os.execvp(sys.argv[2], sys.argv[2:])\n"
    "except Exception as exc:\n"
    "    sys.stderr.write(f'launcher failed: {exc}\\n')\n"
    "    sys.stderr.flush()\n"
    "    sys.exit(127)\n"
)


class LauncherGate:
    """One-byte pipe gate between parent spawn and child execvp."""

    def __init__(
        self,
        read_fd: int | None,
        write_fd: int | None,
        *,
        release_fn: Callable[[int | None], None] | None = None,
        abort_fn: Callable[[int | None], None] | None = None,
    ) -> None:
        self._r = read_fd
        self._w = write_fd
        self._release_fn = _release_launcher_gate if release_fn is None else release_fn
        self._abort_fn = _abort_launcher_gate if abort_fn is None else abort_fn

    @classmethod
    def open(
        cls,
        *,
        release_fn: Callable[[int | None], None] | None = None,
        abort_fn: Callable[[int | None], None] | None = None,
    ) -> LauncherGate:
        try:
            read_fd, write_fd = os.pipe()
        except Exception:
            return cls(None, None, release_fn=release_fn, abort_fn=abort_fn)
        return cls(read_fd, write_fd, release_fn=release_fn, abort_fn=abort_fn)

    @property
    def pass_fds(self) -> tuple[int, ...]:
        return (self._r,) if self._r is not None else ()

    def wrap(self, cmd: list[str]) -> list[str]:
        if self._r is None:
            return cmd
        return [sys.executable, "-c", _LAUNCHER_CODE, str(self._r), *cmd]

    def close_read(self) -> None:
        if self._r is not None:
            fd = self._r
            self._r = None
            with contextlib.suppress(OSError):
                os.close(fd)

    def release(self) -> None:
        if self._w is not None:
            fd = self._w
            # Clear _w only after release_fn returns so finally's abort() closes
            # the write end if a patched helper raises before closing it.
            self._release_fn(fd)
            self._w = None

    def abort(self) -> None:
        if self._w is not None:
            fd = self._w
            self._w = None
            self._abort_fn(fd)
