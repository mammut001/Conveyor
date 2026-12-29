"""Send Feishu text messages and cards over the HTTP API, without the lark-oapi SDK.

The web console and routines only ever need these calls, and importing
lark_oapi costs a second of event-loop time and >100 MB of memory that is never
given back. Behaviour mirrors the SDK: receive_id_type from the id prefix, text
split at 3500 characters, and three attempts for the errors the SDK retries.
``tenant_access_token`` is the one token helper every HTTP sender uses.
"""
from __future__ import annotations

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
import uuid

logger = logging.getLogger("conveyor.channels.feishu_text_api")

TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"
MESSAGE_URL = "https://open.feishu.cn/open-apis/im/v1/messages"
TIMEOUT_SECONDS = 10
CHUNK_LIMIT = 3500
MAX_ATTEMPTS = 3
RETRY_DELAYS = (0.5, 1.5)

# Codes lark_oapi.channel.errors classifies as retryable: stale tokens and
# rate limits. HTTP 429 and 5xx-style codes are retryable too, see _retryable().
_RETRYABLE_CODES = frozenset({
    429, 99991663, 99991664, 99991665, 99991666, 99991668,
    99991402, 11020, 11021,
})


def tenant_access_token(app_id: str, app_secret: str) -> str:
    """Tenant access token, or "" when Feishu refuses to issue one."""
    answer = _post_json(TOKEN_URL, {"app_id": app_id, "app_secret": app_secret})
    token = answer.get("tenant_access_token")
    if answer.get("code") != 0 or not token:
        return ""
    return token


def send_text(app_id: str, app_secret: str, receive_id: str, text: str) -> bool:
    """Send ``text`` to ``receive_id``. True only if every chunk was accepted."""
    token = tenant_access_token(app_id, app_secret)
    if not token:
        logger.warning("Feishu tenant access token was not issued")
        return False
    receive_id_type = _receive_id_type(receive_id)
    for chunk in _split_text(text):
        if not _send_chunk(token, receive_id_type, receive_id, chunk):
            return False
    return True


def send_card(app_id: str, app_secret: str, receive_id: str, card: dict) -> str | None:
    """Send one interactive card. Returns its message_id, or None on failure."""
    token = tenant_access_token(app_id, app_secret)
    if not token:
        logger.warning("Feishu tenant access token was not issued")
        return None
    url = f"{MESSAGE_URL}?receive_id_type={_receive_id_type(receive_id)}"
    body = {
        "receive_id": receive_id,
        "msg_type": "interactive",
        "content": json.dumps(card, ensure_ascii=False),
        # One uuid for the card, reused on retry, so Feishu drops a repeat post.
        "uuid": str(uuid.uuid4()),
    }
    answer = _post_with_retry(url, body, token, "card")
    if answer is None:
        return None
    data = answer.get("data") or {}
    message_id = data.get("message_id") if isinstance(data, dict) else None
    return str(message_id) if message_id else None


def _send_chunk(token: str, receive_id_type: str, receive_id: str, chunk: str) -> bool:
    url = f"{MESSAGE_URL}?receive_id_type={receive_id_type}"
    body = {
        "receive_id": receive_id,
        "msg_type": "text",
        "content": json.dumps({"text": chunk}, ensure_ascii=False),
        # One uuid for the chunk, reused on retry, so Feishu drops a repeat post.
        "uuid": str(uuid.uuid4()),
    }
    return _post_with_retry(url, body, token, "message") is not None


def _post_with_retry(url: str, body: dict, token: str, kind: str) -> dict | None:
    for attempt in range(MAX_ATTEMPTS):
        try:
            answer = _post_json(url, body, token)
        # A dropped connection or unreadable body may still have been accepted:
        # retry with the same uuid, which Feishu uses to drop the repeat.
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if attempt == MAX_ATTEMPTS - 1:
                logger.warning("Feishu %s failed: %s", kind, type(exc).__name__)
                return None
            time.sleep(RETRY_DELAYS[attempt])
            continue
        code = answer.get("code")
        if code == 0:
            return answer
        if not _retryable(code) or attempt == MAX_ATTEMPTS - 1:
            logger.warning("Feishu %s rejected: code=%s", kind, code)
            return None
        time.sleep(RETRY_DELAYS[attempt])
    return None


def _post_json(url: str, payload: dict, token: str = "") -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        method="POST",
    )
    request.add_header("Content-Type", "application/json; charset=utf-8")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            with exc:
                raw = exc.read().decode("utf-8", errors="replace")
        except OSError:
            return {"code": exc.code}
        try:
            parsed = json.loads(raw)
        except ValueError:
            return {"code": exc.code}
        code = parsed.get("code") if isinstance(parsed, dict) else None
        if isinstance(code, int) and not isinstance(code, bool) and code != 0:
            return parsed
        return {"code": exc.code}


def _retryable(code) -> bool:
    if not isinstance(code, int):
        return False
    return code in _RETRYABLE_CODES or 500 <= code < 600 or 50000 <= code < 60000


def _receive_id_type(receive_id: str) -> str:
    if not receive_id:
        return "chat_id"
    if "@" in receive_id:
        return "email"
    if receive_id.startswith("ou_"):
        return "open_id"
    if receive_id.startswith("oc_"):
        return "chat_id"
    if receive_id.startswith("on_"):
        return "union_id"
    return "user_id"


def _split_text(text: str, limit: int = CHUNK_LIMIT) -> list[str]:
    """Split like the SDK's default chunk mode: break at the last newline in each window."""
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks = []
    i = 0
    while i < len(text):
        if len(text) - i <= limit:
            chunks.append(text[i:])
            break
        window = text[i:i + limit]
        idx = window.rfind("\n")
        if idx <= 0:
            chunks.append(window)
            i += limit
        else:
            chunks.append(window[:idx])
            i += idx + 1
    return [chunk for chunk in chunks if chunk]
