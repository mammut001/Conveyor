#!/usr/bin/env python3
"""Feishu/Lark bot — WebSocket long connection + handlers/dispatch.

Run locally while configuring the Feishu developer console (Events must see
an online long-connection client before saving im.message.receive_v1).

  export LARK_APP_ID=cli_xxx
  export LARK_APP_SECRET=xxx
  # optional until first message: LARK_ALLOWED_OPEN_ID=ou_xxx
  .venv/bin/python feishu_bot.py

P2.1: the Feishu adapter (OutboundPort + inbound conversion) lives in
`channel/feishu.py`. This entrypoint only handles startup, WebSocket
connect, message routing, the bootstrap / allowlist gates, and the
Feishu card action callback handler.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
from typing import Any

from lark_oapi.channel import FeishuChannel

from channel.auth import is_allowed
from channel.feishu import FeishuOutbound, fetch_reply, inbound_from_event
from channel.feishu_cards import action_to_command, extract_card_action
from channel.feishu_audio import audio_enabled, handle_audio, is_audio_message
from channel import feishu_live
from channel.types import InboundMessage
from conveyor.core.config import load_feishu_settings
from handlers.dispatch import dispatch
from handlers.context import is_addressed_to_bot
from handlers.tools.runner import cancel_pending, execute_confirmed
from conveyor.core.logging_setup import configure_logging
from conveyor.core.redaction import redact_text
from runner import CodexRunner, create_runtime_runner
from agent_coordination.agent_result_poller_lifecycle import cancel_poller, create_poller

configure_logging(
    service_name="codex_feishu_bot",
    level=logging.INFO,
    fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("codex_feishu_bot")

settings = load_feishu_settings()
runner = create_runtime_runner(settings)

from handlers.job_queue import get_job_queue
get_job_queue().configure(settings, runner)



def _mask_open_id(open_id: str | None) -> str:
    if not open_id:
        return ""
    return f"{open_id[:3]}…{open_id[-4:]}" if len(open_id) > 8 else "…"


def _extract_card_action_event(msg: Any) -> tuple[InboundMessage, dict] | None:
    """Thin wrapper around :func:`channel.feishu_cards.extract_card_action`
    that converts the identity dict into an ``InboundMessage`` so the
    rest of the bot can treat the callback like any other message.
    """
    extracted = extract_card_action(msg)
    if extracted is None:
        return None
    identity, payload = extracted
    inbound = InboundMessage(
        channel="feishu",
        operator_id=identity["operator_id"],
        chat_id=identity["chat_id"],
        message_id=identity["message_id"] or None,
        text="",
        chat_type="p2p",  # card callbacks are p2p from the bot's view
        mentioned_bot=False,
        raw=msg,
    )
    return inbound, payload


async def _handle_card_action(msg: Any) -> None:
    """Card button click: validate sender, map action, dispatch.

    Confirmation actions reuse the existing token-based binding
    (operator + chat + channel + TTL). Slash-style actions
    (status / diff / apply / discard / cancel) synthesize a slash
    command and re-enter the regular dispatch path so behavior
    matches a typed command. Unknown / malformed actions get a
    short safe error.
    """
    extracted = _extract_card_action_event(msg)
    if extracted is None:
        logger.warning("Card action: missing or malformed event payload")
        return
    inbound, payload = extracted
    if not inbound.chat_id:
        return

    # Bootstrap / allowlist gates: card buttons must obey the same
    # allowlist as typed messages. Bootstrap mode echoes the
    # sender's open_id once; subsequent card presses before
    # allowlist is set are ignored.
    if not settings.lark_allowed_open_id:
        logger.warning(
            "Card action before allowlist: open_id=%s action=%s",
            inbound.operator_id, payload["action"],
        )
        return
    if not is_allowed(inbound, settings):
        logger.warning(
            "Rejected card action from unauthorized open_id=%s action=%s",
            inbound.operator_id, payload["action"],
        )
        return

    # We need a port for the reply. Reuse the shared port so
    # card-action replies go through the same code path as typed
    # messages (with card / text fallback).
    port = FeishuOutbound(_get_channel())

    action = payload["action"]
    try:
        if action in ("confirm", "cancel_confirm"):
            token = payload.get("token", "")
            if not token:
                await port.send_new(inbound, "无效的确认 token。")
                return
            if action == "confirm":
                await execute_confirmed(inbound, port, settings, token)
            else:
                await cancel_pending(inbound, port, settings, token)
            return
        if action in ("relay_approve", "relay_reject", "relay_confirm", "relay_cancel"):
            if not getattr(settings, "approval_relay_enabled", False):
                await port.send_new(inbound, "Approval relay is disabled.")
                return
            token = payload.get("token", "")
            if not token:
                await port.send_new(inbound, "无效的确认 token。")
                return
            approve = action in ("relay_approve", "relay_confirm")
            from conveyor.channels import approval_relay
            from conveyor.web.approval_relay_consumer import lane_busy_text
            row = approval_relay.get_relay_row(settings, token) or {}
            busy = lane_busy_text(settings, row.get("tool_name") or "") if approve else ""
            if busy:
                await port.send_new(inbound, busy)
                return
            outcome = await asyncio.to_thread(
                approval_relay.decide,
                settings,
                token,
                approve=approve,
                via="feishu",
                decided_by=inbound.operator_id or "feishu",
            )
            if outcome == "won":
                msg = "已批准，正在原端执行…" if approve else "已拒绝。"
                await port.send_new(inbound, msg)
            elif outcome == "already_decided":
                await port.send_new(inbound, "已被其他端处理。")
            elif outcome == "expired":
                await port.send_new(inbound, "已过期。")
            else:
                await port.send_new(inbound, "未找到该审批或已失效。")
            return
        if action == "agent_switcher":
            from conveyor.agents import agent_switcher
            await agent_switcher.handle(settings, inbound, port, payload.get("token", ""))
            return
        cmd = action_to_command(action)
        if cmd is None:
            await port.send_new(inbound, f"未知卡片操作: {action}")
            return
        stale = _stale_card_job(runner, inbound, action, payload.get("job_id"))
        if stale:
            await port.send_new(inbound, stale)
            return
        # Synthesize a typed slash command and re-enter the regular
        # dispatch path. parse_command will recognize it.
        inbound.text = f"/{cmd}"
        await dispatch(inbound, port, settings, runner)
    except Exception:
        logger.exception("Card action handler failed: action=%s", action)


def _stale_card_job(runner: Any, inbound: Any, action: str, card_job_id: Any) -> str:
    """Refuse a card button that would act on a different job than its card.

    /apply, /discard and /diff act on the chat's latest job and /cancel on the
    running one; a button on an older card used to apply or discard whatever
    job came last. Returns the refusal text, or "" when the card is current.
    """
    if action not in ("apply", "discard", "diff", "cancel") or not card_job_id:
        return ""
    try:
        from conveyor.agents.agent_lanes import runner_for_chat
        lane_runner = runner_for_chat(runner, settings, inbound.channel, inbound.chat_id)
        if action == "cancel":
            current = getattr(getattr(lane_runner, "current_job", None), "id", None)
        else:
            current = lane_runner._last_job_id()
    except Exception:
        logger.debug("Could not resolve the chat's current job for a card action", exc_info=True)
        return "无法确认这张卡片对应的任务，请发送命令操作。"
    if str(current or "") == str(card_job_id):
        return ""
    if action == "cancel":
        return f"任务 {card_job_id} 已不在运行，未执行取消。"
    return (f"这张卡片对应任务 {card_job_id}，但最近的任务是 {current}。"
            "为避免操作错任务，已拒绝；请在最新任务的卡片上操作，或先用 /jobs 查看。")


# ---- Shared channel holder -------------------------------------------------

# FeishuChannel is created in main(); the card callback handler is
# registered before the channel is connected, so the channel is exposed
# through channel.feishu_live for late binding. It lives outside this
# entrypoint so importing it elsewhere never re-runs the entrypoint.
def _get_channel() -> Any:
    return feishu_live.get_channel()


class ConfigurationError(RuntimeError):
    pass


async def main() -> None:
    if not settings.lark_app_id or not settings.lark_app_secret:
        raise RuntimeError("LARK_APP_ID and LARK_APP_SECRET are required")

    if settings.conveyor_feishu_require_allowlist and not settings.lark_allowed_open_id:
        logger.error("Production Safety Error: CONVEYOR_FEISHU_REQUIRE_ALLOWLIST is true, but LARK_ALLOWED_OPEN_ID is unset.")
        raise RuntimeError("Production Safety Error: LARK_ALLOWED_OPEN_ID must be configured when strict mode is enabled.")

    if not settings.lark_allowed_open_id:
        logger.error("Feishu bootstrap error: LARK_ALLOWED_OPEN_ID is missing.")
        raise ConfigurationError("Feishu bootstrap error: LARK_ALLOWED_OPEN_ID is missing.")

    await runner.validate()

    channel = FeishuChannel(
        app_id=settings.lark_app_id,
        app_secret=settings.lark_app_secret,
    )
    feishu_live.set_channel(channel)
    port = FeishuOutbound(channel)

    async def on_message(msg) -> None:
        bot_open_id = getattr(channel.bot_identity, "open_id", None)
        inbound = inbound_from_event(msg, bot_open_id=bot_open_id)
        logger.info(
            "message chat_type=%s sender=%s chat_id=%s text=%r",
            inbound.chat_type,
            inbound.operator_id,
            inbound.chat_id,
            redact_text(inbound.text[:120]),
        )

        if not inbound.chat_id:
            return

        # Group: only respond when @bot; DM: always respond.
        if not is_addressed_to_bot(inbound):
            return

        # Bootstrap hint: when no allowlist is set, surface the sender's
        # open_id once so the operator can paste it into .env.
        if not settings.lark_allowed_open_id:
            hint = (
                f"Bootstrap：你的 open_id 是 `{inbound.operator_id}`\n"
                f"请写入 .env：LARK_ALLOWED_OPEN_ID={inbound.operator_id}\n"
                f"然后重启 feishu_bot.py。"
            )
            await port.send_new(inbound, hint)
            logger.warning("LARK_ALLOWED_OPEN_ID unset; logged sender open_id=%s", inbound.operator_id)
            return

        if not is_allowed(inbound, settings):
            logger.warning("Rejected unauthorized Feishu open_id=%s", inbound.operator_id)
            # Stay silent in groups; only a DM gets the rejection.
            if inbound.chat_type == "p2p" and not (audio_enabled() and is_audio_message(msg)):
                await port.send_new(inbound, "Unauthorized.")
            return

        # Replying to a message (e.g. "@bot 这是真的吗") makes the parent
        # message (its text and images) the context. Fetched only after the allowlist check.
        reply_to, reply_images = await fetch_reply(
            channel, msg, bot_app_id=settings.lark_app_id,
        )
        if reply_to is not None or reply_images:
            inbound = dataclasses.replace(
                inbound,
                reply_to=reply_to,
                attachments=inbound.attachments + reply_images,
            )

        try:
            if await handle_audio(
                msg, inbound, port=port, settings=settings,
                dispatch_text=lambda text: dispatch(
                    dataclasses.replace(inbound, text=text), port, settings, runner,
                ),
            ):
                return
            await dispatch(inbound, port, settings, runner)
        except Exception:
            logger.exception("Failed to handle Feishu message")

    channel.on("message", on_message)
    # Card action callback (Feishu / Lark Open Platform event_type
    # `card.action.trigger`). The actual subscription also needs the
    # matching event enabled in the Feishu developer console — see
    # README "Feishu setup" → "Card callbacks".
    # FeishuChannel only dispatches its own "cardAction" event name; the raw
    # platform name is rejected as unknown and the handler never fires.
    channel.on("cardAction", _handle_card_action)

    logger.info(
        "Feishu bot connecting (app_id=%s workspace=%s allowed_open_id=%s)",
        settings.lark_app_id,
        settings.codex_workspace_root,
        _mask_open_id(settings.lark_allowed_open_id) or "(bootstrap mode)",
    )
    consumer = None
    if getattr(settings, "approval_relay_enabled", False):
        try:
            from conveyor.web.approval_relay_consumer import RelayConsumer
            def make_feishu_port(chat_id: str):
                return FeishuOutbound(_get_channel())
            consumer = RelayConsumer(settings, channel="feishu", port_factory=make_feishu_port)
            consumer.start()
        except Exception:
            logger.exception("Failed to start approval relay consumer in feishu bot")

    from agent_coordination import agent_channel_routing
    result_poller = None
    from agent_coordination import agent_result_outbox
    if agent_channel_routing.enabled(settings) or agent_result_outbox.configured(settings):
        from agent_coordination import agent_channel_results
        async def send_agent_result(chat_id, text):
            # Existing FeishuChannel plain-text send path: avoid card
            # Markdown interpretation of untrusted Agent output.
            result = await channel.send(chat_id, {"text": text})
            if getattr(result, "ok", True) is False:
                raise RuntimeError("Feishu result send rejected")
            return getattr(result, "message_id", None)
        result_poller = create_poller(
            lambda: agent_channel_results.run(settings, "feishu", send_agent_result),
            name="conveyor-agent-feishu-results")
    try:
        await channel.connect()
    finally:
        await cancel_poller(result_poller)
        if consumer:
            consumer.stop()


if __name__ == "__main__":
    asyncio.run(main())
