from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path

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


logger = logging.getLogger("conveyor.config")


from security.secrets import SENSITIVE_SETTING_FIELDS as SENSITIVE_FIELDS


@dataclass(frozen=True)
class Settings:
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
    # Operator profile (onboarding-A/C). Defaults match the project's
    # single-operator / zh-CN / terse / personal-scale assumption;
    # load_settings overrides from .env (OPERATOR_NAME/LANGUAGE/
    # STYLE/STANDING) and then from operator.json if present
    # (onboarding-C wins for persistence). Fields live at the END
    # with defaults so existing Settings(...) positional callers in
    # the smokes keep working unchanged.
    operator_name: str | None = None
    operator_language: str = "zh-CN"
    operator_style: str = "terse"
    operator_standing: str = "personal-scale, single operator"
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
    conveyor_session_enabled: bool = True
    conveyor_session_max_turns: int = 20
    conveyor_session_inject_turns: int = 5
    conveyor_apply_allow_high_risk: bool = False
    conveyor_apply_max_untracked_bytes: int = 1048576
    conveyor_feishu_require_allowlist: bool = False
    conveyor_max_worktrees_bytes: int = 500 * 1024 * 1024
    conveyor_max_pending_jobs: int = 20
    conveyor_max_jobs_per_hour: int = 60
    # Lightweight browser console. It binds to loopback by default and all
    # control/data endpoints require a high-entropy bearer token.
    conveyor_web_enabled: bool = False
    conveyor_web_host: str = "127.0.0.1"
    # Extra private addresses to listen on as well (e.g. a WireGuard or
    # Tailscale interface) so a phone on the VPN can reach the console.
    conveyor_web_extra_hosts: tuple[str, ...] = ()
    conveyor_web_port: int = 8787
    conveyor_web_token: str | None = None  # SENSITIVE
    # The console serves plain HTTP. Binding anything that is not a loopback or
    # private address needs this explicit acknowledgement, because the bearer
    # token would otherwise travel unencrypted over the internet.
    conveyor_web_allow_plaintext: bool = False
    conveyor_event_retention_per_job: int = 2000
    # Gmail App Password backend (P3.3). All optional; gmail.status reports
    # missing config gracefully. OAuth is a future phase.
    gmail_backend: str | None = None  # "imap_smtp" or None
    gmail_address: str | None = None
    gmail_app_password: str | None = None  # 16-char App Password, never exposed
    gmail_imap_host: str = "imap.gmail.com"
    gmail_imap_port: int = 993
    gmail_smtp_host: str = "smtp.gmail.com"
    gmail_smtp_port: int = 587
    # Google OAuth (P3.4). Calendar + Contacts read tools.
    # Gmail remains App Password backend; OAuth only for Calendar/Contacts.
    google_client_secret_path: str | None = None  # path to client_secret_NNNN.json
    google_token_path: str | None = None  # default: codex_memory_root/secrets/google_token.json
    google_oauth_scopes: str | None = None  # comma-separated; default covers calendar+contacts
    google_oauth_redirect_port: int = 8765
    # GitHub (P3.6). Issues / PRs / CI read-first tools.
    github_token: str | None = None  # GitHub Personal Access Token, never exposed
    github_default_repo: str | None = None  # e.g. "mammut001/Conveyor"
    github_api_base: str = "https://api.github.com"
    # Web Fetch (P4.1). READ-only curl wrapper with strict URL validation.
    web_fetch_enabled: bool = True
    web_fetch_timeout_seconds: int = 10
    web_fetch_max_bytes: int = 2000000
    web_fetch_max_redirects: int = 3
    web_user_agent: str = "ConveyorBot/0.1"
    # Web Search (P4.1). Disabled by default; supports searxng/brave/tavily/serper.
    web_search_backend: str = "disabled"  # disabled|searxng|brave|tavily|serper
    web_search_api_key: str | None = None
    web_search_endpoint: str | None = None
    web_search_max_results: int = 8
    # Research (P4.1). Hybrid web.search + fetch + Codex synthesis.
    research_max_sources: int = 5
    research_fetch_top_n: int = 5
    research_max_chars_per_source: int = 6000
    # Chat tier (intent mode). "off" keeps every free-text request on the
    # Codex agent; "auto" answers conversation / Q&A / quotes / images with
    # a direct chat-model call and escalates to Codex only when execution
    # is needed. OpenAI-compatible endpoint; falls back to MINIMAX_*.
    chat_mode: str = ""  # off|auto|"" (unset)
    chat_base_url: str | None = None
    chat_api_key: str | None = None  # SENSITIVE
    chat_model: str | None = None
    chat_vision: bool = False  # the chat model accepts image inputs
    chat_history_turns: int = 6
    chat_timeout_seconds: int = 60
    chat_max_tokens: int = 1500
    # Reasoning models (StepFun step-3.7-flash, …) spend the token budget on hidden
    # reasoning first and can finish "length" with an empty reply. "low" keeps
    # short answers affordable; unset sends no hint (and the client retries once
    # with a wider budget when a reply comes back empty).
    chat_reasoning_effort: str | None = None  # none|minimal|low|medium|high
    chat_tools_enabled: bool = False
    chat_tool_max_steps: int = 6
    # Condense (one extra model call, question-aware) instead of cutting tool output
    # that exceeds the per-result cap. Falls back to plain truncation on any failure.
    chat_tool_condense: bool = True
    chat_tools_network_allow: tuple[str, ...] = ()
    # File Search / Knowledge Base (P4.2). Natural-language-first file search.
    file_search_enabled: bool = True
    file_search_allowed_roots: str | None = None  # comma-separated extra roots
    file_search_max_file_bytes: int = 1000000
    file_search_max_results: int = 10
    file_search_extensions: str = ".md,.txt,.py,.ts,.tsx,.js,.json,.yaml,.yml,.toml"
    kb_root: str | None = None  # default: codex_memory_root/kb
    kb_index_path: str | None = None  # default: codex_memory_root/kb_index.sqlite
    # Execution nodes: phase-0 foundation. The VPS node is always
    # online (the control plane runs on it). The desktop node is
    # opt-in: setting ``conveyor_desktop_node_enabled=True`` makes
    # the registry list it, but it is still ``offline`` until a
    # future local desktop agent is wired up. Real screenshot /
    # mouse / keyboard / Computer Use is intentionally not
    # implemented in this task — see ``docs/desktop_security.md``.
    conveyor_desktop_node_enabled: bool = False
    conveyor_desktop_node_id: str | None = None
    conveyor_desktop_node_name: str | None = None
    conveyor_desktop_agent_token: str | None = None  # SENSITIVE
    conveyor_computer_use_default_mode: str = "observe_only"
    conveyor_desktop_heartbeat_ttl_seconds: int = 90
    # Desktop screenshot observe (P5.2). Read-only local capture via
    # capture-screen-helper; no upload, no Computer Use control.
    conveyor_desktop_screenshot_helper: str | None = None
    conveyor_desktop_screenshot_dir: str | None = None
    conveyor_desktop_screenshot_max_bytes: int = 5000000
    conveyor_desktop_screenshot_allow_upload: bool = False
    # P5.3 remote observe request (metadata only; no upload).
    conveyor_desktop_observe_request_ttl_seconds: int = 300
    conveyor_desktop_observe_poll_interval_seconds: int = 5
    conveyor_desktop_observe_max_pending: int = 3
    # P5.4 remote upload request
    conveyor_desktop_upload_enabled: bool = False
    conveyor_desktop_upload_kind: str = "thumbnail"
    conveyor_desktop_upload_max_bytes: int = 750000
    conveyor_desktop_upload_max_width: int = 1280
    conveyor_desktop_upload_max_height: int = 800
    conveyor_desktop_upload_ttl_seconds: int = 300
    conveyor_desktop_upload_temp_dir: str | None = None
    conveyor_desktop_upload_retention_seconds: int = 600
    # P5.4.3 auto thumbnail on explicit observe
    conveyor_desktop_auto_thumbnail_on_observe: bool = True
    conveyor_desktop_auto_thumbnail_timeout_seconds: int = 45
    # P5.6 Direct Computer Use (Cua backend). All disabled by default.
    # Hands-free desktop control is opt-in and gated behind multiple
    # kill switches (see docs/desktop_security.md).
    conveyor_computer_use_enabled: bool = False
    conveyor_computer_direct_enabled: bool = False
    conveyor_computer_always_direct: bool = False
    conveyor_computer_allow_login_passwords: bool = False
    conveyor_computer_max_steps: int = 20
    conveyor_computer_max_seconds: int = 600
    conveyor_cua_driver_cmd: str = "cua-driver mcp"
    conveyor_computer_allowed_actions: tuple[str, ...] = (
        "observe", "click", "type", "hotkey", "scroll", "wait",
    )
    conveyor_computer_blocked_keywords: tuple[str, ...] = (
        "password", "passcode", "bank", "payment", "crypto",
        "keychain", "system settings", "delete account",
    )
    # Internal/test-only transport switch. "http" (default) drives the
    # real Mac desktop agent over the authenticated control plane;
    # "fake" executes actions against an in-process fake Cua driver so
    # the loop can be smoke-tested with no network and no real Cua.
    conveyor_computer_backend: str = "http"
    conveyor_computer_allowed_apps: tuple[str, ...] = ()
    conveyor_computer_blocked_apps: tuple[str, ...] = (
        "Keychain Access", "System Settings", "Terminal"
    )
    conveyor_takeover_enabled: bool = False
    # Embedded live view + one-click takeover of the host desktop in the Web
    # Console (live_screen.py). Off by default: it shows the screen to, and
    # accepts input from, anyone holding the web token.
    # Named agents, one conversation each (agents.py). Off by default.
    agents_enabled: bool = False
    # Each agent gets its own always-on virtual desktop (agent_desktops.py).
    agent_desktops_enabled: bool = False
    # How many Codex jobs may run at once. Above 1, each agent with its own
    # project folder gets its own lane (job_lanes.py); 1 is one job at a time.
    agent_parallel_jobs: int = 1
    agent_desktop_size: str = "1440x900"
    live_screen_enabled: bool = False
    live_screen_control_enabled: bool = True
    live_screen_fps: float = 4.0
    live_screen_quality: int = 60
    live_screen_display: str = ""
    routines_enabled: bool = False
    webhooks_enabled: bool = False
    hooks_enabled: bool = False
    workers_enabled: bool = True
    workers_install_enabled: bool = True
    workers_unsandboxed: bool = False
    workers_usage_interval_seconds: int = 3600
    routines_feishu_chat_id: str | None = None
    routines_approval_ttl_seconds: int = 86_400
    long_term_memory_enabled: bool = False
    memory_v2_enabled: bool = False
    memory_v2_recall_k: int = 5
    memory_v2_token_cap: int = 1000
    # Hermes-style agent notes (agent_memory.py). None = automatic: on exactly
    # when long-term memory or memory v2 is on. CONVEYOR_AGENT_NOTES overrides.
    agent_notes_enabled: bool | None = None
    # Hermes-style memory nudge: on every N-th owner turn of a session the chat
    # tool loop reminds the model it may persist a durable fact. 0 disables.
    agent_notes_nudge_every: int = 8
    long_term_memory_shared: bool = True
    long_term_memory_groups: bool = False
    approval_inbox_enabled: bool = False
    draft_cards_enabled: bool = False
    draft_cards_ttl_seconds: int = 86_400
    outbound_allowlist: str = ""
    mcp_outbound_tools: tuple[str, ...] = ()
    draft_cards_web_url: str = ""
    skills_enabled: bool = False
    workflows_enabled: bool = False
    child_env_scope_provider_keys: bool = False
    env_isolation: bool = True
    egress_proxy_enabled: bool = False
    egress_allowlist: str = ""
    egress_allow_private_cidrs: str = ""
    egress_proxy_port: int = 0
    secrets_file: Path | None = None

    def __post_init__(self) -> None:
        if self.env_isolation:
            from conveyor.core.subprocess_env import log_startup_check
            log_startup_check(self)
        if self.background_subagents_enabled and self.chat_tools_enabled:
            from conveyor.agents import subagents
            subagents.reconcile(self)

    web_mobile_ui: bool = False
    pwa_enabled: bool = False  # P3-5, default off
    mcp_enabled: bool = False
    mcp_config_path: Path | None = None
    approval_relay_enabled: bool = False
    approval_relay_channels: tuple[str, ...] = ()
    approval_relay_db: Path | None = None
    subagents_enabled: bool = False
    subagents_max_tasks: int = 4
    subagents_max_parallel: int = 3
    subagents_timeout_seconds: int = 90
    subagents_max_steps: int = 3
    subagents_max_output_chars: int = 2500
    background_subagents_enabled: bool = False
    background_subagents_max: int = 3
    background_subagents_steps: int = 3
    background_subagents_tokens: int = 1800
    background_subagents_timeout: int = 90
    # Generic agent supervisor (multi-role, pluggable executors). Off by default.
    agent_supervisor_enabled: bool = False
    agent_supervisor_chat_model: str | None = None
    agent_supervisor_analysis_model: str | None = None
    # None (no CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR) means "pick the first
    # usable executor automatically"; see agent_supervisor.auto_executor_name.
    agent_supervisor_implementation_executor: str | None = None
    agent_supervisor_max_repair_rounds: int = 3
    agent_supervisor_task_timeout_seconds: int = 3600
    # Per-role executor/model/location overrides.
    agent_supervisor_antigravity_bin: str = "agy"
    agent_supervisor_coordinator_executor: str = "chat"
    agent_supervisor_coordinator_model: str | None = None
    agent_supervisor_coordinator_location: str | None = None
    agent_supervisor_analyst_executor: str | None = None
    agent_supervisor_analyst_model: str | None = None
    agent_supervisor_analyst_location: str | None = None
    agent_supervisor_implementer_executor: str | None = None
    agent_supervisor_implementer_model: str | None = None
    agent_supervisor_implementer_location: str | None = None
    agent_supervisor_reviewer_executor: str | None = None
    agent_supervisor_reviewer_model: str | None = None
    agent_supervisor_reviewer_location: str | None = None
    # Immutable operator-configured validation commands (never browser/API-settable).
    agent_supervisor_validation_commands: tuple[tuple[str, tuple[str, ...]], ...] = ()
    agent_supervisor_validation_timeout_seconds: int = 300

    # Always-On Teammate & Proactive Sentry
    teammate_enabled: bool = True
    sentry_interval_seconds: int = 300
    sentry_disk_threshold_pct: float = 90.0
    sentry_disk_threshold_gb: float = 3.0
    sentry_load_threshold_ratio: float = 2.0
    sentry_cooldown_seconds: int = 7200
    sentry_error_burst_threshold: int = 5
    sentry_monitored_services: tuple[str, ...] = (
        "conveyor-telegram-bot",
        "conveyor-feishu-bot",
        "conveyor-vps-computer",
        "conveyor-scheduler",
    )
    # Tell the owner when a goal needs them or finishes (goal_notify.py).
    # Off switch: CONVEYOR_GOAL_NOTIFY=false.
    goal_notify_enabled: bool = True
    # Periodic progress digests for running time-boxed goals (supervisor_goals.py).
    # Off switch: CONVEYOR_GOAL_DIGESTS=false.
    goal_digests_enabled: bool = True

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
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _int_env(name: str, default: int | None = None) -> int:
    value = os.getenv(name)
    if value is None or value == "":
        if default is None:
            raise RuntimeError(f"Missing required environment variable: {name}")
        return default
    try:
        return int(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be an integer") from exc


def _float_env(name: str, default: float) -> float:
    value = os.getenv(name)
    if value is None or value.strip() == "":
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise RuntimeError(f"{name} must be a number") from exc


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
    if value is None or value.strip() == "":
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
    env_file = _resolve_env_file(env_file)
    codex = _load_codex_fields(env_file)
    return Settings(
        telegram_bot_token=_required("TELEGRAM_BOT_TOKEN"),
        telegram_allowed_user_id=_int_env("TELEGRAM_ALLOWED_USER_ID"),
        **codex,
    )


def load_runtime_settings(env_file: str | Path = ".env") -> Settings:
    """Load settings for processes that do not require chat channels (web console, desktop agent)."""
    env_file = _resolve_env_file(env_file)
    codex = _load_codex_fields(env_file)
    return Settings(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_allowed_user_id=_int_env("TELEGRAM_ALLOWED_USER_ID", 0),
        **codex,
    )


def _load_codex_fields(env_file: str | Path = ".env") -> dict:
    """Shared Codex/operator fields for Telegram and Feishu bots."""
    env_file = _resolve_env_file(env_file)
    load_dotenv(env_file)

    workspace_root = Path(_required("CODEX_WORKSPACE_ROOT")).expanduser().resolve()
    task_root = Path(os.getenv("CODEX_TASK_ROOT", workspace_root.parent / "conveyor")).expanduser().resolve()
    memory_root = Path(os.getenv("CODEX_MEMORY_ROOT", "~/.codex")).expanduser().resolve()
    (memory_root / "JOURNAL").mkdir(parents=True, exist_ok=True)
    (memory_root / "snapshots").mkdir(parents=True, exist_ok=True)
    (memory_root / "state").mkdir(parents=True, exist_ok=True)
    user_timezone = os.getenv("USER_TIMEZONE", "America/Toronto").strip() or "America/Toronto"
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(user_timezone)
    except Exception:
        # Some paths fell back to UTC on a bad name while routines crashed on it;
        # pick one behaviour and say so.
        logger.warning("USER_TIMEZONE=%r is not a valid IANA zone; using UTC", user_timezone)
        user_timezone = "UTC"

    # Operator profile (onboarding-C). Resolution order:
    # 1. operator.json (explicit operator choice from /onboard)
    # 2. .env OPERATOR_* (deployment-time override)
    # 3. dataclass default (project assumption)
    profile = load_operator_profile(memory_root)
    operator_name_env = os.getenv("OPERATOR_NAME") or None
    operator_language_env = os.getenv("OPERATOR_LANGUAGE", "zh-CN")
    operator_style_env = os.getenv("OPERATOR_STYLE", "terse")
    operator_standing_env = os.getenv("OPERATOR_STANDING", "personal-scale, single operator")
    operator_name = profile.get("operator_name", operator_name_env) or operator_name_env
    operator_language = profile.get("operator_language", operator_language_env) or operator_language_env
    operator_style = profile.get("operator_style", operator_style_env) or operator_style_env
    operator_standing = profile.get("operator_standing", operator_standing_env) or operator_standing_env

    return {
        "codex_workspace_root": workspace_root,
        "codex_bin": os.getenv("CODEX_BIN", "codex"),
        "codex_task_root": task_root,
        "codex_model": os.getenv("CODEX_MODEL") or None,
        "codex_timeout_seconds": _int_env("CODEX_TIMEOUT_SECONDS", 3600),
        "telegram_progress_seconds": _int_env("TELEGRAM_PROGRESS_SECONDS", 3),
        "codex_retry_429_delays_seconds": _int_list_env("CODEX_RETRY_429_DELAYS_SECONDS", (300, 900, 1800)),
        "codex_memory_root": memory_root,
        "user_timezone": user_timezone,
        "operator_name": operator_name,
        "operator_language": operator_language,
        "operator_style": operator_style,
        "operator_standing": operator_standing,
        "conveyor_progress_mode": _progress_mode_env(
            "CONVEYOR_PROGRESS_MODE", DEFAULT_PROGRESS_MODE,
        ),
        "conveyor_session_enabled": os.getenv("CONVEYOR_SESSION_ENABLED", "true").strip().lower() in ("true", "1", "yes"),
        "conveyor_session_max_turns": _int_env("CONVEYOR_SESSION_MAX_TURNS", 20),
        "conveyor_session_inject_turns": _int_env("CONVEYOR_SESSION_INJECT_TURNS", 5),
        "conveyor_apply_allow_high_risk": os.getenv("CONVEYOR_APPLY_ALLOW_HIGH_RISK", "false").strip().lower() in ("true", "1", "yes"),
        "conveyor_apply_max_untracked_bytes": _int_env("CONVEYOR_APPLY_MAX_UNTRACKED_BYTES", 1048576),
        "conveyor_feishu_require_allowlist": os.getenv("CONVEYOR_FEISHU_REQUIRE_ALLOWLIST", "false").strip().lower() in ("true", "1", "yes"),
        "conveyor_max_worktrees_bytes": _int_env("CONVEYOR_MAX_WORKTREES_BYTES", 500 * 1024 * 1024),
        "conveyor_max_pending_jobs": _int_env("CONVEYOR_MAX_PENDING_JOBS", 20),
        "conveyor_max_jobs_per_hour": _int_env("CONVEYOR_MAX_JOBS_PER_HOUR", 60),
        "conveyor_web_enabled": os.getenv("CONVEYOR_WEB_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_web_host": os.getenv("CONVEYOR_WEB_HOST", "127.0.0.1").strip() or "127.0.0.1",
        "conveyor_web_extra_hosts": tuple(
            h.strip() for h in os.getenv("CONVEYOR_WEB_EXTRA_HOSTS", "").split(",") if h.strip()
        ),
        "conveyor_web_port": _int_env("CONVEYOR_WEB_PORT", 8787),
        "conveyor_web_token": os.getenv("CONVEYOR_WEB_TOKEN") or None,
        "conveyor_web_allow_plaintext": os.getenv("CONVEYOR_WEB_ALLOW_PLAINTEXT", "false").strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_event_retention_per_job": _int_env("CONVEYOR_EVENT_RETENTION_PER_JOB", 2000),
        # Gmail App Password backend (P3.3)
        "gmail_backend": os.getenv("GMAIL_BACKEND") or None,
        "gmail_address": os.getenv("GMAIL_ADDRESS") or None,
        "gmail_app_password": os.getenv("GMAIL_APP_PASSWORD") or None,
        "gmail_imap_host": os.getenv("GMAIL_IMAP_HOST", "imap.gmail.com"),
        "gmail_imap_port": _int_env("GMAIL_IMAP_PORT", 993),
        "gmail_smtp_host": os.getenv("GMAIL_SMTP_HOST", "smtp.gmail.com"),
        "gmail_smtp_port": _int_env("GMAIL_SMTP_PORT", 587),
        # Google OAuth (P3.4)
        "google_client_secret_path": os.getenv("GOOGLE_CLIENT_SECRET_PATH") or None,
        "google_token_path": os.getenv("GOOGLE_TOKEN_PATH") or None,
        "google_oauth_scopes": os.getenv("GOOGLE_OAUTH_SCOPES") or None,
        "google_oauth_redirect_port": _int_env("GOOGLE_OAUTH_REDIRECT_PORT", 8765),
        # GitHub (P3.6)
        "github_token": os.getenv("GITHUB_TOKEN") or None,
        "github_default_repo": os.getenv("GITHUB_DEFAULT_REPO") or None,
        "github_api_base": os.getenv("GITHUB_API_BASE", "https://api.github.com"),
        # Web Fetch (P4.1)
        "web_fetch_enabled": os.getenv("WEB_FETCH_ENABLED", "true").strip().lower() in ("true", "1", "yes"),
        "web_fetch_timeout_seconds": _int_env("WEB_FETCH_TIMEOUT_SECONDS", 10),
        "web_fetch_max_bytes": _int_env("WEB_FETCH_MAX_BYTES", 2000000),
        "web_fetch_max_redirects": _int_env("WEB_FETCH_MAX_REDIRECTS", 3),
        "web_user_agent": os.getenv("WEB_USER_AGENT", "ConveyorBot/0.1"),
        # Web Search (P4.1)
        "web_search_backend": os.getenv("WEB_SEARCH_BACKEND", "disabled").strip().lower(),
        "web_search_api_key": os.getenv("WEB_SEARCH_API_KEY") or None,
        "web_search_endpoint": os.getenv("WEB_SEARCH_ENDPOINT") or None,
        "web_search_max_results": _int_env("WEB_SEARCH_MAX_RESULTS", 8),
        # Research (P4.1)
        "research_max_sources": _int_env("RESEARCH_MAX_SOURCES", 5),
        "research_fetch_top_n": _int_env("RESEARCH_FETCH_TOP_N", 5),
        "research_max_chars_per_source": _int_env("RESEARCH_MAX_CHARS_PER_SOURCE", 6000),
        # Chat tier (intent mode)
        "chat_mode": (os.getenv("CONVEYOR_CHAT_MODE", "").strip().lower()),
        "chat_base_url": (os.getenv("CONVEYOR_CHAT_BASE_URL") or os.getenv("MINIMAX_BASE_URL") or None),
        "chat_api_key": (os.getenv("CONVEYOR_CHAT_API_KEY") or os.getenv("MINIMAX_API_KEY") or None),
        "chat_model": (os.getenv("CONVEYOR_CHAT_MODEL") or os.getenv("MINIMAX_CHAT_MODEL") or None),
        "chat_vision": os.getenv("CONVEYOR_CHAT_VISION", "false").strip().lower() in ("true", "1", "yes", "on"),
        "chat_history_turns": _int_env("CONVEYOR_CHAT_HISTORY_TURNS", 6),
        "chat_timeout_seconds": _int_env("CONVEYOR_CHAT_TIMEOUT_SECONDS", 60),
        "chat_max_tokens": _int_env("CONVEYOR_CHAT_MAX_TOKENS", 1500),
        "chat_reasoning_effort": _reasoning_effort_env(),
        "chat_tools_enabled": os.getenv("CONVEYOR_CHAT_TOOLS", "false").strip().lower() in ("true", "1", "yes", "on"),
        "chat_tool_max_steps": _int_env("CONVEYOR_CHAT_TOOL_MAX_STEPS", 6),
        "chat_tool_condense": os.getenv("CONVEYOR_CHAT_TOOL_CONDENSE", "true").strip().lower() in ("true", "1", "yes", "on"),
        "chat_tools_network_allow": tuple(
            t.strip() for t in os.getenv("CONVEYOR_CHAT_TOOLS_NETWORK_ALLOW", "").split(",") if t.strip()
        ),
        # File Search / Knowledge Base (P4.2)
        "file_search_enabled": os.getenv("FILE_SEARCH_ENABLED", "true").strip().lower() in ("true", "1", "yes"),
        "file_search_allowed_roots": os.getenv("FILE_SEARCH_ALLOWED_ROOTS") or None,
        "file_search_max_file_bytes": _int_env("FILE_SEARCH_MAX_FILE_BYTES", 1000000),
        "file_search_max_results": _int_env("FILE_SEARCH_MAX_RESULTS", 10),
        "file_search_extensions": os.getenv("FILE_SEARCH_EXTENSIONS", ".md,.txt,.py,.ts,.tsx,.js,.json,.yaml,.yml,.toml"),
        "kb_root": os.getenv("KB_ROOT") or None,
        "kb_index_path": os.getenv("KB_INDEX_PATH") or None,
        # Execution nodes (phase 0). All optional; default is
        # VPS-only with Computer Use stubbed. None of these affect
        # existing Telegram/Feishu/Codex behaviour.
        "conveyor_desktop_node_enabled": os.getenv("CONVEYOR_DESKTOP_NODE_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_desktop_node_id": os.getenv("CONVEYOR_DESKTOP_NODE_ID") or None,
        "conveyor_desktop_node_name": os.getenv("CONVEYOR_DESKTOP_NODE_NAME") or None,
        "conveyor_desktop_agent_token": os.getenv("CONVEYOR_DESKTOP_AGENT_TOKEN") or None,
        "conveyor_computer_use_default_mode": os.getenv(
            "CONVEYOR_COMPUTER_USE_DEFAULT_MODE", "observe_only",
        ).strip().lower() or "observe_only",
        "conveyor_desktop_heartbeat_ttl_seconds": _int_env("CONVEYOR_DESKTOP_HEARTBEAT_TTL_SECONDS", 90),
        # Desktop screenshot observe (P5.2)
        "conveyor_desktop_screenshot_helper": os.getenv("CONVEYOR_DESKTOP_SCREENSHOT_HELPER") or None,
        "conveyor_desktop_screenshot_dir": os.getenv("CONVEYOR_DESKTOP_SCREENSHOT_DIR") or None,
        "conveyor_desktop_screenshot_max_bytes": _int_env("CONVEYOR_DESKTOP_SCREENSHOT_MAX_BYTES", 5000000),
        "conveyor_desktop_screenshot_allow_upload": os.getenv(
            "CONVEYOR_DESKTOP_SCREENSHOT_ALLOW_UPLOAD", "false"
        ).strip().lower() in ("true", "1", "yes"),
        # P5.3 remote observe request
        "conveyor_desktop_observe_request_ttl_seconds": _int_env(
            "CONVEYOR_DESKTOP_OBSERVE_REQUEST_TTL_SECONDS", 300,
        ),
        "conveyor_desktop_observe_poll_interval_seconds": _int_env(
            "CONVEYOR_DESKTOP_OBSERVE_POLL_INTERVAL_SECONDS", 5,
        ),
        "conveyor_desktop_observe_max_pending": _int_env(
            "CONVEYOR_DESKTOP_OBSERVE_MAX_PENDING", 3,
        ),
        "conveyor_desktop_upload_enabled": os.getenv("CONVEYOR_DESKTOP_UPLOAD_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_desktop_upload_kind": os.getenv("CONVEYOR_DESKTOP_UPLOAD_KIND", "thumbnail").strip().lower(),
        "conveyor_desktop_upload_max_bytes": _int_env("CONVEYOR_DESKTOP_UPLOAD_MAX_BYTES", 750000),
        "conveyor_desktop_upload_max_width": _int_env("CONVEYOR_DESKTOP_UPLOAD_MAX_WIDTH", 1280),
        "conveyor_desktop_upload_max_height": _int_env("CONVEYOR_DESKTOP_UPLOAD_MAX_HEIGHT", 800),
        "conveyor_desktop_upload_ttl_seconds": _int_env("CONVEYOR_DESKTOP_UPLOAD_TTL_SECONDS", 300),
        "conveyor_desktop_upload_temp_dir": os.getenv("CONVEYOR_DESKTOP_UPLOAD_TEMP_DIR") or None,
        "conveyor_desktop_upload_retention_seconds": _int_env("CONVEYOR_DESKTOP_UPLOAD_RETENTION_SECONDS", 600),
        # P5.4.3 auto thumbnail delivery after explicit observe/screenshot request
        "conveyor_desktop_auto_thumbnail_on_observe": os.getenv(
            "CONVEYOR_DESKTOP_AUTO_THUMBNAIL_ON_OBSERVE", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_desktop_auto_thumbnail_timeout_seconds": _int_env(
            "CONVEYOR_DESKTOP_AUTO_THUMBNAIL_TIMEOUT_SECONDS", 45,
        ),
        # P5.6 Direct Computer Use (Cua backend). All disabled by default.
        "conveyor_computer_use_enabled": os.getenv(
            "CONVEYOR_COMPUTER_USE_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_computer_direct_enabled": os.getenv(
            "CONVEYOR_COMPUTER_DIRECT_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_computer_always_direct": os.getenv(
            "CONVEYOR_COMPUTER_ALWAYS_DIRECT", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_computer_allow_login_passwords": os.getenv(
            "CONVEYOR_COMPUTER_ALLOW_LOGIN_PASSWORDS", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "conveyor_computer_max_steps": _int_env("CONVEYOR_COMPUTER_MAX_STEPS", 20),
        "conveyor_computer_max_seconds": _int_env("CONVEYOR_COMPUTER_MAX_SECONDS", 600),
        "conveyor_cua_driver_cmd": os.getenv(
            "CONVEYOR_CUA_DRIVER_CMD", "cua-driver mcp"
        ).strip(),
        "conveyor_computer_allowed_actions": tuple(
            a.strip().lower()
            for a in os.getenv(
                "CONVEYOR_COMPUTER_ALLOWED_ACTIONS",
                "observe,click,type,hotkey,scroll,wait",
            ).split(",")
            if a.strip()
        ),
        "conveyor_computer_blocked_keywords": tuple(
            k.strip().lower()
            for k in os.getenv(
                "CONVEYOR_COMPUTER_BLOCKED_KEYWORDS",
                "password,passcode,bank,payment,crypto,keychain,system settings,delete account",
            ).split(",")
            if k.strip()
        ),
        "conveyor_computer_backend": os.getenv(
            "CONVEYOR_COMPUTER_BACKEND", "http"
        ).strip().lower(),
        "conveyor_computer_allowed_apps": tuple(
            a.strip()
            for a in os.getenv("CONVEYOR_COMPUTER_ALLOWED_APPS", "").split(",")
            if a.strip()
        ),
        "conveyor_computer_blocked_apps": tuple(
            a.strip()
            for a in os.getenv(
                "CONVEYOR_COMPUTER_BLOCKED_APPS",
                "Keychain Access,System Settings,Terminal"
            ).split(",")
            if a.strip()
        ),
        "conveyor_takeover_enabled": os.getenv(
            "CONVEYOR_TAKEOVER_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "agents_enabled": os.getenv(
            "CONVEYOR_AGENTS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "agent_parallel_jobs": max(1, min(4, _int_env("CONVEYOR_AGENT_PARALLEL_JOBS", 1))),
        "agent_desktops_enabled": os.getenv(
            "CONVEYOR_AGENT_DESKTOPS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "agent_desktop_size": os.getenv("CONVEYOR_AGENT_DESKTOP_SIZE", "1440x900").strip() or "1440x900",
        "live_screen_enabled": os.getenv(
            "CONVEYOR_LIVE_SCREEN_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "live_screen_control_enabled": os.getenv(
            "CONVEYOR_LIVE_SCREEN_CONTROL", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "live_screen_fps": max(0.5, min(10.0, float(os.getenv("CONVEYOR_LIVE_SCREEN_FPS", "4") or 4))),
        "live_screen_quality": max(20, min(90, _int_env("CONVEYOR_LIVE_SCREEN_QUALITY", 60))),
        "live_screen_display": os.getenv("CONVEYOR_LIVE_SCREEN_DISPLAY", "").strip(),
        "routines_enabled": os.getenv(
            "CONVEYOR_ROUTINES_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "webhooks_enabled": os.getenv(
            "CONVEYOR_WEBHOOKS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "hooks_enabled": os.getenv("CONVEYOR_HOOKS_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"),
        "workers_enabled": os.getenv(
            "CONVEYOR_WORKERS_ENABLED", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "workers_install_enabled": os.getenv(
            "CONVEYOR_WORKERS_INSTALL", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "workers_unsandboxed": os.getenv(
            "CONVEYOR_WORKERS_UNSANDBOXED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "workers_usage_interval_seconds": max(
            300, _int_env("CONVEYOR_WORKERS_USAGE_INTERVAL_SECONDS", 3600)
        ),
        "routines_feishu_chat_id": os.getenv("CONVEYOR_ROUTINES_FEISHU_CHAT_ID") or None,
        # Routine approvals outlive the 5-minute interactive TTL: clamp 5 min .. 7 days.
        "routines_approval_ttl_seconds": max(
            300, min(7 * 86_400, _int_env("CONVEYOR_ROUTINES_APPROVAL_TTL_SECONDS", 86_400))
        ),
        # Structured v2 is independently opted in; legacy flag behavior remains unchanged.
        "memory_v2_enabled": os.getenv("CONVEYOR_MEMORY_V2", "false").lower() in ("1", "true", "yes", "on"),
        "memory_v2_recall_k": max(0, min(20, _int_env("CONVEYOR_MEMORY_V2_RECALL_K", 5))),
        "memory_v2_token_cap": max(128, min(4000, _int_env("CONVEYOR_MEMORY_V2_TOKEN_CAP", 1000))),
        # Agent notes: unset/empty = follow the memory flags (see agent_memory.enabled).
        "agent_notes_enabled": (
            None if not os.getenv("CONVEYOR_AGENT_NOTES", "").strip()
            else os.getenv("CONVEYOR_AGENT_NOTES", "").strip().lower() in ("1", "true", "yes", "on")
        ),
        # Memory nudge cadence: every N-th owner turn; 0 turns the nudge off.
        "agent_notes_nudge_every": max(0, _int_env("CONVEYOR_AGENT_NOTES_NUDGE_EVERY", 8)),
        # Durable cross-chat memory. Off: tools hidden, prompts unchanged.
        "long_term_memory_enabled": os.getenv(
            "CONVEYOR_LONG_TERM_MEMORY", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        # Single-operator: one memory shared by web/Telegram/Feishu (false = per operator id).
        "long_term_memory_shared": os.getenv(
            "CONVEYOR_LONG_TERM_MEMORY_SHARED", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        # Group chats get no durable memory (no injection, memory.* refused) unless true.
        "long_term_memory_groups": os.getenv(
            "CONVEYOR_LONG_TERM_MEMORY_GROUPS", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "approval_inbox_enabled": os.getenv(
            "CONVEYOR_APPROVAL_INBOX_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "draft_cards_enabled": os.getenv("CONVEYOR_DRAFT_CARDS", "false").strip().lower() in ("true", "1", "yes", "on"),
        "draft_cards_ttl_seconds": max(300, min(7 * 86400, _int_env("CONVEYOR_DRAFT_TTL_SECONDS", 86400))),
        "outbound_allowlist": os.getenv("CONVEYOR_OUTBOUND_ALLOWLIST", "").strip(),
        "mcp_outbound_tools": tuple(s.strip() for s in os.getenv("CONVEYOR_MCP_OUTBOUND_TOOLS", "").split(",") if s.strip()),
        "draft_cards_web_url": os.getenv("CONVEYOR_DRAFT_CARDS_WEB_URL", "").strip(),
        "skills_enabled": os.getenv(
            "CONVEYOR_SKILLS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "workflows_enabled": os.getenv(
            "CONVEYOR_WORKFLOWS_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "env_isolation": os.getenv("CONVEYOR_ENV_ISOLATION", "true").strip().lower() in ("true", "1", "yes", "on"),
        "egress_proxy_enabled": os.getenv("CONVEYOR_EGRESS_PROXY", "false").strip().lower() in ("true", "1", "yes", "on"),
        "egress_allowlist": os.getenv("CONVEYOR_EGRESS_ALLOWLIST", "").strip(),
        "egress_allow_private_cidrs": os.getenv("CONVEYOR_EGRESS_ALLOW_PRIVATE_CIDRS", "").strip(),
        "egress_proxy_port": _int_env("CONVEYOR_EGRESS_PROXY_PORT", 0),
        "secrets_file": Path(os.environ["CONVEYOR_SECRETS_FILE"]).expanduser() if os.getenv("CONVEYOR_SECRETS_FILE") else memory_root / "secrets" / "console_secrets.json",
        "child_env_scope_provider_keys": os.getenv(
            "CONVEYOR_CHILD_ENV_SCOPE_PROVIDER_KEYS", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "pwa_enabled": os.getenv("CONVEYOR_PWA", "false").strip().lower() in ("true", "1", "yes", "on"),
        "web_mobile_ui": os.getenv(
            "CONVEYOR_WEB_MOBILE_UI", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "mcp_enabled": os.getenv(
            "CONVEYOR_MCP_ENABLED", "false"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "mcp_config_path": (
            Path(os.getenv("CONVEYOR_MCP_CONFIG")).expanduser().resolve()
            if os.getenv("CONVEYOR_MCP_CONFIG")
            else (memory_root / ("mcp_servers.toml" if (memory_root / "mcp_servers.toml").exists() else "mcp_servers.json"))
        ),
        "approval_relay_enabled": (
            (os.getenv("CONVEYOR_APPROVAL_RELAY_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"))
            and (
                True if (os.getenv("CONVEYOR_APPROVAL_INBOX_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"))
                else (logger.warning("CONVEYOR_APPROVAL_RELAY_ENABLED is true but CONVEYOR_APPROVAL_INBOX_ENABLED is false; approval relay disabled") or False)
            )
        ),
        "approval_relay_channels": tuple(
            ch for ch in (c.strip().lower() for c in os.getenv("CONVEYOR_APPROVAL_RELAY_CHANNELS", "").split(","))
            if ch and (
                ch in ("telegram", "feishu")
                or (logger.warning("Unknown channel %r in CONVEYOR_APPROVAL_RELAY_CHANNELS, ignored", ch) or False)
            )
        ),
        "approval_relay_db": (
            Path(os.getenv("CONVEYOR_APPROVAL_RELAY_DB")).expanduser().resolve()
            if os.getenv("CONVEYOR_APPROVAL_RELAY_DB")
            else (memory_root / "approval_relay.db")
        ),
        "subagents_enabled": (
            (os.getenv("CONVEYOR_SUBAGENTS_ENABLED", "false").strip().lower() in ("true", "1", "yes", "on"))
            and (os.getenv("CONVEYOR_CHAT_TOOLS", "false").strip().lower() in ("true", "1", "yes", "on"))
        ),
        "subagents_max_tasks": max(1, min(6, _int_env("CONVEYOR_SUBAGENTS_MAX_TASKS", 4))),
        "subagents_max_parallel": max(1, min(6, _int_env("CONVEYOR_SUBAGENTS_MAX_PARALLEL", 3))),
        "subagents_timeout_seconds": max(10, min(300, _int_env("CONVEYOR_SUBAGENTS_TIMEOUT_SECONDS", 90))),
        "subagents_max_steps": max(0, min(6, _int_env("CONVEYOR_SUBAGENTS_MAX_STEPS", 3))),
        "subagents_max_output_chars": max(500, min(8000, _int_env("CONVEYOR_SUBAGENTS_MAX_OUTPUT_CHARS", 2500))),
        "background_subagents_enabled": os.getenv("CONVEYOR_SUBAGENTS", "0").strip().lower() in ("1", "true", "yes", "on"),
        "background_subagents_max": max(1, min(32, _int_env("CONVEYOR_SUBAGENTS_MAX", 3))),
        "background_subagents_steps": max(1, min(10, _int_env("CONVEYOR_SUBAGENTS_MAX_STEPS", 3))),
        "background_subagents_tokens": max(128, min(16000, _int_env("CONVEYOR_SUBAGENTS_MAX_TOKENS", 1800))),
        "background_subagents_timeout": max(1, min(600, _int_env("CONVEYOR_SUBAGENTS_TIMEOUT_SECONDS", 90))),
        "agent_supervisor_enabled": (
            os.getenv("CONVEYOR_AGENT_SUPERVISOR_ENABLED", os.getenv("CONVEYOR_ANTIGRAVITY_SUPERVISOR_ENABLED", "false"))
        ).strip().lower() in ("true", "1", "yes", "on"),
        "agent_supervisor_chat_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_CHAT_MODEL") or os.getenv("CONVEYOR_SUPERVISOR_CHAT_MODEL") or None),
        "agent_supervisor_analysis_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_ANALYSIS_MODEL") or os.getenv("CONVEYOR_SUPERVISOR_ANALYSIS_MODEL") or None),
        "agent_supervisor_implementation_executor": (
            os.getenv("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTATION_EXECUTOR")
            or os.getenv("CONVEYOR_SUPERVISOR_IMPLEMENTATION_EXECUTOR")
            or ""
        ).strip() or None,
        "agent_supervisor_max_repair_rounds": max(1, min(10, _int_env("CONVEYOR_AGENT_SUPERVISOR_MAX_REPAIR_ROUNDS", 3))),
        "agent_supervisor_task_timeout_seconds": max(60, min(86400, _int_env("CONVEYOR_AGENT_SUPERVISOR_TASK_TIMEOUT_SECONDS", 3600))),
        "agent_supervisor_antigravity_bin": (
            os.getenv("CONVEYOR_ANTIGRAVITY_BIN") or os.getenv("CONVEYOR_AGY_BIN") or "agy"
        ).strip() or "agy",
        "agent_supervisor_coordinator_executor": os.getenv("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_EXECUTOR", "chat").strip() or "chat",
        "agent_supervisor_coordinator_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_MODEL") or "").strip() or None,
        "agent_supervisor_coordinator_location": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_COORDINATOR_LOCATION") or "").strip() or None,
        "agent_supervisor_analyst_executor": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_ANALYST_EXECUTOR") or "").strip() or None,
        "agent_supervisor_analyst_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_ANALYST_MODEL") or "").strip() or None,
        "agent_supervisor_analyst_location": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_ANALYST_LOCATION") or "").strip() or None,
        "agent_supervisor_implementer_executor": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_EXECUTOR") or "").strip() or None,
        "agent_supervisor_implementer_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_MODEL") or "").strip() or None,
        "agent_supervisor_implementer_location": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_IMPLEMENTER_LOCATION") or "").strip() or None,
        "agent_supervisor_reviewer_executor": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_EXECUTOR") or "").strip() or None,
        "agent_supervisor_reviewer_model": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_MODEL") or "").strip() or None,
        "agent_supervisor_reviewer_location": (os.getenv("CONVEYOR_AGENT_SUPERVISOR_REVIEWER_LOCATION") or "").strip() or None,
        "agent_supervisor_validation_commands": _parse_supervisor_validation_commands_env(),
        "agent_supervisor_validation_timeout_seconds": max(
            5, min(3600, _int_env("CONVEYOR_AGENT_SUPERVISOR_VALIDATION_TIMEOUT_SECONDS", 300))
        ),
        "teammate_enabled": os.getenv(
            "CONVEYOR_TEAMMATE_ENABLED", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        "sentry_interval_seconds": max(30, min(86400, _int_env("CONVEYOR_SENTRY_INTERVAL_SECONDS", 300))),
        "sentry_disk_threshold_pct": _float_env("CONVEYOR_SENTRY_DISK_THRESHOLD_PCT", 90.0),
        "sentry_disk_threshold_gb": _float_env("CONVEYOR_SENTRY_DISK_THRESHOLD_GB", 3.0),
        "sentry_load_threshold_ratio": _float_env("CONVEYOR_SENTRY_LOAD_THRESHOLD_RATIO", 2.0),
        "sentry_cooldown_seconds": max(60, min(86400 * 7, _int_env("CONVEYOR_SENTRY_COOLDOWN_SECONDS", 7200))),
        "sentry_error_burst_threshold": max(1, min(100, _int_env("CONVEYOR_SENTRY_ERROR_BURST_THRESHOLD", 5))),
        "sentry_monitored_services": tuple(
            s.strip() for s in os.getenv(
                "CONVEYOR_SENTRY_MONITORED_SERVICES",
                "conveyor-telegram-bot,conveyor-feishu-bot,conveyor-vps-computer,conveyor-scheduler"
            ).split(",") if s.strip()
        ),
        # Owner notifications for goals that need them or finished (goal_notify.py).
        "goal_notify_enabled": os.getenv(
            "CONVEYOR_GOAL_NOTIFY", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
        # Periodic progress digests for running time-boxed goals (supervisor_goals.py).
        "goal_digests_enabled": os.getenv(
            "CONVEYOR_GOAL_DIGESTS", "true"
        ).strip().lower() in ("true", "1", "yes", "on"),
    }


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
    allowed = os.getenv("LARK_ALLOWED_OPEN_ID", "").strip() or None
    return Settings(
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "feishu-only-unused"),
        telegram_allowed_user_id=_int_env("TELEGRAM_ALLOWED_USER_ID", 0),
        lark_app_id=_required("LARK_APP_ID"),
        lark_app_secret=_required("LARK_APP_SECRET"),
        lark_allowed_open_id=allowed,
        **codex,
    )
