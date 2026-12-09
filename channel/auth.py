"""channel/auth.py — single-operator allowlist check across channels.

Telegram: operator_id is the stringified user id.
Feishu:   operator_id is the open_id ("ou_xxx").
"""
from __future__ import annotations

from conveyor.core.config import Settings
from channel.types import ChannelName, InboundMessage


def is_allowed(msg: InboundMessage, settings: Settings) -> bool:
    if msg.channel == "web":
        # The web console is gated by its bearer token at the HTTP layer;
        # there is no per-message operator id to check here.
        return True
    if msg.channel == "telegram":
        return msg.operator_id == str(settings.telegram_allowed_user_id)
    if msg.channel == "feishu":
        # Fail closed: an unset LARK_ALLOWED_OPEN_ID is not permission. The
        # Feishu entrypoint refuses to start in that state, and the bootstrap
        # "echo your open_id" hint runs before this check, so onboarding still
        # works while no unverified sender can reach a handler.
        if not settings.lark_allowed_open_id:
            return False
        return msg.operator_id == settings.lark_allowed_open_id
    return False
