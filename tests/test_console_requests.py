"""The web console reaches the server through web/src/http, and nowhere else."""
from __future__ import annotations

from pathlib import Path
import re
import unittest

SRC = Path(__file__).resolve().parents[1] / "web" / "src"

# Known only to web/src/http, with what the rest of the console uses instead.
PRIVATE = (
    (re.compile(r"\bfetch\("), "a request: use send() or request() from http/request"),
    (re.compile(r"\bBearer\b"), "the access token's header: use send() or request() from http/request"),
    (re.compile(r"""\bbody:.*\bJSON\.stringify\(|\bbody: ?['"`]\s*[\[{]"""), "a JSON body written by hand: pass `json:` instead"),
    (re.compile(r"\.error === 'string'"), "what an error reply says: use replyProblem() or problemIn() from http/request"),
    (re.compile(r"conveyor-token"), "where the access token is stored: use http/token"),
)

# PR 350 is changing these two files. Convert them after it is merged; this list may only get shorter.
NOT_CONVERTED = {"components/ConversationList.tsx", "ux/Shell.tsx"}

IMPORT = re.compile(r"""\b(?:from|import)\s*\(?\s*['"](\.{1,2}/[^'"\n]+)['"]""")


def _sources() -> dict[str, str]:
    return {
        path.relative_to(SRC).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(SRC.rglob("*.ts*"))
    }


def _violations(text: str) -> list[str]:
    return [
        f"line {number}: {what}"
        for number, line in enumerate(text.splitlines(), 1)
        for pattern, what in PRIVATE if pattern.search(line)
    ]


def _imports(name: str, text: str, names: set[str]) -> set[str]:
    """The console's own modules that `name` imports. Style sheets and images do not count."""
    found = set()
    for target in IMPORT.findall(text):
        base = (SRC / name).parent.joinpath(target).resolve()
        choices = [base, *(base.with_name(base.name + end) for end in (".ts", ".tsx")),
                   base / "index.ts", base / "index.tsx"]
        for choice in choices:
            if choice.is_relative_to(SRC) and choice.relative_to(SRC).as_posix() in names:
                found.add(choice.relative_to(SRC).as_posix())
                break
        else:
            if not base.is_file():
                raise AssertionError(f"{name}: cannot find {target}")
    return found


def _cycle(graph: dict[str, set[str]]) -> list[str]:
    """One chain of imports that ends where it began, or an empty list."""
    done: set[str] = set()
    path: list[str] = []

    def visit(name: str) -> list[str]:
        if name in path:
            return [*path[path.index(name):], name]
        if name in done:
            return []
        path.append(name)
        for target in sorted(graph[name]):
            if found := visit(target):
                return found
        path.pop()
        done.add(name)
        return []

    for name in sorted(graph):
        if found := visit(name):
            return found
    return []


class ConsoleRequestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sources = _sources()
        self.assertGreater(len(self.sources), 100, "the console's sources were not found")
        self.graph = {name: _imports(name, text, set(self.sources)) for name, text in self.sources.items()}

    def test_only_the_http_folder_talks_to_the_server(self):
        problems = [
            f"{name} {problem}"
            for name, text in self.sources.items()
            if not name.startswith("http/") and name not in NOT_CONVERTED
            for problem in _violations(text)
        ]
        self.assertEqual(problems, [])

    def test_the_list_of_exceptions_has_no_converted_file(self):
        done = [name for name in sorted(NOT_CONVERTED) if not _violations(self.sources.get(name, ""))]
        self.assertEqual(done, [], "converted: remove from NOT_CONVERTED")

    def test_the_http_folder_depends_on_no_page(self):
        outside = [
            f"{name} imports {target}"
            for name, targets in self.graph.items() if name.startswith("http/")
            for target in sorted(targets) if not target.startswith("http/")
        ]
        self.assertEqual(outside, [])

    def test_no_module_imports_itself_through_others(self):
        self.assertEqual(" -> ".join(_cycle(self.graph)), "")

    def test_the_checks_see_what_they_look_for(self):
        for line in (
            "const res = await fetch('/api/x')",
            "window.fetch(path)",
            "headers: { Authorization: `Bearer ${token}` },",
            "  body: JSON.stringify({ a: 1 }),",
            "  body: draft === undefined ? undefined : JSON.stringify(draft),",
            "{ method: 'POST', body: '{}' }",
            "const text = typeof body.error === 'string' ? body.error : ''",
            "sessionStorage.removeItem('conveyor-token')",
        ):
            self.assertEqual(len(_violations(line)), 1, line)
        for line in ("void fetchRoutines(); prefetch(); JSON.stringify(draft)", "title: '标题', body: '正文',", "body: recording,"):
            self.assertEqual(_violations(line), [], line)
        names = set(self.sources)
        for line in ("import { a } from './request'", "import './request'", "void import('./request')",
                     "export { a } from './request'", "import type { A } from './request'"):
            self.assertEqual(_imports("http/token.ts", line, names), {"http/request.ts"}, line)
        self.assertEqual(_cycle({"a": {"b"}, "b": {"c"}, "c": {"b"}}), ["b", "c", "b"])
        self.assertEqual(_cycle({"a": {"b", "c"}, "b": {"c"}, "c": set()}), [])


if __name__ == "__main__":
    unittest.main()
