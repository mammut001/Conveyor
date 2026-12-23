"""Repository settings that would make git run a program."""
from __future__ import annotations

import os
import re
import stat
from typing import Any

from .git_read import _git, _inside, _is_sha

# --------------------------------------------------------------------------
# repository settings that would make git run a program
# --------------------------------------------------------------------------
# Threat model: the coding agent in a managed worktree is untrusted. It can
# write any file in the worktree and in the shared `.git` directory (`config`,
# files pulled in through `include.path`, `info/attributes`, …). `git diff` /
# `git status` / `git add` hand worktree content to a `filter.<x>.clean`
# program for every path whose attributes say `filter=<x>`, and `git merge`
# runs `merge.<x>.driver`. Driver names are arbitrary, so no fixed `-c`
# override can neutralise them: every owner-triggered action that touches
# worktree content (task/goal diff, merge preview, merge) first calls
# `repo_exec_risks` and refuses to go on when anything is reported.

CODE_UNSAFE_REPO_CONFIG = "unsafe_repo_config"
RISK_KIND_CONFIG = "config"
RISK_KIND_ATTRIBUTES = "attributes"

# `git config` keys whose value is handed to a shell / external program.
_EXEC_CONFIG_EXACT = frozenset({
    "core.fsmonitor",
    "core.hookspath",
    "core.sshcommand",
    "core.pager",
    "core.editor",
    "sequence.editor",
    "diff.external",
    "credential.helper",
    "gpg.program",
})
# Values that disable a feature instead of naming a program to run.
_DISABLING_VALUES = frozenset({"", "false", "0", "no", "off", "none"})
# Only the repository's own config files (and whatever they include) are
# agent-writable; system/global config belongs to the owner, and `command`
# is the `-c` overrides this module passes itself.
_REPO_CONFIG_SCOPES = frozenset({"local", "worktree"})
_GITATTRIBUTES_PATHSPEC = ":(glob)**/.gitattributes"
_ATTRIBUTE_DRIVER_RE = re.compile(r"(?:^|\s)(filter|merge|diff)\s*=\s*([^\s#]+)")
# Drivers git implements itself: naming one never starts a program unless a
# config key (which the config scan reports) attaches a command to it.
_BUILTIN_ATTRIBUTE_DRIVERS = {
    "merge": frozenset({"text", "binary", "union"}),
    "diff": frozenset({
        "ada", "bash", "bibtex", "cpp", "csharp", "css", "dts", "elixir", "fortran",
        "fountain", "golang", "html", "java", "kotlin", "markdown", "matlab", "objc",
        "pascal", "perl", "php", "python", "r", "ruby", "rust", "scheme", "tex",
    }),
}
_MAX_ATTRIBUTE_SCAN_BYTES = 256 * 1024
_MAX_ATTRIBUTE_FILES = 2000


def value_runs_commands(value: Any) -> bool:
    """False for the values that switch a program-running setting off."""
    return str(value or "").strip().lower() not in _DISABLING_VALUES


def config_key_runs_commands(key: Any) -> bool:
    """True for `core.fsmonitor`, `core.hooksPath`, `filter.<x>.clean|smudge|process`,
    `merge.<x>.driver`, `diff.<x>.textconv|command`, `gpg.<x>.program`, …

    The subsection (`<x>`) may itself contain dots, so only the first and the
    last segment are compared.
    """
    cleaned = str(key or "").strip().lower()
    if not cleaned:
        return False
    if cleaned in _EXEC_CONFIG_EXACT:
        return True
    parts = cleaned.split(".")
    if len(parts) < 3:
        return False
    section, leaf = parts[0], parts[-1]
    if section == "filter" and leaf in ("clean", "smudge", "process"):
        return True
    if section == "merge" and leaf == "driver":
        return True
    if section == "diff" and leaf in ("textconv", "command"):
        return True
    if section == "gpg" and leaf == "program":
        return True
    return False


def risky_config_entry(key: Any, value: Any) -> bool:
    """One repository config entry that can make git run a program (or pull in more config)."""
    cleaned = str(key or "").strip().lower()
    if not cleaned:
        return False
    text = str(value or "")
    section = cleaned.split(".", 1)[0]
    leaf = cleaned.rsplit(".", 1)[-1]
    if section in ("include", "includeif"):
        # Any include can bring in keys from a file the scan may not see later.
        return True
    if section == "filter":
        return True
    if cleaned == "core.attributesfile":
        return bool(text.strip())
    if section == "credential" and leaf == "helper":
        return bool(text.strip())
    if section == "pager" or cleaned == "gpg.ssh.defaultkeycommand":
        return value_runs_commands(text)
    return config_key_runs_commands(cleaned) and value_runs_commands(text)


def _repo_config_entries(settings: Any, path: str) -> list[tuple[str, str]] | None:
    """Effective repository-scope config (`include.*` followed); None when unreadable."""
    rc, out, _ = _git(
        settings, path,
        ["config", "--list", "--includes", "--show-origin", "--show-scope", "-z"],
    )
    if rc == 0:
        entries: list[tuple[str, str]] = []
        # `-z` records: <scope>\0<origin>\0<key>\n<value>\0
        parts = out.split("\0")
        i = 0
        while i + 2 < len(parts):
            scope, _origin, record = parts[i], parts[i + 1], parts[i + 2]
            i += 3
            if scope.strip().lower() not in _REPO_CONFIG_SCOPES:
                continue
            key, _sep, value = record.partition("\n")
            if key.strip():
                entries.append((key.strip(), value))
        return entries
    # git older than 2.26 has no `--show-scope`: read the repository files only.
    entries = []
    readable = False
    for scope_flag in ("--local", "--worktree"):
        rc, out, _ = _git(settings, path, ["config", scope_flag, "--list", "--includes", "-z"])
        if rc != 0:
            # `--worktree` is refused without extensions.worktreeConfig.
            continue
        readable = True
        for record in out.split("\0"):
            key, _sep, value = record.partition("\n")
            if key.strip():
                entries.append((key.strip(), value))
    return entries if readable else None


def attribute_text_has_driver(text: str) -> bool:
    """`.gitattributes`-style text naming a filter / merge / diff driver."""
    for line in str(text or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for match in _ATTRIBUTE_DRIVER_RE.finditer(stripped):
            kind = match.group(1).lower()
            value = match.group(2).strip()
            # `-diff` / `!merge` unset the attribute; they name no driver.
            if not value or value.startswith(("-", "!")):
                continue
            if value.lower() in _BUILTIN_ATTRIBUTE_DRIVERS.get(kind, frozenset()):
                continue
            return True
    return False


def _attribute_file_risky(full: str, *, follow_symlinks: bool) -> bool:
    """True when an attributes file names a driver or cannot be vetted safely.

    Never opens anything but a regular file (a FIFO would hang the read), and
    an in-tree symlink is refused outright instead of being followed.
    """
    try:
        st = os.stat(full) if follow_symlinks else os.lstat(full)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_ATTRIBUTE_SCAN_BYTES:
        return True
    try:
        with open(full, "rb") as handle:
            raw = handle.read(_MAX_ATTRIBUTE_SCAN_BYTES + 1)
    except OSError:
        return True
    if len(raw) > _MAX_ATTRIBUTE_SCAN_BYTES:
        return True
    return attribute_text_has_driver(raw.decode("utf-8", "replace"))


def _index_blob_risky(settings: Any, path: str, mode: str, sha: str) -> bool:
    """An attributes blob in the index (git falls back to it when the file is missing)."""
    if mode == "120000" or not _is_sha(sha):
        return True
    rc, out, _ = _git(settings, path, ["cat-file", "-s", sha])
    try:
        size = int(out.strip()) if rc == 0 else -1
    except ValueError:
        size = -1
    if size < 0 or size > _MAX_ATTRIBUTE_SCAN_BYTES:
        return True
    rc, out, _ = _git(settings, path, ["cat-file", "blob", sha])
    if rc != 0:
        return True
    return attribute_text_has_driver(out)


def _ls_files(settings: Any, path: str, args: list[str]) -> list[str] | None:
    rc, out, _ = _git(settings, path, ["ls-files", *args, "-z", "--", _GITATTRIBUTES_PATHSPEC])
    if rc != 0:
        return None
    return [item for item in out.split("\0") if item]


def _checkout_attribute_risks(
    settings: Any,
    checkout: str,
    *,
    label_prefix: str,
    include_untracked: bool,
) -> list[str]:
    """Every `.gitattributes` of one checkout: worktree files and index blobs."""
    unreadable = [f"{label_prefix}.gitattributes（读不出来）"]
    root = os.path.realpath(checkout)
    staged = _ls_files(settings, checkout, ["-s"])
    if staged is None:
        return unreadable
    index_entries: list[tuple[str, str, str]] = []
    for record in staged:
        meta, sep, rel = record.partition("\t")
        fields = meta.split()
        if not sep or len(fields) < 2:
            return unreadable
        index_entries.append((rel, fields[0], fields[1]))

    paths: list[str] = []
    if include_untracked:
        listed = _ls_files(settings, checkout, ["-co", "--exclude-standard"])
        if listed is None:
            return unreadable
        paths.extend(listed)
        # Ignored files still count: git reads `.gitattributes` regardless of
        # ignore rules, so an ignored one still applies to tracked neighbours.
        ignored = _ls_files(settings, checkout, ["-oi", "--exclude-standard"])
        if ignored is None:
            return unreadable
        paths.extend(ignored)
    else:
        paths.extend(rel for rel, _mode, _sha in index_entries)
        # The root file is checked even when untracked.
        paths.append(".gitattributes")
    paths = list(dict.fromkeys(paths))

    # Count each file once (a tracked file is both a path and an index entry);
    # ignored directories are included on purpose.
    if len(set(paths) | {rel for rel, _mode, _sha in index_entries}) > _MAX_ATTRIBUTE_FILES:
        return [f"{label_prefix}.gitattributes（数量太多，无法逐个检查）"]

    risks: list[str] = []
    for rel in paths:
        if not rel or os.path.basename(rel) != ".gitattributes":
            continue
        if not _inside(root, rel) or _attribute_file_risky(
            os.path.join(root, rel), follow_symlinks=False,
        ):
            risks.append(f"{label_prefix}{rel}")
    for rel, mode, sha in index_entries:
        label = f"{label_prefix}{rel}"
        if label in risks:
            continue
        if _index_blob_risky(settings, checkout, mode, sha):
            risks.append(label)
    return risks


def _git_common_dir(settings: Any, path: str) -> str:
    rc, out, _ = _git(settings, path, ["rev-parse", "--git-common-dir"])
    value = out.strip() if rc == 0 else ""
    if not value:
        return ""
    if not os.path.isabs(value):
        value = os.path.join(path, value)
    return os.path.realpath(value)


def _main_checkout_of(common_dir: str) -> str:
    """Main checkout of a non-bare repository (`<main>/.git` is the common dir)."""
    if not common_dir or os.path.basename(common_dir) != ".git":
        return ""
    main = os.path.dirname(common_dir)
    return main if os.path.isdir(main) else ""


def repo_exec_findings(
    settings: Any,
    any_path: str,
    *,
    main_checkout: str | None = None,
) -> list[tuple[str, str]]:
    """`(kind, label)` for every repository setting that could make git run a program.

    `kind` is `RISK_KIND_CONFIG` (label = the config key, as git reports it) or
    `RISK_KIND_ATTRIBUTES` (label = which attributes file). Sources:
    - effective repository config read from `any_path` (so a linked worktree's
      own `config.worktree` is included) and from the main checkout, with
      `include.*` followed;
    - every tracked, untracked or ignored `.gitattributes` in `any_path`
      (worktree file and index blob);
    - the main checkout's tracked `.gitattributes` plus its root file;
    - `<git common dir>/info/attributes`.
    Anything that cannot be read is reported too: unknown means unsafe.
    Only read-only plumbing runs here, never `diff` / `status` / `add`.
    """
    path = str(any_path)
    findings: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, label: str) -> None:
        item = (kind, label)
        if item not in seen:
            seen.add(item)
            findings.append(item)

    common_dir = _git_common_dir(settings, path)
    main = os.path.realpath(main_checkout) if main_checkout else _main_checkout_of(common_dir)
    if main and os.path.realpath(path) == main:
        main = ""

    # 1. repository config (+ includes), from the worktree and the main checkout.
    seen_keys: set[str] = set()
    for config_path in (path, main):
        if not config_path:
            continue
        entries = _repo_config_entries(settings, config_path)
        if entries is None:
            _add(RISK_KIND_CONFIG, "仓库配置（读不出来）")
            continue
        for key, value in entries:
            lowered = key.lower()
            if lowered in seen_keys or not risky_config_entry(key, value):
                continue
            seen_keys.add(lowered)
            _add(RISK_KIND_CONFIG, key)

    # 2. attributes files in the worktree (tracked, untracked and ignored).
    for label in _checkout_attribute_risks(
        settings, path, label_prefix="", include_untracked=True,
    ):
        _add(RISK_KIND_ATTRIBUTES, label)

    # 3. the main checkout's attributes files.
    if main:
        for label in _checkout_attribute_risks(
            settings, main, label_prefix="主工作目录的 ", include_untracked=False,
        ):
            _add(RISK_KIND_ATTRIBUTES, label)

    # 4. `<git common dir>/info/attributes` (shared by every worktree).
    if not common_dir:
        _add(RISK_KIND_ATTRIBUTES, ".git/info/attributes（读不出来）")
    elif _attribute_file_risky(
        os.path.join(common_dir, "info", "attributes"), follow_symlinks=True,
    ):
        _add(RISK_KIND_ATTRIBUTES, ".git/info/attributes")

    return findings


def repo_exec_risks(settings: Any, any_path: str, *, main_checkout: str | None = None) -> list[str]:
    """Labels of every repository setting that could make git run a program (see above)."""
    return [label for _kind, label in repo_exec_findings(
        settings, any_path, main_checkout=main_checkout,
    )]


def unsafe_repo_message(risks: list[str], *, action: str = "显示改动内容") -> str:
    shown = "、".join(risks[:3]) + ("等" if len(risks) > 3 else "")
    return f"这个仓库里有会自动运行程序的设置（{shown}），为了安全，暂不{action}"
