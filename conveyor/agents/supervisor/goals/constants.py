from __future__ import annotations

import logging

log = logging.getLogger("conveyor.supervisor_goals")

GOAL_ID_PREFIX = "goal-"

GOAL_STATES = ("running", "waiting_user", "waiting_quota", "achieved", "stopped", "exhausted", "failed")
GOAL_RUNNING = "running"
GOAL_WAITING_USER = "waiting_user"
GOAL_WAITING_QUOTA = "waiting_quota"
GOAL_ACHIEVED = "achieved"
GOAL_STOPPED = "stopped"
GOAL_EXHAUSTED = "exhausted"
GOAL_FAILED = "failed"
GOAL_TERMINAL_STATES = (GOAL_ACHIEVED, GOAL_STOPPED, GOAL_EXHAUSTED, GOAL_FAILED)
MAX_FINISH_REPORT_BULLETS = 8

GOAL_MODE_OUTCOME = "outcome"
GOAL_MODE_CONTINUOUS = "continuous"
GOAL_MODES = (GOAL_MODE_OUTCOME, GOAL_MODE_CONTINUOUS)

STOP_REASON_DEADLINE = "deadline"
STOP_REASON_QUOTA = "quota"

DECISION_CONTINUE = "continue"
DECISION_ACHIEVED = "achieved"
DECISION_ASK_USER = "ask_user"
DECISION_GIVE_UP = "give_up"
DECISIONS = (DECISION_CONTINUE, DECISION_ACHIEVED, DECISION_ASK_USER, DECISION_GIVE_UP)

# 目标标题：取结果描述的第一行，超过 40 个字就截断并加「…」。
# 绝不用 `truncate()` 的 `...[truncated]` 标记——老板只看中文，看不懂那种标记。
MAX_TITLE_CHARS = 40
TITLE_ELLIPSIS = "…"
MAX_OUTCOME_CHARS = 4000
MAX_QUESTION_CHARS = 1000
MAX_SUMMARY_CHARS = 1200
MAX_REASON_CHARS = 500
MAX_NEXT_PROMPT_CHARS = 6000
LATE_ROUND_FRACTION = 0.5
# Phrase in the summary of a goal stopped because the next round would not fit.
LATE_ROUND_MARKER = "不够再跑一轮"
MAX_EVAL_EXCERPT_CHARS = 3000
# Every previous iteration is included (max_iterations is clamped to 20 below).
EVAL_STALE_SECONDS = 1800
DEFAULT_MAX_ITERATIONS = 5
MIN_MAX_ITERATIONS = 1
MAX_MAX_ITERATIONS = 20
MAX_EVAL_ITERATIONS = MAX_MAX_ITERATIONS
MAX_TIMEBOXED_ITERATIONS = 200
MIN_DURATION_MINUTES = 30
MAX_DURATION_MINUTES = 1440
DEFAULT_QUOTA_PAUSE_MINUTES = 30
CONTINUOUS_CONSECUTIVE_FAILURE_LIMIT = 3
MAX_PASSED_ROUND_TITLES_IN_PROMPT = 30
DIGEST_EVERY_ROUNDS = 3
DIGEST_INTERVAL_SECONDS = 3600
DIGEST_RECENT_TITLES = 3
MIN_EXTEND_ROUNDS = 1
MAX_EXTEND_ROUNDS = 10
MAX_EXTEND_MESSAGE_CHARS = 2000
# 手机上打不出 16 位 hex：`/goals` 和通知里只显示 `goal-` 后面的前 6 位。
SHORT_ID_CHARS = 6
MAX_LESSON_ITEMS = 3
MAX_LESSON_CHARS = 200

FIRST_ITERATION_NOTE = "这是目标的第 1 轮。"
CHECK_SCRIPT_PROMPT_NOTE = (
    "自动检查要求（scripts/check.sh）：创建或维护 `scripts/check.sh`（POSIX sh，`set -e`），"
    "在里面运行这个项目真正的测试/构建；代码有问题时必须失败。"
    "禁止敷衍脚本（禁止只写 `exit 0`、`true`、`echo ok`）。"
    "如果项目还没有测试，请为本轮改动补一个最小真实测试，并在 `scripts/check.sh` 中运行它。\n"
    "Validation requirement: Create or maintain `scripts/check.sh` (POSIX `sh`, `set -e`) "
    "to run this project's real tests/build; it must fail when the code is broken. "
    "Never make it a no-op (`exit 0`, `true`, `echo ok`). "
    "If the project has no tests yet, add a minimal real test for this round's changes and run it from `scripts/check.sh`."
)

# Hard-coded Chinese operator question for the zero-validation-commands case:
# the supervisor never fabricates completion, so the human must judge.
NEEDS_VALIDATION_QUESTION = (
    "这一轮的改动已经做完，但没有配置自动验证命令，请检查结果后告诉我是否达成或还要改什么"
)
EVALUATOR_UNAVAILABLE_QUESTION = (
    "评估器这一轮无法给出明确判断（模型不可用或返回内容无法解析），"
    "请你人工确认这一轮的结果是否达成目标，或者告诉我下一步要改什么。"
)
NO_NEXT_PROMPT_QUESTION = (
    "评估器建议继续迭代，但没有给出明确的下一步指令。"
    "请补充这一轮要做的具体事情，我再继续跑。"
)
CONTINUOUS_FAILURES_QUESTION = (
    "已经连续 3 轮没能通过检查了，可能需求方向或环境有问题。"
    "请看看最新的失败原因，告诉我接下来怎么改，或者先停在这里。"
)
QUOTA_EXCEEDED_DEADLINE_SUMMARY = "模型额度用完了，下次可用时间已经超过截止时间，先停在这里。"
