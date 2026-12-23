"""desktop_computer_planner.py — decides the next desktop action (P5.6).

The planner is the "brain" of the Codex action loop. It receives the
goal, the latest observation, and the redacted trajectory, and returns
the NEXT single action as a JSON object:

    {"action": "observe"}
    {"action": "click", "x": 123, "y": 456}
    {"action": "type", "text": "..."}
    {"action": "hotkey", "keys": ["cmd", "l"]}
    {"action": "scroll", "dx": 0, "dy": -500}
    {"action": "wait", "seconds": 1}
    {"action": "done", "summary": "..."}
    {"action": "stop", "reason": "..."}

Two implementations:
- ``CodexPlanner``: the real path. Drives ``codex exec --json`` with a
  strict one-action instruction and parses the model's JSON reply.
  Later steps of the same task resume that Codex thread.
- ``ScriptedPlanner``: deterministic, network-free. Used by the smoke
  suite and as a fallback when Codex is unavailable.

Simple single-digit Calculator goals (e.g. “点击数字 1”) are handled by
``maybe_simple_digit_action`` *before* Codex, so the product path does
not thrash multiple AX buttons (which produced displays like ``113``).
A short named follow-up such as “再点等号” is handled by
``maybe_followup_label_action``: it presses that button and does not
clear the calculator. A label that is not on screen still goes to Codex.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
from abc import ABC, abstractmethod
from pathlib import Path

from conveyor.core.config import Settings
from conveyor.desktop.desktop_computer_goals import (
    extract_single_digit_click_goal,
    goal_needs_browser,
    goal_needs_loaded_page,
    infer_target_app,
    is_observe_only_goal,
    maybe_observe_only_action,
)
from conveyor.desktop.desktop_computer_prompt import (
    _ALLOWED,
    _BROWSER_NAV_RULE,
    _CLICK_RULE,
    _SCREEN_CLICK_RULE,
    _SCREEN_EXAMPLES,
    _SCREENSHOT_ID,
    _THOUGHT_MAX,
    _THOUGHT_RULE,
    _THOUGHT_SUMMARY_MAX,
    _file_inside,
    _obs_summary,
    _trajectory_summary,
    clean_thought,
    planner_screenshot_path,
    pop_thought,
)
from conveyor.desktop.desktop_computer_shortcuts import (
    _FOLLOWUP_CLICK_LABEL,
    _SPOKEN_BUTTONS,
    _ax_click_from_hint,
    _calculator_window,
    _find_hint,
    _followup_spoken,
    _hint_label,
    _observation_has_screenshot,
    _trajectory_labels,
    followup_click_labels,
    maybe_followup_label_action,
    maybe_simple_digit_action,
    resolve_clicked_label,
)

logger = logging.getLogger("desktop_computer_planner")


class Planner(ABC):
    @abstractmethod
    async def next_action(
        self,
        *,
        goal: str,
        observation: dict,
        trajectory: list[dict],
        steps_used: int,
        max_steps: int,
    ) -> dict:
        """Return the next action dict (or done/stop)."""


class ScriptedPlanner(Planner):
    """Replay a fixed action list, then emit done. For smokes/tests."""

    def __init__(self, actions: list[dict]) -> None:
        self._actions = list(actions)

    async def next_action(
        self,
        *,
        goal: str,
        observation: dict,
        trajectory: list[dict],
        steps_used: int,
        max_steps: int,
    ) -> dict:
        if steps_used < len(self._actions):
            return dict(self._actions[steps_used])
        return {"action": "done", "summary": "scripted sequence complete"}


_THREAD_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _thread_id_from_jsonl(raw: bytes) -> str | None:
    """Session id from a ``thread.started`` event. Anything else is ignored."""
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "thread.started":
            continue
        thread_id = event.get("thread_id")
        if isinstance(thread_id, str) and _THREAD_ID.match(thread_id):
            return thread_id
    return None


async def _read_all(stream) -> bytes:
    if stream is None:
        return b""
    chunks: list[bytes] = []
    while True:
        block = await stream.read(65536)
        if not block:
            break
        chunks.append(block)
    return b"".join(chunks)


class CodexPlanner(Planner):
    """Real planner: asks Codex for the next single action.

    Mirrors the project's ``codex exec --json`` invocation (see
    runner/operators/run.py) but feeds a strict one-action prompt and
    reads the final message file for the JSON reply. The model is told
    to output ONLY the JSON object — no prose.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        sandbox: str = "danger-full-access",
        resume_thread_id: str | None = None,
        screen_coordinates: bool = False,
    ) -> None:
        self.settings = settings
        self.sandbox = sandbox
        # True on an agent's own desktop: one full-screen screenshot per
        # observation and clicks in its pixels (see desktop_x11.py).
        self.screen_coordinates = screen_coordinates
        self._thread_id: str | None = None
        if isinstance(resume_thread_id, str) and _THREAD_ID.fullmatch(resume_thread_id):
            self._thread_id = resume_thread_id

    @property
    def thread_id(self) -> str | None:
        return self._thread_id

    def _build_prompt(
        self,
        *,
        goal: str,
        observation: dict,
        trajectory: list[dict],
        steps_used: int,
        max_steps: int,
    ) -> str:
        allowed = ", ".join(_ALLOWED)
        digit = extract_single_digit_click_goal(goal)
        digit_rule = ""
        if digit is not None:
            digit_rule = (
                f"完成规则（单数字目标={digit}）：\n"
                f"- 最多点击一次 label 为 \"{digit}\" 的按钮，然后必须输出 done。\n"
                "- 禁止再点其它数字或运算符；禁止为了“确认”重复点击。\n"
                "- 若轨迹里已有对该数字的成功 click，直接 done。\n"
            )
        else:
            digit_rule = (
                "完成规则：目标一旦达成立即 done，不要多余 click。"
                "不要为了“保险”重复同一操作。"
                "上一步失败时不要 done。\n"
            )
        if self.screen_coordinates:
            return (
                "你是桌面自动化规划器。目标：\n"
                f"{goal}\n\n"
                "只输出一个 JSON 对象（不要任何解释、不要 markdown 代码块），"
                "描述下一步要执行的单个桌面动作。可选 action：\n"
                f"{allowed}\n\n"
                f"{_SCREEN_CLICK_RULE}"
                f"{_BROWSER_NAV_RULE}"
                f"{_THOUGHT_RULE}"
                "- 上一次动作失败时不要输出 done。\n"
                f"{digit_rule}\n"
                "动作示例：\n"
                f"{_SCREEN_EXAMPLES}"
                f"当前观察: {_obs_summary(observation)}\n"
                f"已完成步骤 ({steps_used}/{max_steps}):\n{_trajectory_summary(trajectory)}\n\n"
                "输出下一个动作（若目标已完成则输出 done）："
            )
        return (
            "你是桌面自动化规划器。目标：\n"
            f"{goal}\n\n"
            "只输出一个 JSON 对象（不要任何解释、不要 markdown 代码块），"
            "描述下一步要执行的单个桌面动作。可选 action：\n"
            f"{allowed}\n\n"
            "点击策略：\n"
            f"{_CLICK_RULE}"
            f"{_BROWSER_NAV_RULE}"
            f"{_THOUGHT_RULE}"
            "- 若观察里有 elements / element_hints / action_hints，先据此选择目标。\n"
            "- 如果目标明确提到某个 App，observe 时加入 target_app（使用 App 的正式名称）；"
            "不要凭空猜测未提到的 App。\n"
            "- windows 列出当前窗口（app、title、z、pid、window_id、x、y、w、h）。"
            "z 越大越靠前。名字里带 panel 的条和 desktop 壁纸不是目标。\n"
            "- 上一次 click 失败，或目标窗口还不是最前的非面板窗口时，禁止输出 done。\n"
            "- type、hotkey、scroll 必须带上目标窗口的 pid 和 window_id。"
            "不要往终端里打命令来打开应用。\n"
            f"{digit_rule}\n"
            "动作示例：\n"
            '{"thought":"需要先看清当前窗口","action":"observe"}\n'
            '{"thought":"按钮在目标窗口里，点击它","action":"click","pid":123,"window_id":0,"element_index":5}\n'
            '{"thought":"按钮不在列表里，点截图坐标","action":"click","x":123,"y":456}\n'
            '{"thought":"输入框已聚焦，输入文字","action":"type","text":"要输入的文字","pid":123,"window_id":0}\n'
            '{"thought":"焦点不在地址栏，先聚焦","action":"hotkey","keys":["cmd","l"]}\n'
            # dy < 0 scrolls down on the host driver (LocalCuaTransport._scroll).
            '{"thought":"结果在下方，向下滚动","action":"scroll","dx":0,"dy":-500}\n'
            '{"thought":"等待页面加载","action":"wait","seconds":1}\n'
            '{"thought":"结果已确认","action":"done","summary":"完成说明"}\n'
            '{"thought":"无法继续","action":"stop","reason":"无法继续的原因"}\n\n'
            f"当前观察: {_obs_summary(observation)}\n"
            f"已完成步骤 ({steps_used}/{max_steps}):\n{_trajectory_summary(trajectory)}\n\n"
            "输出下一个动作（若目标已完成则输出 done）："
        )

    def _build_followup(
        self,
        *,
        goal: str,
        observation: dict,
        trajectory: list[dict],
        steps_used: int,
        max_steps: int,
    ) -> str:
        """Later step in the same Codex thread. The rules are already there."""
        return (
            "按当前要求继续操作这台桌面。只输出一个 JSON 对象，不要解释。\n"
            f"{_SCREEN_CLICK_RULE if self.screen_coordinates else _CLICK_RULE}"
            f"{_BROWSER_NAV_RULE}"
            f"{_THOUGHT_RULE}"
            f"目标：{goal}\n"
            f"当前观察: {_obs_summary(observation)}\n"
            f"已完成步骤 ({steps_used}/{max_steps}):\n{_trajectory_summary(trajectory)}\n"
            "输出下一个动作（若目标已完成则输出 done）："
        )

    async def next_action(
        self,
        *,
        goal: str,
        observation: dict,
        trajectory: list[dict],
        steps_used: int,
        max_steps: int,
    ) -> dict:
        prompt = self._build_prompt(
            goal=goal,
            observation=observation,
            trajectory=trajectory,
            steps_used=steps_used,
            max_steps=max_steps,
        )
        image = planner_screenshot_path(self.settings, observation)
        image_note = (
            "\n一张当前窗口截图已附在这次调用上。用图里的窗口内像素。\n"
            if image is not None
            else ""
        )
        full = prompt + image_note
        followup = self._build_followup(
            goal=goal,
            observation=observation,
            trajectory=trajectory,
            steps_used=steps_used,
            max_steps=max_steps,
        ) + image_note
        try:
            if self.screen_coordinates:
                # Keep one current frame per visual decision. Resumed threads
                # accumulate old screenshots and stale address-bar states.
                # The full goal and redacted action history still travel with
                # every call; the legacy AX/macOS resume path is unchanged.
                raw = await self._run_codex(full, image=image, resume=False)
            elif self._thread_id:
                raw = await self._run_codex(followup, image=image)
                if raw is None:
                    raw = await self._run_codex(full, image=image, resume=False)
            else:
                raw = await self._run_codex(full, image=image)
            action = self._parse_action(raw or "")
            if action.get("action") == "stop" and action.get("reason") in {
                "invalid_json_in_planner_output", "no_json_in_planner_output",
            }:
                # No desktop action has run. Retry the same observation once,
                # without quoting or recording the malformed model response.
                retry = full + "\n上一输出无法解析。只输出一个合法 JSON 动作对象，不要附加其他内容。"
                raw = await self._run_codex(retry, image=image, resume=False)
                action = self._parse_action(raw or "")
            return action
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("CodexPlanner codex run failed: %s", exc)
            return {"action": "stop", "reason": f"planner_error:{type(exc).__name__}"}

    async def _run_codex(
        self,
        prompt: str,
        *,
        image: Path | None = None,
        resume: bool = True,
    ) -> str | None:
        settings = self.settings
        worktree = Path(settings.codex_workspace_root)
        add_dir = Path(settings.codex_task_root)
        with tempfile.NamedTemporaryFile(
            "r+", suffix=".txt", delete=False, encoding="utf-8",
        ) as out_file:
            out_path = out_file.name
        proc = None
        readers: list[asyncio.Task] = []
        use_resume = bool(resume and self._thread_id)
        try:
            if use_resume:
                # Resume has no --sandbox/--cd; the first exec already set those.
                # --image sits before the next flag so it cannot swallow "-".
                command = [settings.codex_bin, "exec", "resume"]
                if image is not None:
                    command += ["--image", str(image)]
                command += ["--json", "--output-last-message", out_path]
                if settings.codex_model:
                    command += ["--model", settings.codex_model]
                command += [self._thread_id, "-"]
                logger.info("desktop planner resume")
            else:
                command = [
                    settings.codex_bin,
                    "exec",
                    "--json",
                    "--sandbox", self.sandbox,
                    "--cd", str(worktree),
                    "--add-dir", str(add_dir),
                    "--output-last-message", out_path,
                    "-",
                ]
                if settings.codex_model:
                    command[2:2] = ["--model", settings.codex_model]
                if image is not None:
                    # Same placement as the chat runner: one path, then a flag,
                    # so --image cannot swallow the trailing "-" stdin prompt.
                    command[2:2] = ["--image", str(image)]
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=(__import__("conveyor.core.subprocess_env", fromlist=["*"]).agent_env(settings) if getattr(settings, "env_isolation", False)
                     else dict(os.environ)),
            )
            assert proc.stdin is not None
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            if getattr(proc, "stdout", None) is not None:
                readers.append(asyncio.create_task(_read_all(proc.stdout)))
            if getattr(proc, "stderr", None) is not None:
                readers.append(asyncio.create_task(_read_all(proc.stderr)))
            await asyncio.wait_for(proc.wait(), timeout=settings.codex_timeout_seconds)
            try:
                text = Path(out_path).read_text(encoding="utf-8", errors="replace")
            except Exception:
                text = ""
            raw_out = b""
            if readers:
                done = await asyncio.gather(*readers, return_exceptions=True)
                readers.clear()
                if done and isinstance(done[0], bytes):
                    raw_out = done[0]
            if use_resume and (proc.returncode not in (0, None) or not text.strip()):
                logger.info("desktop planner resume failed, starting a new session")
                self._thread_id = None
                return None
            found = _thread_id_from_jsonl(raw_out)
            if found and proc.returncode in (0, None):
                self._thread_id = found
            return text
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            # A task stop or planner timeout cancels this coroutine. The
            # cancellation must also reap the Codex child, otherwise a
            # detached model process can continue consuming time/API quota.
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=3)
                    except Exception:
                        logger.warning("unable to reap cancelled Codex planner process")
            try:
                os.unlink(out_path)
            except Exception:
                pass

    @staticmethod
    def _parse_action(raw: str) -> dict:
        text = (raw or "").strip()
        if not text:
            return {"action": "stop", "reason": "empty_planner_output"}
        # Find the first balanced-ish JSON object in the output.
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return {"action": "stop", "reason": "no_json_in_planner_output"}
        try:
            obj = json.loads(text[start:end + 1])
        except Exception:
            return {"action": "stop", "reason": "invalid_json_in_planner_output"}
        if not isinstance(obj, dict) or "action" not in obj:
            return {"action": "stop", "reason": "planner_action_missing"}
        # thought is optional: keep a cleaned, length-capped string or drop it.
        thought = clean_thought(obj.pop("thought", None))
        if thought is not None:
            obj["thought"] = thought
        return obj
