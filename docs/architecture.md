# Architecture & Internals

This document describes how the coding orchestration harness is structured, how its components communicate, and how persistence, concurrency, and TUI rendering work.

## High-Level Architecture

```mermaid
flowchart LR
    User["User (Terminal)"] --> TUI["OrchestratorTUI (prompt_toolkit)"]
    TUI --> Conductor["Conductor (agy / omp)"]
    TUI --> Pipeline["TaskPipeline (Stage 1 -> Stage 2)"]
    TUI --> Bridge["ControlBridge (127.0.0.1 HTTP)"]
    TUI --> UsageHub["UsageHub (Google AI + OpenRouter)"]
    TUI --> Store["Store (SQLite WAL)"]

    Conductor -->|"ORCH_CTL_URL"| Bridge
    Conductor --> Adapters["Engine Adapters (agy / omp)"]
    Pipeline --> Adapters
    Pipeline --> Locks["Locks & Git Diff Auditor"]
    Pipeline --> Verify["Policy Scanner & Slice Commit"]

    Adapters --> Store
    Bridge --> Store
    UsageHub --> Store
```

## Module Map

| Module | Responsibility |
|---|---|
| `orchestrator/__main__.py` | CLI argument parsing (`--repo`, `--init-config`, `--orchestrator`, `--resume`, `--usage-only`), startup wiring, and Launch Gate invocation. |
| `orchestrator/config.py` | `HarnessConfig` dataclass, `.orchestrator.toml` loader (`tomllib`), auto-detection for context files & test runners, binary resolution, and prompt builders. |
| `orchestrator/store.py` | Thread-safe SQLite store (`WAL` mode, `RLock`) for `sessions`, `chat_messages`, `tasks`, `events`, and `usage_samples`, plus orphaned-task recovery on restart. |
| `orchestrator/conductor.py` | Manages multi-turn orchestrator chat sessions (`agy` or `omp`) and mid-session engine switching with structured handoff digests. |
| `orchestrator/pipeline.py` | Orchestrates Stage 1 Worker -> Stage 2 Zero-Context Blind Reviewer, coalesces high-frequency token streams, parses verdicts, and enforces mechanical guardrails. |
| `orchestrator/locks.py` | Cross-platform path/glob overlap detection, active task lock checks, git porcelain/diff extraction (including synthetic diffs for untracked files), and out-of-slice auditing. |
| `orchestrator/verify.py` | Configurable regex diff policy scanner, shell verification runner, git state inspection, and safe file-scoped local `slice_commit`. |
| `orchestrator/ctl.py` | In-process threaded localhost HTTP server (`ControlBridge`) and the `orchctl` CLI client exposed to orchestrator agents. |
| `orchestrator/adapters/` | `AgentAdapter` interface, `psutil` process-tree cancellation (`base.py`), Antigravity NDJSON adapter (`agy.py`), and Oh My Pi JSON adapter (`omp.py`). |
| `orchestrator/usage/` | Google AI Plan usage poller + burn rate (`google_ai.py`), standalone stdlib OpenRouter client (`openrouter.py`), and combined background `UsageHub` (`openrouter_bridge.py`). |
| `orchestrator/tui/` | Full-screen 3-pane `prompt_toolkit` UI (`app.py`), 2-line telemetry header & plain renderer (`header.py`), Launch Gate & blind verdict formatter (`modals.py`). |

## SQLite Persistence Schema

State is stored per target repository in `<repo>/.orchestrator/state.db` (or `ORCH_STATE_DIR`):

- **`sessions`**: Tracks active orchestrator engine, model, effort, native `engine_session_id`, and `auto_review` preference.
- **`chat_messages`**: Full user/orchestrator/handoff/system transcript with usage metadata.
- **`tasks`**: Specification, acceptance criteria, `owned_files_json`, `verify_cmd`, suggested vs assigned worker/reviewer runners, status lifecycle, fix cycle counter, token usage, durations, `last_diff`, `last_audit_json`, `last_review_json`, and `commit_sha`.
- **`events`**: Coalesced structural & text/thought stream records per session/task/stage.
- **`usage_samples`**: Timestamped Google AI and OpenRouter snapshots used to estimate hourly quota burn rate.

### Orphaned Task Recovery

If the TUI terminates unexpectedly while tasks are in `working` or `reviewing`, `Store.recover_orphaned_tasks()` automatically transitions them on next startup (`working` -> `ready`, `reviewing` -> `ready_for_review`) so file locks are never permanently wedged.

## Localhost Control Bridge (`ControlBridge`)

When the TUI starts, it binds a threaded `http.server` on `127.0.0.1:0` (ephemeral port) and exports `ORCH_CTL_URL=http://127.0.0.1:<port>` into the orchestrator's environment:

| Endpoint | Method | Purpose |
|---|---|---|
| `/api/health` | `GET` | Session ID, project name, and repo root |
| `/api/usage` | `GET` | Latest Google AI Plan + OpenRouter telemetry snapshot |
| `/api/tasks` | `GET` | List tasks in the current session |
| `/api/tasks/<id>` | `GET` | Inspect full task record including audit & blind review verdict |
| `/api/locks` | `GET` | List `owned_files` held by currently `working` / `reviewing` tasks |
| `/api/tasks` | `POST` | Queue a new task in `ready` state (returns any `lock_warnings`) |
| `/api/tasks/<id>/status` | `POST` | Change a task's status (`ready`, `ready_for_review`, `review_passed`, `needs_fix`, `done`, `failed`, `cancelled`) |
| `/api/verify` | `POST` | Run a verification/test command inside the target repo |

## High-Throughput TUI Rendering & Cancellation

- **Coalesced 25 FPS Repaints**: `_TaskStreamBuffer` maintains a bounded in-memory ring buffer (400 lines per task) and coalesces rapid streaming token deltas before flushing to SQLite (at 400 chars, newlines, or structural events). Background threads signal a `threading.Event` rather than synchronously invalidating `prompt_toolkit`, keeping agent stdout non-blocking.
- **Process-Tree Cancellation**: `RunningHandle.cancel()` uses `psutil.Process(pid).children(recursive=True)` to terminate and kill the entire subprocess tree cleanly across Linux, macOS, and Windows when a user aborts a turn (`Ctrl+X`), kills a task (`k`), or quits the TUI (`Ctrl+Q`).
