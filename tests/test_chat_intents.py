"""Unit & HTTP tests for web chat intent detection, execution, and action cards."""
from __future__ import annotations

import asyncio
import http.client
import json
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from conveyor.agents import agent_supervisor as ags
from conveyor.agents import chat_intents
from conveyor.agents import goal_notify
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_service as svc
from conveyor.agents.intent_decider import Decision
from conveyor.core.transcript_store import get_transcript_store
from conveyor.web.web_chat import WebChatPort, build_history
from channel.types import InboundMessage
from tests.test_supervisor_api import TOKEN, _HttpHarness, _make_settings

_GOAL_ROLES = ("analyst", "implementer", "reviewer")


class _AlwaysAvailableExecutor:
    """Stand-in supervisor executor: behaves as if a coding CLI were installed."""

    name = "pool"

    def available(self) -> tuple[bool, str]:
        return True, "ok"

    async def run(self, **_kwargs: Any) -> Any:
        return ags.ExecutionResult(success=False, output="", error="test stub executor")


def _start_available_executor_patches(test: unittest.TestCase) -> None:
    """Report every supervisor executor as available for the whole test.

    Chat intent flows refuse to start a goal when no executor reports available
    (「目前没有可用的执行者…」), so without these stubs the goal-starting tests
    only pass on machines that happen to have a coding CLI installed. Tests that
    assert the refusal patch their own unavailable state inside the test body;
    those patches start afterwards and therefore still win.
    """
    caps_patch = patch.object(
        chat_intents.svc,
        "get_capabilities",
        return_value={
            "roles": {
                role: {
                    "executor": "pool",
                    "model": None,
                    "location": "local",
                    "available": True,
                    "reason": "",
                    "auto_selected": True,
                }
                for role in _GOAL_ROLES
            },
            "executors": [
                {"name": name, "label": label, "available": True, "reason": ""}
                for name, label in chat_intents.svc._UI_EXPOSED_EXECUTORS
            ],
            "coordinator": {"executor": "pool", "model": None, "available": True},
        },
    )
    caps_patch.start()
    test.addCleanup(caps_patch.stop)

    from tests.supervisor_patch_helpers import patch_get_executor
    executor_patch = patch_get_executor(lambda _settings, _name: _AlwaysAvailableExecutor())
    executor_patch.start()
    test.addCleanup(executor_patch.stop)


class _MemoryPort:
    def __init__(self, settings, session_id: str) -> None:
        self.settings = settings
        self.durable_session_id = session_id
        self.events: list[tuple[str, dict]] = []
        self.prompt = ""
        self._user_persisted = False
        self._delivered_final = False

    def emit(self, event: str, payload: dict) -> None:
        self.events.append((event, payload))

    def _persist_turn(self, msg, text: str, *, kind: str = "chat", metadata=None, final: bool = True) -> None:
        store = get_transcript_store(self.settings)
        ident = dict(channel=msg.channel, operator_id=msg.operator_id, source_chat_id=msg.chat_id)
        if not self._user_persisted:
            store.append(self.durable_session_id, "user", msg.text, kind="chat", **ident)
            self._user_persisted = True
        store.append(self.durable_session_id, "assistant", text, kind=kind, metadata=metadata, **ident)


class DetectIntentTests(unittest.TestCase):
    def test_detect_intent_positives_and_negatives(self) -> None:
        cases: list[tuple[str, str | None, str | None, int | None, str | None]] = [
            # --- create_project positives ---
            ("帮我创建一个 repo 叫 todo-app", "create_project", "todo-app", None, None),
            ("新建一个仓库，名为 billing-ui", "create_project", "billing-ui", None, None),
            ("创建一个叫 portal-web 的项目", "create_project", "portal-web", None, None),
            ("帮我建一个 Git 仓库 叫 demo_1", "create_project", "demo_1", None, None),
            ("帮我建个新项目，做一个番茄钟小网页，名字叫 sim-pomodoro", "create_project", "sim-pomodoro", None, "做一个番茄钟小网页"),
            ("帮我建个新项目，做一个番茄钟小网页，叫 sim-pomodoro", "create_project", "sim-pomodoro", None, "做一个番茄钟小网页"),
            ("我想做个记账小程序，帮我建个项目", "create_project", None, None, "我想做个记账小程序"),
            ("帮我建一个新的项目可以吗", "create_project", None, None, ""),
            ("帮我建个新项目吧", "create_project", None, None, ""),
            ("帮我新建个项目呗", "create_project", None, None, ""),
            ("帮我新建个项目好吗", "create_project", None, None, ""),
            ("帮我新建个项目行吗", "create_project", None, None, ""),
            ("老板让我开个新项目，帮我建个新项目", "create_project", None, None, None),
            ("帮我建个新项目，名字叫 abc", "create_project", "abc", None, ""),
            ("帮我建一个新项目叫 abc", "create_project", "abc", None, ""),
            ("帮我建新项目叫 abc", "create_project", "abc", None, ""),
            ("帮我建个新项目，做一个叫番茄钟的小网页", "create_project", None, None, "做一个叫番茄钟的小网页"),
            ("创建一个项目，用来管理客户名单，字段包括 name: string, phone", "create_project", None, None, "用来管理客户名单，字段包括 name: string, phone"),
            ("创建一个项目，用来管理客户名单，字段包括 name: my-crm，名字叫 my-crm", "create_project", "my-crm", None, "用来管理客户名单，字段包括 name: my-crm"),
            ("帮我建个项目，做一个点名网站，打开后显示：叫 Tom 起床", "create_project", None, None, "做一个点名网站，打开后显示：叫 Tom 起床"),
            ("帮我建个项目，做一个点名网站，打开后显示：名字叫 Tom 起床", "create_project", None, None, "做一个点名网站，打开后显示：名字叫 Tom 起床"),
            ("帮我建个项目，做一个点名网站，打开后显示：叫 Tom 起床，名字叫 roll-call", "create_project", "roll-call", None, "做一个点名网站，打开后显示：叫 Tom 起床"),
            ("帮我建个项目，打开后显示：叫 demo 起床，名字叫 demo", "create_project", "demo", None, "打开后显示：叫 demo 起床"),
            ("帮我建个新项目", "create_project", None, None, ""),
            ("新建项目 alpha", "create_project", "alpha", None, None),
            ("开一个新的代码库", "create_project", None, None, None),
            ("新建一个项目", "create_project", None, None, None),
            ("帮我创建一个 repo", "create_project", None, None, None),
            ("create a repo named cool-app", "create_project", "cool-app", None, None),
            ("create a new project called beta-api", "create_project", "beta-api", None, None),
            ("create a github repo", "create_project", None, None, None),
            ("create a new project", "create_project", None, None, None),
            ("create a new repo", "create_project", None, None, None),
            ("please create a new project", "create_project", None, None, None),
            ("please create a new project called ledger", "create_project", "ledger", None, None),
            ("Create a new project called ledger that tracks my daily expenses", "create_project", "ledger", None, None),
            ("新建一个项目叫 shop，持续改进 5 小时：做商城", "create_project", "shop", None, None),
            ("在 pm 上持续改进 2 小时：做一个能创建项目和任务的看板", "start_timed_goal", "pm", 120, None),
            ("持续改进 2 小时：做一个能创建项目和任务的看板", "start_timed_goal", None, 120, None),
            ("帮我创建一个 GitHub repo 叫 gh-demo", "create_project", "gh-demo", None, None),
            # --- start_timed_goal positives ---
            ("你来迭代十个小时，把首页做好", "start_timed_goal", None, 600, "把首页做好"),
            ("持续改进 3 小时，完善测试", "start_timed_goal", None, 180, "完善测试"),
            ("持续改两个小时：修掉所有警告", "start_timed_goal", None, 120, "修掉所有警告"),
            ("跑半小时", "start_timed_goal", None, 30, ""),
            ("帮我在 todo-app 上干十二个小时，优化性能", "start_timed_goal", "todo-app", 720, "优化性能"),
            ("跑 1.5h，把文档补齐", "start_timed_goal", None, 90, "把文档补齐"),
            ("在 my-app 上迭代一个小时，修好登录", "start_timed_goal", "my-app", 60, "修好登录"),
            ("持续优化两小时半，整理样式", "start_timed_goal", None, 150, "整理样式"),
            ("iterate on todo-app for 4 hours to fix login", "start_timed_goal", "todo-app", 240, "fix login"),
            ("work for 2h", "start_timed_goal", None, 120, ""),
            ("在 repo_1 上跑 45 分钟，跑一遍端到端测试", "start_timed_goal", "repo_1", 45, "跑一遍端到端测试"),
            # --- filler / connector stripping after duration ---
            ("那你来迭代十个小时吧，把它做成一个好用的待办应用", "start_timed_goal", None, 600, "把它做成一个好用的待办应用"),
            ("那你来迭代 2 小时呢，然后把测试补齐吧！", "start_timed_goal", None, 120, "把测试补齐"),
            ("持续改进三小时啊，那么就优化一下性能嘛。", "start_timed_goal", None, 180, "优化一下性能"),
            ("在 todo-app 上跑半小时哈：并且把文档写好！", "start_timed_goal", "todo-app", 30, "把文档写好"),
            ("把它做成一个好用的待办应用，跑十个小时吧", "start_timed_goal", None, 600, "把它做成一个好用的待办应用"),
            ("那你来迭代十个小时吧", "start_timed_goal", None, 600, ""),
            # --- negatives (questions, past tense, negations, general chat) ---
            ("怎么创建 repo？", None, None, None, None),
            ("怎么新建一个项目？", None, None, None, None),
            ("不要建个新项目，名字叫 abc", None, None, None, None),
            ("我要开一个新项目的会，帮我列议程", None, None, None, None),
            ("老板让我开个新项目，你帮我想想从哪下手", None, None, None, None),
            ("帮我写一封邮件，说我们要搞个新项目，邀请大家周五开会", None, None, None, None),
            ("下周公司要开新项目启动会，帮我写个开场白", None, None, None, None),
            ("我要开一个项目的会", None, None, None, None),
            ("老板让我开个新项目，做一个番茄钟，名字叫 foo", None, None, None, None),
            ("我要开一个新项目的会，名字叫 foo", None, None, None, None),
            ("repo 是什么", None, None, None, None),
            ("迭代十个小时要花多少钱", None, None, None, None),
            ("我昨天迭代了十个小时", None, None, None, None),
            ("我上周创建了一个 repo", None, None, None, None),
            ("刚才建了个项目", None, None, None, None),
            ("不要创建 repo", None, None, None, None),
            ("别跑了，先停一下", None, None, None, None),
            ("how to create a repo?", None, None, None, None),
            ("what is a repository", None, None, None, None),
            ("I iterated for 5 hours yesterday", None, None, None, None),
            ("/goal 把测试修好", None, None, None, None),
            ("今天天气怎么样", None, None, None, None),
        ]
        self.assertGreaterEqual(len(cases), 25)
        for text, exp_kind, exp_proj, exp_dur, exp_goal in cases:
            with self.subTest(text=text):
                got = chat_intents.detect_intent(text)
                if exp_kind is None:
                    self.assertIsNone(got)
                else:
                    self.assertIsNotNone(got)
                    assert got is not None
                    self.assertEqual(got.kind, exp_kind)
                    self.assertEqual(got.project_name, exp_proj)
                    self.assertEqual(got.duration_minutes, exp_dur)
                    if exp_goal is not None:
                        self.assertEqual(got.goal_text, exp_goal)

    def test_github_flag_extracted(self) -> None:
        got = chat_intents.detect_intent("帮我建一个 GitHub repo 叫 my-web")
        self.assertIsNotNone(got)
        assert got is not None
        self.assertTrue(got.mentions_github)
        self.assertEqual(got.project_name, "my-web")

    def test_short_goal_title_first_clause_and_boundaries(self) -> None:
        self.assertEqual(
            chat_intents._short_goal_title("把它做成一个好用的待办应用，支持增删改查和本地存储"),
            "把它做成一个好用的待办应用",
        )
        long_cjk = chat_intents._short_goal_title("把整个项目的首页界面交互体验和响应式布局全部重做一遍，加上测试")
        self.assertLessEqual(len(long_cjk), 24)
        self.assertTrue(long_cjk.endswith("…"))

        word_bound = chat_intents._short_goal_title("给这个项目加上完整的 authentication 和 authorization 机制")
        self.assertEqual(word_bound, "给这个项目加上完整的…")
        self.assertLessEqual(len(word_bound), 24)

        self.assertEqual(
            chat_intents._short_goal_title("fix v1.5 layout, and add dark mode"),
            "fix v1.5 layout",
        )

    def test_extract_project_description(self) -> None:
        cases = [
            ("帮我建个新项目，做一个番茄钟小网页，名字叫 sim-pomodoro", "做一个番茄钟小网页"),
            ("帮我创建一个 repo 叫 todo-app，做一个待办应用", "做一个待办应用"),
            ("帮我创建一个 repo 叫 todo-app", ""),
            ("帮我创建一个项目，名字叫 sim-pomodoro", ""),
            ("帮我创建一个项目，做一个番茄钟小网页，叫 sim-pomodoro", "做一个番茄钟小网页"),
            ("帮我创建一个 repo 叫 todo-app，做一个叫番茄钟的小网页", "做一个叫番茄钟的小网页"),
            ("帮我建一个叫 portal-web 的项目，用于管理后台", "用于管理后台"),
            ("帮我创建一个项目，。！", ""),
            ("帮我创建一个项目，的", ""),
            ("create a repo named cool-app to build a timer", "build a timer"),
            ("Create a new project called ledger that tracks my daily expenses", "that tracks my daily expenses"),
            ("帮我建一个新的项目可以吗", ""),
            ("帮我新建个项目呗，谢谢", ""),
            ("在 GitHub 上新建一个仓库叫 demo", ""),
            ("帮我在 GitHub 上新建一个仓库叫 demo", ""),
            ("帮我新建个项目行吗", ""),
            ("帮我新建个项目好吗", ""),
            ("麻烦了，帮我新建个项目", ""),
            ("帮我建一个项目，做一个待办应用，谢谢", "做一个待办应用"),
            ("create a new project called demo, please", ""),
            ("can you create a new project called demo, thank you", ""),
            ("帮我建一个项目，做一个工具在 GitHub 上展示星标", "做一个工具在 GitHub 上展示星标"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(chat_intents._extract_project_description(text), expected)

        parsed_en = chat_intents.detect_intent("Create a new project called ledger that tracks my daily expenses")
        self.assertIsNotNone(parsed_en)
        self.assertEqual(parsed_en.kind, "create_project")
        self.assertEqual(parsed_en.project_name, "ledger")
        self.assertEqual(parsed_en.goal_text, "that tracks my daily expenses")

        parsed_prefill = chat_intents.detect_intent("在 pm 上持续改进 2 小时：做一个能创建项目和任务的看板")
        self.assertIsNotNone(parsed_prefill)
        self.assertEqual(parsed_prefill.kind, "start_timed_goal")
        self.assertEqual(parsed_prefill.project_name, "pm")
        self.assertEqual(parsed_prefill.duration_minutes, 120)
        self.assertEqual(parsed_prefill.goal_text, "做一个能创建项目和任务的看板")

        parsed_create_with_dur = chat_intents.detect_intent("新建一个项目叫 shop，持续改进 5 小时：做商城")
        self.assertIsNotNone(parsed_create_with_dur)
        self.assertEqual(parsed_create_with_dur.kind, "create_project")
        self.assertEqual(parsed_create_with_dur.project_name, "shop")
        self.assertEqual(parsed_create_with_dur.goal_text, "持续改进 5 小时：做商城")

        for empty_req in (
            "帮我建一个新的项目可以吗",
            "帮我新建个项目呗，谢谢",
            "在 GitHub 上新建一个仓库叫 demo",
            "please create a new project",
        ):
            with self.subTest(empty_req=empty_req):
                parsed = chat_intents.detect_intent(empty_req)
                self.assertIsNotNone(parsed)
                self.assertEqual(parsed.kind, "create_project")
                self.assertEqual(parsed.goal_text, "")

        long_desc = "a" * 350
        extracted = chat_intents._extract_project_description(f"帮我创建一个项目，做 {long_desc}")
        self.assertEqual(len(extracted), chat_intents.MAX_PROJECT_DESCRIPTION_CHARS)
        self.assertTrue(extracted.startswith("做 a"))

    def test_is_activity_question_exact_match_only(self) -> None:
        for text in ("你在干嘛", "你在干嘛？", "在忙什么", "在忙什么?", "你在做什么。", "现在在跑什么！", "  你在干嘛  "):
            with self.subTest(text=text):
                self.assertTrue(chat_intents.is_activity_question(text))
        for text in ("", "你在干嘛，帮我查日志", "我想知道你在做什么功能", "我不在忙什么", "现在在跑什么测试"):
            with self.subTest(text=text):
                self.assertFalse(chat_intents.is_activity_question(text))

    def test_classify_intent_fallback_strict_json_and_error_safety(self) -> None:
        with tempfile.TemporaryDirectory(prefix="conveyor-ci-cls-") as tmp:
            settings = _make_settings(Path(tmp) / "env")

            async def valid_model(_messages):
                return {
                    "content": json.dumps({
                        "intent": "start_timed_goal",
                        "project_name": "todo-app",
                        "duration_minutes": 180,
                        "goal_text": "整理代码",
                    })
                }

            res = asyncio.run(chat_intents.classify_intent("请帮我给 todo-app 项目持续推进多轮直到天亮", settings, model=valid_model))
            self.assertIsNotNone(res)
            assert res is not None
            self.assertEqual(res.kind, "start_timed_goal")
            self.assertEqual(res.duration_minutes, 180)
            self.assertEqual(res.project_name, "todo-app")

            async def bad_json_model(_messages):
                return {"content": "not json"}

            self.assertIsNone(
                asyncio.run(chat_intents.classify_intent("项目要不要持续三小时", settings, model=bad_json_model))
            )

            async def bad_range_model(_messages):
                return {"content": '{"intent":"start_timed_goal","duration_minutes":5,"goal_text":"x"}'}

            self.assertIsNone(
                asyncio.run(chat_intents.classify_intent("项目跑一下小时吧", settings, model=bad_range_model))
            )


class ChatIntentsFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-chat-intents-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root / "env")
        self.session_id = "web:web-console:test-intent-session"
        _start_available_executor_patches(self)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _send(self, text: str) -> _MemoryPort:
        port = _MemoryPort(self.settings, self.session_id)
        msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id="test-intent-session",
            message_id="m1",
            text=text,
            chat_type="p2p",
        )
        handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, self.settings, text))
        self.assertTrue(handled)
        return port

    def test_create_project_end_to_end_and_duplicate_and_invalid(self) -> None:
        port = self._send("帮我创建一个 repo 叫 todo-app")
        self.assertEqual(len(port.events), 1)
        ev, payload = port.events[0]
        self.assertEqual(ev, "message")
        self.assertIn("已创建项目 todo-app（空的 Git 仓库），可以开始了。", payload["text"])
        card = payload["action_card"]
        labels = [b["label"] for b in card["buttons"]]
        self.assertEqual(labels, ["打开项目", "让它开始干活"])

        repos = svc.list_repositories(self.settings)
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0]["name"], "todo-app")
        managed_wts = [w for w in repos[0]["worktrees"] if w["managed"] and not w["is_main"]]
        self.assertEqual(len(managed_wts), 1)

        # build_history resolves action_card cleanly.
        session = get_transcript_store(self.settings).get_session(self.session_id)
        hist = build_history(session, settings=self.settings)
        assistant_msgs = [m for m in hist if m["role"] == "assistant"]
        self.assertIn("action_card", assistant_msgs[-1])

        # Duplicate name -> says already exists & offers 打开项目.
        dup_port = self._send("帮我创建一个 repo 叫 todo-app")
        _, dup_payload = dup_port.events[0]
        self.assertIn("已经", dup_payload["text"])
        self.assertEqual([b["label"] for b in dup_payload["action_card"]["buttons"]], ["打开项目"])

        # Invalid name -> service's Chinese error.
        bad_port = self._send("帮我创建一个 repo 叫 -bad")
        _, bad_payload = bad_port.events[0]
        self.assertNotIn("action_card", bad_payload)
        self.assertIn("项目名称", bad_payload["text"])

    def test_create_project_pending_followup_and_expiry(self) -> None:
        ask_port = self._send("帮我创建一个 repo")
        self.assertEqual(ask_port.events[0][1]["text"], "项目叫什么名字？（英文字母、数字、短横线）")

        # Next owner message creates the project cleanly.
        follow_port = self._send("my-first-app")
        self.assertIn("已创建项目 my-first-app", follow_port.events[0][1]["text"])
        self.assertEqual(svc.list_repositories(self.settings)[0]["name"], "my-first-app")

        # Expiry after 10 minutes: no longer consumes unrelated next message.
        base_time = 1000.0
        with patch("conveyor.agents.chat_intents.time.time", return_value=base_time):
            self._send("新建一个项目")
        with patch("conveyor.agents.chat_intents.time.time", return_value=base_time + chat_intents.PENDING_TTL_SECONDS + 5):
            port = _MemoryPort(self.settings, self.session_id)
            msg = InboundMessage(
                channel="web",
                operator_id="web-console",
                chat_id="test-intent-session",
                message_id="m2",
                text="not-a-project-anymore",
                chat_type="p2p",
            )
            handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, self.settings, msg.text))
            self.assertFalse(handled)

    def test_create_project_github_mention_never_calls_github(self) -> None:
        self.settings = replace(self.settings, github_token="ghp_dummy_token_for_test")
        port = self._send("帮我建一个 GitHub repo 叫 hosted-only")
        payload = port.events[0][1]
        self.assertIn("GitHub", payload["text"])
        self.assertEqual(svc.list_repositories(self.settings), [])
        card = payload["action_card"]
        create_btn = card["buttons"][0]
        self.assertEqual(create_btn["action"], "create_hosted_project")
        status, res = chat_intents.execute_action(None, self.settings, create_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertTrue(res["ok"])
        self.assertEqual(svc.list_repositories(self.settings)[0]["name"], "hosted-only")

    def test_start_timed_goal_confirmation_creation_and_replay_rejected(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")
        long_outcome = "把它做成一个好用的待办应用，支持增删改查、标签筛选、本地存储和深色模式"
        port = self._send(f"那你来迭代十个小时吧，{long_outcome}")
        payload = port.events[0][1]
        self.assertIn(f"准备在 todo-app 上持续改进 10 小时：{long_outcome}", payload["text"])
        self.assertIn("时间到或者模型额度用完会自动停。", payload["text"])
        self.assertIn(
            "这个项目还没有自动检查：会让执行者先写一个 scripts/check.sh 跑真正的测试，之后每一轮都用它来验证。",
            payload["text"],
        )
        self.assertNotIn("执行者：", payload["text"])
        card = payload["action_card"]
        self.assertEqual([b["label"] for b in card["buttons"]], ["开始", "每轮等我确认", "改一改", "取消"])

        captured: dict[str, object] = {}
        orig_create_goal = goals_mod.create_goal

        def spy_create_goal(server, settings, body):
            captured.update(body)
            return orig_create_goal(server, settings, body)

        start_btn_id = card["buttons"][0]["id"]
        with patch.object(goals_mod, "create_goal", side_effect=spy_create_goal):
            status, res = chat_intents.execute_action(None, self.settings, start_btn_id)
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(captured["duration_minutes"], 600)
        self.assertEqual(captured["mode"], "continuous")
        self.assertEqual(captured["outcome"], long_outcome)
        self.assertEqual(captured["title"], "把它做成一个好用的待办应用")
        goals = goals_mod.list_goals(self.settings)
        self.assertEqual(goals[0]["title"], "把它做成一个好用的待办应用")
        self.assertEqual(goals[0]["outcome"], long_outcome)

        # Backend supports duration_minutes, so the goal has deadline_at; reply uses a relative phrase
        # (never a server-clock HH:MM) while the action card carries the ISO UTC deadline_at.
        follow_text = res["follow_up_message"]["text"]
        self.assertEqual(
            follow_text,
            "已经开始了，大约 10 小时后结束。随时在 项目 › 目标 里看进度或停止。",
        )
        self.assertNotRegex(follow_text, r"\b\d{1,2}:\d{2}\b")
        follow_card = res["follow_up_message"]["action_card"]
        self.assertTrue(follow_card["deadline_at"])
        self.assertEqual(goals[0]["mode"], "continuous")
        self.assertTrue(goals[0]["deadline_at"])

        # Replay of same action_id -> 409 rejected.
        replay_status, replay_body = chat_intents.execute_action(None, self.settings, start_btn_id)
        self.assertEqual(replay_status, HTTPStatus.CONFLICT)
        self.assertEqual(replay_body["error_code"], "action_already_used")

        # Clicking 开始 on a no-checks repo automatically stores ["check-script"].
        from conveyor.agents import supervisor_validation

        repos = svc.list_repositories(self.settings)
        val_state = supervisor_validation.get_repo_validation(self.settings, repos[0]["id"])
        self.assertEqual(val_state["selected"], ["check-script"])
        self.assertEqual(val_state["source"], "repo")

        # Manual, Edit AND Cancel buttons on the same already-used card -> 409 rejected.
        manual_btn_id = card["buttons"][1]["id"]
        manual_status, _ = chat_intents.execute_action(None, self.settings, manual_btn_id)
        self.assertEqual(manual_status, HTTPStatus.CONFLICT)
        edit_btn_id = card["buttons"][2]["id"]
        edit_status, _ = chat_intents.execute_action(None, self.settings, edit_btn_id)
        self.assertEqual(edit_status, HTTPStatus.CONFLICT)
        cancel_btn_id = card["buttons"][3]["id"]
        cancel_status, _ = chat_intents.execute_action(None, self.settings, cancel_btn_id)
        self.assertEqual(cancel_status, HTTPStatus.CONFLICT)

    def test_start_timed_goal_with_deadline_at_and_executor_summary_formats(self) -> None:
        svc.create_managed_project(self.settings, name="todo-app")

        # 1. All roles = pool -> "由执行者池自动安排"
        with patch.object(
            chat_intents.svc,
            "get_capabilities",
            return_value={
                "roles": {
                    "analyst": {"executor": "pool", "available": True},
                    "implementer": {"executor": "pool", "available": True},
                    "reviewer": {"executor": "pool", "available": True},
                }
            },
        ):
            pool_port = self._send("迭代十个小时，把首页做好")
        pool_text = pool_port.events[0][1]["text"]
        self.assertIn("由执行者池自动安排。", pool_text)
        self.assertNotIn("执行者：", pool_text)
        self.assertNotIn("自动轮换", pool_text)

        # 2. Distinct non-pool executors -> listed once cleanly ("用 Pi 和 Claude Code")
        with patch.object(
            chat_intents.svc,
            "get_capabilities",
            return_value={
                "roles": {
                    "analyst": {"executor": "pi", "available": True},
                    "implementer": {"executor": "claude", "available": True},
                    "reviewer": {"executor": "pi", "available": True},
                }
            },
        ):
            mixed_port = self._send("迭代两小时，完善测试")
        mixed_payload = mixed_port.events[0][1]
        self.assertIn("用 Pi 和 Claude Code。", mixed_payload["text"])
        self.assertNotIn("执行者：", mixed_payload["text"])

        # 3. Backend returns deadline_at -> reply stays relative and card carries ISO UTC deadline_at.
        deadline_iso = "2026-11-15T18:30:00Z"
        start_btn_id = mixed_payload["action_card"]["buttons"][0]["id"]
        with patch.object(
            goals_mod,
            "create_goal",
            return_value={
                "id": "goal-deadlined",
                "max_iterations": 20,
                "deadline_at": deadline_iso,
            },
        ):
            status, res = chat_intents.execute_action(None, self.settings, start_btn_id)
        self.assertEqual(status, HTTPStatus.OK)
        follow_text = res["follow_up_message"]["text"]
        self.assertEqual(
            follow_text,
            "已经开始了，大约 2 小时后结束。随时在 项目 › 目标 里看进度或停止。",
        )
        self.assertNotRegex(follow_text, r"\b\d{1,2}:\d{2}\b")
        follow_card = res["follow_up_message"]["action_card"]
        self.assertEqual(follow_card["deadline_at"], "2026-11-15T18:30:00+00:00")
        stored_card = chat_intents.get_action_card(self.settings, follow_card["id"])
        self.assertIsNotNone(stored_card)
        assert stored_card is not None
        self.assertEqual(stored_card["deadline_at"], "2026-11-15T18:30:00+00:00")

    def test_edit_button_claims_card_and_navigation_only_stays_usable(self) -> None:
        # 1. Create project card: 打开项目 (nav-only) + 让它开始干活 (action).
        proj_port = self._send("帮我创建一个 repo 叫 nav-demo")
        proj_card = proj_port.events[0][1]["action_card"]
        open_btn = next(b for b in proj_card["buttons"] if b["action"] == "open_project")
        prefill_btn = next(b for b in proj_card["buttons"] if b["action"] == "prefill_timed_goal")

        # Clicking navigation-only 打开项目 leaves card unused so action button still works.
        nav_status, nav_res = chat_intents.execute_action(None, self.settings, open_btn["id"])
        self.assertEqual(nav_status, HTTPStatus.OK)
        self.assertFalse(nav_res["card"]["used"])

        # Claiming 让它开始干活 marks card used...
        act_status, act_res = chat_intents.execute_action(None, self.settings, prefill_btn["id"])
        self.assertEqual(act_status, HTTPStatus.OK)
        self.assertTrue(act_res["card"]["used"])
        self.assertEqual(act_res["outcome"], "已填到输入框，确认后发送就开始")
        self.assertEqual(
            act_res["client_action"],
            {"type": "prefill_chat", "text": "在 nav-demo 上持续改进 2 小时："},
        )

        # ...yet navigation-only 打开项目 STILL stays usable afterwards!
        nav_after_status, nav_after_res = chat_intents.execute_action(None, self.settings, open_btn["id"])
        self.assertEqual(nav_after_status, HTTPStatus.OK)
        self.assertTrue(nav_after_res["card"]["used"])

        # 2. Timed goal card: claiming 改一改 marks whole card used -> 开始 and 取消 return 409.
        goal_port = self._send("持续改进 2 小时，整理页面")
        goal_card = goal_port.events[0][1]["action_card"]
        by_label = {b["label"]: b for b in goal_card["buttons"]}
        start_btn = by_label["开始"]
        edit_btn = by_label["改一改"]
        cancel_btn = by_label["取消"]
        edit_status, edit_res = chat_intents.execute_action(None, self.settings, edit_btn["id"])
        self.assertEqual(edit_status, HTTPStatus.OK)
        self.assertTrue(edit_res["card"]["used"])
        self.assertEqual(edit_res["client_action"]["type"], "edit_timed_goal")

        start_after_status, _ = chat_intents.execute_action(None, self.settings, start_btn["id"])
        self.assertEqual(start_after_status, HTTPStatus.CONFLICT)
        cancel_after_status, _ = chat_intents.execute_action(None, self.settings, cancel_btn["id"])
        self.assertEqual(cancel_after_status, HTTPStatus.CONFLICT)

    def test_ambiguous_project_picks_from_buttons_and_executor_refusal(self) -> None:
        svc.create_managed_project(self.settings, name="proj-a")
        svc.create_managed_project(self.settings, name="proj-b")
        # Clear recent_repo_id by using a fresh session.
        self.session_id = "web:web-console:fresh-session"
        port = self._send("持续改进两小时，修好登录")
        payload = port.events[0][1]
        self.assertIn("在哪个项目上干？", payload["text"])
        btn_labels = [b["label"] for b in payload["action_card"]["buttons"]]
        self.assertEqual(set(btn_labels), {"proj-a", "proj-b"})

        # Pick proj-b -> follows up with confirmation card.
        pick_btn = next(b for b in payload["action_card"]["buttons"] if b["label"] == "proj-b")
        status, res = chat_intents.execute_action(None, self.settings, pick_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        confirm_card = res["follow_up_message"]["action_card"]
        self.assertIn("proj-b", confirm_card["text"])

        # Simulate executor_check_failed refusal.
        start_btn = confirm_card["buttons"][0]
        with patch.object(
            goals_mod,
            "create_goal",
            side_effect=svc.SupervisorServiceError(
                HTTPStatus.CONFLICT,
                "执行者检查未通过，请先确认执行环境",
                code="executor_check_failed",
            ),
        ):
            r_status, r_res = chat_intents.execute_action(None, self.settings, start_btn["id"])
        self.assertEqual(r_status, HTTPStatus.OK)
        self.assertIn("执行者检查未通过", r_res["follow_up_message"]["text"])
        self.assertEqual(r_res["follow_up_message"]["action_card"]["buttons"][0]["action"], "open_workers")

    def test_timed_goal_relative_phrases_and_no_server_clock_hhmm(self) -> None:
        cases = (
            (30, "大约 30 分钟后结束"),
            (90, "大约 1 小时 30 分后结束"),
            (600, "大约 10 小时后结束"),
            (1440, "大约 24 小时后结束"),
        )
        for minutes, expected_phrase in cases:
            self.assertEqual(chat_intents.format_relative_deadline_zh(minutes), expected_phrase)

        created = svc.create_managed_project(self.settings, name="rel-proj")
        repo_id = created["repository"]["id"]
        for minutes, expected_phrase in cases:
            card = chat_intents.create_action_card(
                self.settings,
                session_id=self.session_id,
                title="确认开始持续改进",
                text="confirm",
                buttons=[
                    {
                        "label": "开始",
                        "action": "confirm_start_timed_goal",
                        "style": "primary",
                        "client_payload": {},
                        "server_payload": {
                            "repo_id": repo_id,
                            "duration_minutes": minutes,
                            "goal_text": f"测试 {minutes} 分钟",
                        },
                    }
                ],
            )
            with patch.object(
                goals_mod,
                "create_goal",
                return_value={
                    "id": f"goal-{minutes}",
                    "max_iterations": 20,
                    "deadline_at": "2026-11-15T18:30:00Z",
                },
            ):
                status, res = chat_intents.execute_action(None, self.settings, card["buttons"][0]["id"])
            self.assertEqual(status, HTTPStatus.OK)
            follow_text = res["follow_up_message"]["text"]
            self.assertEqual(
                follow_text,
                f"已经开始了，{expected_phrase}。随时在 项目 › 目标 里看进度或停止。",
            )
            self.assertNotRegex(follow_text, r"\b\d{1,2}:\d{2}\b")
            self.assertEqual(
                res["follow_up_message"]["action_card"]["deadline_at"],
                "2026-11-15T18:30:00+00:00",
            )

    def test_timed_goal_manual_confirm_leaves_validation_empty(self) -> None:
        from conveyor.agents import supervisor_validation

        created = svc.create_managed_project(self.settings, name="manual-proj")
        repo_id = created["repository"]["id"]
        port = self._send("在 manual-proj 上持续改进 2 小时，整理代码")
        payload = port.events[0][1]
        self.assertIn("scripts/check.sh", payload["text"])
        card = payload["action_card"]
        self.assertEqual([b["label"] for b in card["buttons"]], ["开始", "每轮等我确认", "改一改", "取消"])

        manual_btn = next(b for b in card["buttons"] if b["label"] == "每轮等我确认")
        status, res = chat_intents.execute_action(None, self.settings, manual_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertTrue(res["ok"])
        self.assertEqual(len(goals_mod.list_goals(self.settings)), 1)
        val_state = supervisor_validation.get_repo_validation(self.settings, repo_id)
        self.assertEqual(val_state["selected"], [])
        self.assertEqual(val_state["source"], "none")

    def test_timed_goal_repo_with_checks_keeps_unchanged_card(self) -> None:
        from conveyor.agents import supervisor_validation

        created = svc.create_managed_project(self.settings, name="checked-proj")
        repo_id = created["repository"]["id"]
        repo_path = Path(created["repository"]["path"])
        (repo_path / "Makefile").write_text("test:\n\t@true\n", encoding="utf-8")
        supervisor_validation.set_repo_validation(self.settings, repo_id, ["make-test"])

        port = self._send("在 checked-proj 上持续改进 2 小时，修好接口")
        payload = port.events[0][1]
        self.assertNotIn("scripts/check.sh", payload["text"])
        self.assertNotIn("还没有自动检查", payload["text"])
        card = payload["action_card"]
        self.assertEqual([b["label"] for b in card["buttons"]], ["开始", "改一改", "取消"])

        start_btn = card["buttons"][0]
        status, res = chat_intents.execute_action(None, self.settings, start_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertTrue(res["ok"])
        # Existing validation selection must remain intact.
        val_state = supervisor_validation.get_repo_validation(self.settings, repo_id)
        self.assertEqual(val_state["selected"], ["make-test"])

    def test_duration_clamp_note(self) -> None:
        svc.create_managed_project(self.settings, name="test-proj")

        # 1. 20 分钟 → 30 (clamped)
        port1 = self._send("在 test-proj 上持续迭代 20 分钟")
        text1 = port1.events[0][1]["text"]
        self.assertIn("半小时", text1)
        self.assertIn("你说的是 20 分钟，最短是半小时，所以按半小时安排。", text1)

        # 2. 30 小时 → 1440 (clamped)
        port2 = self._send("在 test-proj 上持续迭代 30 小时")
        text2 = port2.events[0][1]["text"]
        self.assertIn("24 小时", text2)
        self.assertIn("你说的是 30 小时，最长是 24 小时，所以按 24 小时安排。", text2)

        # 3. 2 小时 → 120 (not clamped)
        port3 = self._send("在 test-proj 上持续迭代 2 小时")
        text3 = port3.events[0][1]["text"]
        self.assertIn("2 小时", text3)
        self.assertNotIn("你说的是", text3)

    def test_duration_clamp_note_survives_project_picker(self) -> None:
        svc.create_managed_project(self.settings, name="alpha-proj")
        svc.create_managed_project(self.settings, name="beta-proj")
        port = self._send("迭代 20 分钟，加一个帮助说明")
        card = port.events[0][1]["action_card"]
        pick = next(b for b in card["buttons"] if b["label"] == "beta-proj")
        status, res = chat_intents.execute_action(None, self.settings, pick["id"])
        self.assertEqual(status, HTTPStatus.OK)
        follow_up = json.dumps(res, ensure_ascii=False)
        self.assertIn("准备在 beta-proj 上持续改进 半小时", follow_up)
        self.assertIn("你说的是 20 分钟，最短是半小时，所以按半小时安排。", follow_up)



class ChatActionsHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        _start_available_executor_patches(self)

    def test_http_chat_actions_executes_server_payload_only_and_rejects_replay(self) -> None:
        # Cleanups run LIFO: close client conn -> close HTTP server & worker ->
        # drain async goal_notify queue -> remove temp dir.
        tmp_dir = tempfile.TemporaryDirectory(prefix="conveyor-ci-http-")
        self.addCleanup(tmp_dir.cleanup)
        self.addCleanup(goal_notify.drain)

        settings = _make_settings(Path(tmp_dir.name) / "env")
        created = svc.create_managed_project(settings, name="web-repo")
        repo_id = created["repository"]["id"]
        card = chat_intents.create_action_card(
            settings,
            session_id="web:web-console:default",
            title="确认开始持续改进",
            text="准备在 web-repo 上持续改进 2 小时：修好页面。",
            buttons=[
                {
                    "label": "开始",
                    "action": "confirm_start_timed_goal",
                    "style": "primary",
                    "client_payload": {},
                    "server_payload": {
                        "repo_id": repo_id,
                        "duration_minutes": 120,
                        "goal_text": "修好页面",
                    },
                }
            ],
        )
        btn_id = card["buttons"][0]["id"]
        h = _HttpHarness(settings)
        self.addCleanup(h.close)
        conn = http.client.HTTPConnection("127.0.0.1", h.port, timeout=10)
        self.addCleanup(conn.close)

        conn.request(
            "POST",
            "/api/chat/actions",
            body=json.dumps({
                "action_id": btn_id,
                # Client attempts to tamper with duration & repo_id; must be ignored!
                "duration_minutes": 1440,
                "repo_id": "forged-repo",
            }),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(resp.status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["card"]["used"])
        goals = goals_mod.list_goals(settings)
        self.assertEqual(len(goals), 1)
        self.assertEqual(goals[0]["repo_id"], repo_id)

        # Replay same action_id -> HTTP 409.
        conn.request(
            "POST",
            "/api/chat/actions",
            body=json.dumps({"action_id": btn_id}),
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        resp2 = conn.getresponse()
        resp2.read()
        self.assertEqual(resp2.status, 409)


class ChatIntentsFailSafeTests(unittest.TestCase):
    def test_db_path_uses_codex_memory_root_state(self) -> None:
        with tempfile.TemporaryDirectory(prefix="conveyor-ci-dbpath-") as tmp:
            settings = SimpleNamespace(codex_memory_root=Path(tmp))
            db_path = chat_intents._db_path(settings)
            expected_state = Path(tmp).resolve() / "state"
            self.assertEqual(db_path, expected_state / "chat_intents.sqlite3")
            self.assertTrue(expected_state.is_dir())

    def test_has_pending_or_detected_intent_fails_safe_on_db_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="conveyor-ci-ro1-") as tmp:
            settings = SimpleNamespace(codex_memory_root=Path(tmp))
            with (
                patch(
                    "conveyor.agents.chat_intents._connect",
                    side_effect=OSError(30, "Read-only file system"),
                ),
                patch(
                    "conveyor.agents.intents.store._connect",
                    side_effect=OSError(30, "Read-only file system"),
                ),
            ):
                with self.assertLogs(chat_intents.logger, level="ERROR") as logs:
                    self.assertFalse(chat_intents.has_pending_or_detected_intent(settings, "s", "你好"))
                self.assertTrue(any("chat intent state unavailable" in entry for entry in logs.output))
                with self.assertLogs(chat_intents.logger, level="ERROR"):
                    self.assertTrue(
                        chat_intents.has_pending_or_detected_intent(settings, "s", "帮我创建一个 repo 叫 x")
                    )

    def test_maybe_handle_web_chat_returns_false_on_db_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="conveyor-ci-ro2-") as tmp:
            settings = SimpleNamespace(codex_memory_root=Path(tmp))
            port = _MemoryPort(settings, "web:web-console:s")
            msg = InboundMessage(
                channel="web",
                operator_id="web-console",
                chat_id="s",
                message_id="m1",
                text="你好",
                chat_type="p2p",
            )
            with (
                patch(
                    "conveyor.agents.chat_intents._connect",
                    side_effect=OSError(30, "Read-only file system"),
                ),
                patch(
                    "conveyor.agents.intents.store._connect",
                    side_effect=OSError(30, "Read-only file system"),
                ),
            ):
                with self.assertLogs(chat_intents.logger, level="ERROR"):
                    handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, settings, "你好"))
            self.assertFalse(handled)
            self.assertEqual(port.events, [])


class ChatIntentsDeciderTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-ci-decider-")
        self.root = Path(self._tmp.name)
        self.settings = _make_settings(self.root / "env")
        self.session_id = "web:web-console:decider-session"
        _start_available_executor_patches(self)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, text: str) -> tuple[bool, _MemoryPort]:
        port = _MemoryPort(self.settings, self.session_id)
        msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id="decider-session",
            message_id="m1",
            text=text,
            chat_type="p2p",
        )
        handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, self.settings, text))
        return handled, port

    def test_deterministic_pattern_wins_over_decider(self) -> None:
        with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
            handled, port = self._run("帮我创建一个 repo 叫 pattern-wins")
        self.assertTrue(handled)
        spy_decide.assert_not_called()
        self.assertIn("pattern-wins", port.events[0][1]["text"])

    def test_decider_none_or_chat_or_low_confidence_falls_back_to_normal_chat(self) -> None:
        from conveyor.agents.intent_decider import Decision

        with patch.object(chat_intents.intent_decider, "is_configured", return_value=True), \
             patch.object(chat_intents.intent_decider, "decide_intent", return_value=None):
            handled, port = self._run("帮我看下这个项目")
        self.assertFalse(handled)
        self.assertEqual(port.events, [])

        with patch.object(chat_intents.intent_decider, "decide_intent", return_value=Decision("chat", 0.95, {"chat": 0.95}, "gemini", 120)):
            handled, port = self._run("今天天气不错")
        self.assertFalse(handled)

        with patch.object(chat_intents.intent_decider, "decide_intent", return_value=Decision("progress", 0.49, {"progress": 0.49}, "gemini", 120)):
            handled, port = self._run("随便说点什么")
        self.assertFalse(handled)

    def _decider_health(self, *, kind: str | None, failures: int, unhealthy: bool) -> dict:
        return {
            "provider": "gemini",
            "consecutive_failures": failures,
            "last_error_kind": kind,
            "last_error_at": "2026-11-17T00:00:00Z",
            "last_ok_at": None,
            "last_error_message": "密钥被拒绝了（谷歌说绑定的账号已删除或停用）" if kind else "",
            "unhealthy": unhealthy,
        }

    def _run_with_health(self, text: str, health: dict) -> tuple[bool, _MemoryPort]:
        with patch.object(chat_intents.intent_decider, "is_configured", return_value=True), \
             patch.object(chat_intents.intent_decider, "decide_intent", return_value=None), \
             patch.object(chat_intents.intent_decider, "get_decider_health", return_value=health):
            return self._run(text)

    def _notice_rows(self) -> list[tuple[float]]:
        conn = chat_intents._connect(self.settings)
        try:
            rows = conn.execute(
                "SELECT last_notice_at FROM chat_decider_notices WHERE session_id = ?",
                (self.session_id,),
            ).fetchall()
            return [(float(row["last_notice_at"] or 0.0),) for row in rows]
        finally:
            conn.close()

    def test_decider_unhealthy_posts_one_notice_per_six_hours(self) -> None:
        rejected = self._decider_health(kind="auth", failures=3, unhealthy=True)

        handled, port = self._run_with_health("帮我看下这个项目", rejected)
        self.assertFalse(handled)
        self.assertEqual(len(port.events), 1)
        event, payload = port.events[0]
        self.assertEqual(event, "message")
        self.assertEqual(payload["kind"], "notice")
        self.assertIn("理解指令暂时用不了（密钥被拒绝）", payload["text"])
        self.assertIn("这次按普通聊天回答", payload["text"])
        self.assertIn("设置 › 理解指令", payload["text"])
        self.assertEqual(len(self._notice_rows()), 1)

        # A second message in the same session stays quiet for six hours.
        handled_again, port_again = self._run_with_health("帮我看下这个项目", rejected)
        self.assertFalse(handled_again)
        self.assertEqual(port_again.events, [])

        # Once the six hours are over the owner hears about it again.
        conn = chat_intents._connect(self.settings)
        try:
            conn.execute(
                "UPDATE chat_decider_notices SET last_notice_at = ? WHERE session_id = ?",
                (time.time() - 7 * 3600, self.session_id),
            )
            conn.commit()
        finally:
            conn.close()
        handled_later, port_later = self._run_with_health("帮我看下这个项目", rejected)
        self.assertFalse(handled_later)
        self.assertEqual(len(port_later.events), 1)
        self.assertEqual(port_later.events[0][1]["kind"], "notice")

    def test_decider_healthy_or_single_failure_posts_no_notice(self) -> None:
        for health in (
            self._decider_health(kind=None, failures=0, unhealthy=False),
            self._decider_health(kind="timeout", failures=1, unhealthy=False),
        ):
            with self.subTest(kind=health["last_error_kind"]):
                handled, port = self._run_with_health("帮我看下这个项目", health)
                self.assertFalse(handled)
                self.assertEqual(port.events, [])
        self.assertEqual(self._notice_rows(), [])

    def test_decider_notice_uses_the_consecutive_failure_reason(self) -> None:
        # Unhealthy through the counter (not auth) still tells the owner, with its own reason.
        timing_out = self._decider_health(kind="timeout", failures=4, unhealthy=True)
        handled, port = self._run_with_health("帮我看下这个项目", timing_out)
        self.assertFalse(handled)
        self.assertEqual(len(port.events), 1)
        self.assertIn("理解指令暂时用不了（连接超时）", port.events[0][1]["text"])
        # The fallback still returns to the caller: the normal answer is not blocked.
        self.assertEqual([event for event, _payload in port.events], ["message"])

    def test_questions_never_act_directly_and_clarifying_card_yes_no(self) -> None:
        from conveyor.agents.intent_decider import Decision

        # Create a running goal so progress has something to show when confirmed.
        created = svc.create_managed_project(self.settings, name="alpha-app")
        repo = created["repository"]
        wt = next(w for w in repo["worktrees"] if w["managed"] and not w["is_main"])
        goals_mod.create_goal(None, self.settings, {
            "repo_id": repo["id"],
            "worktree_id": wt["id"],
            "outcome": "把首页做好",
            "duration_minutes": 120,
            "mode": "continuous",
        })

        for q in ("现在能停吗", "怎么查看进度", "如何停止", "为什么停了", "什么是目标"):
            with self.subTest(question=q):
                with patch.object(
                    chat_intents.intent_decider,
                    "decide_intent",
                    return_value=Decision("progress", 0.99, {"progress": 0.99}, "gemini", 100),
                ):
                    handled, port = self._run(q)
                self.assertTrue(handled)
                payload = port.events[0][1]
                self.assertIn("你是想查看项目进度吗？", payload["text"])
                card = payload["action_card"]
                self.assertEqual([b["label"] for b in card["buttons"]], ["是", "不是"])

    def test_progress_questions_answered_directly_without_clarifying_card(self) -> None:
        # Progress is read-only, so a plain progress question is answered straight
        # away by the progress handler: no clarifying card, no 是/不是 buttons.
        created = svc.create_managed_project(self.settings, name="alpha-app")
        repo = created["repository"]
        wt = next(w for w in repo["worktrees"] if w["managed"] and not w["is_main"])
        goals_mod.create_goal(None, self.settings, {
            "repo_id": repo["id"],
            "worktree_id": wt["id"],
            "outcome": "把首页做好",
            "duration_minutes": 120,
            "mode": "continuous",
        })

        for q in ("进度怎么样了？", "进度怎么样了?", "做到哪了呢"):
            with self.subTest(question=q):
                with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
                    handled, port = self._run(q)
                self.assertTrue(handled)
                spy_decide.assert_not_called()
                payload = port.events[0][1]
                self.assertIn("alpha-app", payload["text"])
                self.assertNotIn("你是想查看项目进度吗？", payload["text"])
                card = payload["action_card"]
                self.assertEqual([b["label"] for b in card["buttons"]], ["查看进度"])
                self.assertNotIn("是", [b["label"] for b in card["buttons"]])
                self.assertNotIn("不是", [b["label"] for b in card["buttons"]])

        # Confidence 0.5-0.8 on non-question -> clarifying card
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("progress", 0.65, {"progress": 0.65}, "gemini", 100),
        ):
            handled, port = self._run("看下状况")
        self.assertTrue(handled)
        card_yes = port.events[0][1]["action_card"]
        yes_btn, _no_btn = card_yes["buttons"]
        status, res = chat_intents.execute_action(None, self.settings, yes_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        follow = res["follow_up_message"]
        self.assertIn("alpha-app", follow["text"])
        self.assertEqual(follow["action_card"]["buttons"][0]["label"], "查看进度")

        # Click 不是 -> returns client_action normal_chat and next call skips decider
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("progress", 0.65, {"progress": 0.65}, "gemini", 100),
        ):
            handled2, port2 = self._run("这是普通问题吗")
        self.assertTrue(handled2)
        no_btn2 = port2.events[0][1]["action_card"]["buttons"][1]
        status2, res2 = chat_intents.execute_action(None, self.settings, no_btn2["id"])
        self.assertEqual(status2, HTTPStatus.OK)
        self.assertEqual(res2["client_action"], {"type": "normal_chat", "text": "这是普通问题吗"})
        with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
            handled_after, _ = self._run("这是普通问题吗")
        self.assertFalse(handled_after)
        spy_decide.assert_not_called()

    def test_progress_stop_resume_create_and_timed_goal_flows(self) -> None:
        from conveyor.agents.intent_decider import Decision

        # 1. Progress with no goals -> 现在没有在跑的目标。
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("progress", 0.95, {"progress": 0.95}, "gemini", 110),
        ):
            handled, port = self._run("进度怎么样了")
        self.assertTrue(handled)
        self.assertEqual(port.events[0][1]["text"], "现在没有在跑的目标。")

        # 2. Progress with two projects, named project wins, includes rounds + round_title + 查看进度 button.
        c1 = svc.create_managed_project(self.settings, name="proj-one")
        c2 = svc.create_managed_project(self.settings, name="proj-two")
        r1, w1 = c1["repository"], next(w for w in c1["repository"]["worktrees"] if w["managed"] and not w["is_main"])
        r2, w2 = c2["repository"], next(w for w in c2["repository"]["worktrees"] if w["managed"] and not w["is_main"])

        g1 = goals_mod.create_goal(None, self.settings, {
            "repo_id": r1["id"],
            "worktree_id": w1["id"],
            "outcome": "优化登录页",
            "duration_minutes": 180,
            "mode": "continuous",
        })
        goals_mod.create_goal(None, self.settings, {
            "repo_id": r2["id"],
            "worktree_id": w2["id"],
            "outcome": "重构接口",
            "duration_minutes": 180,
            "mode": "continuous",
        })
        # Record a passed round on g1 directly in goals DB to verify round_title & counts
        conn = goals_mod._connect(self.settings)
        try:
            conn.execute(
                """INSERT INTO supervisor_goal_iterations
                   (goal_id, n, task_id, prompt, decision, decision_reason, started_at, finished_at, task_final_state, passed, round_title)
                   VALUES (?, 1, 't-1', 'p', 'continue', 'ok', '2026-11-16T00:00:00Z', '2026-11-16T00:05:00Z', 'completed', 1, '补齐了登录单元测试')""",
                (g1["id"],),
            )
            conn.commit()
        finally:
            conn.close()

        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("progress", 0.96, {"progress": 0.96}, "gemini", 95),
        ):
            handled, port = self._run("proj-one 进度怎么样了")
        self.assertTrue(handled)
        p_text = port.events[0][1]["text"]
        self.assertIn("proj-one", p_text)
        self.assertIn("还剩", p_text)
        self.assertIn("已跑 1 轮 / 通过 1 轮", p_text)
        self.assertIn("补齐了登录单元测试", p_text)
        self.assertEqual(port.events[0][1]["action_card"]["buttons"][0]["label"], "查看进度")

        # 3. Stop flow -> confirmation card -> 停止 calls goals_mod.stop_goal
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("stop", 0.92, {"stop": 0.92}, "gemini", 90),
        ):
            handled, stop_port = self._run("先停一下 proj-one")
        self.assertTrue(handled)
        stop_payload = stop_port.events[0][1]
        self.assertEqual(stop_payload["text"], "要停止 proj-one 的目标吗？已经做好的改动会保留。")
        stop_card = stop_payload["action_card"]
        self.assertEqual([b["label"] for b in stop_card["buttons"]], ["停止", "先不停"])
        status, res = chat_intents.execute_action(None, self.settings, stop_card["buttons"][0]["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(goals_mod.get_goal(self.settings, g1["id"])["state"], goals_mod.GOAL_STOPPED)

        # 4. Resume flow -> asks duration 1 小时 / 3 小时 / 10 小时 -> timed-goal confirmation card -> starts new goal
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("resume", 0.91, {"resume": 0.91}, "gemini", 105),
        ):
            handled, res_port = self._run("把昨天那个 proj-one 接着做")
        self.assertTrue(handled)
        res_card = res_port.events[0][1]["action_card"]
        self.assertEqual([b["label"] for b in res_card["buttons"]], ["1 小时", "3 小时", "10 小时", "取消"])
        btn_3h = res_card["buttons"][1]
        status, res_pick = chat_intents.execute_action(None, self.settings, btn_3h["id"])
        self.assertEqual(status, HTTPStatus.OK)
        confirm_card = res_pick["follow_up_message"]["action_card"]
        self.assertIn("准备在 proj-one 上持续改进 3 小时：优化登录页", confirm_card["text"])

        # 5. create_project without name -> asks for project name, next message creates it
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("create_project", 0.94, {"create_project": 0.94}, "gemini", 80),
        ):
            handled, cp_port = self._run("帮我开个新仓库")
        self.assertTrue(handled)
        self.assertEqual(cp_port.events[0][1]["text"], "项目叫什么名字？（英文字母、数字、短横线）")
        handled_name, created_port = self._run("decider-new-proj")
        self.assertTrue(handled_name)
        self.assertIn("已创建项目 decider-new-proj", created_port.events[0][1]["text"])

        # 6. timed_goal without duration -> asks duration
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("timed_goal", 0.90, {"timed_goal": 0.90}, "gemini", 85),
        ):
            handled, tg_port = self._run("给 proj-one 一直做性能优化")
        self.assertTrue(handled)
        tg_card = tg_port.events[0][1]["action_card"]
        self.assertEqual([b["label"] for b in tg_card["buttons"]], ["1 小时", "3 小时", "10 小时", "取消"])

    def test_create_project_prefill_keeps_description_single_and_two_step(self) -> None:
        # 1. Single-message create carries description in server_payload & prefill text.
        port = self._run("帮我创建一个 repo 叫 sim-pomodoro，做一个番茄钟小网页")[1]
        card = port.events[0][1]["action_card"]
        prefill_btn = next(b for b in card["buttons"] if b["action"] == "prefill_timed_goal")
        self.assertNotIn("description", prefill_btn["payload"])
        status, res = chat_intents.execute_action(None, self.settings, prefill_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(res["outcome"], "已填到输入框，确认后发送就开始")
        self.assertEqual(
            res["client_action"],
            {"type": "prefill_chat", "text": "在 sim-pomodoro 上持续改进 2 小时：做一个番茄钟小网页"},
        )

        # 2. Two-message flow (decider picks create_project without name, then owner sends name).
        from conveyor.agents.intents import turn as turn_mod

        with (
            patch.object(turn_mod, "detect_intent", return_value=None),
            patch.object(
                chat_intents.intent_decider,
                "decide_intent",
                return_value=Decision("create_project", 0.95, {"create_project": 0.95}, "gemini", 80),
            ),
        ):
            handled_ask, ask_port = self._run("帮我建个新项目，做一个番茄钟小网页，名字叫 sim-pomo-2")
        self.assertTrue(handled_ask)
        self.assertEqual(ask_port.events[0][1]["text"], "项目叫什么名字？（英文字母、数字、短横线）")
        handled_create, created_port = self._run("sim-pomo-2")
        self.assertTrue(handled_create)
        card2 = created_port.events[0][1]["action_card"]
        prefill_btn2 = next(b for b in card2["buttons"] if b["action"] == "prefill_timed_goal")
        status2, res2 = chat_intents.execute_action(None, self.settings, prefill_btn2["id"])
        self.assertEqual(status2, HTTPStatus.OK)
        self.assertEqual(res2["outcome"], "已填到输入框，确认后发送就开始")
        self.assertEqual(
            res2["client_action"],
            {"type": "prefill_chat", "text": "在 sim-pomo-2 上持续改进 2 小时：做一个番茄钟小网页"},
        )

        # 3. GitHub mention keeps description through the confirmation button.
        handled_gh, gh_port = self._run("帮我建一个 GitHub repo 叫 gh-pomo，做一个番茄钟小网页")
        self.assertTrue(handled_gh)
        gh_confirm_btn = gh_port.events[0][1]["action_card"]["buttons"][0]
        gh_status, gh_res = chat_intents.execute_action(None, self.settings, gh_confirm_btn["id"])
        self.assertEqual(gh_status, HTTPStatus.OK)
        gh_created_card = gh_res["follow_up_message"]["action_card"]
        gh_prefill_btn = next(b for b in gh_created_card["buttons"] if b["action"] == "prefill_timed_goal")
        _, gh_prefill_res = chat_intents.execute_action(None, self.settings, gh_prefill_btn["id"])
        self.assertEqual(
            gh_prefill_res["client_action"],
            {"type": "prefill_chat", "text": "在 gh-pomo 上持续改进 2 小时：做一个番茄钟小网页"},
        )

    def test_create_project_classify_fallback_keeps_description(self) -> None:
        from conveyor.agents.intents import turn as turn_mod

        raw = "帮我建个新项目，做一个番茄钟小网页，名字叫 sim-pomodoro"

        async def name_only_classify(_text, _settings, model=None):
            return chat_intents.Intent(kind="create_project", project_name="sim-pomodoro", goal_text="")

        with (
            patch.object(turn_mod, "detect_intent", return_value=None),
            patch.object(turn_mod.intent_decider, "is_configured", return_value=False),
            patch.object(turn_mod.intent_decider, "decide_intent", return_value=None),
            patch.object(turn_mod, "classify_intent", side_effect=name_only_classify),
        ):
            handled, _reply, card, _notice = asyncio.run(
                turn_mod.resolve_intent_turn(self.settings, self.session_id, raw)
            )
        self.assertTrue(handled)
        self.assertIsNotNone(card)
        prefill_btn = next(b for b in card["buttons"] if b["action"] == "prefill_timed_goal")
        status, res = chat_intents.execute_action(None, self.settings, prefill_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        self.assertEqual(
            res["client_action"],
            {"type": "prefill_chat", "text": "在 sim-pomodoro 上持续改进 2 小时：做一个番茄钟小网页"},
        )

        # If classify_intent returns a non-empty description, keep it instead of overwriting.
        async def model_desc_classify(_text, _settings, model=None):
            return chat_intents.Intent(
                kind="create_project",
                project_name="sim-pomo-model",
                goal_text="模型给出的描述",
            )

        with (
            patch.object(turn_mod, "detect_intent", return_value=None),
            patch.object(turn_mod.intent_decider, "is_configured", return_value=False),
            patch.object(turn_mod.intent_decider, "decide_intent", return_value=None),
            patch.object(turn_mod, "classify_intent", side_effect=model_desc_classify),
        ):
            handled2, _reply2, card2, _notice2 = asyncio.run(
                turn_mod.resolve_intent_turn(self.settings, self.session_id, raw)
            )
        self.assertTrue(handled2)
        self.assertIsNotNone(card2)
        prefill_btn2 = next(b for b in card2["buttons"] if b["action"] == "prefill_timed_goal")
        status2, res2 = chat_intents.execute_action(None, self.settings, prefill_btn2["id"])
        self.assertEqual(status2, HTTPStatus.OK)
        self.assertEqual(
            res2["client_action"],
            {"type": "prefill_chat", "text": "在 sim-pomo-model 上持续改进 2 小时：模型给出的描述"},
        )

    def test_prefill_uses_duration_in_description_and_round_trips(self) -> None:
        # 1. Explicit duration in description flows from create_project -> prefill -> detect_intent.
        _, port = self._run("新建一个项目叫 shop，持续改进 5 小时：做商城")
        card = port.events[0][1]["action_card"]
        prefill_btn = next(b for b in card["buttons"] if b["action"] == "prefill_timed_goal")
        status, res = chat_intents.execute_action(None, self.settings, prefill_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        prefill_text = res["client_action"]["text"]
        self.assertEqual(prefill_text, "在 shop 上持续改进 5 小时：做商城")
        round_trip = chat_intents.detect_intent(prefill_text)
        self.assertIsNotNone(round_trip)
        self.assertEqual(round_trip.kind, "start_timed_goal")
        self.assertEqual(round_trip.project_name, "shop")
        self.assertEqual(round_trip.duration_minutes, 300)
        self.assertEqual(round_trip.goal_text, "做商城")

        # 2. Existing min/max clamping limits apply and round-trip cleanly.
        cases = (
            ("shop-low", "持续改进 10 分钟：修 bug", "在 shop-low 上持续改进 半小时：修 bug", 30, "修 bug"),
            ("shop-high", "持续改进 30 小时：做商城", "在 shop-high 上持续改进 24 小时：做商城", 1440, "做商城"),
            ("shop-half", "持续改进 90 分钟：做商城", "在 shop-half 上持续改进 1 个半小时：做商城", 90, "做商城"),
        )
        for name, desc, expected_text, expected_mins, expected_goal in cases:
            with self.subTest(name=name):
                _, p = self._run(f"新建一个项目叫 {name}，{desc}")
                c = p.events[0][1]["action_card"]
                btn = next(b for b in c["buttons"] if b["action"] == "prefill_timed_goal")
                st, r = chat_intents.execute_action(None, self.settings, btn["id"])
                self.assertEqual(st, HTTPStatus.OK)
                text = r["client_action"]["text"]
                self.assertEqual(text, expected_text)
                rt = chat_intents.detect_intent(text)
                self.assertIsNotNone(rt)
                self.assertEqual(rt.kind, "start_timed_goal")
                self.assertEqual(rt.project_name, name)
                self.assertEqual(rt.duration_minutes, expected_mins)
                self.assertEqual(rt.goal_text, expected_goal)

        # 3. A duration buried inside the description is kept as part of the 2-hour goal.
        _, bg_port = self._run("新建一个项目叫 pomo-bg，做一个番茄钟，每 25 分钟改一次背景颜色")
        bg_card = bg_port.events[0][1]["action_card"]
        bg_btn = next(b for b in bg_card["buttons"] if b["action"] == "prefill_timed_goal")
        bg_status, bg_res = chat_intents.execute_action(None, self.settings, bg_btn["id"])
        self.assertEqual(bg_status, HTTPStatus.OK)
        self.assertEqual(
            bg_res["client_action"]["text"],
            "在 pomo-bg 上持续改进 2 小时：做一个番茄钟，每 25 分钟改一次背景颜色",
        )

    def test_progress_prefers_recent_repo_and_prefixes_when_recent_has_no_active_goal(self) -> None:
        c_other = svc.create_managed_project(self.settings, name="conveyor-testbed")
        c_recent = svc.create_managed_project(self.settings, name="sim-pomodoro")
        r_other = c_other["repository"]
        w_other = next(w for w in r_other["worktrees"] if w["managed"] and not w["is_main"])
        r_recent = c_recent["repository"]
        w_recent = next(w for w in r_recent["worktrees"] if w["managed"] and not w["is_main"])

        # Only conveyor-testbed has an active goal; sim-pomodoro is this session's recent project.
        goals_mod.create_goal(None, self.settings, {
            "repo_id": r_other["id"],
            "worktree_id": w_other["id"],
            "outcome": "修测试",
            "duration_minutes": 120,
            "mode": "continuous",
        })
        chat_intents._set_recent_repo(self.settings, self.session_id, r_recent["id"])

        handled, port = self._run("做到哪了")
        self.assertTrue(handled)
        text = port.events[0][1]["text"]
        self.assertTrue(text.startswith("sim-pomodoro 还没有在跑的目标。conveyor-testbed"))
        # Recent repo must not be overwritten by the fallback mention.
        self.assertEqual(
            chat_intents._get_session_state(self.settings, self.session_id)["recent_repo_id"],
            r_recent["id"],
        )

        # Once sim-pomodoro itself has an active goal, answer about it directly without prefix.
        goals_mod.create_goal(None, self.settings, {
            "repo_id": r_recent["id"],
            "worktree_id": w_recent["id"],
            "outcome": "做番茄钟",
            "duration_minutes": 120,
            "mode": "continuous",
        })
        handled2, port2 = self._run("做到哪了")
        self.assertTrue(handled2)
        text2 = port2.events[0][1]["text"]
        self.assertTrue(text2.startswith("sim-pomodoro（"))
        self.assertNotIn("还没有在跑的目标", text2)

    def test_activity_question_replies_only_when_goal_is_running(self) -> None:
        # No goals -> unhandled and does not consult decider.
        with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
            handled, port = self._run("你在干嘛")
        self.assertFalse(handled)
        self.assertEqual(port.events, [])
        spy_decide.assert_not_called()

        # Non-running active state (waiting_user) -> still unhandled.
        c = svc.create_managed_project(self.settings, name="sim-pomodoro")
        repo = c["repository"]
        wt = next(w for w in repo["worktrees"] if w["managed"] and not w["is_main"])
        with patch.object(
            goals_mod,
            "list_goals",
            return_value=[{"id": "g-wait", "repo_id": repo["id"], "worktree_id": wt["id"], "state": "waiting_user"}],
        ):
            with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
                handled_wait, _ = self._run("你在干嘛")
        self.assertFalse(handled_wait)
        spy_decide.assert_not_called()

        # Real running goal -> handled with the progress line.
        goals_mod.create_goal(None, self.settings, {
            "repo_id": repo["id"],
            "worktree_id": wt["id"],
            "outcome": "做番茄钟",
            "duration_minutes": 120,
            "mode": "continuous",
        })
        for q in ("你在干嘛", "在忙什么？", "你在做什么", "现在在跑什么！"):
            with self.subTest(question=q):
                with patch.object(chat_intents.intent_decider, "decide_intent") as spy_decide:
                    handled_run, run_port = self._run(q)
                self.assertTrue(handled_run)
                spy_decide.assert_not_called()
                self.assertIn("sim-pomodoro", run_port.events[0][1]["text"])
                self.assertEqual(run_port.events[0][1]["action_card"]["buttons"][0]["label"], "查看进度")

        # Longer sentence containing those words is not intercepted as an activity question.
        with patch.object(chat_intents.intent_decider, "decide_intent", return_value=None) as spy_decide:
            handled_long, _ = self._run("你在干嘛，帮我查一下日志")
        self.assertFalse(handled_long)
        spy_decide.assert_called_once()

    def test_activity_question_picks_running_goal_without_waiting_or_prefix(self) -> None:
        c_wait = svc.create_managed_project(self.settings, name="wait-proj")
        c_run = svc.create_managed_project(self.settings, name="run-proj")
        r_wait = c_wait["repository"]
        w_wait = next(w for w in r_wait["worktrees"] if w["managed"] and not w["is_main"])
        r_run = c_run["repository"]
        w_run = next(w for w in r_run["worktrees"] if w["managed"] and not w["is_main"])

        waiting_goal = {
            "id": "g-wait",
            "repo_id": r_wait["id"],
            "worktree_id": w_wait["id"],
            "state": "waiting_user",
            "rounds_total": 1,
            "rounds_passed": 0,
        }
        running_goal = {
            "id": "g-run",
            "repo_id": r_run["id"],
            "worktree_id": w_run["id"],
            "state": "running",
            "rounds_total": 2,
            "rounds_passed": 1,
        }
        # Recent repo is waiting_user; fallback must pick the running goal without prefix or clobbering recent.
        chat_intents._set_recent_repo(self.settings, self.session_id, r_wait["id"])
        with (
            patch.object(goals_mod, "list_goals", return_value=[waiting_goal, running_goal]),
            patch.object(goals_mod, "get_goal", side_effect=lambda _s, gid: waiting_goal if gid == "g-wait" else running_goal),
        ):
            handled, port = self._run("你在干嘛")
        self.assertTrue(handled)
        text = port.events[0][1]["text"]
        self.assertTrue(text.startswith("run-proj（"))
        self.assertNotIn("wait-proj", text)
        self.assertNotIn("还没有在跑的目标", text)
        self.assertEqual(
            chat_intents._get_session_state(self.settings, self.session_id)["recent_repo_id"],
            r_wait["id"],
        )

        # When the recent repo IS running, prefer it over an earlier running goal.
        other_running = {
            "id": "g-other-run",
            "repo_id": r_wait["id"],
            "worktree_id": w_wait["id"],
            "state": "running",
            "rounds_total": 3,
            "rounds_passed": 2,
        }
        with (
            patch.object(goals_mod, "list_goals", return_value=[running_goal, other_running]),
            patch.object(goals_mod, "get_goal", side_effect=lambda _s, gid: running_goal if gid == "g-run" else other_running),
        ):
            handled2, port2 = self._run("你在干嘛")
        self.assertTrue(handled2)
        text2 = port2.events[0][1]["text"]
        self.assertTrue(text2.startswith("wait-proj（"))
        self.assertNotIn("还没有在跑的目标", text2)


class ScheduleListIntentTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="conveyor-ci-sched-")
        self.root = Path(self._tmp.name)
        self.settings = replace(
            _make_settings(self.root / "env", supervisor_enabled=False),
            user_timezone="Asia/Shanghai",
            telegram_allowed_user_id=42,
        )
        self.session_id = "web:web-console:sched-session"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run(self, text: str, settings: Any = None) -> tuple[bool, _MemoryPort]:
        target = settings if settings is not None else self.settings
        port = _MemoryPort(target, self.session_id)
        msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id="sched-session",
            message_id="m1",
            text=text,
            chat_type="p2p",
        )
        handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, target, text))
        return handled, port

    def test_detection_matches_short_schedule_questions(self) -> None:
        positives = [
            "我有哪些定时任务",
            "我有哪些定时任务？",
            "有哪些定时任务",
            "我现在有哪些定时任务",
            "现在我有哪些定时任务",
            "我都有哪些定时任务",
            "我现在都有哪些定时任务吗？",
            "现在都有哪些定时任务?",
            "我有哪些提醒",
            "有哪些提醒",
            "我都有哪些提醒",
            "现在还有提醒吗",
            "现在还有提醒吗？",
            "现在还有提醒",
            "还有提醒吗",
            "我还有提醒吗",
            "还有没有提醒",
            "现在还有定时任务吗",
            "列出我的提醒",
            "列出我的提醒。",
            "列出我的定时任务",
            "现在列出我的提醒",
            "列出提醒",
            "列出定时任务",
            "我有哪些定时任务和提醒？",
            "  我有哪些定时任务  ",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(chat_intents.is_schedule_list_question(text))

    def test_detection_excludes_system_long_and_mutating_requests(self) -> None:
        negatives = [
            "",
            "   ",
            "/reminders",
            "/我有哪些提醒",
            "服务器有哪些定时任务",
            "系统的定时任务有哪些",
            "我有哪些系统提醒",
            "我有哪些 systemd timer",
            "SYSTEMD timer",
            "有哪些 cron",
            "有哪些 cron 任务",
            "我有哪些 timer",
            "服务器现在还有提醒吗",
            "我有哪些定时任务，顺便帮我查一下日志",
            "列出我的提醒并把第一个取消",
            "我想知道我有哪些定时任务才能决定怎么改",
            "帮我创建一个定时任务",
            "新建定时任务",
            "修改我的定时任务",
            "取消我的提醒",
            "删除提醒 1",
            "暂停定时任务",
            "帮我加个提醒",
            "昨天我有哪些提醒",
            "定时任务",
            "提醒",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(chat_intents.is_schedule_list_question(text))
                # 「暂停定时任务」 hits the existing stop status intent, not schedule listing.
                if chat_intents.detect_status_intent(text) is not None:
                    continue
                with patch.object(chat_intents.intent_decider, "decide_intent", return_value=None) as spy:
                    handled, port = self._run(text)
                self.assertFalse(handled)
                self.assertEqual(port.events, [])
                if text.strip() and not text.strip().startswith("/"):
                    spy.assert_called_once()

    def test_empty_state_answers_without_decider_even_when_supervisor_off(self) -> None:
        for text in (
            "我有哪些定时任务",
            "有哪些定时任务",
            "我有哪些提醒",
            "现在还有提醒吗",
            "列出我的提醒",
        ):
            with self.subTest(text=text):
                with patch.object(chat_intents.intent_decider, "decide_intent") as spy:
                    handled, port = self._run(text)
                self.assertTrue(handled)
                spy.assert_not_called()
                self.assertEqual(port.events[0][1]["text"], "现在没有定时任务，也没有待发的提醒。")

    def test_both_kinds_present_shows_owner_pending_reminders_and_routine_state(self) -> None:
        from datetime import timezone
        from conveyor.automation import routines_store
        from personal_tools.store import PersonalToolsStore

        now = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        routines_store.create_routine(
            self.settings,
            name="每日简报",
            schedule="0 9 * * *",
            prompt="汇报今天安排",
            now=now,
        )
        paused = routines_store.create_routine(
            self.settings,
            name="周报草稿",
            schedule="0 18 * * 5",
            prompt="写周报",
            now=now,
        )
        routines_store.pause_routine(self.settings, paused["id"], now=now)

        store = PersonalToolsStore(self.settings)
        # 02:30 UTC == 10:30 Asia/Shanghai
        pending_rem = store.create_reminder(
            "42",
            "交月度报告",
            datetime(2026, 12, 25, 2, 30, tzinfo=timezone.utc),
        )
        cancelled_rem = store.create_reminder(
            "42",
            "已取消的提醒",
            datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc),
        )
        store.cancel_reminder("42", cancelled_rem.id)
        store.create_reminder(
            "99",
            "别人的提醒",
            datetime(2026, 12, 25, 4, 0, tzinfo=timezone.utc),
        )

        with patch.object(chat_intents.intent_decider, "decide_intent") as spy:
            handled, port = self._run("我有哪些定时任务？")
        self.assertTrue(handled)
        spy.assert_not_called()
        reply = port.events[0][1]["text"]

        self.assertIn("每日简报", reply)
        self.assertIn("启用中", reply)
        self.assertIn("0 9 * * *", reply)
        # 01:00 UTC is already 09:00 CST, so the next 0 9 * * * fire is the next day.
        self.assertIn("2026-12-25 09:00 CST", reply)

        self.assertIn("周报草稿", reply)
        self.assertIn("已暂停", reply)
        self.assertIn("0 18 * * 5", reply)
        self.assertIn("下次：—", reply)

        self.assertIn(f"#{pending_rem.id}", reply)
        self.assertIn("10:30", reply)
        self.assertIn("交月度报告", reply)
        self.assertNotIn("已取消的提醒", reply)
        self.assertNotIn("别人的提醒", reply)

    def test_one_store_failing_still_shows_the_other(self) -> None:
        from datetime import timezone
        from conveyor.automation import routines_store
        from personal_tools.store import PersonalToolsStore

        now = datetime(2026, 12, 24, 1, 0, tzinfo=timezone.utc)
        routines_store.create_routine(
            self.settings,
            name="每日简报",
            schedule="0 9 * * *",
            prompt="汇报今天安排",
            now=now,
        )
        rem = PersonalToolsStore(self.settings).create_reminder(
            "42",
            "交月度报告",
            datetime(2026, 12, 25, 2, 30, tzinfo=timezone.utc),
        )

        with (
            patch.object(routines_store, "list_routines", side_effect=RuntimeError("db broken")),
            self.assertLogs(chat_intents.logger, level="ERROR"),
        ):
            handled, port = self._run("我有哪些提醒")
        self.assertTrue(handled)
        text = port.events[0][1]["text"]
        self.assertIn("定时任务", text)
        self.assertIn("失败", text)
        self.assertIn(f"#{rem.id}", text)
        self.assertIn("交月度报告", text)

        with (
            patch.object(PersonalToolsStore, "list_reminders", side_effect=RuntimeError("db broken")),
            self.assertLogs(chat_intents.logger, level="ERROR"),
        ):
            handled2, port2 = self._run("我有哪些定时任务")
        self.assertTrue(handled2)
        text2 = port2.events[0][1]["text"]
        self.assertIn("每日简报", text2)
        self.assertIn("提醒", text2)
        self.assertIn("失败", text2)

        with (
            patch.object(routines_store, "list_routines", side_effect=RuntimeError("db broken")),
            patch.object(PersonalToolsStore, "list_reminders", side_effect=RuntimeError("db broken")),
            self.assertLogs(chat_intents.logger, level="ERROR"),
        ):
            handled3, port3 = self._run("现在还有提醒吗")
        self.assertTrue(handled3)
        text3 = port3.events[0][1]["text"]
        self.assertIn("定时任务", text3)
        self.assertIn("提醒", text3)
        self.assertNotIn("现在没有定时任务，也没有待发的提醒。", text3)

    def test_missing_owner_id_still_lists_routines(self) -> None:
        from datetime import timezone
        from conveyor.automation import routines_store

        routines_store.create_routine(
            self.settings,
            name="晨间检查",
            schedule="30 8 * * *",
            prompt="检查服务",
            now=datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc),
        )
        no_owner = replace(self.settings, telegram_allowed_user_id=None)
        handled, port = self._run("列出我的提醒", settings=no_owner)
        self.assertTrue(handled)
        reply = port.events[0][1]["text"]
        self.assertIn("晨间检查", reply)
        self.assertIn("待发提醒：没有。", reply)

    def test_merges_and_sorts_telegram_and_feishu_reminders(self) -> None:
        from datetime import timezone
        from personal_tools.store import PersonalToolsStore

        dual = replace(self.settings, telegram_allowed_user_id=42, lark_allowed_open_id="ou_owner")
        store = PersonalToolsStore(dual)
        tg_late = store.create_reminder("42", "TG 较晚提醒", datetime(2026, 12, 25, 5, 0, tzinfo=timezone.utc))
        fs_early = store.create_reminder("ou_owner", "飞书较早提醒", datetime(2026, 12, 25, 2, 0, tzinfo=timezone.utc))
        tg_mid = store.create_reminder("42", "TG 中间提醒", datetime(2026, 12, 25, 3, 30, tzinfo=timezone.utc))

        handled, port = self._run("我有哪些提醒", settings=dual)
        self.assertTrue(handled)
        reply = port.events[0][1]["text"]
        self.assertIn("待发提醒（3）：", reply)
        idx_early = reply.index(f"#{fs_early.id}")
        idx_mid = reply.index(f"#{tg_mid.id}")
        idx_late = reply.index(f"#{tg_late.id}")
        self.assertLess(idx_early, idx_mid)
        self.assertLess(idx_mid, idx_late)

        # Deduplicate when both owner IDs resolve to the same value.
        same = replace(self.settings, telegram_allowed_user_id=42, lark_allowed_open_id="42")
        handled_same, port_same = self._run("我有哪些提醒", settings=same)
        self.assertTrue(handled_same)
        self.assertIn("待发提醒（2）：", port_same.events[0][1]["text"])

        # Only Feishu owner configured still returns Feishu reminders.
        feishu_only = replace(self.settings, telegram_allowed_user_id=None, lark_allowed_open_id="ou_owner")
        handled_fs, port_fs = self._run("我有哪些提醒", settings=feishu_only)
        self.assertTrue(handled_fs)
        reply_fs = port_fs.events[0][1]["text"]
        self.assertIn("待发提醒（1）：", reply_fs)
        self.assertIn(f"#{fs_early.id}", reply_fs)
        self.assertNotIn(f"#{tg_late.id}", reply_fs)


class ActionTurnSessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.settings = _make_settings(Path(self._tmp.name) / "env")
        self.chat_id = "webchat-action-turn"
        self.session_id = f"web:web-console:{self.chat_id}"
        self.msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id=self.chat_id,
            message_id="m1",
            text="",
            chat_type="p2p",
        )
        _start_available_executor_patches(self)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _send(self, text: str) -> _MemoryPort:
        msg = InboundMessage(
            channel="web",
            operator_id="web-console",
            chat_id=self.chat_id,
            message_id="m1",
            text=text,
            chat_type="p2p",
        )
        port = _MemoryPort(self.settings, self.session_id)
        handled = asyncio.run(chat_intents.maybe_handle_web_chat(msg, port, self.settings, text))
        self.assertTrue(handled)
        return port

    def _transcript_messages(self, session_id: str | None = None) -> list[dict]:
        session = get_transcript_store(self.settings).get_session(session_id or self.session_id)
        return list(session["messages"]) if session else []

    def test_start_and_stop_goal_buttons_record_once_without_transcript_duplicate(self) -> None:
        from conveyor.agents.intent_decider import Decision
        from handlers.session import get_recent_turns

        svc.create_managed_project(self.settings, name="turn-demo")
        port = self._send("持续改进 2 小时，补齐测试")
        start_card = port.events[0][1]["action_card"]
        start_btn = next(b for b in start_card["buttons"] if b["label"] == "开始")

        before_start = len(self._transcript_messages())
        status, res = chat_intents.execute_action(None, self.settings, start_btn["id"])
        self.assertEqual(status, HTTPStatus.OK)
        start_reply = res["follow_up_message"]["text"]

        turns = get_recent_turns(self.settings, self.msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], "点击「开始」")
        self.assertEqual(turns[0]["assistant"], start_reply)
        self.assertEqual(turns[0]["kind"], "action_card")
        # TranscriptStore gains only the single follow-up message, not the session mirror.
        self.assertEqual(len(self._transcript_messages()), before_start + 1)

        # Navigation button on the follow-up card adds nothing.
        nav_btn = next(b for b in res["follow_up_message"]["action_card"]["buttons"] if b["action"] == "open_goal_progress")
        nav_status, _ = chat_intents.execute_action(None, self.settings, nav_btn["id"])
        self.assertEqual(nav_status, HTTPStatus.OK)
        self.assertEqual(len(get_recent_turns(self.settings, self.msg)), 1)

        # Replay of the already-used 开始 button adds nothing.
        replay_status, _ = chat_intents.execute_action(None, self.settings, start_btn["id"])
        self.assertEqual(replay_status, HTTPStatus.CONFLICT)
        self.assertEqual(len(get_recent_turns(self.settings, self.msg)), 1)

        # Stop the running goal by button.
        with patch.object(
            chat_intents.intent_decider,
            "decide_intent",
            return_value=Decision("stop", 0.95, {"stop": 0.95}, "gemini", 50),
        ):
            stop_port = self._send("先停一下")
        stop_card = stop_port.events[0][1]["action_card"]
        stop_btn = next(b for b in stop_card["buttons"] if b["label"] == "停止")

        before_stop = len(self._transcript_messages())
        stop_status, stop_res = chat_intents.execute_action(None, self.settings, stop_btn["id"])
        self.assertEqual(stop_status, HTTPStatus.OK)
        stop_reply = stop_res["follow_up_message"]["text"]

        turns = get_recent_turns(self.settings, self.msg)
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["user"], "点击「停止」")
        self.assertEqual(turns[1]["assistant"], stop_reply)
        self.assertEqual(turns[1]["kind"], "action_card")
        # TranscriptStore gains the stop follow-up plus the deferred finish report card, no duplicate.
        after_stop_msgs = self._transcript_messages()[before_stop:]
        self.assertEqual(
            [m["content"] for m in after_stop_msgs].count(stop_reply),
            1,
        )
        self.assertFalse(any(m["content"] == "点击「停止」" for m in after_stop_msgs))

    def test_skips_prefill_failed_and_supwt_and_handles_outcome_only_and_write_error(self) -> None:
        from handlers.session import get_recent_turns

        # Prefill-only button adds nothing.
        proj_port = self._send("帮我创建一个 repo 叫 skip-demo")
        proj_card = proj_port.events[0][1]["action_card"]
        open_btn = next(b for b in proj_card["buttons"] if b["action"] == "open_project")
        prefill_btn = next(b for b in proj_card["buttons"] if b["action"] == "prefill_timed_goal")
        self.assertEqual(chat_intents.execute_action(None, self.settings, open_btn["id"])[0], HTTPStatus.OK)
        self.assertEqual(chat_intents.execute_action(None, self.settings, prefill_btn["id"])[0], HTTPStatus.OK)
        self.assertEqual(get_recent_turns(self.settings, self.msg), [])

        # Failed action adds nothing.
        fail_card = chat_intents.create_action_card(
            self.settings,
            session_id=self.session_id,
            title="t",
            text="停止不存在的目标",
            buttons=[{"label": "停止", "action": "confirm_stop_goal", "server_payload": {"goal_id": "missing"}}],
        )
        self.assertEqual(chat_intents.execute_action(None, self.settings, fail_card["buttons"][0]["id"])[0], HTTPStatus.OK)
        self.assertEqual(get_recent_turns(self.settings, self.msg), [])

        # Button without follow-up records its outcome.
        cancel_card = chat_intents.create_action_card(
            self.settings,
            session_id=self.session_id,
            title="t",
            text="确认吗",
            buttons=[{"label": "取消", "action": "cancel_action", "server_payload": {"outcome": "已取消操作"}}],
        )
        self.assertEqual(chat_intents.execute_action(None, self.settings, cancel_card["buttons"][0]["id"])[0], HTTPStatus.OK)
        turns = get_recent_turns(self.settings, self.msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], "点击「取消」")
        self.assertEqual(turns[0]["assistant"], "已取消操作")
        self.assertEqual(turns[0]["kind"], "action_card")

        # Write failure does not break the action.
        ok_card = chat_intents.create_action_card(
            self.settings,
            session_id=self.session_id,
            title="t",
            text="再确认",
            buttons=[{"label": "算了", "action": "cancel_action", "server_payload": {"outcome": "已忽略"}}],
        )
        with patch("handlers.session.append_turn", side_effect=RuntimeError("disk full")):
            st, body = chat_intents.execute_action(None, self.settings, ok_card["buttons"][0]["id"])
        self.assertEqual(st, HTTPStatus.OK)
        self.assertEqual(body["outcome"], "已忽略")

        # supwt- conversations add nothing.
        sup_chat = "supwt-demo-1"
        sup_sid = f"web:web-console:{sup_chat}"
        get_transcript_store(self.settings).ensure_session(
            sup_sid, channel="web", operator_id="web-console", source_chat_id=sup_chat,
        )
        sup_card = chat_intents.create_action_card(
            self.settings,
            session_id=sup_sid,
            title="t",
            text="sup",
            buttons=[{"label": "取消", "action": "cancel_action", "server_payload": {"outcome": "已取消"}}],
        )
        self.assertEqual(chat_intents.execute_action(None, self.settings, sup_card["buttons"][0]["id"])[0], HTTPStatus.OK)
        sup_msg = InboundMessage(channel="web", operator_id="web-console", chat_id=sup_chat, message_id="m1", text="")
        self.assertEqual(get_recent_turns(self.settings, sup_msg), [])

    def test_deferred_goal_report_agent_session_and_phone_id_do_not_misroute(self) -> None:
        from conveyor.agents import agents
        from handlers.session import get_recent_turns

        default_sid = agents.session_id_for(agents.DEFAULT_AGENT_ID)
        chat_intents.post_goal_finish_report(
            self.settings,
            session_id=default_sid,
            report_text="目标已结束",
            goal_id="g1",
            repo_id="r1",
            worktree_id="w1",
            source_branch="feat",
            target_branch="main",
            outcome="完成",
        )
        cancel_card = chat_intents.create_action_card(
            self.settings,
            session_id=default_sid,
            title="t",
            text="确认",
            buttons=[{"label": "不用了", "action": "cancel_action", "server_payload": {"outcome": "已取消"}}],
        )
        self.assertEqual(chat_intents.execute_action(None, self.settings, cancel_card["buttons"][0]["id"])[0], HTTPStatus.OK)
        agent_msg = InboundMessage(
            channel=agents.WEB_CHANNEL,
            operator_id=agents.WEB_OPERATOR,
            chat_id=agents.chat_id_for(agents.DEFAULT_AGENT_ID),
            message_id="m1",
            text="",
        )
        turns = get_recent_turns(self.settings, agent_msg)
        self.assertEqual(len(turns), 1)
        self.assertEqual(turns[0]["user"], "点击「不用了」")
        self.assertEqual(turns[0]["assistant"], "已取消")

        # 2-part phone session ids without TranscriptStore source_chat_id do not write to web sessions.
        phone_card = chat_intents.create_action_card(
            self.settings,
            session_id="telegram:c99",
            title="t",
            text="确认",
            buttons=[{"label": "取消", "action": "cancel_action", "server_payload": {"outcome": "已取消"}}],
        )
        self.assertEqual(chat_intents.execute_action(None, self.settings, phone_card["buttons"][0]["id"])[0], HTTPStatus.OK)
        phone_msg = InboundMessage(channel="telegram", operator_id="1", chat_id="c99", message_id="m1", text="")
        self.assertEqual(get_recent_turns(self.settings, phone_msg), [])
