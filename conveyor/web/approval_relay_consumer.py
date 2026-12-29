"""Background consumer for the cross-channel approval relay."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from channel.types import InboundMessage, OutboundPort
from conveyor.core.tool_confirm import (
    PendingToolAction,
    get_pending,
    list_pending,
)
from conveyor.channels import approval_relay as relay
from conveyor.channels.prefixed_port import PrefixedOutboundPort
from conveyor.core.approval_relay_db import is_relay_enabled

logger = logging.getLogger("conveyor.approval_relay")


def lane_busy_text(settings: Any, tool_name: str) -> str:
    """Busy text when approving tool_name now would find the Pi lane taken, else ''."""
    if tool_name != "pi.destructive_task":
        return ""
    from handlers.tools.executors import PI_LANE_BUSY_TEXT, pi_lane_busy
    return PI_LANE_BUSY_TEXT if pi_lane_busy(settings) else ""


class RelayConsumer:
    """Background consumer that polls for decisions claimed by this process and executes them."""

    def __init__(
        self,
        settings: Any,
        channel: str,
        *,
        instance_id: str | None = None,
        poll_interval: float = 1.0,
        port_factory: Callable[[str], OutboundPort] | None = None,
        get_local_pending_fn: Callable[[], list[PendingToolAction]] | None = None,
    ) -> None:
        self.settings = settings
        self.channel = channel
        self.instance_id = instance_id or relay.INSTANCE_ID
        self.poll_interval = poll_interval
        self.port_factory = port_factory
        self.get_local_pending_fn = get_local_pending_fn
        self._running = False
        self._task: asyncio.Task | None = None

    def _get_local_actions(self) -> dict[str, PendingToolAction]:
        if self.get_local_pending_fn is not None:
            actions = self.get_local_pending_fn()
        else:
            actions = list_pending(channel=self.channel)
        return {a.token: a for a in actions}

    async def poll_once(self) -> int:
        if not is_relay_enabled(self.settings):
            return 0
        local_map = self._get_local_actions()
        if not local_map:
            return 0
        local_tokens = list(local_map.keys())
        claimed = relay.claim_decisions_for_instance(self.settings, self.instance_id, local_tokens)
        if not claimed:
            return 0

        # One bad row must not strand the rest. Do not retry it: the action
        # may already have run.
        for row in claimed:
            try:
                token = row["token"]
                action = local_map.get(token) or get_pending(token)
                if action is None:
                    relay.mark_local(self.settings, token, "expired")
                    continue

                approve = (row["status"] == "approved")
                decided_via = row.get("decided_via") or "unknown"
                via_label = {
                    "web": "Web",
                    "telegram": "Telegram",
                    "feishu": "飞书",
                }.get(decided_via, decided_via)
                prefix = f"✅ 已在 {via_label} 批准" if approve else f"❌ 已在 {via_label} 拒绝"

                if self.channel == "web":
                    from conveyor.web.web_chat import decide_tool_approval
                    res = await decide_tool_approval(action, approve, self.settings)
                    # execute_confirmed / cancel_pending already marked the row
                    # done/failed/cancelled; only handle the raced-expiry case.
                    if res.get("status") == "expired":
                        relay.mark_local(self.settings, token, "expired")
                    elif res.get("status") == "lane_busy":
                        relay.release_claim(self.settings, token, row["claimed_at"])
                else:
                    from handlers.tools.runner import cancel_pending, execute_confirmed_result
                    msg = InboundMessage(
                        channel=action.channel,
                        operator_id=action.operator_id,
                        chat_id=action.chat_id,
                        message_id=None,
                        text="确认" if approve else "取消",
                        chat_type="p2p",
                    )
                    if self.port_factory:
                        raw_port = self.port_factory(action.chat_id)
                    else:
                        from conveyor.core.collecting_port import CollectingPort
                        raw_port = CollectingPort()
                    prefixed_port = PrefixedOutboundPort(raw_port, prefix)
                    if approve:
                        # The "已在… 批准" prefix would contradict a busy-lane answer.
                        busy = lane_busy_text(self.settings, action.tool_name)
                        if busy:
                            relay.release_claim(self.settings, token, row["claimed_at"])
                            await raw_port.reply(msg, busy)
                            continue
                        outcome = await execute_confirmed_result(msg, prefixed_port, self.settings, token)
                        if outcome.status == "lane_busy":
                            # The lane was taken after the check above; nothing ran.
                            relay.release_claim(self.settings, token, row["claimed_at"])
                    else:
                        await cancel_pending(msg, prefixed_port, self.settings, token)
            except Exception:
                logger.exception(
                    "relay row %s failed after claim; not retrying",
                    row.get("token") if isinstance(row, dict) else "?",
                )

        return len(claimed)

    async def run(self) -> None:
        self._running = True
        try:
            while self._running:
                try:
                    await self.poll_once()
                except asyncio.CancelledError:
                    break
                except Exception:
                    logger.exception("Error in RelayConsumer loop for channel %s", self.channel)
                try:
                    await asyncio.sleep(self.poll_interval)
                except asyncio.CancelledError:
                    break
        finally:
            self._running = False

    def start(self) -> asyncio.Task:
        if self._task is None or self._task.done():
            self._running = True
            self._task = asyncio.create_task(self.run())
        return self._task

    def stop(self) -> None:
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()


_RELAY_TASKS: set[asyncio.Task] = set()


def start_relay_worker(
    loop: asyncio.AbstractEventLoop,
    settings: Any,
    channel: str = "web",
) -> RelayConsumer | None:
    """Start the RelayConsumer on the provided event loop."""
    if not is_relay_enabled(settings):
        return None
    consumer = RelayConsumer(settings, channel=channel)
    # Hold the task (the loop keeps only a weak reference to it).
    task = loop.create_task(consumer.run())
    _RELAY_TASKS.add(task)
    task.add_done_callback(_RELAY_TASKS.discard)
    consumer.task = task
    return consumer
