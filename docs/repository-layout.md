# Repository layout

Application implementation lives under `conveyor/`. The root keeps standard project metadata and dependency configuration. Python service entrypoints live under `conveyor/entrypoints/`.

| Directory | Responsibility |
|---|---|
| `conveyor/agents/` | Agent identity, memory, Supervisor, goals, routing, and worker login and checks |
| `conveyor/automation/` | Routines, event triggers, durable workflows and overnight runs |
| `conveyor/browser/` | Browser workflows, authentication and network policy |
| `conveyor/channels/` | Telegram helpers, voice and approvals |
| `conveyor/desktop/` | Computer actions, observations, live screen and takeover |
| `conveyor/web/` | Web API helpers, chat and control services |
| `conveyor/web/console/` | Web Console HTTP handler, auth, routes and static files |
| `conveyor/core/` | Providers, worker pool, process environment, transcripts, runtime state, tool registry and confirmations |
| `agent_coordination/` | Delegation queues, channel routing and result delivery |
| `channel/`, `handlers/`, `runner/`, `personal_tools/` | Existing channel adapters, request handlers, execution backends and tools |
| `web/`, `menubar-agent/` | Browser and macOS client applications |
| `scripts/`, `systemd/`, `deploy/` | Development commands and deployment configuration |
| `tests/`, `docs/` | Regression coverage and documentation |

## Python imports

Use the full package path for implementation modules:

```python
from conveyor.agents import agent_supervisor
from conveyor.browser import browser_auth_policy
from conveyor.desktop import live_screen
```

Invoke services with `python -m conveyor.entrypoints.<name>` from the repository root. The old `runner.py` shim is replaced by the existing `python -m runner` command. See [entrypoint migration](entrypoint-migration.md) before updating an existing installation. Overnight services use `python -m conveyor.automation.overnight_cli` and `python -m conveyor.automation.overnight_control`.

Python implementation modules are imported through their package paths, including `conveyor.core.config`, `conveyor.core.redaction`, and `conveyor.core.logging_setup`. Source-file locations do not change configured storage directories or database schemas. Deploy the complete revision together; the rsync deployment list includes `conveyor/` as a whole.

## Import layers

A module may import its own layer and the layers below it, also inside functions. `tests/test_import_layers.py` checks this together with the few exceptions that are left, each with its reason.

| Layer | Packages |
|---|---|
| 11 | `conveyor/entrypoints/` |
| 10 | `conveyor/web/` |
| 9 | `conveyor/channels/`, `conveyor/automation/` |
| 8 | `handlers/` |
| 7 | `conveyor/agents/`, `agent_coordination/` |
| 6 | `runner/`, and the approval gate: `conveyor/channels/approval_relay.py`, `conveyor/channels/outbound_draft_cards.py` |
| 5 | `personal_tools/` |
| 4 | `conveyor/browser/`, `conveyor/desktop/`, `mcp_client/` |
| 3 | `channel/`, `nodes/`, `conveyor/channels/prefixed_port.py` |
| 2 | `conveyor/core/` |
| 1 | `security/` |

`scripts/` has no layer. The few product modules that use a script are listed in `ALLOWED_SCRIPTS` of the test; put new shared code in `conveyor/core/` instead.

When a lower layer needs something from a higher one:

1. Move the small piece it needs down, usually to `conveyor/core/`. Leave an alias at the old path if tests or open branches still use it, and list it in `MOVED_MODULES` of the test.
2. If the piece belongs to the higher layer, let the caller pass it in. These places work like this:
   - `Job.persist_queue_binding`: the runner creates the worktree, the queue records it. Set in `handlers/queueing/refinement.py`, called in `runner/worktree.py`.
   - `ChildTools` in `conveyor/agents/subagents.py`: a sub-agent gets its tools from the chat that starts it. Built in `handlers/chat_tools.py`.
   - `set_tool_policy` in `agent_coordination/agent_delegation.py`: which chat tools a delegated turn may use. A process that never installed it gets an error, not an empty tool list.
   - `request_confirmation` of `maybe_route` in `conveyor/agents/main_router.py`: shows the approval card before work is handed to another agent. Passed by `handlers/dispatch.py` and `conveyor/web/web_chat.py`.
   - `mcp_spec` and `outbound` in `conveyor/core/outbound_policy.py`: how to look up an MCP tool, and what counts as sending something out. Both are required arguments.

Inside `conveyor/agents/supervisor/`, import the module that defines a name (`service/store.py`, `goals/store.py`, `runtime/task_reads.py`), not the facades `agent_supervisor`, `supervisor_service`, `supervisor_goals`, `supervisor_merge`. A facade imports everything, so one import of it ties all these modules together.

## Web console

`web/src/http/` is the only place that talks to the server. A page calls `request()`, which takes and returns JSON and throws a `RequestError` with the server's sentence, code and status, or `send()` when it needs the raw reply. A change can also be answered with `null`: it was made, but the reply was cut off on the way, so the page reads the new state again. The access token, the JSON type, the error format and the cache for unchanged lists (304) are known nowhere else. A page that looks at a failed reply itself asks `replyProblem()` what it says.

That folder imports nothing from the pages, and no module in `web/src` may import itself through others. `tests/test_console_requests.py` checks these rules and names the one file that still has to be converted.

The MCP example is in `deploy/examples/mcp_servers.toml`; historical project notes are in `docs/project-history.md`. Standard `requirements.txt`, README files, contribution policies and the Makefile remain at the root for tooling and repository navigation.
