# Conveyor local Makefile
#
# make smoke       runs the env-free AST/behavior smokes. Use it as a pre-deploy
#                  gate before 'bash scripts/deploy.sh'. memo_smoke needs a populated
#                  .env and is gated behind 'make smoke-all' for that reason.

PY ?= .venv/bin/python
SMOKE_JOBS ?= 1
SMOKE_FREE = scripts/check_service_entrypoints.py scripts/auto_maintain_smoke.py scripts/desktop_observe_request_smoke.py scripts/compress_day_smoke.py scripts/clean_worktrees_smoke.py scripts/clean_old_jobs_smoke.py scripts/classify_memo_smoke.py scripts/memo_flow_smoke.py scripts/memo_fastpath_smoke.py scripts/progress_smoke.py scripts/handlers_smoke.py scripts/jobs_dedupe_smoke.py scripts/jobs_progress_mode_smoke.py scripts/ops_intent_smoke.py scripts/ops_smoke.py scripts/ops_run_smoke.py scripts/telegram_outbound_smoke.py scripts/tools_intent_smoke.py scripts/tools_runner_smoke.py scripts/telegram_command_fallback_smoke.py scripts/confirm_strict_smoke.py scripts/ps_full_smoke.py scripts/diagnose_command_smoke.py scripts/restart_alias_smoke.py scripts/tools_output_smoke.py scripts/confirmation_context_smoke.py scripts/tool_audit_smoke.py scripts/audit_tools_smoke.py scripts/telegram_live_helpers_smoke.py scripts/docs_consistency_smoke.py scripts/channel_telegram_smoke.py scripts/channel_feishu_smoke.py scripts/feishu_cards_smoke.py scripts/import_boundary_smoke.py scripts/deploy_workflow_smoke.py scripts/deploy_status_smoke.py scripts/deploy_verify_p5_2.py scripts/deploy_transaction_smoke.py scripts/session_summary_smoke.py scripts/audit_rotation_smoke.py scripts/personal_tools_smoke.py scripts/scheduler_probe_smoke.py scripts/gmail_smoke.py scripts/google_tools_smoke.py scripts/briefing_smoke.py scripts/github_smoke.py scripts/planner_smoke.py scripts/job_queue_smoke.py scripts/project_profiles_smoke.py scripts/setup_smoke.py scripts/project_io_smoke.py scripts/web_tools_smoke.py scripts/research_smoke.py scripts/file_search_smoke.py scripts/nl_router_smoke.py scripts/reply_context_smoke.py scripts/image_context_smoke.py scripts/chat_tier_smoke.py scripts/chat_memory_smoke.py scripts/topic_watch_smoke.py scripts/sentry_smoke.py scripts/pr35_regression_smoke.py scripts/nodes_smoke.py scripts/desktop_agent_protocol_smoke.py scripts/desktop_screenshot_smoke.py scripts/desktop_computer_smoke.py scripts/worktree_isolation_smoke.py scripts/apply_policy_smoke.py scripts/session_lock_smoke.py scripts/redaction_policy_smoke.py scripts/security_audit_smoke.py scripts/quota_smoke.py scripts/security_regression_smoke.py scripts/subagents_smoke.py scripts/agent_supervisor_smoke.py scripts/antigravity_supervisor_smoke.py scripts/browser_auth_smoke.py scripts/browser_login_smoke.py

.PHONY: smoke smoke-all web-test web-build help

help:
	@echo 'make smoke        run env-free smokes (pre-deploy gate)'
	@echo 'make smoke-all    also run memo_smoke (requires .env)'
	@echo 'make web-test     run event/API unit tests'
	@echo 'make web-build    typecheck and build static console assets'

ENV_TEST ?= $(if $(wildcard .env.test),.env.test,.env.test.example)

# Smokes create many temp dirs and not all of them clean up; give the run its
# own TMPDIR and remove it, so a deploy does not grow /tmp on the host.
smoke:
	@set -e; tmp=$$(mktemp -d "$${TMPDIR:-/tmp}/conveyor-smoke.XXXXXX"); trap 'rm -rf "$$tmp"' EXIT; \
	TMPDIR="$$tmp" CONVEYOR_ENV_FILE=$(ENV_TEST) $(PY) scripts/run_smokes.py --jobs $(SMOKE_JOBS) $(SMOKE_FREE)

smoke-all: smoke
	@echo '>>> scripts/memo_smoke.py (requires .env)'
	@$(PY) scripts/memo_smoke.py

web-test:
	@CONVEYOR_ENV_FILE=$(ENV_TEST) $(PY) -m unittest discover -s tests -v

web-build:
	@cd web && npm ci && npm run typecheck && npm run lint && npm run build
