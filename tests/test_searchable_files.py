"""Which files files.read, files.search and the knowledge base may open: one rule for all three."""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from personal_tools import file_search, kb


class SearchableFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        # The folder above the project may be called anything; only what is inside it counts.
        self.base = Path(temp.name).resolve() / "private-tokens"
        self.project = self.base / "project"
        self.settings = SimpleNamespace(
            file_search_enabled=True, file_search_extensions=".md,.txt", file_search_allowed_roots=None,
            file_search_max_results=10, file_search_max_file_bytes=10_000,
            codex_workspace_root=self.project, codex_memory_root=self.base / "memory",
            kb_root=None, kb_index_path=str(self.base / "kb.sqlite"),
        )
        self.write("docs/plain.md", "ordinary needle\n如何部署这个服务\n")

    def write(self, name: str, content: str) -> Path:
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def link(self, name: str, target: Path) -> Path:
        path = self.project / name
        path.symlink_to(target)
        return path

    def read(self, path: object) -> str:
        return file_search.read_file(self.settings, str(path)).text

    def search(self, query: str) -> str:
        return file_search.search_files(self.settings, query).text

    def index(self) -> str:
        return kb.index_files(self.settings).text

    def lookup(self, query: str) -> str:
        return kb.search_kb(self.settings, query).text

    def test_a_link_does_not_open_what_it_hides(self) -> None:
        outside = self.base / "outside.md"
        outside.write_text("needle OUTSIDE\n")
        links = [
            self.link("docs/readme.md", self.write(".env", "needle INSIDE\n")),
            self.link("docs/guide.md", outside),
        ]
        self.index()
        for shown in (self.read(links[0]), self.read(links[1]), self.search("needle"), self.lookup("needle")):
            self.assertNotIn("INSIDE", shown)
            self.assertNotIn("OUTSIDE", shown)
        self.assertIn("ordinary needle", self.search("needle"))
        self.assertIn("ordinary needle", self.lookup("needle"))

    def test_a_link_to_an_ordinary_file_works(self) -> None:
        self.assertIn("ordinary needle", self.read(self.link("docs/again.md", self.project / "docs/plain.md")))

    def test_a_secret_name_is_refused_even_as_a_link_to_a_harmless_one(self) -> None:
        self.write("env/production", "INSIDE\n")
        self.write("vault/db.txt", "INSIDE\n")
        for name, target in ((".env", "env/production"), ("id_rsa", "env/production"), ("secrets", "vault")):
            link = self.link(name, self.project / target)
            asked = link / "db.txt" if name == "secrets" else link
            for path in (asked, asked.relative_to(self.project), f"docs/../{asked.relative_to(self.project)}"):
                with self.subTest(str(path)):
                    self.assertIn("拒绝访问敏感文件", self.read(path))

    def test_a_folder_inside_another_root_has_its_own_rules(self) -> None:
        self.write("private/notes/plan.md", "needle PLAN\n")
        self.assertIn("拒绝访问敏感文件", self.read("private/notes/plan.md"))
        self.settings.file_search_allowed_roots = str(self.project / "private/notes")
        self.assertIn("PLAN", self.read(self.project / "private/notes/plan.md"))
        self.assertIn("PLAN", self.search("needle"))

    def test_files_that_hold_passwords_are_refused(self) -> None:
        for name in (".npmrc", ".netrc", ".git/config", ".ssh/id_ecdsa", "SECRETS/db.txt"):
            with self.subTest(name):
                self.assertIn("拒绝访问敏感文件", self.read(self.write(name, "INSIDE\n")))
        # A Mac opens "secrets" by this name too.
        self.assertTrue(file_search._is_blocked_pattern("ſecrets/db.txt"))
        self.assertIn("ordinary", self.read(self.write(".github/ci.md", "ordinary\n")))

    def test_a_file_is_found_by_its_own_name_and_before_its_copies(self) -> None:
        self.write("docs/HANDBOOK.md", "needle HANDBOOK\n")
        self.link("Start.md", self.project / "docs/HANDBOOK.md")
        for number in range(12):
            self.write(f".claude/worktrees/{number}/docs/plain.md", "needle COPY\n")
        self.assertIn("docs/HANDBOOK.md", self.search("needle"))
        self.assertIn("docs/plain.md (", self.search("needle"))
        self.index()
        self.assertIn("HANDBOOK.md", self.lookup("HANDBOOK"))

    def test_links_in_a_circle_are_skipped(self) -> None:
        circle = self.link("docs/a.md", self.project / "docs/b.md")
        self.link("docs/b.md", self.project / "docs/a.md")
        self.assertIn("⚠️", self.read(circle))
        self.assertIn("ordinary needle", self.search("needle"))

    def test_a_path_can_be_read_as_the_search_shows_it(self) -> None:
        self.assertIn("docs/plain.md", self.search("needle"))
        self.assertIn("ordinary needle", self.read("docs/plain.md"))
        self.assertIn("文件不存在", self.read("docs/missing.md"))
        (self.base / "outside.md").write_text("OUTSIDE\n")
        self.assertIn("不在允许的搜索范围内", self.read("../outside.md"))

    def test_two_files_with_the_same_path_have_to_be_told_apart(self) -> None:
        notes = self.base / "memory/notes/docs"
        notes.mkdir(parents=True)
        (notes / "plain.md").write_text("needle NOTES\n")
        shown = self.read("docs/plain.md")
        self.assertIn(str(self.project / "docs/plain.md"), shown)
        self.assertIn(str(notes / "plain.md"), shown)
        self.assertIn("NOTES", self.read(notes / "plain.md"))

    def test_a_name_that_cannot_be_gives_a_plain_answer(self) -> None:
        for name in ("x" * 300, "a\0b", "~nobody-here/x.md"):
            for path in (name, f"{self.project}/{name}"):
                with self.subTest(path[-20:]):
                    self.assertRegex(self.read(path), "文件不存在|不在允许的搜索范围内")

    def test_installed_packages_are_not_searched(self) -> None:
        self.write("web/node_modules/pkg/README.md", "needle PACKAGE\n")
        self.assertNotIn("PACKAGE", self.search("needle"))

    def test_the_knowledge_base_folder_may_start_with_a_tilde(self) -> None:
        (self.base / "kb").mkdir()
        (self.base / "kb" / "note.md").write_text("needle NOTE\n")
        self.settings.kb_root = "~/kb"
        with patch.dict(os.environ, {"HOME": str(self.base)}):
            self.assertIn("NOTE", self.search("needle"))

    def test_the_index_forgets_files_that_are_gone(self) -> None:
        self.write("docs/old.md", "obsolete\n")
        self.assertIn("新增/更新 2 个文件, 移除 0 个", self.index())
        self.assertIn("obsolete", self.lookup("obsolete"))
        (self.project / "docs/old.md").unlink()
        self.assertIn("新增/更新 0 个文件, 移除 1 个, 跳过 1 个", self.index())
        self.assertIn("未找到", self.lookup("obsolete"))

    def test_the_knowledge_base_finds_a_word_inside_a_chinese_sentence(self) -> None:
        self.write("docs/percent.md", "这里写着 100% 完成\n")
        self.write("docs/todo.md", "部署 明天\n")
        self.write("docs/log.md", "上次的部署很顺利，花了十分钟。" * 100 + "\n" + "又一次部署\n" * 2000)
        self.settings.file_search_max_file_bytes = 100_000
        self.index()
        found = self.lookup("部署")
        # Once each: a long file does not take all the places.
        self.assertEqual([found.count(name) for name in ("todo.md", "plain.md", "log.md")], [1, 1, 1])
        self.assertIn("如何部署这个服务", found)
        self.assertIn("percent.md", self.lookup("0% 完"))
        self.assertIn("未找到", self.lookup("5% 完"))

    def test_a_question_with_a_chinese_word_is_answered_from_the_files_as_they_are(self) -> None:
        self.index()
        self.write("docs/plain.md", "如何部署这个服务：端口 9090\n")
        self.write("docs/new.md", "部署前先备份\n")
        evidence = kb.collect_evidence(self.settings, "me", "部署")
        self.assertIn("9090", evidence)
        self.assertIn("先备份", evidence)

    def test_the_index_keeps_the_files_of_a_folder_that_is_away(self) -> None:
        for disk in (self.base / "disk", self.project / "disk"):
            with self.subTest(disk.parent.name):
                self.check_a_folder_that_is_away(disk)

    def check_a_folder_that_is_away(self, disk: Path) -> None:
        disk.mkdir()
        (disk / "note.md").write_text("needle NOTE\n")
        self.settings.kb_root = str(disk)
        self.index()

        def away() -> None:
            self.assertIn("移除 0 个", self.index())
            self.assertIn("1 个文件所在的目录现在是空的或打不开", self.index())
            self.assertIn("NOTE", self.lookup("NOTE"))

        disk.rename(self.base / "elsewhere")
        away()
        disk.mkdir()  # what an unmounted disk leaves behind
        away()
        disk.rmdir()
        (self.base / "elsewhere").rename(disk)
        if os.geteuid() != 0:  # root can list it all the same
            disk.chmod(0)
            try:
                away()
            finally:
                disk.chmod(0o755)
        self.assertIn("移除 0 个, 跳过 2 个, 错误 0 个", self.index())
        self.assertNotIn("打不开", self.index())
        (disk / "second.md").write_text("needle SECOND\n")
        self.index()
        (disk / "note.md").unlink()  # that one is gone for good
        self.assertIn("移除 1 个", self.index())
        self.assertNotIn("打不开", self.index())
        (disk / "second.md").unlink()
        self.settings.kb_root = None
        self.assertIn("移除 1 个", self.index())

    def test_the_last_note_of_a_folder_can_be_deleted(self) -> None:
        folder = self.base / "notes"
        folder.mkdir()
        (folder / "scan.pdf").write_bytes(b"x")
        (folder / "note.md").write_text("needle NOTE\n")
        self.settings.kb_root = str(folder)
        self.index()
        (folder / "note.md").unlink()
        self.assertIn("移除 1 个", self.index())

    def test_the_index_forgets_a_folder_that_is_no_longer_set(self) -> None:
        for number, still_there in enumerate((True, False)):
            with self.subTest(still_there=still_there):
                disk = self.base / f"disk{number}"
                disk.mkdir()
                (disk / "note.md").write_text(f"needle NOTE{number}\n")
                self.settings.kb_root = str(disk)
                self.index()
                if not still_there:
                    disk.rename(self.base / "elsewhere")
                self.settings.kb_root = None
                self.assertIn("移除 1 个", self.index())
                self.assertNotIn("打不开", self.index())

    def test_the_index_keeps_what_another_process_adds_meanwhile(self) -> None:
        real = file_search.searchable_files

        def slow(settings):
            files = list(real(settings))
            self.write("docs/new.md", "needle NEW\n")
            with patch.object(file_search, "searchable_files", real), patch.object(kb, "_INDEX_LOCK", threading.Lock()):
                self.index()
            yield from files

        with patch.object(file_search, "searchable_files", slow):
            self.assertIn("移除 0 个", self.index())
        self.assertIn("NEW", self.lookup("NEW"))

    def test_a_secret_from_an_older_index_is_not_shown(self) -> None:
        self.write(".npmrc.md", "needle INSIDE\n")
        with patch.object(file_search, "_BLOCKED_PATTERNS", ()):
            self.index()
            self.assertIn("INSIDE", self.lookup("needle"))
        self.assertNotIn("INSIDE", self.lookup("needle"))
        self.assertIn("ordinary needle", self.lookup("needle"))
        self.assertNotIn("INSIDE", kb.collect_evidence(self.settings, "me", "needle"))


if __name__ == "__main__":
    unittest.main()
