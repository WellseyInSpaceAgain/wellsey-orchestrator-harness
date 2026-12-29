# Engine Adapters & Usage Telemetry

This document covers how the harness drives `agy` and `omp` headlessly, normalizes their event streams, and tracks live quota & spend telemetry.

## Engine Adapters (`orchestrator/adapters/`)

Both adapters implement `AgentAdapter`:

- `build_command(spec: AgentSpec) -> tuple[list[str], str | None]`
- `run(spec: AgentSpec, on_event, on_handle) -> RunResult`

Every run saves its raw NDJSON stdout/stderr log to `<state_dir>/runs/raw_<engine>_<role>_<run_id>.jsonl` for debugging and auditability.

### Antigravity (`AgyAdapter` — `agy`)

- Invokes `agy -p <prompt> --output-format stream-json --dangerously-skip-permissions`.
- **Large Prompt Packetizing**: When a prompt exceeds `MAX_INLINE_PROMPT_CHARS` (6,000 chars—common when reviewing large diffs), the adapter writes the full prompt to `<state_dir>/runs/agy_<role>_<run_id>.md` and passes a short instruction referencing that file. This stays safely under OS argv limits (including Windows' 32 KB `CreateProcess` ceiling).
- **Session Isolation**:
  - `role == "orchestrator"`: passes `--conversation <session_id>` on subsequent turns to maintain conversation continuity.
  - `role in ("worker", "reviewer")`: **never** passes `--conversation`.
- **Structured Output**: Passes `--json-schema <path>` for Stage 2 blind reviews and extracts `structured_output` or `response` from the final `result` envelope.
- **Stream Parsing**: `parse_agy_stream_line()` normalizes native `step_update` (`agent_response`, `thought`, `tool`) and `result` envelopes, plus generic stream-json message block dialects, into unified `AgentEvent` objects.

### Oh My Pi (`OmpAdapter` — `omp`)

- Invokes `omp -p --mode json --no-pty --no-title --auto-approve --cwd <repo_root>` and feeds the prompt via **stdin** (avoiding argv length limits natively).
- **Model Defaults**: Omits `--model` when left blank so `omp` uses whatever default model the user has configured.
- **System Prompt**: Written to `<state_dir>/runs/omp_sys_<role>_<run_id>.md` and passed via `--append-system-prompt`.
- **Session & Tool Isolation**:
  - `role == "orchestrator"`: uses `--session-dir <state_dir>/omp_sessions --session-id <uuid>`.
  - `role == "worker"`: uses `--no-session`.
  - `role == "reviewer"`: uses `--no-session --tools read,grep,glob,bash` (strictly read-only toolset) plus `--output-schema <path> --output-schema-mode permissive`.
- **Stream Parsing**: `parse_omp_json_line()` handles `session`, `message_update` (`text_delta`, `thinking_delta`, `toolcall_start`), `tool_execution_start`/`end` (capturing structured `yield` payloads), `message_end`, `turn_end`, `agent_end`, and `error`.

## Live Usage Telemetry (`orchestrator/usage/`)

`UsageHub` polls both providers on a background daemon thread (default every 60 seconds) and triggers an immediate provider refresh after every orchestrator, worker, or reviewer turn finishes.

### Google AI Plan (`google_ai.py`)

- Polls `agy usage --json` (never raises; preserves last-known-good snapshot flagged `stale` on transient errors).
- Extracts 5-hour and weekly buckets for Gemini and third-party models, computes reset countdowns (`2h45m`, `5d1h`), and records historical snapshots in SQLite.
- **Burn-Rate Estimation**: `compute_burn_rate_pct_per_hr()` computes percentage points consumed per hour across samples, automatically ignoring samples prior to a quota reset boundary.
- **Quota Guard**: Evaluates `min(gemini_5h, gemini_weekly)` against `google_ai_warn_fraction` (20%) and `google_ai_guard_fraction` (10%).

### OpenRouter (`openrouter.py` + `openrouter_bridge.py`)

- Pure-stdlib HTTPS client against:
  - `GET /api/v1/credits` (total credits, usage, remaining USD)
  - `GET /api/v1/auth/key` (key label, limit, usage)
  - `GET /api/v1/activity` (best-effort 30-day per-day, per-model spend when using a management key)
- Renders a Unicode 30-day spend sparkline (`▁▂▃▄▅▆▇█`) and top-models breakdown in the `F3` Usage Detail modal and `orchestrator --usage-only` CLI.
- Evaluates remaining USD against `openrouter_warn_usd` ($2.00) and `openrouter_guard_usd` ($0.50).
