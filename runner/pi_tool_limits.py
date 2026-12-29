"""How long one shell or search call of a pi job may run before the job is stopped."""
from __future__ import annotations

import math
import os
import re
import shlex
from typing import Any

from runner.types import Job, JobMode

# Seconds; see tool_time_limit. A test may set them.
TOOL_LIMIT_SEARCH_SECONDS = 180.0
TOOL_LIMIT_DEFAULT_SECONDS = 900.0
TOOL_DECLARED_CEILING_SECONDS = 1800.0
TOOL_TIMEOUT_GRACE_SECONDS = 15.0
LIMITED_TOOLS = frozenset({"bash", "grep", "find"})
# Commands that make a bash call a search (short limit, RUN mode only).
SEARCH_COMMANDS = frozenset({"grep", "egrep", "fgrep", "rg", "find", "ag", "ack", "du"})
# Commands a search may be piped with and still count as a search.
_HARMLESS_COMMANDS = frozenset({
    "cd", "ls", "cat", "head", "tail", "sort", "uniq", "wc", "cut", "tr", "awk", "sed",
    "echo", "printf", "date", "pwd", "true", "test",
})
_FIND_ACTIONS = frozenset({"-delete", "-exec", "-execdir", "-ok", "-okdir"})
_SHELL_OPERATOR_CHARS = frozenset("();<>|&")
# Shell syntax the word split cannot follow: the call gets the normal limit.
_SHELL_UNSURE = ("<<", "`", "$(", "<(", ">(", "\n", "\r")
_COMMAND_PREFIXES = frozenset({"sudo", "time", "nice", "nohup", "xargs", "env", "command", "exec"})
_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_LS_RECURSIVE = re.compile(r"-[A-Za-z]*R[A-Za-z]*|--recursive")


def declared_timeout(args: Any) -> float | None:
    """The bash ``timeout`` argument as seconds; numeric strings count (pi converts them)."""
    raw = args.get("timeout") if isinstance(args, dict) else None
    if isinstance(raw, str):
        try:
            raw = float(raw.strip())
        except ValueError:
            return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, (int, float))
        or not math.isfinite(raw)
        or raw <= 0
    ):
        return None
    return float(raw)


def simple_commands(command: str) -> list[list[str]] | None:
    """The words of each simple command in a shell line, redirections dropped.

    None when the line has syntax this split does not follow (heredocs,
    substitutions, newlines, unbalanced quotes).
    """
    if any(mark in command for mark in _SHELL_UNSURE):
        return None
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        return None
    commands: list[list[str]] = [[]]
    skip_target = False
    for token in tokens:
        if skip_target:
            skip_target = False
        elif set(token) <= _SHELL_OPERATOR_CHARS:
            if "<" in token or ">" in token:
                skip_target = True
            else:
                commands.append([])
        else:
            commands[-1].append(token)
    return commands


def is_search_command(command: str) -> bool:
    """True when a shell line is a search (grep, rg, find, du, ls -R) and nothing else.

    Every other simple command must be a harmless reader; anything unknown,
    a find that deletes or runs commands, or unclear syntax means not a search.
    """
    commands = simple_commands(command)
    if commands is None:
        return False
    found = False
    for words in commands:
        while words and (words[0] in _COMMAND_PREFIXES or _ENV_ASSIGNMENT.match(words[0])):
            words = words[1:]
        if not words:
            continue
        name = os.path.basename(words[0])
        if name == "find" and any(word in _FIND_ACTIONS for word in words[1:]):
            return False
        if name in SEARCH_COMMANDS or (name == "ls" and any(_LS_RECURSIVE.fullmatch(word) for word in words[1:])):
            found = True
        elif name not in _HARMLESS_COMMANDS:
            return False
    return found


def tool_time_limit(job: Job, tool_name: str, args: Any) -> float:
    """Seconds one shell or search tool call may run before the job is stopped.

    A declared ``timeout`` wins, with a grace so pi's own kill fires first.
    Without one, searches get the short limit and every other call the default,
    so downloads, installs, clones and builds are not cut at three minutes.
    """
    declared = declared_timeout(args)
    if declared is not None:
        return min(declared, TOOL_DECLARED_CEILING_SECONDS) + TOOL_TIMEOUT_GRACE_SECONDS
    if getattr(job, "destructive_confirmed", False):
        return TOOL_LIMIT_DEFAULT_SECONDS
    if tool_name in ("grep", "find"):
        return TOOL_LIMIT_SEARCH_SECONDS
    if (
        tool_name == "bash"
        and job.mode == JobMode.RUN
        and isinstance(args, dict)
        and is_search_command(str(args.get("command") or ""))
    ):
        return TOOL_LIMIT_SEARCH_SECONDS
    return TOOL_LIMIT_DEFAULT_SECONDS
