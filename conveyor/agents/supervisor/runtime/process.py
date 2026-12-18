from __future__ import annotations

import ctypes
import errno
import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Durable cross-platform process identity (macOS XNU libproc + Linux /proc)
# ---------------------------------------------------------------------------

_DARWIN_PROC_PIDTBSDINFO = 3
_DARWIN_SZOMB = 5
_DARWIN_LIB: Any = None
_DARWIN_LIB_LOCK = threading.Lock()
_CACHED_BOOT_ID: str | None = None


class _DarwinTimeval(ctypes.Structure):
    _fields_ = [
        ("tv_sec", ctypes.c_long),
        ("tv_usec", ctypes.c_int32),
        ("_pad", ctypes.c_int32),
    ]


class _DarwinProcBsdInfo(ctypes.Structure):
    _fields_ = [
        ("pbi_flags", ctypes.c_uint32),
        ("pbi_status", ctypes.c_uint32),
        ("pbi_xstatus", ctypes.c_uint32),
        ("pbi_pid", ctypes.c_uint32),
        ("pbi_ppid", ctypes.c_uint32),
        ("pbi_uid", ctypes.c_uint32),
        ("pbi_gid", ctypes.c_uint32),
        ("pbi_ruid", ctypes.c_uint32),
        ("pbi_rgid", ctypes.c_uint32),
        ("pbi_svuid", ctypes.c_uint32),
        ("pbi_svgid", ctypes.c_uint32),
        ("rfu_1", ctypes.c_uint32),
        ("pbi_comm", ctypes.c_char * 16),
        ("pbi_name", ctypes.c_char * 32),
        ("pbi_nfiles", ctypes.c_uint32),
        ("pbi_pgid", ctypes.c_uint32),
        ("pbi_pjobc", ctypes.c_uint32),
        ("e_tdev", ctypes.c_uint32),
        ("e_tpgid", ctypes.c_uint32),
        ("pbi_nice", ctypes.c_int32),
        ("pbi_start_tvsec", ctypes.c_uint64),
        ("pbi_start_tvusec", ctypes.c_uint64),
    ]


def _darwin_lib() -> Any:
    global _DARWIN_LIB
    if sys.platform != "darwin":
        return None
    if _DARWIN_LIB is not None:
        return _DARWIN_LIB
    with _DARWIN_LIB_LOCK:
        if _DARWIN_LIB is not None:
            return _DARWIN_LIB
        lib = ctypes.CDLL("/usr/lib/libSystem.dylib", use_errno=True)
        lib.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        lib.sysctlbyname.restype = ctypes.c_int
        lib.proc_pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        lib.proc_pidinfo.restype = ctypes.c_int
        _DARWIN_LIB = lib
        return lib


def _boot_id() -> str:
    """Return kernel boot identity on Linux (/proc boot_id) or macOS (kern.boottime)."""
    global _CACHED_BOOT_ID
    if _CACHED_BOOT_ID:
        return _CACHED_BOOT_ID
    if Path("/proc/sys/kernel/random/boot_id").is_file():
        try:
            raw = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip()
            if raw:
                _CACHED_BOOT_ID = f"linux-{raw}"
                return _CACHED_BOOT_ID
        except OSError:
            pass
    if sys.platform == "darwin":
        try:
            lib = _darwin_lib()
            if lib is not None:
                tv = _DarwinTimeval()
                sz = ctypes.c_size_t(ctypes.sizeof(tv))
                rc = lib.sysctlbyname(b"kern.boottime", ctypes.byref(tv), ctypes.byref(sz), None, 0)
                if rc == 0 and tv.tv_sec > 0:
                    _CACHED_BOOT_ID = f"darwin-{tv.tv_sec}.{tv.tv_usec}"
                    return _CACHED_BOOT_ID
        except Exception:
            pass
    return ""


def _inspect_pid_kernel(pid: int) -> tuple[str, dict[str, Any]]:
    """Query kernel metadata for ``pid``.

    Returns ``("alive", {...})``, ``("zombie", {...})``, ``("dead", {})``,
    or ``("unknown", {"reason": ...})``. Never relies on bare PID equality.
    """
    try:
        pid_i = int(pid)
    except (TypeError, ValueError):
        return "unknown", {"reason": "invalid_pid"}
    if pid_i <= 0:
        return "unknown", {"reason": "non_positive_pid"}

    boot = _boot_id()
    if Path("/proc").is_dir() and boot.startswith("linux-"):
        stat_path = Path(f"/proc/{pid_i}/stat")
        proc_dir = Path(f"/proc/{pid_i}")
        try:
            st = proc_dir.stat()
            raw = stat_path.read_text(encoding="utf-8")
            rparen = raw.rfind(") ")
            if rparen < 0:
                return "unknown", {"reason": "malformed_proc_stat"}
            fields = raw[rparen + 2:].split()
            if len(fields) <= 19:
                return "unknown", {"reason": "short_proc_stat"}
            proc_state = fields[0]
            start_ticks = int(fields[19])
            pgrp = int(fields[2])
            ident = f"{boot}:{st.st_uid}:{start_ticks}"
            kind = "zombie" if proc_state in ("Z", "X", "x") else "alive"
            return kind, {"identity": ident, "uid": st.st_uid, "pgid": pgrp}
        except FileNotFoundError:
            return "dead", {}
        except PermissionError:
            return "unknown", {"reason": "eperm"}
        except (OSError, ValueError, IndexError):
            return "unknown", {"reason": "proc_read_error"}

    if sys.platform == "darwin" and boot.startswith("darwin-"):
        lib = _darwin_lib()
        if lib is None:
            return "unknown", {"reason": "darwin_lib_unavailable"}
        info = _DarwinProcBsdInfo()
        ctypes.set_errno(0)
        ret = lib.proc_pidinfo(
            pid_i, _DARWIN_PROC_PIDTBSDINFO, 0, ctypes.byref(info), ctypes.sizeof(info)
        )
        err = ctypes.get_errno()
        if ret == ctypes.sizeof(info) and int(info.pbi_pid) == pid_i:
            if int(info.pbi_status) == _DARWIN_SZOMB or (
                info.pbi_start_tvsec == 0 and info.pbi_start_tvusec == 0
            ):
                return "zombie", {"uid": int(info.pbi_uid), "pgid": int(info.pbi_pgid)}
            ident = f"{boot}:{int(info.pbi_uid)}:{int(info.pbi_start_tvsec)}.{int(info.pbi_start_tvusec)}"
            return "alive", {
                "identity": ident,
                "uid": int(info.pbi_uid),
                "pgid": int(info.pbi_pgid),
            }
        if err == errno.ESRCH:
            try:
                os.kill(pid_i, 0)
            except ProcessLookupError:
                return "dead", {}
            except PermissionError:
                return "unknown", {"reason": "eperm"}
            except OSError:
                return "unknown", {"reason": "kill0_error"}
            # Kernel has PID entry (e.g., zombie not readable via TBSDINFO).
            return "zombie", {}
        if err == errno.EPERM:
            return "unknown", {"reason": "eperm"}
        return "unknown", {"reason": f"proc_pidinfo_errno_{err}"}

    return "unknown", {"reason": "unsupported_platform"}


def _process_identity(pid: int | None) -> str | None:
    """Return durable ``<boot>:<uid>:<start>`` identity for a live PID, or None."""
    if not pid:
        return None
    kind, data = _inspect_pid_kernel(int(pid))
    if kind == "alive":
        ident = data.get("identity")
        return str(ident) if ident else None
    return None


def _parse_identity_parts(identity: str | None) -> tuple[str, str] | None:
    """Validate durable identity string; rejects empty or bare PID/PGID values."""
    if not isinstance(identity, str):
        return None
    raw = identity.strip()
    if not raw or ":" not in raw:
        return None
    parts = raw.split(":")
    if len(parts) == 3:
        boot_part, uid_part, start_part = parts
        if not boot_part or not uid_part.isdigit() or not start_part:
            return None
        if not (boot_part.startswith("linux-") or boot_part.startswith("darwin-")):
            return None
        return boot_part, f"{uid_part}:{start_part}"
    if len(parts) == 2:
        # Back-compat for 2-part Linux <boot_uuid>:<start_ticks> rows (never bare PID).
        boot_part, start_part = parts
        if len(boot_part) >= 16 and "-" in boot_part and start_part.isdigit():
            return f"linux-{boot_part}", start_part
    return None


def _identity_boot_mismatch(identity: str) -> bool:
    """True only when a valid recorded identity provably comes from another boot."""
    parsed = _parse_identity_parts(identity)
    current = _boot_id()
    if parsed is None or not current:
        return False
    recorded_boot, _ = parsed
    return recorded_boot != current


def _verify_process_identity(pid: int | None, expected_identity: str | None) -> bool | None:
    """Verify whether ``pid`` is currently running as ``expected_identity``.

    Returns:
      - ``True``: ``pid`` is alive right now with the exact durable identity.
      - ``False``: provably NOT that process (different boot, PID gone/zombie,
        or PID recycled to a different process start timestamp/UID).
      - ``None``: liveness/identity cannot be verified (missing/invalid recorded
        identity, EPERM, or unsupported platform).
    """
    parsed = _parse_identity_parts(expected_identity)
    if parsed is None:
        return None
    if _identity_boot_mismatch(str(expected_identity)):
        return False
    if not pid or int(pid) <= 0:
        return None
    kind, data = _inspect_pid_kernel(int(pid))
    if kind in ("dead", "zombie"):
        return False
    if kind == "alive":
        live_ident = str(data.get("identity") or "")
        if not live_ident:
            return None
        if live_ident == str(expected_identity).strip():
            return True
        # Legacy 2-part Linux comparison if needed
        live_parsed = _parse_identity_parts(live_ident)
        if live_parsed and parsed[0] == live_parsed[0] and ":" not in parsed[1]:
            if live_parsed[1].endswith(f":{parsed[1]}"):
                return True
        return False
    return None


def _pgid_alive(pgid: int | None) -> bool | None:
    """True/False/None for a recorded process group; False is provable only
    when the OS reports the group is gone entirely."""
    if not pgid or int(pgid) <= 0:
        return None
    try:
        os.killpg(int(pgid), 0)
        return True
    except ProcessLookupError:
        return False
    except (PermissionError, OSError, ValueError):
        return None


def _writer_liveness(
    writer_pid: int | None,
    writer_pgid: int | None,
    writer_identity: str | None,
    writer_status: str | None = None,
) -> str:
    """Classify lock writer status as 'none', 'dead', 'alive', 'spawning', or 'unknown'.

    Only 'none' and 'dead' allow releasing or taking over a worktree lock.
    """
    if str(writer_status or "").strip() == "spawning":
        return "spawning"
    if not writer_pgid and not writer_pid:
        return "none"
    ident = str(writer_identity or "").strip()
    if ident and _identity_boot_mismatch(ident):
        return "dead"
    pg_state = _pgid_alive(writer_pgid) if writer_pgid else None
    if writer_pgid and pg_state is False:
        if not writer_pid:
            return "dead"
        pid_kind, _ = _inspect_pid_kernel(int(writer_pid))
        if pid_kind in ("dead", "zombie"):
            return "dead"
        if ident and _verify_process_identity(writer_pid, ident) is False:
            return "dead"
    if ident and writer_pid:
        match = _verify_process_identity(writer_pid, ident)
        if match is True:
            return "alive"
        if match is False:
            pid_kind, _ = _inspect_pid_kernel(int(writer_pid))
            # If the session-leader PID was already recycled to a new live process,
            # POSIX guarantees the previous process group with that ID had emptied.
            if pid_kind == "alive" and (not writer_pgid or int(writer_pgid) == int(writer_pid)):
                return "dead"
            if pg_state is False:
                return "dead"
            if pg_state is True:
                return "alive"
            return "unknown"
    if pg_state is True:
        return "unknown" if not ident else "alive"
    return "unknown"


def runtime_owner_id(role: str = "agent-supervisor") -> str:
    inherited = os.getenv("CONVEYOR_RUNTIME_OWNER_ID")
    if inherited:
        return str(inherited)
    return f"{role or os.getenv('CONVEYOR_PROCESS_ROLE', 'agent-supervisor')}:{os.uname().nodename}:{os.getpid()}"


def _reap_direct_children_in_pgid(target_pgid: int) -> None:
    if target_pgid <= 0:
        return
    while True:
        try:
            pid_r, _ = os.waitpid(-target_pgid, os.WNOHANG)
        except (ChildProcessError, OSError):
            break
        if pid_r <= 0:
            break


def kill_process_group(
    pgid: int | None,
    *,
    graceful: bool = True,
    grace_seconds: float = 0.25,
    reap_children: bool = False,
) -> bool:
    """SIGTERM then SIGKILL a verified process group; returns True when signalled."""
    if not pgid or int(pgid) <= 0:
        return False
    target_pgid = int(pgid)
    signalled = False
    if graceful:
        try:
            os.killpg(target_pgid, signal.SIGTERM)
            try:
                os.killpg(target_pgid, signal.SIGCONT)
            except OSError:
                pass
            signalled = True
        except ProcessLookupError:
            if reap_children:
                _reap_direct_children_in_pgid(target_pgid)
            return False
        except (PermissionError, OSError):
            pass
        deadline = time.monotonic() + max(0.0, grace_seconds)
        while time.monotonic() < deadline:
            if reap_children:
                _reap_direct_children_in_pgid(target_pgid)
            if _pgid_alive(target_pgid) is False:
                return signalled
            time.sleep(0.02)
    try:
        os.killpg(target_pgid, signal.SIGKILL)
        signalled = True
    except ProcessLookupError:
        if reap_children:
            _reap_direct_children_in_pgid(target_pgid)
        return signalled
    except (PermissionError, OSError):
        pass
    deadline = time.monotonic() + min(0.5, max(0.05, grace_seconds))
    while time.monotonic() < deadline:
        if reap_children:
            _reap_direct_children_in_pgid(target_pgid)
        if _pgid_alive(target_pgid) is False:
            break
        time.sleep(0.02)
    if reap_children:
        _reap_direct_children_in_pgid(target_pgid)
    return signalled
