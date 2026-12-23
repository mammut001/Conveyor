from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol

from .models import (
    SupervisorStateError,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Content fingerprint: tracked changes AND untracked files
# ---------------------------------------------------------------------------

MAX_HASH_FILE_BYTES = 512 * 1024 * 1024
_HASH_CHUNK_BYTES = 256 * 1024
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX_GIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_valid_sha256_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_SHA256_RE.match(value))


def _is_valid_git_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_GIT_SHA_RE.match(value))


def _run_git_bytes(wt_root: Path, *args: str, timeout: int = 60) -> bytes:
    try:
        r = subprocess.run(
            ["git", "-C", str(wt_root), "-c", "core.quotePath=false", *args],
            capture_output=True,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise SupervisorStateError(
            f"git {args[0] if args else 'command'} failed for target identity: {exc}"
        ) from exc
    if r.returncode != 0:
        detail = (r.stderr or b"").decode("utf-8", "replace").strip()[:300]
        raise SupervisorStateError(
            f"git {args[0] if args else 'command'} failed for target identity"
            + (f": {detail}" if detail else f" (exit {r.returncode})")
        )
    return r.stdout or b""


def _hash_regular_file_no_follow(full_bytes: bytes) -> tuple[int, int, str]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(full_bytes, flags)
    except OSError as exc:
        raise SupervisorStateError(f"cannot read worktree file for target identity: {exc}") from exc
    try:
        try:
            fst = os.fstat(fd)
        except OSError as exc:
            raise SupervisorStateError(f"cannot fstat worktree file: {exc}") from exc
        if not stat.S_ISREG(fst.st_mode):
            raise SupervisorStateError("worktree path is not a regular file when opened")
        if fst.st_size > MAX_HASH_FILE_BYTES:
            raise SupervisorStateError(
                f"worktree file exceeds maximum hash size ({fst.st_size} > {MAX_HASH_FILE_BYTES} bytes)"
            )
        hasher = hashlib.sha256()
        total = 0
        while True:
            try:
                chunk = os.read(fd, _HASH_CHUNK_BYTES)
            except OSError as exc:
                raise SupervisorStateError(f"read error while hashing worktree file: {exc}") from exc
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_HASH_FILE_BYTES:
                raise SupervisorStateError(
                    f"worktree file grew past maximum hash size ({total} > {MAX_HASH_FILE_BYTES} bytes)"
                )
            hasher.update(chunk)
        return stat.S_IMODE(fst.st_mode), total, hasher.hexdigest()
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _validate_internal_symlink(wt_root: Path, wt_root_bytes: bytes,
                               leaf_bytes: bytes, link_target: bytes) -> None:
    if not link_target:
        raise SupervisorStateError("empty symlink target in worktree")
    if os.path.isabs(link_target):
        raise SupervisorStateError("external absolute symlink rejected in worktree")
    lexical_target = os.path.normpath(os.path.join(os.path.dirname(leaf_bytes), link_target))
    if not (lexical_target == wt_root_bytes or lexical_target.startswith(wt_root_bytes + b"/")):
        raise SupervisorStateError("external relative symlink traversal rejected in worktree")
    try:
        resolved_target = Path(os.fsdecode(lexical_target)).resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SupervisorStateError(f"cannot validate symlink target in worktree: {exc}") from exc
    if resolved_target != wt_root and wt_root not in resolved_target.parents:
        raise SupervisorStateError("external chained symlink traversal rejected in worktree")


def _snapshot_worktree_entry(wt_root: Path, wt_root_bytes: bytes, rel_path_bytes: bytes,
                             *, allow_missing: bool, _depth: int = 0) -> dict[str, Any]:
    if _depth > 16:
        raise SupervisorStateError("nested directory depth exceeded during target identity snapshot")
    clean_rel = rel_path_bytes.rstrip(b"/")
    if not clean_rel or clean_rel.startswith(b"/") or b"\x00" in clean_rel:
        raise SupervisorStateError("invalid relative path in target identity snapshot")
    segments = clean_rel.split(b"/")
    if any(seg in (b"", b".", b"..") for seg in segments):
        raise SupervisorStateError("invalid path segment in target identity snapshot")

    cur = wt_root_bytes
    for seg in segments[:-1]:
        cur = os.path.join(cur, seg)
        try:
            pst = os.lstat(cur)
        except FileNotFoundError:
            if allow_missing:
                return {"kind": "missing"}
            raise SupervisorStateError("untracked parent directory missing during target identity snapshot")
        except OSError as exc:
            raise SupervisorStateError(f"cannot lstat worktree parent directory: {exc}") from exc
        if stat.S_ISLNK(pst.st_mode):
            raise SupervisorStateError("symlink directory traversal rejected in worktree")
        if not stat.S_ISDIR(pst.st_mode):
            if allow_missing:
                return {"kind": "blocked_by_non_dir", "parent_mode": stat.S_IMODE(pst.st_mode)}
            raise SupervisorStateError("non-directory parent encountered in worktree")

    leaf_bytes = os.path.join(wt_root_bytes, clean_rel)
    try:
        lst = os.lstat(leaf_bytes)
    except FileNotFoundError:
        if allow_missing:
            return {"kind": "missing"}
        raise SupervisorStateError("untracked file missing during target identity snapshot")
    except OSError as exc:
        raise SupervisorStateError(f"cannot lstat worktree path: {exc}") from exc

    if stat.S_ISLNK(lst.st_mode):
        try:
            link_target = os.readlink(leaf_bytes)
        except OSError as exc:
            raise SupervisorStateError(f"cannot read symlink metadata in worktree: {exc}") from exc
        _validate_internal_symlink(wt_root, wt_root_bytes, leaf_bytes, link_target)
        return {
            "kind": "symlink",
            "mode": stat.S_IMODE(lst.st_mode),
            "link_sha256": _sha256(link_target),
        }

    if stat.S_ISREG(lst.st_mode):
        mode, size, digest = _hash_regular_file_no_follow(leaf_bytes)
        return {"kind": "file", "mode": mode, "size": size, "sha256": digest}

    if stat.S_ISDIR(lst.st_mode):
        dir_path = Path(os.fsdecode(leaf_bytes))
        if (dir_path / ".git").exists():
            sub_identity = target_identity(str(dir_path))
            return {
                "kind": "gitlink",
                "sha": sub_identity["sha"],
                "fingerprint": sub_identity["fingerprint"],
            }
        children: list[list[Any]] = []
        try:
            with os.scandir(leaf_bytes) as it:
                names = sorted(entry.name for entry in it)
        except OSError as exc:
            raise SupervisorStateError(f"cannot scan directory in worktree: {exc}") from exc
        for name_b in names:
            if name_b == b".git":
                continue
            child_rel = clean_rel + b"/" + name_b
            children.append([
                name_b.hex(),
                _snapshot_worktree_entry(
                    wt_root, wt_root_bytes, child_rel,
                    allow_missing=False, _depth=_depth + 1,
                ),
            ])
        return {"kind": "dir", "entries": children}

    raise SupervisorStateError("unsupported special file type in worktree")


def target_identity(worktree_path: str) -> dict[str, str]:
    """Content-bound snapshot of git worktree identity.

    Binds HEAD commit SHA, complete staged/index entries (modes, blob OIDs,
    stages, additions/deletions), actual working-tree bytes/modes/deletions for
    tracked paths, and all untracked file contents via NUL-safe git output and
    incremental SHA-256 hashing. Fails closed on git/read/symlink errors.
    """
    if not isinstance(worktree_path, (str, os.PathLike)) or not str(worktree_path).strip():
        raise SupervisorStateError("target identity requires a worktree")
    try:
        wt_root = Path(worktree_path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SupervisorStateError(f"cannot resolve worktree {worktree_path!r}: {exc}") from exc
    if not wt_root.is_dir():
        raise SupervisorStateError(f"worktree is not a directory: {worktree_path}")

    # One call prints the toplevel line, then the sha. Split on the last newline: the path may contain one.
    rev_raw = _run_git_bytes(wt_root, "rev-parse", "--show-toplevel", "--verify", "HEAD", timeout=30)
    toplevel_raw, _, head_raw = rev_raw.removesuffix(b"\n").rpartition(b"\n")
    try:
        toplevel = Path(os.fsdecode(toplevel_raw)).resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SupervisorStateError(f"cannot resolve git toplevel for {worktree_path!r}: {exc}") from exc
    if toplevel != wt_root:
        raise SupervisorStateError(f"path is not a git worktree root: {worktree_path}")

    try:
        head = head_raw.decode("ascii", "strict").strip()
    except UnicodeDecodeError as exc:
        raise SupervisorStateError(f"invalid HEAD output for {worktree_path}") from exc
    if not _is_valid_git_sha(head):
        raise SupervisorStateError(f"cannot resolve HEAD for {worktree_path}")

    stage_raw = _run_git_bytes(wt_root, "ls-files", "--stage", "-z")
    index_entries: list[list[Any]] = []
    tracked_paths: set[bytes] = set()
    for rec in stage_raw.split(b"\x00"):
        if not rec:
            continue
        if b"\t" not in rec:
            raise SupervisorStateError("malformed git ls-files --stage output")
        meta_b, path_b = rec.split(b"\t", 1)
        try:
            parts = meta_b.decode("ascii", "strict").split(" ")
            stage_num = int(parts[2]) if len(parts) == 3 else -1
        except (UnicodeDecodeError, ValueError) as exc:
            raise SupervisorStateError("invalid git ls-files --stage metadata") from exc
        if len(parts) != 3 or stage_num < 0 or not path_b:
            raise SupervisorStateError("invalid git ls-files --stage entry")
        mode_s, oid_s, _ = parts
        index_entries.append([path_b.hex(), stage_num, mode_s, oid_s])
        tracked_paths.add(path_b)
    index_entries.sort()

    diff_cached_raw = _run_git_bytes(wt_root, "diff-index", "--cached", "--name-only", "-z", "HEAD")
    for path_b in diff_cached_raw.split(b"\x00"):
        if path_b:
            tracked_paths.add(path_b)

    others_raw = _run_git_bytes(wt_root, "ls-files", "--others", "--exclude-standard", "-z")
    untracked_paths: set[bytes] = set()
    for path_b in others_raw.split(b"\x00"):
        if path_b:
            untracked_paths.add(path_b)

    wt_root_bytes = os.fsencode(wt_root)
    tracked_worktree = [
        [p.hex(), _snapshot_worktree_entry(wt_root, wt_root_bytes, p, allow_missing=True)]
        for p in sorted(tracked_paths)
    ]
    untracked_worktree = [
        [p.hex(), _snapshot_worktree_entry(wt_root, wt_root_bytes, p, allow_missing=False)]
        for p in sorted(untracked_paths)
    ]

    payload = json.dumps(
        {
            "v": 2,
            "head": head,
            "index": index_entries,
            "tracked_worktree": tracked_worktree,
            "untracked": untracked_worktree,
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    fingerprint = _sha256(payload.encode("utf-8"))
    return {"sha": head, "fingerprint": fingerprint}
