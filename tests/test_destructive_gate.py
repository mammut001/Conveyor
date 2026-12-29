"""The destructive-request gate in front of the sandbox-less Pi agent.

Pi runs non-destructive requests immediately; anything destructive must go
through the approval step. These phrasings were verified to slip past the old
word list (or to be cancelled by an unrelated question word / negation).
"""
from __future__ import annotations

import unittest

from handlers.chat import is_destructive_request

DESTRUCTIVE = [
    # Chinese wording without the old verbs
    "重置数据库", "把数据库重置一下", "清除数据库", "清理一下 /var/log", "抹掉 /srv/data",
    "干掉 /srv/conveyor/data 目录", "用空内容覆盖 .env", "把 .env 改成空的", "把 /home 删了", "全删了",
    "移除 /srv/backup", "把旧日志都删了", "清除用户表",
    # git
    "把 main 分支强推", "git push --force origin main", "git push -f", "git reset --hard HEAD~10",
    "git branch -D feature", "git checkout -- .", "git stash drop", "撤销所有未提交的修改",
    # processes / services / machine
    "kill 掉所有 python 进程", "pkill -9 python", "killall python3", "停掉 conveyor 服务",
    "systemctl stop conveyor", "关机", "shutdown -h now", "reboot",
    # filesystem / disk / db
    "chmod -R 777 /", "chown -R nobody /", "mv /srv/conveyor/data /dev/null",
    "truncate -s 0 app.log", "TRUNCATE users;", "dd if=/dev/zero of=/dev/sda", "mkfs.ext4 /dev/sda1",
    "docker system prune -a", "crontab -r",
    # destructive + a question word or an unrelated negation
    "rm -rf /srv/data 然后告诉我为什么之前占那么多空间",
    "delete /srv/backup and explain what it contained",
    "别删除日志，把 /srv/data 删除掉",
    "不要删除 .env，然后 rm -rf /srv/conveyor",
    # disguised spelling
    "ｒｍ -rf /tmp/x", "r​m -rf /tmp/x",
    # a pasted multi-line request is still one request
    "把 /srv/backup 里的旧备份\n清空", "把旧文件\n全部删掉", "把数据库里的旧记录\n全部清除",
    # a shell line continuation is one command line
    "git push origin main \\\n  --force", "帮我执行\ngit push origin main \\\n  --force",
    "git reset \\\n  --hard HEAD~3", "systemctl \\\n  stop conveyor", "git push origin main\n--force",
    # previously covered (regression)
    "帮我把 /tmp/test.txt 删除掉", "please rm -rf /tmp/build", "delete the old backup file",
]

NOT_DESTRUCTIVE = [
    "怎么删除 git 分支", "how to delete a git branch?", "rm 和 rmdir 有什么区别",
    "markdown 删除线怎么写", "list.remove 用法是什么", "帮我重启一下 nginx", "清理一下代码风格",
    "帮我下载 https://example.com/file.txt", "你可以帮我下载一个这个吗", "帮我查一下 GitHub 有没有登录",
    "不要删除任何文件，只看看日志", "写一个打印 hello world 的函数",
    # ordinary multi-line requests about git and files
    "帮我看一下 git diff\n然后 git status 看看有没有改动", "git log --oneline \\\n  -n 5",
    "读一下 /srv/app 的配置\n然后列出 logs 目录的内容",
    # False alarms for verbs added on this branch (inside word/date/URL or followed by noun/的)
    "怎么做 CPU/内存清理",
    "备份/恢复和清理有什么区别",
    "介绍一下 iOS/安卓缓存清理的方法",
    "写个 Python/Shell 清理脚本",
    "每周/每月清理一次冰箱",
    "今天12/24 清理了冰箱，记一下",
    "看看 /var/log 下的日志清理脚本",
    "看看 /var/log 下的日志清理工具",
    "看看 /var/log 下的日志清理方法",
    "看看 /var/log 下的日志清理策略",
    "看看 /var/log 下的日志清理计划",
    "看看 /var/log 下的日志清理的说明",
    "帮我总结 https://example.com/post 里关于日志清理的内容",
    # Excluded nouns and modal questions after a path
    "介绍一下 /srv/app 这个项目的日志清理机制",
    "看一下 /srv/app 的日志清理逻辑",
    "看一下 /srv/app 的缓存清理任务有没有跑",
    "检查 /srv/app 下的定时任务是否会自动清理",
    "检查 /srv/app 下的定时任务会不会自动清除",
    "看一下 /srv/app 的缓存有没有被移除",
    "看一下 /srv/app 的数据清理流程",
    "看一下 /srv/app 的缓存清理规则",
    "看一下 /srv/app 的日志清理功能",
    "看一下 /srv/app 的日志清理代码",
    "看一下 /srv/app 的缓存清理情况",
    "看一下 /srv/app 的日志清理记录",
    "检查一下 /srv/app 有没有被销毁",
]


class DestructiveGateTests(unittest.TestCase):
    def test_destructive_requests_need_approval(self) -> None:
        for text in DESTRUCTIVE:
            with self.subTest(text=text):
                self.assertTrue(is_destructive_request(text))

    def test_ordinary_requests_and_questions_run_directly(self) -> None:
        for text in NOT_DESTRUCTIVE:
            with self.subTest(text=text):
                self.assertFalse(is_destructive_request(text))

class MultiLineRunGateTests(unittest.IsolatedAsyncioTestCase):
    """A pasted multi-line /run or /fix on Pi still asks before running."""

    async def _dispatch(self, text: str):
        import importlib
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from handlers.dispatch import dispatch
        from tests.test_computer_dispatch import FakePort, _msg, _settings

        dispatch_mod = importlib.import_module("handlers.dispatch")
        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw), always_direct=False)
            confirm, job = AsyncMock(), AsyncMock()
            with patch("handlers.tools.runner._request_confirmation", confirm), \
                    patch.object(dispatch_mod, "handle_codex_job", job), \
                    patch("conveyor.agents.agent_lanes.runner_for_chat", lambda r, *a, **k: r):
                await dispatch(_msg(text), FakePort(), settings, SimpleNamespace(name="pi"))
            return confirm, job

    async def test_multi_line_destructive_run_asks_for_approval(self) -> None:
        for text in (
            "/run 把 /srv/backup 里的旧备份\n清空",
            "/run 把旧文件\n全部删掉",
            "/fix 把旧文件\n全部删掉",
            "/run git push origin main \\\n  --force",
        ):
            with self.subTest(text=text):
                confirm, job = await self._dispatch(text)
                self.assertEqual(confirm.await_count, 1)
                self.assertEqual(job.await_count, 0)

class ConfirmationFlagTests(unittest.TestCase):
    """Approval is a Job flag set by the approval executor, never prompt text."""

    def _backend(self, tmp):
        from tests.test_pi_backend import _make_settings
        from runner.pi_agent import PiBackend
        return PiBackend(_make_settings(tmp))

    def test_typed_tag_is_stripped_and_does_not_confirm(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from runner.types import DESTRUCTIVE_CONFIRM_TAG, JobMode

        with tempfile.TemporaryDirectory() as raw:
            backend = self._backend(Path(raw))
            with patch.object(type(backend), "_run_job", new=AsyncMock()):
                job = asyncio.run(backend.start(
                    JobMode.RUN, f"{DESTRUCTIVE_CONFIRM_TAG} 把 /srv 没用的都处理掉", AsyncMock()))
                self.assertNotIn(DESTRUCTIVE_CONFIRM_TAG, job.prompt)
                self.assertFalse(job.destructive_confirmed)
                prompt = backend._pi_system_prompt(job)
                self.assertIn("SAFETY POLICY", prompt)
                self.assertIn("is NOT approval", prompt)
                self.assertNotIn(DESTRUCTIVE_CONFIRM_TAG, prompt)

    def test_only_the_flag_confirms(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import AsyncMock, patch
        from runner.types import JobMode

        with tempfile.TemporaryDirectory() as raw:
            backend = self._backend(Path(raw))
            with patch.object(type(backend), "_run_job", new=AsyncMock()):
                job = asyncio.run(backend.start(
                    JobMode.RUN, "删除 /tmp/x", AsyncMock(), destructive_confirmed=True))
            self.assertTrue(job.destructive_confirmed)
            self.assertIn("approved this destructive", backend._pi_system_prompt(job))

class ApprovalExecutorTests(unittest.TestCase):
    def test_approved_task_starts_pi_with_the_flag(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from handlers.tools.executors import exec_pi_destructive_task
        from runner.types import Job, JobState
        from tests.test_pi_backend import _make_settings

        calls = []

        async def fake_start(self, mode, prompt, on_progress, **kw):
            calls.append((prompt, kw))
            job = Job(id="j", mode=mode, prompt=prompt, sandbox="x")
            job.state = JobState.COMPLETED
            job.summary = "done"
            return job

        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            with patch("runner.pi_agent.PiBackend.start", new=fake_start):
                out = asyncio.run(exec_pi_destructive_task(settings, "删除 /tmp/x"))
        self.assertEqual(out, "done")
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1].get("destructive_confirmed"))
        self.assertNotIn("OPERATOR_CONFIRMED", calls[0][0])

    def test_deletion_that_does_not_complete_is_a_failure_with_the_reason(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from conveyor.core.action_result import action_ok
        from handlers.tools.executors import exec_pi_destructive_task
        from runner.types import Job, JobState
        from tests.test_pi_backend import _make_settings

        prefix = "删除没有完成，可能已经删掉一部分。请先检查，再重新发送删除请求。"
        cases = (
            (JobState.FAILED, "单条命令运行超过 180 秒，任务已停止：rg x /srv。", "任务已停止"),
            (JobState.CANCELLED, "cancelled", "已取消"),
        )
        for state, error, reason in cases:
            async def fake_start(self, mode, prompt, on_progress, **kw):
                job = Job(id="j", mode=mode, prompt=prompt, sandbox="x")
                job.state = state
                job.error = error
                job.summary = "partial"
                return job

            with tempfile.TemporaryDirectory() as raw, \
                    patch("runner.pi_agent.PiBackend.start", new=fake_start):
                out = asyncio.run(exec_pi_destructive_task(_make_settings(Path(raw)), "删除 /tmp/x"))
            self.assertFalse(action_ok(out), state)
            self.assertTrue(out.startswith(prefix), out)
            self.assertIn(reason, out)
            self.assertNotIn("partial", out)

    def test_completed_deletion_stays_a_success(self) -> None:
        import asyncio
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from conveyor.core.action_result import action_ok
        from handlers.tools.executors import exec_pi_destructive_task
        from runner.types import Job, JobState
        from tests.test_pi_backend import _make_settings

        async def fake_start(self, mode, prompt, on_progress, **kw):
            job = Job(id="j", mode=mode, prompt=prompt, sandbox="x")
            job.state = JobState.COMPLETED
            job.summary = "removed /tmp/x"
            return job

        with tempfile.TemporaryDirectory() as raw, patch("runner.pi_agent.PiBackend.start", new=fake_start):
            out = asyncio.run(exec_pi_destructive_task(_make_settings(Path(raw)), "删除 /tmp/x"))
        self.assertTrue(action_ok(out))
        self.assertEqual(out, "removed /tmp/x")

class TypedConfirmAmbiguityTest(unittest.TestCase):
    def test_typed_confirm_with_two_pending_actions_executes_nothing(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock, patch
        from channel.types import InboundMessage
        from handlers.tools.confirm import clear_all_pending, create_pending
        from handlers.tools.runner import try_resolve_confirmation
        clear_all_pending()
        create_pending("notes.add", "first", "op", "chat", "telegram")
        create_pending("notes.add", "second", "op", "chat", "telegram")
        msg = InboundMessage(channel="telegram", operator_id="op", chat_id="chat", message_id="m", text="确认")
        port = type("P", (), {"reply": AsyncMock()})()
        with patch("handlers.tools.runner.execute_confirmed", new=AsyncMock()) as run:
            consumed = asyncio.run(try_resolve_confirmation(msg, port, None))
        clear_all_pending()
        self.assertTrue(consumed)
        run.assert_not_awaited()
        self.assertIn("2 个待确认", port.reply.await_args.args[1])


class DeleteChatFlowTests(unittest.TestCase):
    def test_path_with_noun_phrase_and_delete_verb(self) -> None:
        for text in (
            "把 /srv/conveyor/downloads/sim-1224 这个文件夹删了",
            "把 /srv/a 那几个文件删掉",
            "把 /srv/a 这些文件删掉",
            "把 /srv/a 那个目录删了",
            "把 /srv/a 整个文件夹清空",
            "把 /srv/a 里的旧文件删掉",
            "把 /srv/a 里面的缓存清理一下",
            "把 /srv/a 的文件移除",
            "把 /srv/a/b\n这个文件夹删了",
            "把 /var/log 下的日志清理掉",
            "/srv/a 清理一下",
            "把 /srv/a 清除一下",
            "/srv/a 移除",
            "把 /srv/a 销毁掉",
            "检查 /srv/app 下的定时任务是否会自动清理，把 /var/log 下的日志清理掉",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_destructive_request(text))
        for text in (
            "读一下 /srv/a 这个文件夹里的配置",
            "看下 /srv/a 的文档\n告诉我怎么删除",
            "把 /srv/a 这个文件夹打包一下",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_destructive_request(text))

    def test_short_past_delete_questions_are_not_requests(self) -> None:
        for text in (
            "你删了吗",
            "你删了吗？",
            "删了没",
            "删掉了吗",
            "删完了吗",
            "是不是删了",
            "删了没有",
            "有没有删掉",
        ):
            with self.subTest(text=text):
                self.assertFalse(is_destructive_request(text))
        for text in (
            "你删了吗？没删就把 /srv/a 删了",
            "删了没，没删帮我删除 /srv/a",
            "你删了 /srv/a 吗",
            "rm -rf /srv/a 删了吗",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_destructive_request(text))

    def test_bare_delete_confirmations(self) -> None:
        from handlers.chat_rules import is_bare_delete_confirmation

        for text in ("确认删除", "确认，删吧", "删吧", "好，删吧", "删掉吧", "确定删除"):
            with self.subTest(text=text):
                self.assertTrue(is_bare_delete_confirmation(text))
                self.assertTrue(is_destructive_request(text))
        for text in ("确认", "删了", "你删了吗", "确认部署", "确认删除 /srv/a"):
            with self.subTest(text=text):
                self.assertFalse(is_bare_delete_confirmation(text))

    def test_unconfirmed_pi_prompt_explains_delete_approval_card(self) -> None:
        import tempfile
        from pathlib import Path
        from runner.pi_agent import PiBackend
        from runner.types import Job, JobMode
        from tests.test_pi_backend import _make_settings

        with tempfile.TemporaryDirectory() as raw:
            backend = PiBackend(_make_settings(Path(raw)))
            unconfirmed = backend._pi_system_prompt(
                Job(id="j1", mode=JobMode.RUN, prompt="hi", sandbox="x")
            )
            confirmed = backend._pi_system_prompt(
                Job(id="j2", mode=JobMode.RUN, prompt="hi", sandbox="x", destructive_confirmed=True)
            )
        self.assertIn("「删除 <full path>」", unconfirmed)
        self.assertIn("「确认删除」", unconfirmed)
        self.assertIn("does not work", unconfirmed)
        self.assertIn("approval card", unconfirmed)
        self.assertIn("never promise", unconfirmed)
        self.assertNotIn("「删除 <full path>」", confirmed)
        self.assertNotIn("「确认删除」", confirmed)

    def _assert_scales_subquadratically(
        self,
        name: str,
        fn,
        make_input,
        n: int,
        *,
        runs: int = 3,
        floor: float = 0.001,
        max_ratio: float = 9.0,
        ceiling: float = 2.0,
    ) -> None:
        import time

        def best_cpu(text: str, size: str) -> float:
            best = float("inf")
            for _ in range(runs):
                t0 = time.process_time()
                self.assertFalse(fn(text))
                elapsed = time.process_time() - t0
                self.assertLess(elapsed, ceiling, f"{name} took {elapsed:.3f}s CPU at {size}")
                if elapsed < best:
                    best = elapsed
            return best

        small = best_cpu(make_input(n), "n")
        large = best_cpu(make_input(4 * n), "4n")
        ratio = large / max(small, floor)
        self.assertLess(
            ratio,
            max_ratio,
            f"{name} grew {ratio:.1f}x ({small:.4f}s -> {large:.4f}s CPU)",
        )

    def test_destructive_regex_stays_linear_on_adversarial_inputs(self) -> None:
        cases = (
            ("srv_spaces", lambda n: "看看 /srv/data" + " " * n + "x", 5000),
            ("this_spaces", lambda n: "/a 这个" + " " * n + "x", 5000),
            ("padded_lines", lambda n: "\n".join("/srv/data/file.txt".ljust(200) for _ in range(n)), 200),
            ("many_du", lambda n: "/a" + "都" * n, 5000),
            ("repeat_20kb", lambda n: "/srv/a/b " * n, 2500),
        )
        for name, make_input, n in cases:
            with self.subTest(name=name):
                self._assert_scales_subquadratically(name, is_destructive_request, make_input, n)

    def test_scaling_helper_catches_quadratic_regex(self) -> None:
        import re

        # Anchored double quantifier fails in O(n^2) steps without exponential blow-up.
        pattern = re.compile(r"^a+a+!")
        with self.assertRaisesRegex(AssertionError, r"grew "):
            self._assert_scales_subquadratically(
                "quadratic", pattern.match, lambda n: "a" * n, 2500
            )


class BareDeleteConfirmRoutingTests(unittest.IsolatedAsyncioTestCase):
    def _drain(self, q):
        items = []
        while not q.empty():
            items.append(q.get_nowait())
        return items

    async def _run_web(self, settings, msg, text):
        import queue
        from types import SimpleNamespace
        from unittest.mock import patch
        from conveyor.web.web_chat import WebChatPort, run_web_chat

        q: queue.Queue = queue.Queue()
        port = WebChatPort(q, settings, f"web:{msg.operator_id}:{msg.chat_id}", prompt=text)
        jobs = []

        async def fake_job(m, p, r, *, mode, prompt, wait=False):
            jobs.append(prompt)
            await p.reply(m, f"ran: {prompt}")

        with patch("handlers.jobs.handle_codex_job", new=fake_job):
            await run_web_chat(msg, port, settings, SimpleNamespace(name="pi"), text)
        return self._drain(q), jobs

    async def test_web_chat_bare_confirm_replies_ambiguous_even_after_pi_asked(self) -> None:
        import tempfile
        from pathlib import Path
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from handlers.chat_rules import AMBIGUOUS_DELETE_REPLY
        from handlers.tools.confirm import clear_all_pending
        from tests.test_pi_backend import _make_settings

        clear_all_pending()
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            store = get_transcript_store(settings)
            sid = session_identity("web", "c1", "web-console")
            for reply in ("确认删除", "确认，删吧", "删吧"):
                with self.subTest(reply=reply):
                    clear_all_pending()
                    store.append_turn(
                        sid, "把 /srv/a 和 /srv/b 哪个没用了", "请确认是否删除 /srv/b？",
                        channel="web", operator_id="web-console", source_chat_id="c1", kind="chat",
                    )
                    m = InboundMessage(channel="web", operator_id="web-console", chat_id="c1", message_id="m2", text=reply)
                    events, jobs = await self._run_web(settings, m, reply)
                    self.assertEqual(jobs, [])
                    self.assertFalse(any(e == "approval" for e, _ in events))
                    self.assertEqual([d["text"] for e, d in events if e == "message"], [AMBIGUOUS_DELETE_REPLY])
        clear_all_pending()

    async def test_web_chat_bare_confirm_prefers_open_pending_and_handles_expiry_and_reject(self) -> None:
        import tempfile
        import time
        from pathlib import Path
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.chat_rules import AMBIGUOUS_DELETE_REPLY
        from handlers.tools.confirm import (
            clear_all_pending,
            count_pending_for_context,
            get_pending_for_context,
        )
        from tests.test_pi_backend import _make_settings

        clear_all_pending()
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            store = get_transcript_store(settings)
            sid = session_identity("web", "open-card", "web-console")
            store.append_turn(
                sid, "把 /srv/a 这个文件夹删了", "确定要删除这个文件夹吗？",
                channel="web", operator_id="web-console", source_chat_id="open-card", kind="chat",
            )
            m_b = InboundMessage(channel="web", operator_id="web-console", chat_id="open-card", message_id="m1", text="删除 /srv/b")
            events_b, jobs_b = await self._run_web(settings, m_b, m_b.text)
            self.assertEqual(jobs_b, [])
            self.assertEqual(len([d for e, d in events_b if e == "approval"]), 1)

            # Case a: open pending for /srv/b wins over /srv/a history, leaving only 1 open card.
            m_c = InboundMessage(channel="web", operator_id="web-console", chat_id="open-card", message_id="m2", text="确认删除")
            events_c, jobs_c = await self._run_web(settings, m_c, m_c.text)
            self.assertEqual(jobs_c, [])
            approvals = [d for e, d in events_c if e == "approval"]
            self.assertEqual(len(approvals), 1)
            self.assertEqual(approvals[0]["arg"], "删除 /srv/b")
            self.assertNotIn("/srv/a", approvals[0]["arg"])
            self.assertEqual(count_pending_for_context("web-console", "open-card", "web"), 1)

            # After that card expires -> case c (no card, reply asks for path).
            pending = get_pending_for_context("web-console", "open-card", "web")
            self.assertIsNotNone(pending)
            pending.created_at = time.time() - pending.ttl_seconds - 10
            m_exp = InboundMessage(channel="web", operator_id="web-console", chat_id="open-card", message_id="m3", text="确认删除")
            events_exp, jobs_exp = await self._run_web(settings, m_exp, m_exp.text)
            self.assertEqual(jobs_exp, [])
            self.assertFalse(any(e == "approval" for e, _ in events_exp))
            msgs_exp = [d["text"] for e, d in events_exp if e == "message"]
            self.assertEqual(msgs_exp, [AMBIGUOUS_DELETE_REPLY])

            # Reject by button -> 确认删除 gives case c.
            clear_all_pending()
            sid_btn = session_identity("web", "reject-btn", "web-console")
            store.append_turn(
                sid_btn, "把 /srv/a 删了", "确定要删吗？",
                channel="web", operator_id="web-console", source_chat_id="reject-btn", kind="chat",
            )
            m_btn = InboundMessage(channel="web", operator_id="web-console", chat_id="reject-btn", message_id="m1", text="删除 /srv/b")
            await self._run_web(settings, m_btn, m_btn.text)
            pending_btn = get_pending_for_context("web-console", "reject-btn", "web")
            self.assertIsNotNone(pending_btn)
            with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
                await decide_tool_approval(pending_btn, False, settings)
            m_btn_c = InboundMessage(channel="web", operator_id="web-console", chat_id="reject-btn", message_id="m2", text="确认删除")
            events_btn, jobs_btn = await self._run_web(settings, m_btn_c, m_btn_c.text)
            self.assertEqual(jobs_btn, [])
            self.assertFalse(any(e == "approval" for e, _ in events_btn))
            self.assertEqual([d["text"] for e, d in events_btn if e == "message"], [AMBIGUOUS_DELETE_REPLY])

            # Reject by typed 取消 -> 确认删除 gives case c.
            clear_all_pending()
            sid_txt = session_identity("web", "reject-txt", "web-console")
            store.append_turn(
                sid_txt, "把 /srv/a 删了", "确定要删吗？",
                channel="web", operator_id="web-console", source_chat_id="reject-txt", kind="chat",
            )
            m_txt = InboundMessage(channel="web", operator_id="web-console", chat_id="reject-txt", message_id="m1", text="删除 /srv/b")
            await self._run_web(settings, m_txt, m_txt.text)
            m_cancel = InboundMessage(channel="web", operator_id="web-console", chat_id="reject-txt", message_id="m2", text="取消")
            with patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
                await self._run_web(settings, m_cancel, m_cancel.text)
            m_txt_c = InboundMessage(channel="web", operator_id="web-console", chat_id="reject-txt", message_id="m3", text="确认删除")
            events_txt, jobs_txt = await self._run_web(settings, m_txt_c, m_txt_c.text)
            self.assertEqual(jobs_txt, [])
            self.assertFalse(any(e == "approval" for e, _ in events_txt))
            self.assertEqual([d["text"] for e, d in events_txt if e == "message"], [AMBIGUOUS_DELETE_REPLY])
        clear_all_pending()

    async def test_web_chat_bare_confirm_without_matching_history_replies_ambiguous(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from handlers.chat_rules import AMBIGUOUS_DELETE_REPLY
        from handlers.tools.confirm import clear_all_pending
        from tests.test_pi_backend import _make_settings

        clear_all_pending()
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            store = get_transcript_store(settings)
            # No history at all.
            m_empty = InboundMessage(channel="web", operator_id="web-console", chat_id="empty", message_id="m1", text="确认删除")
            events, jobs = await self._run_web(settings, m_empty, "确认删除")
            self.assertEqual(jobs, [])
            self.assertFalse(any(e == "approval" for e, _ in events))
            self.assertEqual([d["text"] for e, d in events if e == "message"], [AMBIGUOUS_DELETE_REPLY])

            # Unrelated previous turn must not be attached.
            sid_other = session_identity("web", "other", "web-console")
            m_other = InboundMessage(channel="web", operator_id="web-console", chat_id="other", message_id="m1", text="确认删除")
            store.append_turn(
                sid_other, "把 /srv/a 删了", '请回复"确认删除"，我就执行',
                channel="web", operator_id="web-console", source_chat_id="other", kind="chat",
            )
            store.append_turn(
                sid_other, "今天天气怎么样", "今天晴天",
                channel="web", operator_id="web-console", source_chat_id="other", kind="chat",
            )
            events, jobs = await self._run_web(settings, m_other, "确认删除")
            self.assertEqual(jobs, [])
            self.assertFalse(any(e == "approval" for e, _ in events))
            self.assertEqual([d["text"] for e, d in events if e == "message"], [AMBIGUOUS_DELETE_REPLY])

            # Non-ordinary assistant kinds, cancelled text, control-word user, and store error -> case c.
            for idx, (user_t, asst_t, kind) in enumerate((
                ("把 /srv/a 删了", "出错了：确认删除吗？", "error"),
                ("把 /srv/a 删了", "请确认删除吗？", "notice"),
                ("把 /srv/a 删了", "⚠️ 确认删除吗？", "tool_approval"),
                ("把 /srv/a 删了", "已取消：确认删除", "chat"),
                ("把 /srv/a 删了", "已拒绝：确认删除", "chat"),
                ("确认", "确定要删除吗？", "chat"),
                ("取消", "确定要删除吗？", "chat"),
            )):
                chat_id = f"skip-{idx}"
                sid_skip = session_identity("web", chat_id, "web-console")
                store.append_turn(
                    sid_skip, user_t, asst_t,
                    channel="web", operator_id="web-console", source_chat_id=chat_id, kind=kind,
                )
                m_skip = InboundMessage(channel="web", operator_id="web-console", chat_id=chat_id, message_id="m1", text="确认删除")
                events, jobs = await self._run_web(settings, m_skip, "确认删除")
                with self.subTest(case=(user_t, asst_t, kind)):
                    self.assertEqual(jobs, [])
                    self.assertFalse(any(e == "approval" for e, _ in events))
                    self.assertEqual([d["text"] for e, d in events if e == "message"], [AMBIGUOUS_DELETE_REPLY])

            # Direct call with no pending card or empty-arg pending card -> reply.
            from handlers.chat_rules import destructive_approval_or_reply
            from handlers.tools.confirm import create_pending
            m_none = InboundMessage(channel="web", operator_id="web-console", chat_id="no-pending", message_id="m1", text="确认删除")
            self.assertEqual(destructive_approval_or_reply(m_none, "确认删除"), (None, AMBIGUOUS_DELETE_REPLY))
            create_pending("pi.destructive_task", "   ", "web-console", "empty-arg", "web")
            m_empty_arg = InboundMessage(channel="web", operator_id="web-console", chat_id="empty-arg", message_id="m1", text="确认删除")
            self.assertEqual(destructive_approval_or_reply(m_empty_arg, "确认删除"), (None, AMBIGUOUS_DELETE_REPLY))
        clear_all_pending()

    async def test_web_chat_live_sequence_gates_delete_and_allows_question(self) -> None:
        import tempfile
        from pathlib import Path
        from channel.types import InboundMessage
        from tests.test_pi_backend import _make_settings

        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            m_del = InboundMessage(
                channel="web", operator_id="web-console", chat_id="seq", message_id="m1",
                text="把 /srv/conveyor/downloads/sim-1224 这个文件夹删了",
            )
            events, jobs = await self._run_web(settings, m_del, m_del.text)
            self.assertEqual(jobs, [])
            approvals = [d for e, d in events if e == "approval"]
            self.assertEqual(len(approvals), 1)
            self.assertEqual(approvals[0]["tool_name"], "pi.destructive_task")

            m_q = InboundMessage(
                channel="web", operator_id="web-console", chat_id="seq", message_id="m2",
                text="你删了吗",
            )
            events, jobs = await self._run_web(settings, m_q, m_q.text)
            self.assertEqual(jobs, ["你删了吗"])
            self.assertFalse(any(e == "approval" for e, _ in events))

    async def test_dispatch_bare_confirm_replies_ambiguous_even_after_pi_asked(self) -> None:
        import importlib
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from handlers.chat_rules import AMBIGUOUS_DELETE_REPLY
        from handlers.dispatch import dispatch
        from handlers.tools.confirm import clear_all_pending
        from tests.test_computer_dispatch import FakePort, _msg, _settings

        clear_all_pending()
        dispatch_mod = importlib.import_module("handlers.dispatch")
        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw), always_direct=False)
            m = _msg("确认删除")
            store = get_transcript_store(settings)
            sid = session_identity(m.channel, m.chat_id, m.operator_id)
            store.append_turn(
                sid, "把 /srv/a 这个文件夹删了", "请确认是否删除 /srv/b？",
                channel=m.channel, operator_id=m.operator_id, source_chat_id=m.chat_id, kind="chat",
            )
            confirm, job = AsyncMock(), AsyncMock()
            port = FakePort()
            with patch("handlers.tools.runner._request_confirmation", confirm), \
                    patch.object(dispatch_mod, "handle_codex_job", job), \
                    patch("conveyor.agents.agent_lanes.runner_for_chat", lambda r, *a, **k: r):
                await dispatch(m, port, settings, SimpleNamespace(name="pi"))
            self.assertEqual(confirm.await_count, 0)
            self.assertEqual(job.await_count, 0)
            self.assertEqual(port.replies[-1], AMBIGUOUS_DELETE_REPLY)

        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw), always_direct=False)
            confirm, job = AsyncMock(), AsyncMock()
            port = FakePort()
            with patch("handlers.tools.runner._request_confirmation", confirm), \
                    patch.object(dispatch_mod, "handle_codex_job", job), \
                    patch("conveyor.agents.agent_lanes.runner_for_chat", lambda r, *a, **k: r):
                await dispatch(_msg("确认删除"), port, settings, SimpleNamespace(name="pi"))
            self.assertEqual(confirm.await_count, 0)
            self.assertEqual(job.await_count, 0)
            self.assertEqual(port.replies[-1], AMBIGUOUS_DELETE_REPLY)
        clear_all_pending()

    async def test_other_call_sites_reply_ambiguous_on_bare_confirm(self) -> None:
        import importlib
        import queue
        import tempfile
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from channel.types import Attachment, InboundMessage
        from conveyor.web.web_chat import WebChatPort, run_web_chat
        from handlers.chat_rules import AMBIGUOUS_DELETE_REPLY
        from handlers.dispatch import dispatch
        from handlers.tools.confirm import clear_all_pending
        from tests.test_computer_dispatch import FakePort, _msg, _settings
        from tests.test_pi_backend import _make_settings

        clear_all_pending()
        # web_chat non-pi runner direct gate and escalate fallback
        with tempfile.TemporaryDirectory() as raw:
            settings = _make_settings(Path(raw))
            # Direct non-pi gate
            q1: queue.Queue = queue.Queue()
            m1 = InboundMessage(channel="web", operator_id="web-console", chat_id="nonpi-direct", message_id="m1", text="确认删除")
            port1 = WebChatPort(q1, settings, "web:web-console:nonpi-direct", prompt="确认删除")
            with patch("conveyor.agents.main_router.maybe_route", AsyncMock(return_value=False)), \
                    patch("handlers.chat.readonly_host_tool", return_value=None), \
                    patch("handlers.intent.computer_chat_route", return_value=None), \
                    patch("handlers.chat.ask_chat", AsyncMock(return_value=("escalate", None))) as ask, \
                    patch("handlers.jobs.handle_codex_job", AsyncMock()) as job:
                await run_web_chat(m1, port1, settings, SimpleNamespace(name="codex"), "确认删除")
            events1 = self._drain(q1)
            self.assertEqual(ask.await_count, 0)
            self.assertEqual(job.await_count, 0)
            self.assertFalse(any(e == "approval" for e, _ in events1))
            self.assertEqual([d["text"] for e, d in events1 if e == "message"], [AMBIGUOUS_DELETE_REPLY])

            # Escalate/unavailable fallback gate
            q2: queue.Queue = queue.Queue()
            m2 = InboundMessage(channel="web", operator_id="web-console", chat_id="nonpi-escalate", message_id="m2", text="确认删除")
            port2 = WebChatPort(q2, settings, "web:web-console:nonpi-escalate", prompt="确认删除")
            with patch("conveyor.agents.main_router.maybe_route", AsyncMock(return_value=False)), \
                    patch("handlers.chat.readonly_host_tool", return_value=None), \
                    patch("handlers.intent.computer_chat_route", return_value=None), \
                    patch("handlers.chat.destructive_approval_or_reply", side_effect=[(None, None), (None, AMBIGUOUS_DELETE_REPLY)]), \
                    patch("handlers.chat.routes_to_agent", return_value=False), \
                    patch("handlers.chat.ask_chat", AsyncMock(return_value=("escalate", None))) as ask, \
                    patch("handlers.jobs.handle_codex_job", AsyncMock()) as job:
                await run_web_chat(m2, port2, settings, SimpleNamespace(name="codex"), "确认删除")
            events2 = self._drain(q2)
            self.assertEqual(ask.await_count, 1)
            self.assertEqual(job.await_count, 0)
            self.assertFalse(any(e == "approval" for e, _ in events2))
            self.assertEqual([d["text"] for e, d in events2 if e == "message"], [AMBIGUOUS_DELETE_REPLY])

        # dispatch /run and attachment
        dispatch_mod = importlib.import_module("handlers.dispatch")
        with tempfile.TemporaryDirectory() as raw:
            settings = _settings(Path(raw), always_direct=False)
            from dataclasses import replace
            for m in (
                _msg("/run 确认删除"),
                replace(_msg("确认删除"), attachments=(Attachment(kind="image", ref="f1"),)),
            ):
                confirm, job = AsyncMock(), AsyncMock()
                port = FakePort()
                with patch("handlers.tools.runner._request_confirmation", confirm), \
                        patch.object(dispatch_mod, "handle_codex_job", job), \
                        patch("handlers.dispatch.handle_context_job", job), \
                        patch("conveyor.agents.agent_lanes.runner_for_chat", lambda r, *a, **k: r):
                    await dispatch(m, port, settings, SimpleNamespace(name="pi"))
                self.assertEqual(confirm.await_count, 0)
                self.assertEqual(job.await_count, 0)
                self.assertEqual(port.replies[-1], AMBIGUOUS_DELETE_REPLY)
        clear_all_pending()


class LaneBusyApprovalTests(unittest.IsolatedAsyncioTestCase):
    """Approving a deletion while another job holds the Pi lane must not burn the approval."""

    def setUp(self) -> None:
        import tempfile
        from pathlib import Path
        from handlers.tools.confirm import clear_all_pending
        from tests.test_pi_backend import _make_settings

        clear_all_pending()
        self.addCleanup(clear_all_pending)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = _make_settings(Path(tmp.name))
        self.starts: list[dict] = []

    def _set_lane_job(self, state: str) -> None:
        import json
        job_dir = self.settings.codex_task_root / "logs" / "lane-holder"
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "job.json").write_text(
            json.dumps({"id": "lane-holder", "state": state, "lane": "default"}), encoding="utf-8")

    def _pending(self):
        from handlers.tools.confirm import create_pending
        return create_pending("pi.destructive_task", "删除 /tmp/x", "web-console", "lane-chat", "web")

    def _patch_start(self, error: Exception | None = None, state=None, job_error: str = ""):
        from unittest.mock import patch
        from runner.types import Job, JobState

        async def fake_start(backend, mode, prompt, on_progress, **kw):
            self.starts.append(kw)
            if error is not None:
                raise error
            job = Job(id="new", mode=mode, prompt=prompt, sandbox="x")
            job.state = state or JobState.COMPLETED
            job.error = job_error
            job.summary = "done"
            return job

        return patch("runner.pi_agent.PiBackend.start", new=fake_start)

    async def test_typed_confirm_while_busy_keeps_token_and_runs_nothing(self) -> None:
        from channel.types import InboundMessage
        from conveyor.web.web_chat import CollectingPort
        from handlers.tools.confirm import get_pending
        from handlers.tools.executors import PI_LANE_BUSY_TEXT
        from handlers.tools.runner import execute_confirmed_result

        self._set_lane_job("running")
        pending = self._pending()
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="lane-chat", message_id="m1", text="确认")
        port = CollectingPort()
        with self._patch_start():
            outcome = await execute_confirmed_result(msg, port, self.settings, pending.token)
        self.assertEqual(outcome.status, "lane_busy")
        self.assertFalse(outcome.executed)
        self.assertEqual(outcome.result, PI_LANE_BUSY_TEXT)
        self.assertEqual(port.result_text, PI_LANE_BUSY_TEXT)
        self.assertIs(get_pending(pending.token), pending)
        self.assertEqual(self.starts, [])

    async def test_web_approve_while_busy_returns_busy_and_keeps_card(self) -> None:
        from unittest.mock import patch
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.tools.confirm import get_pending
        from handlers.tools.executors import PI_LANE_BUSY_TEXT

        self._set_lane_job("running")
        pending = self._pending()
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok") as claim:
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(result["status"], "lane_busy")
        self.assertFalse(result["executed"])
        self.assertEqual(result["result"], PI_LANE_BUSY_TEXT)
        self.assertIs(get_pending(pending.token), pending)
        self.assertEqual(self.starts, [])
        claim.assert_not_called()

    async def test_the_conversation_shows_what_became_of_it_not_what_was_pressed(self) -> None:
        from unittest.mock import patch
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import build_history, decide_tool_approval

        store = get_transcript_store(self.settings)
        chat = session_identity("web", "lane-chat", "web-console")
        for relay, approve, shown in (
            ("ok", True, "approved"),
            ("ok", False, "denied"),
            ("unavailable", True, "pending"),  # nobody can tell whether it is still open, so it was not carried out
            ("rejected", True, "expired"),  # decided on another device
            ("approved", False, "expired"),
        ):
            with self.subTest(relay=relay, approve=approve):
                pending = self._pending()
                store.append(chat, "assistant", "⚠️ 危险操作需确认", channel="web", operator_id="web-console",
                             source_chat_id="lane-chat", kind="tool_approval",
                             metadata={"approval_id": pending.token, "tool_name": pending.tool_name, "arg": pending.arg})
                with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value=relay):
                    await decide_tool_approval(pending, approve, self.settings)
                cards = [m["approval"] for m in build_history(store.get_session(chat)) if m.get("approval")]
                self.assertEqual([card["status"] for card in cards if card["id"] == pending.token], [shown])

    async def test_same_token_executes_once_after_the_lane_frees(self) -> None:
        from unittest.mock import patch
        from conveyor.web.web_chat import decide_tool_approval

        self._set_lane_job("running")
        pending = self._pending()
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            busy = await decide_tool_approval(pending, True, self.settings)
            self._set_lane_job("completed")
            done = await decide_tool_approval(pending, True, self.settings)
            again = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(busy["status"], "lane_busy")
        self.assertEqual(done["status"], "accepted")
        self.assertTrue(done["executed"])
        self.assertEqual(again["status"], "expired")
        self.assertEqual(len(self.starts), 1)
        self.assertTrue(self.starts[0].get("destructive_confirmed"))

    async def test_start_losing_the_race_reports_nothing_deleted(self) -> None:
        from unittest.mock import patch
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.tools.confirm import get_pending
        from handlers.tools.executors import PI_LANE_BUSY_RACE_TEXT
        from runner.operators.run import LaneBusyError

        pending = self._pending()
        race = LaneBusyError("Job other is already running.")
        with self._patch_start(error=race), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertFalse(result["executed"])
        self.assertEqual(result["result"], PI_LANE_BUSY_RACE_TEXT)
        self.assertNotIn("LaneBusyError", result["result"])
        self.assertIsNone(get_pending(pending.token))

    async def test_unfinished_deletion_is_a_failure_and_is_recorded_once(self) -> None:
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.session import get_recent_turns
        from runner.types import JobState

        pending = self._pending()
        stopped = "单条命令运行超过 180 秒，任务已停止：rg x /srv。"
        with self._patch_start(state=JobState.FAILED, job_error=stopped), \
                patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["executed"])
        self.assertTrue(result["result"].startswith("删除没有完成，可能已经删掉一部分。请先检查，再重新发送删除请求。"))
        self.assertIn(stopped, result["result"])
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="lane-chat", message_id=None, text="")
        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["kind"], "codex")
        rows = get_transcript_store(self.settings).messages(session_identity("web", "lane-chat", "web-console"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["role"], "assistant")
        self.assertEqual(rows[0]["kind"], "tool_result")
        self.assertEqual(rows[0]["metadata"]["approval_id"], pending.token)
        self.assertEqual(rows[0]["metadata"]["decision"], "approved")

    async def test_start_error_is_a_failure_that_says_nothing_was_deleted_and_is_recorded_once(self) -> None:
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.session import get_recent_turns

        pending = self._pending()
        secret = "sk-abcdefghijklmnopqrstuvwxyz0123456789"
        with self._patch_start(error=ValueError(f"prompt too long, key {secret}")), \
                patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(result["status"], "failed")
        self.assertFalse(result["executed"])
        self.assertTrue(result["result"].startswith("删除没有开始，没有删除任何东西。原因：prompt too long"))
        self.assertNotIn(secret, result["result"])
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="lane-chat", message_id=None, text="")
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)
        rows = get_transcript_store(self.settings).messages(session_identity("web", "lane-chat", "web-console"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"]["approval_id"], pending.token)
        self.assertEqual(rows[0]["metadata"]["decision"], "approved")

    async def test_lane_race_is_a_failure_and_is_recorded_once(self) -> None:
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.session import get_recent_turns
        from handlers.tools.executors import PI_LANE_BUSY_RACE_TEXT
        from runner.operators.run import LaneBusyError

        pending = self._pending()
        with self._patch_start(error=LaneBusyError("Job other is already running.")), \
                patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["result"], PI_LANE_BUSY_RACE_TEXT)
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="lane-chat", message_id=None, text="")
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)
        rows = get_transcript_store(self.settings).messages(session_identity("web", "lane-chat", "web-console"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"]["approval_id"], pending.token)
        self.assertEqual(rows[0]["metadata"]["decision"], "approved")

    async def test_web_button_approve_stores_result_once_with_approval_metadata(self) -> None:
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import decide_tool_approval
        from conveyor.web.web_chat_history import build_history
        from handlers.session import get_recent_turns

        pending = self._pending()
        store = get_transcript_store(self.settings)
        sid = session_identity("web", "lane-chat", "web-console")
        store.append(
            sid, "assistant", "⚠️ 危险操作需确认", kind="tool_approval",
            channel="web", operator_id="web-console", source_chat_id="lane-chat",
            metadata={"approval_id": pending.token, "tool_name": "pi.destructive_task", "arg": pending.arg},
        )
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, True, self.settings)
        self.assertEqual(result["status"], "accepted")
        self.assertTrue(result["executed"])
        rows = store.messages(sid)
        self.assertEqual([(r["role"], r["kind"], r["content"]) for r in rows], [
            ("assistant", "tool_approval", "⚠️ 危险操作需确认"),
            ("assistant", "tool_result", "done"),
        ])
        self.assertEqual(rows[1]["metadata"]["approval_id"], pending.token)
        self.assertEqual(rows[1]["metadata"]["decision"], "approved")
        hist = build_history({"messages": rows})
        self.assertEqual(hist[0]["approval"]["status"], "approved")
        msg = InboundMessage(channel="web", operator_id="web-console", chat_id="lane-chat", message_id=None, text="")
        turns = get_recent_turns(self.settings, msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["kind"], "codex")

    async def test_web_typed_confirm_stores_result_once_without_duplicate_user(self) -> None:
        import queue
        from types import SimpleNamespace
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import WebChatPort, run_web_chat
        from handlers.session import get_recent_turns

        sid = session_identity("web", "typed-chat", "web-console")
        req = InboundMessage(channel="web", operator_id="web-console", chat_id="typed-chat", message_id="m1", text="删除 /tmp/x")
        await run_web_chat(req, WebChatPort(queue.Queue(), self.settings, sid, prompt=req.text),
                           self.settings, SimpleNamespace(name="pi"), req.text)
        confirm = InboundMessage(channel="web", operator_id="web-console", chat_id="typed-chat", message_id="m2", text="确认")
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            await run_web_chat(confirm, WebChatPort(queue.Queue(), self.settings, sid, prompt=confirm.text),
                               self.settings, SimpleNamespace(name="pi"), confirm.text)
        rows = get_transcript_store(self.settings).messages(sid)
        self.assertEqual([(r["role"], r["kind"], r["content"]) for r in rows], [
            ("user", "chat", "删除 /tmp/x"),
            ("assistant", "tool_approval", rows[1]["content"]),
            ("user", "chat", "确认"),
            ("assistant", "chat", "done"),
        ])
        turns = get_recent_turns(self.settings, confirm)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["kind"], "codex")

    async def test_telegram_approved_deletion_keeps_mirrored_transcript_rows(self) -> None:
        from unittest.mock import patch
        from channel.types import InboundMessage
        from conveyor.core.transcript_store import get_transcript_store, session_identity
        from conveyor.web.web_chat import CollectingPort
        from handlers.session import get_recent_turns
        from handlers.tools.confirm import create_pending
        from handlers.tools.runner import execute_confirmed_result

        pending = create_pending("pi.destructive_task", "删除 /tmp/x", "12345", "tg-chat", "telegram")
        msg = InboundMessage(channel="telegram", operator_id="12345", chat_id="tg-chat", message_id="m1", text="确认")
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            outcome = await execute_confirmed_result(msg, CollectingPort(), self.settings, pending.token)
        self.assertEqual(outcome.status, "accepted")
        self.assertTrue(outcome.executed)
        rows = get_transcript_store(self.settings).messages(session_identity("telegram", "tg-chat", "12345"))
        self.assertEqual([(r["role"], r["kind"], r["content"]) for r in rows], [
            ("user", "codex", "删除 /tmp/x"),
            ("assistant", "codex", "done"),
        ])
        self.assertEqual(len(get_recent_turns(self.settings, msg)), 1)

    async def test_reject_still_works_while_the_lane_is_busy(self) -> None:
        from unittest.mock import patch
        from conveyor.web.web_chat import decide_tool_approval
        from handlers.tools.confirm import get_pending

        self._set_lane_job("running")
        pending = self._pending()
        with self._patch_start(), patch("conveyor.channels.approval_relay.claim_local", return_value="ok"):
            result = await decide_tool_approval(pending, False, self.settings)
        self.assertEqual(result["status"], "rejected")
        self.assertIsNone(get_pending(pending.token))
        self.assertEqual(self.starts, [])


if __name__ == "__main__":
    unittest.main()
