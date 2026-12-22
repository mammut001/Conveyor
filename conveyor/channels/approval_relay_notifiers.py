"""Notifiers for the cross-channel approval relay."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Protocol
import urllib.parse
import urllib.request

from conveyor.core.redaction import truncate

logger = logging.getLogger("conveyor.approval_relay")

# -----------------------------------------------------------------------------
# Rate Limiting for Notifications
# -----------------------------------------------------------------------------

class NotificationRateLimiter:
    """Sliding-window limiter: at most max_count notifications per window_seconds."""

    def __init__(self, max_count: int = 30, window_seconds: float = 600.0) -> None:
        self.max_count = max_count
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._timestamps: dict[str, list[float]] = {}

    def allow(self, channel: str) -> bool:
        now = time.time()
        with self._lock:
            history = self._timestamps.setdefault(channel, [])
            cutoff = now - self.window_seconds
            history[:] = [t for t in history if t > cutoff]
            if len(history) >= self.max_count:
                return False
            history.append(now)
            return True

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()

# -----------------------------------------------------------------------------
# Notifier Protocol & Implementations
# -----------------------------------------------------------------------------

@dataclass(frozen=True)
class ApprovalNotificationRequest:
    token: str
    channel: str
    target: str
    tool_name: str
    summary: str
    danger: str
    arg_preview: str  # redacted, <= 500 chars
    source: str
    expires_at: float


class ApprovalNotifier(Protocol):
    channel: str

    def send(self, request: ApprovalNotificationRequest) -> str | None:
        """Send notification message, returning external_id or None."""
        ...

    def update(self, external_id: str, target: str, text: str) -> bool:
        """Update existing notification message, removing buttons. Returns True on success."""
        ...


class TelegramRelayNotifier:
    channel: str = "telegram"

    def __init__(self, settings: Any) -> None:
        self.settings = settings

    def send(self, request: ApprovalNotificationRequest) -> str | None:
        token = getattr(self.settings, "telegram_bot_token", "")
        if not token:
            return None
        expires_str = datetime.fromtimestamp(request.expires_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        text = (
            f"⚠️ 危险操作需确认 [来源: {request.source}]\n\n"
            f"工具: {request.tool_name}\n"
            f"说明: {request.summary}\n"
            f"风险: {request.danger}\n"
        )
        if request.arg_preview.strip():
            text += f"参数: {request.arg_preview[:500]}\n"
        text += f"过期时间: {expires_str}\n\n确认执行？"
        if getattr(self.settings, "draft_cards_enabled", False) and request.tool_name in ("email.send", "github.comment", "github.create_issue"):
            text += "\n✏️ Edit in Web Approval Inbox"
            if getattr(self.settings, "draft_cards_web_url", ""):
                text += ": " + self.settings.draft_cards_web_url

        reply_markup = {
            "inline_keyboard": [[
                {"text": "✅ 批准", "callback_data": f"relay:approve:{request.token}"},
                {"text": "❌ 拒绝", "callback_data": f"relay:reject:{request.token}"},
            ]]
        }
        if getattr(self.settings, "draft_cards_enabled", False) and request.tool_name in ("email.send", "github.comment", "github.create_issue"):
            url = getattr(self.settings, "draft_cards_web_url", "")
            if url.startswith("https://"):
                reply_markup["inline_keyboard"].append([{"text": "✏️ Edit in web", "url": url}])
        data = {
            "chat_id": str(request.target),
            "text": truncate(text, 4000),
            "disable_web_page_preview": "true",
            "reply_markup": json.dumps(reply_markup),
        }
        payload = urllib.parse.urlencode(data).encode("utf-8")
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        req = urllib.request.Request(url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                res_data = json.load(resp)
            if res_data.get("ok"):
                return str(res_data["result"]["message_id"])
        except Exception:
            logger.debug("Telegram sendMessage failed for relay notification", exc_info=True)
        return None

    def update(self, external_id: str, target: str, text: str) -> bool:
        token = getattr(self.settings, "telegram_bot_token", "")
        if not token:
            return False
        data = {
            "chat_id": str(target),
            "message_id": int(external_id),
            "text": truncate(text, 4000),
            "disable_web_page_preview": "true",
            "reply_markup": json.dumps({"inline_keyboard": []}),
        }
        payload = urllib.parse.urlencode(data).encode("utf-8")
        url = f"https://api.telegram.org/bot{token}/editMessageText"
        req = urllib.request.Request(url, data=payload, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                res_data = json.load(resp)
            return bool(res_data.get("ok"))
        except Exception as exc:
            if "not modified" in str(exc).lower():
                return True
            logger.debug("Telegram editMessageText failed for relay notification", exc_info=True)
            return False


class FeishuRelayNotifier:
    channel: str = "feishu"

    def __init__(self, settings: Any) -> None:
        self.settings = settings

    def _get_tenant_token(self) -> str | None:
        app_id = getattr(self.settings, "lark_app_id", None)
        app_secret = getattr(self.settings, "lark_app_secret", None)
        if not app_id or not app_secret:
            return None
        token_url = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
        token_payload = json.dumps({"app_id": app_id, "app_secret": app_secret}).encode("utf-8")
        req = urllib.request.Request(token_url, data=token_payload, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                tok_data = json.load(resp)
            return tok_data.get("tenant_access_token")
        except Exception:
            logger.debug("Failed to get Feishu tenant access token", exc_info=True)
            return None

    def send(self, request: ApprovalNotificationRequest) -> str | None:
        tenant_token = self._get_tenant_token()
        if not tenant_token or not request.target:
            return None
        try:
            expires_str = datetime.fromtimestamp(request.expires_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            body_text = (
                f"**工具**: {request.tool_name}\n"
                f"**说明**: {request.summary}\n"
                f"**风险**: {request.danger}\n"
                f"**参数**: {request.arg_preview[:500]}\n"
                f"**过期时间**: {expires_str}"
            )
            if getattr(self.settings, "draft_cards_enabled", False) and request.tool_name in ("email.send", "github.comment", "github.create_issue"):
                body_text += "\n✏️ Edit in Web Approval Inbox"
                if getattr(self.settings, "draft_cards_web_url", ""):
                    body_text += ": " + self.settings.draft_cards_web_url
            card = {
                "config": {"wide_screen_mode": True, "update_multi": True},
                "header": {
                    "title": {"tag": "plain_text", "content": f"⚠️ 危险操作需确认 [来源: {request.source}]"},
                    "template": "orange",
                },
                "elements": [
                    {"tag": "markdown", "content": body_text},
                    {
                        "tag": "action",
                        "actions": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "✅ 批准"},
                                "type": "primary",
                                "value": {"action": "relay_approve", "token": request.token},
                            },
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": "❌ 拒绝"},
                                "type": "default",
                                "value": {"action": "relay_reject", "token": request.token},
                            },
                        ],
                    },
                ],
            }
            if getattr(self.settings, "draft_cards_enabled", False) and request.tool_name in ("email.send", "github.comment", "github.create_issue"):
                url = getattr(self.settings, "draft_cards_web_url", "")
                if url.startswith("https://"):
                    card["elements"].append({"tag": "action", "actions": [{
                        "tag": "button", "text": {"tag": "plain_text", "content": "✏️ Edit in web"},
                        "type": "default", "url": url,
                    }]})
            msg_url = "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=open_id"
            msg_payload = json.dumps({
                "receive_id": request.target,
                "msg_type": "interactive",
                "content": json.dumps(card),
            }).encode("utf-8")
            msg_req = urllib.request.Request(
                msg_url,
                data=msg_payload,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tenant_token}"},
                method="POST",
            )
            with urllib.request.urlopen(msg_req, timeout=10) as resp:
                msg_data = json.load(resp)
            if msg_data.get("code") == 0:
                return str(msg_data["data"]["message_id"])
        except Exception:
            logger.debug("Feishu send failed for relay notification", exc_info=True)
        return None

    def update(self, external_id: str, target: str, text: str) -> bool:
        tenant_token = self._get_tenant_token()
        if not tenant_token or not external_id:
            return False
        try:
            card = {
                "config": {"wide_screen_mode": True, "update_multi": True},
                "header": {
                    "title": {"tag": "plain_text", "content": "审批操作结果"},
                    "template": "blue",
                },
                "elements": [
                    {"tag": "markdown", "content": truncate(text, 1500)},
                ],
            }
            patch_url = f"https://open.feishu.cn/open-apis/im/v1/messages/{external_id}"
            patch_payload = json.dumps({"content": json.dumps(card)}).encode("utf-8")
            patch_req = urllib.request.Request(
                patch_url,
                data=patch_payload,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {tenant_token}"},
                method="PATCH",
            )
            with urllib.request.urlopen(patch_req, timeout=10) as resp:
                res_data = json.load(resp)
            return res_data.get("code") == 0
        except Exception:
            logger.debug("Feishu card update failed for relay notification", exc_info=True)
            return False


class FakeNotifier:
    """Test and dev-script notifier that records sends and updates without network."""

    def __init__(self, channel: str, log_file: Path | str | None = None) -> None:
        self.channel = channel
        self.log_file = Path(log_file) if log_file else None
        self.sent: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self._counter = 0

    def send(self, request: ApprovalNotificationRequest) -> str | None:
        self._counter += 1
        ext_id = f"fake-{self.channel}-{self._counter}"
        rec = {
            "token": request.token,
            "channel": self.channel,
            "target": request.target,
            "tool_name": request.tool_name,
            "summary": request.summary,
            "danger": request.danger,
            "arg_preview": request.arg_preview,
            "source": request.source,
            "external_id": ext_id,
            "created_at": time.time(),
        }
        self.sent.append(rec)
        if self.log_file:
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return ext_id

    def update(self, external_id: str, target: str, text: str) -> bool:
        rec = {
            "external_id": external_id,
            "target": target,
            "text": text,
            "updated_at": time.time(),
        }
        self.updated.append(rec)
        if self.log_file:
            with self.log_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return True
