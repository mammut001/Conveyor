from __future__ import annotations

import ast
import logging
import os
import subprocess

from .snapshot import (
    _is_valid_git_sha,
)
from .store import (
    _canonical_path,
)

log = logging.getLogger("agent_supervisor")

# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------

def _git_head(worktree_path: str) -> str:
    canon = _canonical_path(worktree_path)
    if not canon:
        return ""
    try:
        r = subprocess.run(["git", "-C", canon, "rev-parse", "--verify", "HEAD"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return ""
        head = (r.stdout or "").strip()
        return head if _is_valid_git_sha(head) else ""
    except Exception:
        return ""


def _get_python_outline(file_path: str) -> str:
    try:
        if os.path.getsize(file_path) > 2 * 1024 * 1024:
            return ""
        with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
            tree = ast.parse(f.read())
        outline = []
        entry_count = 0
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if entry_count >= 250:
                    break
                if isinstance(node, ast.ClassDef):
                    outline.append(f"L{node.lineno} class {node.name}")
                    entry_count += 1
                    for item in node.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if entry_count >= 250:
                                break
                            outline.append(f"  L{item.lineno} {item.name}")
                            entry_count += 1
                else:
                    outline.append(f"L{node.lineno} def {node.name}")
                    entry_count += 1
        if entry_count >= 250:
            outline.append("… (outline truncated; grep for more)")
        return "\n".join(outline)
    except Exception:
        return ""


def build_reading_guide(worktree_path: str, *, role: str) -> str:
    """Return a guide for reading files in the repository."""
    if os.environ.get("CONVEYOR_READING_GUIDE", "1") == "0":
        return ""

    canon = _canonical_path(worktree_path)
    if not canon or not os.path.exists(os.path.join(canon, ".git")):
        return ""

    try:
        r = subprocess.run(
            ["git", "-C", canon, "ls-files", "-z"],
            capture_output=True, timeout=10,
        )
        if r.returncode != 0:
            return ""

        files = [p.decode("utf-8", "replace") for p in r.stdout.split(b"\x00") if p]
        
        file_list = []
        for f in files:
            full_path = os.path.join(canon, f)
            try:
                file_list.append((f, os.path.getsize(full_path)))
            except OSError:
                continue

        # Sort by path
        file_list.sort(key=lambda x: x[0])

        guide = "Repository files (tracked, size):\n"
        
        capped = False
        if len(file_list) > 120:
            capped = True
            to_display = file_list[:120]
        else:
            to_display = file_list

        for f, size in to_display:
            size_str = "<1 KB" if size < 1024 else f"{round(size / 1024)} KB"
            marker = " LARGE" if size > 20 * 1024 else ""
            guide += f"  {f}  {size_str}{marker}\n"

        if capped:
            guide += f"  ... and {len(file_list) - 120} more files\n"

        # Outline section: only when at least one large .py file has entries.
        outline_text = ""
        outline_size = 0
        outline_capped = False
        
        for f, size in file_list:
            if size > 20 * 1024 and f.endswith(".py"):
                file_outline = _get_python_outline(os.path.join(canon, f))
                if file_outline:
                    # Need to check if adding this outline exceeds 24 KB
                    if outline_size + len(file_outline) + len(f) + 20 > 24 * 1024:
                        outline_text += f"  {f} outline: … (outline truncated; grep for more)\n"
                        outline_capped = True
                        break
                    
                    outline_text += f"  {f} outline:\n"
                    # Indent the outline lines
                    indented_outline = "\n".join([f"    {line}" for line in file_outline.splitlines()])
                    outline_text += indented_outline + "\n"
                    outline_size += len(file_outline) + len(f) + 20
        
        if outline_capped:
            outline_text += "  … (outline section truncated; grep for more)\n"
        if outline_text:
            guide += "\nOutline (large .py files, use these line numbers):\n" + outline_text

        guide += "\nReading rules:\n"
        guide += "- Use the outline line numbers with read offset/limit instead of paging through a file.\n"
        guide += "- Files over 20 KB (marked LARGE): do not read them whole. grep for the names you need first, then read only those line ranges with read offset/limit.\n"
        guide += "- Never read the same range of a file twice; keep notes instead.\n"
        guide += "- Issue independent reads/greps in the same turn.\n"

        if role == "reviewer":
            guide += "- The full candidate diff is included below; do not re-read changed files in full — read only the surrounding lines you need to verify a specific concern.\n"

        return guide

    except Exception:
        return ""


def _git_diff_stat(worktree_path: str, base_sha: str = "") -> str:
    canon = _canonical_path(worktree_path)
    if not canon:
        return ""
    ref = base_sha if _is_valid_git_sha(base_sha) else "HEAD"
    try:
        r = subprocess.run(["git", "-C", canon, "-c", "core.quotePath=false", "diff", "--stat", ref],
                           capture_output=True, text=True, timeout=30)
        return (r.stdout or "").strip()
    except Exception:
        return ""


def _git_diff(worktree_path: str, base_sha: str = "") -> str:
    """Actual diff of candidate changes from captured ``base_sha`` through BOTH
    committed and uncommitted (staged + unstaged) working-tree edits, plus
    commit log and untracked files, capped so huge diffs cannot exhaust prompts."""
    canon = _canonical_path(worktree_path)
    if not canon:
        return ""
    ref = base_sha if _is_valid_git_sha(base_sha) else "HEAD"
    try:
        sections: list[str] = []
        if _is_valid_git_sha(base_sha):
            lg = subprocess.run(
                ["git", "-C", canon, "log", "--oneline", f"{ref}..HEAD"],
                capture_output=True, text=True, timeout=30,
            )
            commits = (lg.stdout or "").strip()
            if commits:
                sections.append("--commits--\n" + commits[:8_000])
        r = subprocess.run(
            ["git", "-C", canon, "-c", "core.quotePath=false", "diff", ref],
            capture_output=True, text=True, timeout=60,
        )
        diff = r.stdout or ""
        sections.append(diff[:120_000])
        u = subprocess.run(
            ["git", "-C", canon, "-c", "core.quotePath=false", "ls-files", "--others", "--exclude-standard", "-z"],
            capture_output=True, timeout=30,
        )
        untracked = [
            p.decode("utf-8", "replace")
            for p in (u.stdout or b"").split(b"\x00")
            if p
        ]
        sections.append("--untracked--\n" + "\n".join(untracked[:200]))
        return "\n".join(sections)
    except Exception:
        return ""
