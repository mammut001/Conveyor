from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover - production installs python-dotenv
    def load_dotenv(env_file: str | Path = ".env") -> bool:
        path = Path(env_file)
        if not path.is_file():
            return False
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("'\""))
        return True


from conveyor.core.env_fields import flag, number, read_env_fields, read_number, read_text, read_words, text, words
from conveyor.core.env_flags import env_flag
from security.secrets import SENSITIVE_SETTING_FIELDS as SENSITIVE_FIELDS

logger = logging.getLogger("conveyor.config")


DAY = 86_400


@dataclass(frozen=True)
class Settings:
    """A field with flag(), text(), number() or words() is read from the variable named there.

    The others are set in _load_codex_fields() or, for the chat accounts, in the load_*
    function of the process. A new secret also belongs in security/secrets.py.
    """

    telegram_bot_token: str
    telegram_allowed_user_id: int
    codex_workspace_root: Path
    codex_bin: str
    codex_task_root: Path
    codex_model: str | None
    codex_timeout_seconds: int
    telegram_progress_seconds: int
    codex_retry_429_delays_seconds: tuple[int, ...]
    codex_memory_root: Path
    user_timezone: str
    # Operator profile. What the operator chose in /onboard (operator.json)
    # wins over these variables.
    operator_name: str | None = text("OPERATOR_NAME")
    operator_language: str = text("OPERATOR_LANGUAGE", default="zh-CN")
    operator_style: str = text("OPERATOR_STYLE", default="terse")
    operator_standing: str = text("OPERATOR_STANDING", default="personal-scale, single operator")
    # Feishu/Lark bot (feishu_bot.py). Optional for Telegram-only deploys.
    lark_app_id: str | None = None
    lark_app_secret: str | None = None
    lark_allowed_open_id: str | None = None
    # Progress verbosity for the Codex streaming UX.
    # verbose → every Codex event (prose, tool indicator, thinking,
    #          tool-pulse) is forwarded to the chat (debug-friendly).
    # compact (default) → suppress intermediate agent prose; only
    #          tool indicators, thinking indicator, and tool-pulse
    #          reach the chat. The final summary is still sent.
    # quiet   → no intermediate progress at all; only the initial
    #          placeholder and the final summary reach the chat.
    # Invalid env values fall back to "compact" with a warning.
    conveyor_progress_mode: str = "compact"
    # Session summary: lightweight per-chat context for "继续" / "continue".
    # Stores recent turns in codex_memory_root/session/ as JSONL.
    # Not long-term memory — can be cleared with /forget.
    conveyor_session_enabled: bool = flag("CONVEYOR_SESSION_ENABLED", True)
    conveyor_session_max_turns: int = number("CONVEYOR_SESSION_MAX_TURNS", 20)
    conveyor_session_inject_turns: int = number("CONVEYOR_SESSION_INJECT_TURNS", 5)
    conveyor_apply_allow_high_risk: bool = flag("CONVEYOR_APPLY_ALLOW_HIGH_RISK")
    conveyor_apply_max_untracked_bytes: int = number("CONVEYOR_APPLY_MAX_UNTRACKED_BYTES", 1048576)
    conveyor_feishu_require_allowlist: bool = flag("CONVEYOR_FEISHU_REQUIRE_ALLOWLIST")
    conveyor_max_worktrees_bytes: int = number("CONVEYOR_MAX_WORKTREES_BYTES", 500 * 1024 * 1024)
    conveyor_max_pending_jobs: int = number("CONVEYOR_MAX_PENDING_JOBS", 20)
    conveyor_max_jobs_per_hour: int = number("CONVEYOR_MAX_JOBS_PER_HOUR", 60)
    # Lightweight browser console. It binds to loopback by default and all
    # control/data endpoints require a high-entropy bearer token.
    conveyor_web_enabled: bool = flag("CONVEYOR_WEB_ENABLED")
    conveyor_web_host: str = text("CONVEYOR_WEB_HOST", default="127.0.0.1")
    # Extra private addresses to listen on as well (e.g. a WireGuard or
    # Tailscale interface) so a phone on the VPN can reach the console.
    conveyor_web_extra_hosts: tuple[str, ...] = words("CONVEYOR_WEB_EXTRA_HOSTS")
    conveyor_web_port: int = number("CONVEYOR_WEB_PORT", 8787)
    conveyor_web_token: str | None = text("CONVEYOR_WEB_TOKEN")  # SENSITIVE
    # The console serves plain HTTP. Binding anything that is not a loopback or
    # private address needs this explicit acknowledgement, because the bearer
    # token would otherwise travel unencrypted over the internet.
    conveyor_web_allow_plaintext: bool = flag("CONVEYOR_WEB_ALLOW_PLAINTEXT")
    conveyor_event_retention_per_job: int = number("CONVEYOR_EVENT_RETENTION_PER_JOB", 2000)
    # Gmail App Password backend (P3.3). All optional; gmail.status reports
    # missing config gracefully. OAuth is a future phase.
    gmail_backend: str | None = text("GMAIL_BACKEND")  # "imap_smtp" or None
    gmail_address: str | None = text("GMAIL_ADDRESS")
    gmail_app_password: str | None = text("GMAIL_APP_PASSWORD")  # 16-char App Password, never exposed
    gmail_imap_host: str = text("GMAIL_IMAP_HOST", default="imap.gmail.com")
    gmail_imap_port: int = number("GMAIL_IMAP_PORT", 993)
    gmail_smtp_host: str = text("GMAIL_SMTP_HOST", default="smtp.gmail.com")
    gmail_smtp_port: int = number("GMAIL_SMTP_PORT", 587)
    # Google OAuth (P3.4). Calendar + Contacts read tools.
    # Gmail remains App Password backend; OAuth only for Calendar/Contacts.
    google_client_secret_path: str | None = text("GOOGLE_CLIENT_SECRET_PATH")  # path to client_secret_NNNN.json
    google_token_path: str | None = text("GOOGLE_TOKEN_PATH")  # default: codex_memory_root/secrets/google_token.json
    google_oauth_scopes: str | None = text("GOOGLE_OAUTH_SCOPES")  # comma-separated; default covers calendar+contacts
    google_oauth_redirect_port: int = number("GOOGLE_OAUTH_REDIRECT_PORT", 8765)
    # GitHub (P3.6). Issues / PRs / CI read-first tools.
    github_token: str | None = text("GITHUB_TOKEN")  # GitHub Personal Access Token, never exposed
    github_default_repo: str | None = text("GITHUB_DEFAULT_REPO")  # e.g. "mammut001/Conveyor"
    github_api_base: str = text("GITHUB_API_BASE", default="https://api.github.com")
    # Web Fetch (P4.1). READ-only curl wrapper with strict URL validation.
    web_fetch_enabled: bool = flag("WEB_FETCH_ENABLED", True)
    web_fetch_timeout_seconds: int = number("WEB_FETCH_TIMEOUT_SECONDS", 10)
    web_fetch_max_bytes: int = number("WEB_FETCH_MAX_BYTES", 2000000)
    web_user_agent: str = text("WEB_USER_AGENT", default="ConveyorBot/0.1")
    # Web Search (P4.1). Disabled by default; supports searxng/brave/tavily/serper.
    # disabled|searxng|brave|tavily|serper
    web_search_backend: str = text("WEB_SEARCH_BACKEND", default="disabled", lower=True)
    web_search_api_key: str | None = text("WEB_SEARCH_API_KEY")
    web_search_endpoint: str | None = text("WEB_SEARCH_ENDPOINT")
    web_search_max_results: int = number("WEB_SEARCH_MAX_RESULTS", 8)
    # Research (P4.1). Hybrid web.search + fetch + Codex synthesis.
    research_max_sources: int = number("RESEARCH_MAX_SOURCES", 5)
    research_fetch_top_n: int = number("RESEARCH_FETCH_TOP_N", 5)
    research_max_chars_per_source: int = number("RESEARCH_MAX_CHARS_PER_SOURCE", 6000)
    # Chat tier (intent mode). "off" keeps every free-text request on the
    # Codex agent; "auto" answers conversation / Q&A / quotes / images with
    # a direct chat-model call and escalates to Codex only when execution
    # is needed. OpenAI-compatible endpoint; falls back to MINIMAX_*.
    chat_mode: str = text("CONVEYOR_CHAT_MODE", default="", lower=True)  # off|auto|"" (unset)
    chat_base_url: str | None = text("CONVEYOR_CHAT_BASE_URL", "MINIMAX_BASE_URL")
    chat_api_key: str | None = text("CONVEYOR_CHAT_API_KEY", "MINIMAX_API_KEY")  # SENSITIVE
    chat_model: str | None = text("CONVEYOR_CHAT_MODEL", "MINIMAX_CHAT_MODEL")
    chat_vision: bool = flag("CONVEYOR_CHAT_VISION")  # the chat model accepts image inputs
    chat_history_turns: int = number("CONVEYOR_CHAT_HISTORY_TURNS", 6)
    chat_timeout_seconds: int = number("CONVEYOR_CHAT_TIMEOUT_SECONDS", 60)
    chat_max_tokens: int = number("CONVEYOR_CHAT_MAX_TOKENS", 1500)
    # Reasoning models (StepFun step-3.7-flash, …) spend the token budget on hidden
    # reasoning first and can finish "length" with an empty reply. "low" keeps
    # short answers affordable; unset sends no hint (and the client retries once
    # with a wider budget when a reply comes back empty).
    chat_reasoning_effort: str | None = None  # none|minimal|low|medium|high
    chat_tools_enabled: bool = flag("CONVEYOR_CHAT_TOOLS")
    chat_tool_max_steps: int = number("CONVEYOR_CHAT_TOOL_MAX_STEPS", 6)
    # Condense (one extra model call, question-aware) instead of cutting tool output
    # that exceeds the per-result cap. Falls back to plain truncation on any failure.
    chat_tool_condense: bool = flag("CONVEYOR_CHAT_TOOL_CONDENSE", True)
    chat_tools_network_allow: tuple[str, ...] = words("CONVEYOR_CHAT_TOOLS_NETWORK_ALLOW")
    # File Search / Knowledge Base (P4.2). Natural-language-first file search.
    file_search_enabled: bool = flag("FILE_SEARCH_ENABLED", True)
    file_search_allowed_roots: str | None = text("FILE_SEARCH_ALLOWED_ROOTS")  # comma-separated extra roots
    file_search_max_file_bytes: int = number("FILE_SEARCH_MAX_FILE_BYTES", 1000000)
    file_search_max_results: int = number("FILE_SEARCH_MAX_RESULTS", 10)
    file_search_extensions: str = text(
        "FILE_SEARCH_EXTENSIONS", default=".md,.txt,.py,.ts,.tsx,.js,.json,.yaml,.yml,.toml",
    )
    kb_root: str | None = text("KB_ROOT")  # default: codex_memory_root/kb
    kb_index_path: str | None = text("KB_INDEX_PATH")  # default: codex_memory_root/kb_index.sqlite
    # Execution nodes: phase-0 foundation. The VPS node is always
    # online (the control plane runs on it). The desktop node is
    # opt-in: setting ``conveyor_desktop_node_enabled=True`` makes
    # the registry list it, but it is still ``offline`` until a
    # future local desktop agent is wired up. Real screenshot /
    # mouse / keyboard / Computer Use is intentionally not
    # implemented in this task — see ``docs/desktop_security.md``.
    conveyor_desktop_node_enabled: bool = flag("CONVEYOR_DESKTOP_NODE_ENABLED")
    conveyor_desktop_node_id: str | None = text("CONVEYOR_DESKTOP_NODE_ID")
    conveyor_desktop_node_name: str | None = text("CONVEYOR_DESKTOP_NODE_NAME")
    conveyor_desktop_agent_token: str | None = text("CONVEYOR_DESKTOP_AGENT_TOKEN")  # SENSITIVE
    conveyor_computer_use_default_mode: str = text(
        "CONVEYOR_COMPUTER_USE_DEFAULT_MODE", default="observe_only", lower=True,
    )
    conveyor_desktop_heartbeat_ttl_seconds: int = number("CONVEYOR_DESKTOP_HEARTBEAT_TTL_SECONDS", 90)
    # Desktop screenshot observe (P5.2). Read-only local capture via
    # capture-screen-helper; no upload, no Computer Use control.
    conveyor_desktop_screenshot_helper: str | None = text("CONVEYOR_DESKTOP_SCREENSHOT_HELPER")
    conveyor_desktop_screenshot_dir: str | None = text("CONVEYOR_DESKTOP_SCREENSHOT_DIR")
    conveyor_desktop_screenshot_max_bytes: int = number("CONVEYOR_DESKTOP_SCREENSHOT_MAX_BYTES", 5000000)
    conveyor_desktop_screenshot_allow_upload: bool = flag("CONVEYOR_DESKTOP_SCREENSHOT_ALLOW_UPLOAD")
    # P5.3 remote observe request (metadata only; no upload).
    conveyor_desktop_observe_request_ttl_seconds: int = number("CONVEYOR_DESKTOP_OBSERVE_REQUEST_TTL_SECONDS", 300)
    conveyor_desktop_observe_poll_interval_seconds: int = number("CONVEYOR_DESKTOP_OBSERVE_POLL_INTERVAL_SECONDS", 5)
    conveyor_desktop_observe_max_pending: int = number("CONVEYOR_DESKTOP_OBSERVE_MAX_PENDING", 3)
    # P5.4 remote upload request
    conveyor_desktop_upload_enabled: bool = flag("CONVEYOR_DESKTOP_UPLOAD_ENABLED")
    conveyor_desktop_upload_max_bytes: int = number("CONVEYOR_DESKTOP_UPLOAD_MAX_BYTES", 750000)
    conveyor_desktop_upload_max_width: int = number("CONVEYOR_DESKTOP_UPLOAD_MAX_WIDTH", 1280)
    conveyor_desktop_upload_max_height: int = number("CONVEYOR_DESKTOP_UPLOAD_MAX_HEIGHT", 800)
    conveyor_desktop_upload_ttl_seconds: int = number("CONVEYOR_DESKTOP_UPLOAD_TTL_SECONDS", 300)
    conveyor_desktop_upload_temp_dir: str | None = text("CONVEYOR_DESKTOP_UPLOAD_TEMP_DIR")
    conveyor_desktop_upload_retention_seconds: int = number("CONVEYOR_DESKTOP_UPLOAD_RETENTION_SECONDS", 600)
    # P5.4.3 auto thumbnail on explicit observe
    conveyor_desktop_auto_thumbnail_on_observe: bool = flag("CONVEYOR_DESKTOP_AUTO_THUMBNAIL_ON_OBSERVE", True)
    conveyor_desktop_auto_thumbnail_timeout_seconds: int = number("CONVEYOR_DESKTOP_AUTO_THUMBNAIL_TIMEOUT_SECONDS", 45)
    # P5.6 Direct Computer Use (Cua backend). All disabled by default.
    # Hands-free desktop control is opt-in and gated behind multiple
    # kill switches (see docs/desktop_security.md).
    conveyor_computer_use_enabled: bool = flag("CONVEYOR_COMPUTER_USE_ENABLED")
    conveyor_computer_direct_enabled: bool = flag("CONVEYOR_COMPUTER_DIRECT_ENABLED")
    conveyor_computer_always_direct: bool = flag("CONVEYOR_COMPUTER_ALWAYS_DIRECT")
    conveyor_computer_allow_login_passwords: bool = flag("CONVEYOR_COMPUTER_ALLOW_LOGIN_PASSWORDS")
    conveyor_computer_max_steps: int = number("CONVEYOR_COMPUTER_MAX_STEPS", 20)
    conveyor_computer_max_seconds: int = number("CONVEYOR_COMPUTER_MAX_SECONDS", 600)
    conveyor_cua_driver_cmd: str = text("CONVEYOR_CUA_DRIVER_CMD", default="cua-driver mcp")
    conveyor_computer_allowed_actions: tuple[str, ...] = words(
        "CONVEYOR_COMPUTER_ALLOWED_ACTIONS", ("observe", "click", "type", "hotkey", "scroll", "wait"), lower=True,
    )
    conveyor_computer_blocked_keywords: tuple[str, ...] = words(
        "CONVEYOR_COMPUTER_BLOCKED_KEYWORDS",
        ("password", "passcode", "bank", "payment", "crypto", "keychain", "system settings", "delete account"),
        lower=True,
    )
    # Internal/test-only transport switch. "http" (default) drives the
    # real Mac desktop agent over the authenticated control plane;
    # "fake" executes actions against an in-process fake Cua driver so
    # the loop can be smoke-tested with no network and no real Cua.
    conveyor_computer_backend: str = text("CONVEYOR_COMPUTER_BACKEND", default="http", lower=True)
    conveyor_computer_allowed_apps: tuple[str, ...] = words("CONVEYOR_COMPUTER_ALLOWED_APPS")
    conveyor_computer_blocked_apps: tuple[str, ...] = words(
        "CONVEYOR_COMPUTER_BLOCKED_APPS", ("Keychain Access", "System Settings", "Terminal"),
    )
    conveyor_takeover_enabled: bool = flag("CONVEYOR_TAKEOVER_ENABLED")
    # Named agents, one conversation each (agents.py). Off by default.
    agents_enabled: bool = flag("CONVEYOR_AGENTS_ENABLED")
    # Each agent gets its own always-on virtual desktop (agent_desktops.py).
    agent_desktops_enabled: bool = flag("CONVEYOR_AGENT_DESKTOPS_ENABLED")
    agent_desktop_size: str = text("CONVEYOR_AGENT_DESKTOP_SIZE", default="1440x900")
    # How many Codex jobs may run at once. Above 1, each agent with its own
    # project folder gets its own lane (job_lanes.py); 1 is one job at a time.
    agent_parallel_jobs: int = number("CONVEYOR_AGENT_PARALLEL_JOBS", 1, low=1, high=4)
    # Embedded live view + one-click takeover of the host desktop in the Web
    # Console (live_screen.py). Off by default: it shows the screen to, and
    # accepts input from, anyone holding the web token.
    live_screen_enabled: bool = flag("CONVEYOR_LIVE_SCREEN_ENABLED")
    live_screen_control_enabled: bool = flag("CONVEYOR_LIVE_SCREEN_CONTROL", True)
    live_screen_fps: float = number("CONVEYOR_LIVE_SCREEN_FPS", 4.0, low=0.5, high=10.0)
    live_screen_quality: int = number("CONVEYOR_LIVE_SCREEN_QUALITY", 60, low=20, high=90)
    live_screen_display: str = text("CONVEYOR_LIVE_SCREEN_DISPLAY", default="")
    routines_enabled: bool = flag("CONVEYOR_ROUTINES_ENABLED")
    webhooks_enabled: bool = flag("CONVEYOR_WEBHOOKS_ENABLED")
    hooks_enabled: bool = flag("CONVEYOR_HOOKS_ENABLED")
    workers_enabled: bool = flag("CONVEYOR_WORKERS_ENABLED", True)
    workers_install_enabled: bool = flag("CONVEYOR_WORKERS_INSTALL", True)
    workers_unsandboxed: bool = flag("CONVEYOR_WORKERS_UNSANDBOXED")
    workers_usage_interval_seconds: int = number("CONVEYOR_WORKERS_USAGE_INTERVAL_SECONDS", 3600, low=300)
    routines_feishu_chat_id: str | None = text("CONVEYOR_ROUTINES_FEISHU_CHAT_ID")
    # A routine's approval may wait longer than the 5 minutes of an interactive one.
    routines_approval_ttl_seconds: int = number("CONVEYOR_ROUTINES_APPROVAL_TTL_SECONDS", DAY, low=300, high=7 * DAY)
    # Durable memory across chats. Off: its tools are hidden and prompts stay the same.
    long_term_memory_enabled: bool = flag("CONVEYOR_LONG_TERM_MEMORY")
    # One memory for web, Telegram and Feishu; false: one per operator id.
    long_term_memory_shared: bool = flag("CONVEYOR_LONG_TERM_MEMORY_SHARED", True)
    # Group chats get no durable memory (nothing injected, memory.* refused) unless this is on.
    long_term_memory_groups: bool = flag("CONVEYOR_LONG_TERM_MEMORY_GROUPS")
    # Structured memory, with a switch of its own.
    memory_v2_enabled: bool = flag("CONVEYOR_MEMORY_V2")
    memory_v2_recall_k: int = number("CONVEYOR_MEMORY_V2_RECALL_K", 5, low=0, high=20)
    memory_v2_token_cap: int = number("CONVEYOR_MEMORY_V2_TOKEN_CAP", 1000, low=128, high=4000)
    # Hermes-style agent notes (agent_memory.py). None = automatic: on exactly
    # when long-term memory or memory v2 is on. CONVEYOR_AGENT_NOTES overrides.
    agent_notes_enabled: bool | None = None
    # Hermes-style memory nudge: on every N-th owner turn of a session the chat
    # tool loop reminds the model it may persist a durable fact. 0 disables.
    agent_notes_nudge_every: int = number("CONVEYOR_AGENT_NOTES_NUDGE_EVERY", 8, low=0)
    approval_inbox_enabled: bool = flag("CONVEYOR_APPROVAL_INBOX_ENABLED")
    draft_cards_enabled: bool = flag("CONVEYOR_DRAFT_CARDS")
    draft_cards_ttl_seconds: int = number("CONVEYOR_DRAFT_TTL_SECONDS", DAY, low=300, high=7 * DAY)
    outbound_allowlist: str = text("CONVEYOR_OUTBOUND_ALLOWLIST", default="")
    mcp_outbound_tools: tuple[str, ...] = words("CONVEYOR_MCP_OUTBOUND_TOOLS")
    draft_cards_web_url: str = text("CONVEYOR_DRAFT_CARDS_WEB_URL", default="")
    skills_enabled: bool = flag("CONVEYOR_SKILLS_ENABLED")
    workflows_enabled: bool = flag("CONVEYOR_WORKFLOWS_ENABLED")
    child_env_scope_provider_keys: bool = flag("CONVEYOR_CHILD_ENV_SCOPE_PROVIDER_KEYS")
    env_isolation: bool = flag("CONVEYOR_ENV_ISOLATION", True)
    egress_proxy_enabled: bool = flag("CONVEYOR_EGRESS_PROXY")
    egress_allowlist: str = text("CONVEYOR_EGRESS_ALLOWLIST", default="")
    egress_allow_private_cidrs: str = text("CONVEYOR_EGRESS_ALLOW_PRIVATE_CIDRS", default="")
    egress_proxy_port: int = number("CONVEYOR_EGRESS_PROXY_PORT", 0)
    secrets_file: Path | None = None
    web_mobile_ui: bool = flag("CONVEYOR_WEB_MOBILE_UI")
    pwa_enabled: bool = flag("CONVEYOR_PWA")  # P3-5, default off
    mcp_enabled: bool = flag("CONVEYOR_MCP_ENABLED")
    mcp_config_path: Path | None = None
    approval_relay_enabled: bool = False
    approval_relay_channels: tuple[str, ...] = ()
    approval_relay_db: Path | None = None
    subagents_enabled: bool = False
    subagents_max_tasks: int = number("CONVEYOR_SUBAGENTS_MAX_TASKS", 4, low=1, high=6)
    subagents_max_parallel: int = number("CONVEYOR_SUBAGENTS_MAX_PARALLEL", 3, low=1, high=6)
    subagents_timeout_seconds: int = number("CONVEYOR_SUBAGENTS_TIMEOUT_SECONDS", 90, low=10, high=300)
    subagents_max_steps: int = number("CONVEYOR_SUBAGENTS_MAX_STEPS", 3, low=0, high=6)
    subagents_max_output_chars: int = number("CONVEYOR_SUBAGENTS_MAX_OUTPUT_CHARS", 2500, low=500, high=8000)
    background_subagents_enabled: bool = flag("CONVEYOR_SUBAGENTS")
    background_subagents_max: int = number("CONVEYOR_SUBAGENTS_MAX", 3, low=1, high=32)
    background_subagents_steps: int = number("CONVEYOR_SUBAGENTS_MAX_STEPS", 3, low=1, high=10)
    background_subagents_tokens: int = number("CONVEYOR_SUBAGENTS_MAX_TOKENS", 1800, low=128, high=16000)
    background_subagents_timeout: int = number("CONVEYOR_SUBAGENTS_TIMEOUT_SECONDS", 90, low=1, high=600)
    # Generic agent supervisor (multi-role, pluggable executors). Off by default.
    agent_supervisor_enabled: bool = False
    agent_supervisor_chat_model: str | None = text(
        "CONVEYOR_AGENT_SUPERVISOR_CHAT_MODEL", "CONVEYOR_SUPERVISOR_CHAT_MODEL",
    )
    agent_supervisor_analysis_model: str | None = text(
        "CONVEYOR_AGENT_SUPERVISOR_ANALYSIS_MODEL", "CONVEYOR_SUPERVISOR_ANALYSIS_MODEL",
    )
    # None (no CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR) means "pick the first
    # usable executor automatically"; see agent_supervisor.auto_executor_name.
    agent_supervisor_implementation_executor: str | None = text(
        "CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR", "CONVEYOR_SUPERVISOR_IMPLEMENTATION_EXECUTOR",
    )
    agent_supervisor_max_repair_rounds: int = number("CONVEYOR_AGENT_SUPERVISOR_MAX_REPAIR_ROUNDS", 3, low=1, high=10)
    agent_supervisor_task_timeout_seconds: int = number(
        "CONVEYOR_AGENT_SUPERVISOR_TASK_TIMEOUT_SECONDS", 3600, low=60, high=DAY,
    )
    # Per-role executor/model/location overrides.
    agent_supervisor_antigravity_bin: str = text("CONVEYOR_ANTIGRAVITY_BIN", "CONVEYOR_AGY_BIN", default="agy")
    agent_supervisor_coordinator_executor: str = text("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_EXECUTOR", default="chat")
    agent_supervisor_coordinator_model: str | None = text("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_MODEL")
    agent_supervisor_coordinator_location: str | None = text("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_LOCATION")
    agent_supervisor_analyst_executor: str | None = text("CONVEYOR_AGENT_SUPERVISOR_ANALYST_EXECUTOR")
    agent_supervisor_analyst_model: str | None = text("CONVEYOR_AGENT_SUPERVISOR_ANALYST_MODEL")
    agent_supervisor_analyst_location: str | None = text("CONVEYOR_AGENT_SUPERVISOR_ANALYST_LOCATION")
    agent_supervisor_implementer_executor: str | None = text("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_EXECUTOR")
    agent_supervisor_implementer_model: str | None = text("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_MODEL")
    agent_supervisor_implementer_location: str | None = text("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_LOCATION")
    agent_supervisor_reviewer_executor: str | None = text("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_EXECUTOR")
    agent_supervisor_reviewer_model: str | None = text("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_MODEL")
    agent_supervisor_reviewer_location: str | None = text("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_LOCATION")
    # Immutable operator-configured validation commands (never browser/API-settable).
    agent_supervisor_validation_commands: tuple[tuple[str, tuple[str, ...]], ...] = ()
    agent_supervisor_validation_timeout_seconds: int = number(
        "CONVEYOR_AGENT_SUPERVISOR_VALIDATION_TIMEOUT_SECONDS", 300, low=5, high=3600,
    )
    # Always-On Teammate & Proactive Sentry
    teammate_enabled: bool = flag("CONVEYOR_TEAMMATE_ENABLED", True)
    sentry_interval_seconds: int = number("CONVEYOR_SENTRY_INTERVAL_SECONDS", 300, low=30, high=DAY)
    sentry_disk_threshold_pct: float = number("CONVEYOR_SENTRY_DISK_THRESHOLD_PCT", 90.0)
    sentry_disk_threshold_gb: float = number("CONVEYOR_SENTRY_DISK_THRESHOLD_GB", 3.0)
    sentry_load_threshold_ratio: float = number("CONVEYOR_SENTRY_LOAD_THRESHOLD_RATIO", 2.0)
    sentry_cooldown_seconds: int = number("CONVEYOR_SENTRY_COOLDOWN_SECONDS", 7200, low=60, high=7 * DAY)
    sentry_error_burst_threshold: int = number("CONVEYOR_SENTRY_ERROR_BURST_THRESHOLD", 5, low=1, high=100)
    sentry_monitored_services: tuple[str, ...] = words(
        "CONVEYOR_SENTRY_MONITORED_SERVICES",
        ("conveyor-telegram-bot", "conveyor-feishu-bot", "conveyor-vps-computer", "conveyor-scheduler"),
    )
    # Tell the owner when a goal needs them or finishes (goal_notify.py).
    # Off switch: CONVEYOR_GOAL_NOTIFY=false.
    goal_notify_enabled: bool = flag("CONVEYOR_GOAL_NOTIFY", True)
    # Periodic progress digests for running time-boxed goals (supervisor_goals.py).
    # Off switch: CONVEYOR_GOAL_DIGESTS=false.
    goal_digests_enabled: bool = flag("CONVEYOR_GOAL_DIGESTS", True)

    def __post_init__(self) -> None:
        if self.env_isolation:
            from conveyor.core.subprocess_env import log_startup_check
            log_startup_check(self)
        if self.background_subagents_enabled and self.chat_tools_enabled:
            from conveyor.core.subagent_records import reconcile
            reconcile(self)

    def __getattr__(self, name: str) -> Any:
        _aliases = {
            "antigravity_supervisor_enabled": "agent_supervisor_enabled",
            "supervisor_chat_model": "agent_supervisor_chat_model",
            "supervisor_analysis_model": "agent_supervisor_analysis_model",
            "supervisor_implementation_executor": "agent_supervisor_implementation_executor",
            "supervisor_max_repair_rounds": "agent_supervisor_max_repair_rounds",
            "supervisor_task_timeout_seconds": "agent_supervisor_task_timeout_seconds",
        }
        if name in _aliases:
            return getattr(self, _aliases[name])
        raise AttributeError(name)

    def __repr__(self) -> str:
        """Redact sensitive fields in repr."""
        fields = []
        for f in self.__dataclass_fields__.values():
            value = getattr(self, f.name)
            if f.name in SENSITIVE_FIELDS and value:
                fields.append(f"{f.name}='[REDACTED]'")
            else:
                fields.append(f"{f.name}={value!r}")
        return f"Settings({', '.join(fields)})"


VALID_PROGRESS_MODES = ("verbose", "compact", "quiet")
DEFAULT_PROGRESS_MODE = "compact"


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _path(name: str, default: str | Path) -> Path:
    return Path(read_text(name) or default).expanduser().resolve()


def _progress_mode_env(name: str, default: str) -> str:
    """Read CONVEYOR_PROGRESS_MODE. Unknown values fall back to
    ``default`` with a logged warning; this is intentionally lenient
    so a typo in .env does not brick a deploy."""
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return default
    if value not in VALID_PROGRESS_MODES:
        logger.warning(
            "%s=%r is not one of %s; falling back to %r",
            name, value, list(VALID_PROGRESS_MODES), default,
        )
        return default
    return value


VALID_CHAT_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high")


def _reasoning_effort_env(name: str = "CONVEYOR_CHAT_REASONING_EFFORT") -> str | None:
    """Read the chat reasoning-effort hint; unknown values mean "no hint".

    Reasoning models bill hidden reasoning tokens against ``max_tokens``, so a
    small budget can be spent entirely on reasoning and the operator gets an
    empty reply. An explicit effort (``low`` for step-3.7-flash) keeps short
    answers inside the budget. Lenient on purpose: a typo, or a provider that
    does not know the knob, falls back to None instead of failing a deploy.
    """
    value = (os.getenv(name) or "").strip().lower()
    if not value:
        return None
    if value not in VALID_CHAT_REASONING_EFFORTS:
        logger.warning(
            "%s=%r is not one of %s; sending no reasoning_effort",
            name, value, list(VALID_CHAT_REASONING_EFFORTS),
        )
        return None
    return value


def _int_list_env(name: str, default: tuple[int, ...] = ()) -> tuple[int, ...]:
    value = os.getenv(name)
    if value is None:
        return default
    delays: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            delay = int(part)
        except ValueError as exc:
            raise RuntimeError(f"{name} must be a comma-separated list of integers") from exc
        if delay < 0:
            raise RuntimeError(f"{name} values must be non-negative")
        delays.append(delay)
    return tuple(delays)


# Onboarding-C operator profile loader. Reads
# codex_memory_root/operator.json if it exists, and returns a dict
# of overrides for the 4 operator_* Settings fields. The JSON file
# is written by the /onboard Telegram conversation handler and
# is the source of truth for the operator's chosen identity once
# the user has completed first-run onboarding. .env values are the
# deployment-time defaults; operator.json wins when both are set.
# Stale or unknown fields in the JSON are silently dropped so a
# hand-edited or older profile file can't break load_settings.
OPERATOR_PROFILE_FIELDS = (
    "operator_name",
    "operator_language",
    "operator_style",
    "operator_standing",
)


def load_operator_profile(memory_root: Path) -> dict[str, str | None]:
    path = memory_root / "operator.json"
    if not path.exists():
        return {}
    try:
        content = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return {}
    if not content:
        return {}
    try:
        data = json.loads(content)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        key: data[key]
        for key in OPERATOR_PROFILE_FIELDS
        if key in data and isinstance(data[key], (str, type(None)))
    }


def _resolve_env_file(env_file: str | Path = ".env") -> str | Path:
    if env_file == ".env":
        alt = os.getenv("CONVEYOR_ENV_FILE")
        if alt and Path(alt).exists():
            return alt
    return env_file


def load_settings(env_file: str | Path = ".env") -> Settings:
    codex = _load_codex_fields(env_file)
    token = _required("TELEGRAM_BOT_TOKEN")
    _required("TELEGRAM_ALLOWED_USER_ID")
    return Settings(
        telegram_bot_token=token,
        telegram_allowed_user_id=read_number("TELEGRAM_ALLOWED_USER_ID", 0),
        **codex,
    )


def load_runtime_settings(env_file: str | Path = ".env") -> Settings:
    """Load settings for processes that do not require chat channels (web console, desktop agent)."""
    codex = _load_codex_fields(env_file)
    return Settings(
        telegram_bot_token=read_text("TELEGRAM_BOT_TOKEN", default=""),
        telegram_allowed_user_id=read_number("TELEGRAM_ALLOWED_USER_ID", 0),
        **codex,
    )


def _load_codex_fields(env_file: str | Path = ".env") -> dict:
    """Every setting except the chat accounts, which each load_* function adds."""
    load_dotenv(_resolve_env_file(env_file))

    workspace_root = Path(_required("CODEX_WORKSPACE_ROOT")).expanduser().resolve()
    memory_root = _path("CODEX_MEMORY_ROOT", "~/.codex")
    for folder in ("JOURNAL", "snapshots", "state"):
        (memory_root / folder).mkdir(parents=True, exist_ok=True)
    mcp_config = "mcp_servers.toml" if (memory_root / "mcp_servers.toml").exists() else "mcp_servers.json"
    secrets_file = read_text("CONVEYOR_SECRETS_FILE")

    values = read_env_fields(Settings)
    values.update({name: value for name, value in load_operator_profile(memory_root).items() if value})
    values.update(
        codex_workspace_root=workspace_root,
        codex_task_root=_path("CODEX_TASK_ROOT", workspace_root.parent / "conveyor"),
        codex_memory_root=memory_root,
        codex_bin=read_text("CODEX_BIN", default="codex"),
        codex_model=read_text("CODEX_MODEL"),
        codex_timeout_seconds=read_number("CODEX_TIMEOUT_SECONDS", 3600),
        telegram_progress_seconds=read_number("TELEGRAM_PROGRESS_SECONDS", 3),
        codex_retry_429_delays_seconds=_int_list_env("CODEX_RETRY_429_DELAYS_SECONDS", (300, 900, 1800)),
        user_timezone=_timezone(),
        conveyor_progress_mode=_progress_mode_env("CONVEYOR_PROGRESS_MODE", DEFAULT_PROGRESS_MODE),
        chat_reasoning_effort=_reasoning_effort_env(),
        # Blank or not set: follow the memory flags (see agent_memory.enabled).
        agent_notes_enabled=env_flag("CONVEYOR_AGENT_NOTES") if read_text("CONVEYOR_AGENT_NOTES") else None,
        secrets_file=(
            Path(secrets_file).expanduser() if secrets_file else memory_root / "secrets" / "console_secrets.json"
        ),
        mcp_config_path=_path("CONVEYOR_MCP_CONFIG", memory_root / mcp_config),
        approval_relay_enabled=_approval_relay_enabled(),
        approval_relay_channels=_approval_relay_channels(),
        approval_relay_db=_path("CONVEYOR_APPROVAL_RELAY_DB", memory_root / "approval_relay.db"),
        subagents_enabled=env_flag("CONVEYOR_SUBAGENTS_ENABLED") and env_flag("CONVEYOR_CHAT_TOOLS"),
        agent_supervisor_enabled=env_flag(
            "CONVEYOR_AGENT_SUPERVISOR_ENABLED", env_flag("CONVEYOR_ANTIGRAVITY_SUPERVISOR_ENABLED"),
        ),
        agent_supervisor_validation_commands=_parse_supervisor_validation_commands_env(),
    )
    return values


def _timezone() -> str:
    name = read_text("USER_TIMEZONE", default="America/Toronto")
    try:
        ZoneInfo(name)
    except Exception:
        # Some paths fell back to UTC on a bad name while routines crashed on it;
        # pick one behaviour and say so.
        logger.warning("USER_TIMEZONE=%r is not a valid IANA zone; using UTC", name)
        return "UTC"
    return name


def _approval_relay_enabled() -> bool:
    if not env_flag("CONVEYOR_APPROVAL_RELAY_ENABLED"):
        return False
    if not env_flag("CONVEYOR_APPROVAL_INBOX_ENABLED"):
        logger.warning(
            "CONVEYOR_APPROVAL_RELAY_ENABLED is true but CONVEYOR_APPROVAL_INBOX_ENABLED is false; "
            "approval relay disabled"
        )
        return False
    return True


def _approval_relay_channels() -> tuple[str, ...]:
    known = []
    for name in read_words("CONVEYOR_APPROVAL_RELAY_CHANNELS", lower=True):
        if name in ("telegram", "feishu"):
            known.append(name)
        else:
            logger.warning("Unknown channel %r in CONVEYOR_APPROVAL_RELAY_CHANNELS, ignored", name)
    return tuple(known)


def _parse_supervisor_validation_commands_env() -> tuple[tuple[str, tuple[str, ...]], ...]:
    """Parse immutable operator-configured validation commands from JSON env.

    Accepts JSON array of ``{"name": "...", "argv": ["..."]}`` or ``["name", ["..."]]``.
    Explicit argv lists only; never accepts shell command strings.
    """
    raw = (os.getenv("CONVEYOR_AGENT_SUPERVISOR_VALIDATION_COMMANDS_JSON") or "").strip()
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except Exception:
        logger.warning("CONVEYOR_AGENT_SUPERVISOR_VALIDATION_COMMANDS_JSON is not valid JSON; ignored")
        return ()
    if not isinstance(parsed, list):
        logger.warning("CONVEYOR_AGENT_SUPERVISOR_VALIDATION_COMMANDS_JSON must be a JSON list; ignored")
        return ()
    specs: list[tuple[str, tuple[str, ...]]] = []
    for idx, item in enumerate(parsed):
        name, argv = "", None
        if isinstance(item, dict):
            name = str(item.get("name") or "").strip()
            argv = item.get("argv")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            name = str(item[0] or "").strip()
            argv = item[1]
        if not name or not isinstance(argv, (list, tuple)) or not argv or any(not isinstance(a, str) or not a for a in argv):
            logger.warning("Invalid supervisor validation command entry at index %d; ignored", idx)
            continue
        specs.append((name, tuple(argv)))
    return tuple(specs)


def is_subagents_enabled(settings: Any) -> bool:
    """True when subagents are enabled and chat tools are available."""
    return bool(getattr(settings, "subagents_enabled", False)) and bool(getattr(settings, "chat_tools_enabled", False))


def load_feishu_settings(env_file: str | Path = ".env") -> Settings:
    """Load settings for feishu_bot.py (Codex + Lark credentials)."""
    codex = _load_codex_fields(env_file)
    return Settings(
        telegram_bot_token=read_text("TELEGRAM_BOT_TOKEN", default=""),
        telegram_allowed_user_id=read_number("TELEGRAM_ALLOWED_USER_ID", 0),
        lark_app_id=_required("LARK_APP_ID"),
        lark_app_secret=_required("LARK_APP_SECRET"),
        lark_allowed_open_id=read_text("LARK_ALLOWED_OPEN_ID"),
        **codex,
    )
