"""Intent detection and server-backed action cards for the owner web chat (对话).

Handles two natural-language intents cleanly and safely:
- ``create_project``: create a Conveyor-hosted empty Git repository + worktree
- ``start_timed_goal``: confirm and start a continuous timed supervisor goal

Deterministic regex patterns run first; only ambiguous intent-like messages
fall back to the configured chat-tier model for strict JSON classification.
Every interactive button points to a server-stored action ID whose payload is
authoritative on the server and disabled after a single execution.
"""

from __future__ import annotations

import logging
import time  # patched in tests/test_chat_intents.py (time.time)

from conveyor.agents import agent_supervisor as ags  # patched in tests/test_chat_intents.py
from conveyor.agents import intent_decider  # patched in tests/test_chat_intents.py, test_goal_finish_report.py, test_supervisor_archive_projects.py
from conveyor.agents import supervisor_goals as goals_mod
from conveyor.agents import supervisor_merge as merge_mod
from conveyor.agents import supervisor_service as svc  # patched in tests/test_chat_intents.py
from conveyor.agents import supervisor_validation
from conveyor.agents.intents.actions import (
    _NAVIGATION_ONLY_ACTIONS,
    _resolve_merge_branches,
    card_context_text,
    execute_action,
)
from conveyor.agents.intents.cards import (
    _CLARIFY_ACTION_TEXT,
    _build_clarifying_card,
    _build_created_project_card,
    _build_duration_picker_card,
    _build_existing_project_card,
    _build_merge_confirmation_card,
    _build_pick_project_card,
    _build_timed_goal_confirmation_card,
)
from conveyor.agents.intents.classify import (
    _parse_model_json,
    classify_intent,
)
from conveyor.agents.intents.delivery import (
    DECIDER_NOTICE_INTERVAL_SECONDS,
    _compute_decider_notice,
    _emit_card_reply,
    _emit_decider_notice,
    _emit_plain_reply,
    _mark_decider_notice,
    _persist_follow_up_message,
    _should_emit_decider_notice,
)
from conveyor.agents.intents.detection import (
    MAX_DURATION_MINUTES,
    MAX_GOAL_TITLE_CHARS,
    MAX_PROJECT_DESCRIPTION_CHARS,
    MIN_DURATION_MINUTES,
    _AMBIGUOUS_INTENT_HINT_RE,
    _CLAUSE_SPLIT_RE,
    _CN_DIGITS,
    _CREATE_ART,
    _CREATE_PREFIX,
    _CREATE_VERB,
    _DURATION_PATTERN,
    _DURATION_VERB_RE,
    _EN_CREATE_RE,
    _EN_PAST_VERB_RE,
    _FILLER_AND_PUNCT_EDGE_CHARS,
    _GITHUB_RE,
    _HOUR_CN_TOKENS,
    _LEADING_CONNECTOR_RE,
    _NAME_INTRO,
    _NAME_TOKEN,
    _NEGATION_RE,
    _NEGATIVE_INTERROGATIVE_RE,
    _PAST_TIME_RE,
    _PAST_VERB_LE_RE,
    _PROJECT_IN_TIMED_RE,
    _QUESTION_ENDING_RE,
    _REPO_NOUN,
    _REQUEST_LEAD_RE,
    _STATUS_HOWTO_ZH_RE,
    _STATUS_PROGRESS_EN_RE,
    _STATUS_PROGRESS_NEGATION_RE,
    _STATUS_PROGRESS_ZH_RE,
    _STATUS_STOP_EN_RE,
    _STATUS_STOP_ZH_RE,
    _STOP_NAME_TOKENS,
    _TIMED_ACTION_EN,
    _TIMED_ACTION_ZH,
    _TIMED_VERB_DURATION_RE,
    _ZH_CREATE_NAME_BETWEEN_RE,
    _ZH_CREATE_NAMED_AFTER_NOUN_RE,
    _ZH_CREATE_NAMED_BEFORE_NOUN_RE,
    Intent,
    _clean_project_candidate,
    _extract_goal_text,
    _extract_project_description,
    _is_clear_negative,
    _is_word_char,
    _parse_duration_match,
    _short_goal_title,
    _strip_goal_edges,
    detect_intent,
    detect_status_intent,
    is_activity_question,
    is_schedule_list_question,
)
from conveyor.agents.intents.formatting import (
    DEFAULT_TIMED_GOAL_OUTCOME,
    _EXECUTOR_ZH_LABELS,
    _duration_clamp_note,
    _executor_label,
    _format_duration_zh,
    _format_executors_summary,
    _format_remaining_zh,
    _normalize_deadline_iso,
    format_relative_deadline_zh,
)
from conveyor.agents.intents.goal_flow import (
    _ACTIVE_GOAL_STATES,
    _dispatch_decider_choice,
    _handle_decider_timed_goal_intent,
    _handle_progress_intent,
    _handle_resume_intent,
    _handle_stop_intent,
    _has_running_goal,
)
from conveyor.agents.intents.goal_reports import (
    post_goal_finish_report,
    post_goal_progress_digest,
)
from conveyor.agents.intents.repos import (
    _ensure_ready_worktree,
    _find_repo_by_id,
    _find_repo_by_name,
    _first_managed_worktree,
    _has_github_configured,
    _match_repo_mentioned_in_text,
    _repo_has_validation,
    _safe_list_repos,
    _summarize_roles_and_overrides,
)
from conveyor.agents.intents.start_flow import (
    GOAL_TIMEBOX_SUPPORTED,
    _execute_create_project_now,
    _handle_create_project_intent,
    _handle_start_timed_goal_intent,
    _start_timed_goal_from_action,
)
from conveyor.agents.intents.store import (
    PENDING_TTL_SECONDS,
    _DB_INIT_LOCK,
    _INITIALIZED_DBS,
    _SCHEMA_SQL,
    _clear_pending_state,
    _connect,
    _db_path,
    _decode_json_dict,
    _get_session_state,
    _has_active_pending,
    _row_to_card,
    _set_pending_state,
    _set_recent_repo,
    create_action_card,
    get_action_card,
    get_action_card_session,
    pop_pending_choice,
    store_pending_choice,
)
from conveyor.agents.intents.turn import (
    DECIDER_CONFIDENCE_CLARIFY,
    DECIDER_CONFIDENCE_DIRECT,
    _DECIDER_QUESTION_END_RE,
    _DECIDER_QUESTION_START_RE,
    _is_question_for_decider,
    has_pending_or_detected_intent,
    has_pending_skip_decider,
    maybe_handle_web_chat,
    resolve_intent_turn,
)

logger = logging.getLogger(__name__)  # asserted via assertLogs in tests/test_chat_intents.py
