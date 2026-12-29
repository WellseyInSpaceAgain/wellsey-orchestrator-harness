# Wellsey Orchestrator Harness

A dual-engine coding orchestration harness and full-screen TUI built around **Antigravity (`agy`)** and **Oh My Pi (`omp`)**. It lets you plan and decompose coding tasks with an orchestrator agent, execute each task on your chosen engine, and automatically audit every change with a **zero-context Blind Reviewer & Verifier** before making a safe, file-scoped git commit.

## Key Features

- **Dual-Engine Orchestration (`agy` + `omp`)**: Pick either `agy` (Google AI Plan — frontier reasoning) or `omp` (OpenRouter / fast local-configured default) as your session orchestrator, and switch engines mid-session (`F5`) with an automated structured handoff digest.
- **Two-Stage Execution Pipeline**:
  - **Stage 1 (Worker)**: Edits only declared `owned_files` and runs the task's verification command.
  - **Stage 2 (Blind Reviewer)**: Automatically launches in a fresh, context-isolated session with **zero worker transcript, thoughts, or self-reported summary**. It inspects only the original task spec, actual git diff, mechanical audits, and live test results, returning a structured JSON verdict (`PASS`, `CHANGES_REQUESTED`, or `FAIL`).
- **Mechanical Guardrails & File-Ownership Locks**:
  - Prevents two active tasks from modifying overlapping files or globs simultaneously.
  - Audits every git change against declared `owned_files` and read-only `reference_dirs`.
  - Optional regex diff policy scanner (`.orchestrator.toml`) to catch forbidden patterns mechanically—overriding false `PASS` verdicts if violated.
- **Live Telemetry & Quota Guards**:
  - Persistent 2-line top header showing Google AI Plan 5-hour & weekly quotas, reset countdowns, burn rate, and OpenRouter credit balance with a 30-day activity sparkline.
  - Configurable warning and hard-guard thresholds that prompt before launching tasks when quota/balance is critically low.
- **Safe Slice Commits (`F6`)**: Stages **only** the task's declared `owned_files` (refuses `.`, `*`, `-A`) and creates a local commit—never pushes automatically.
- **Repo-Agnostic**: Works against any git repository via `--repo PATH` (or current working directory) with optional `.orchestrator.toml` customization and automatic test/doc detection.

## Prerequisites

- **Python 3.11+** (uses stdlib `tomllib`, `sqlite3`, `http.server`, `urllib.request`)
- **Git**
- At least one supported agent CLI on your `PATH`:
  - `agy` (Antigravity CLI)
  - `omp` (Oh My Pi CLI)
- *(Optional)* `OPENROUTER_API_KEY` environment variable (or `config.local.json` / `~/.config/orchestrator/config.json`) for live OpenRouter balance & activity telemetry.

## Installation

### Recommended (Global Launcher on `PATH`)

Run `./install.sh` once to bootstrap `.venv` and symlink `orchestrator` and `orchctl` into `~/.local/bin`:

```bash
git clone https://github.com/WellseyInSpaceAgain/wellsey-orchestrator-harness.git
cd wellsey-orchestrator-harness
./install.sh
```

After that, you never need to activate the virtual environment—just run `orchestrator` directly from any git repository!

- To install to a custom directory: `./install.sh --dir /usr/local/bin`
- To remove the symlinks later: `./install.sh --uninstall`
- Or invoke the self-bootstrapping wrapper directly without installing: `/path/to/wellsey-orchestrator-harness/bin/orchestrator`

### Manual Virtual Environment Setup

```bash
python3 -m venv .venv
source .venv/bin/activate   # On Windows: .venv\Scripts\activate
pip install -e .
```

This installs two console entrypoints:
- `orchestrator` (equivalent to `python -m orchestrator`)
- `orchctl` (equivalent to `python -m orchestrator.ctl`)

## Quick Start

Run the harness from inside any git repository (or pass `--repo`):

```bash
# Launch interactive Startup Gate in the current repo
orchestrator

# Target a specific repository
orchestrator --repo /path/to/your/project

# Generate a starter .orchestrator.toml in the target repo
orchestrator --repo /path/to/your/project --init-config

# Skip the Launch Gate and start directly with agy or omp
orchestrator --orchestrator agy --model gemini-4-neon-high --effort high
orchestrator --orchestrator omp

# Resume the most recent session for this repo
orchestrator --resume

# Print live Google AI Plan + OpenRouter usage and exit
orchestrator --usage-only
```

## Typical Workflow

1. **Plan & Decompose**: Chat with the orchestrator in the left pane. Ask it to analyze the codebase and break your goal into crisp, non-overlapping tasks. It calls `orchctl task-create` via the localhost control bridge, placing tasks on the Task Board in `READY` state with a suggested runner (`omp` vs `agy`) and rationale.
2. **Review & Assign**: Focus the Task Board (`Tab`), inspect each task, and toggle the Stage 1 Worker (`w`) or Stage 2 Blind Reviewer (`v`) as needed (the reviewer defaults to the opposite engine from the worker for cross-model diversity).
3. **Execute & Blind Review**: Press `Enter` (or `r`) to launch Stage 1. Watch live coalesced streaming output in the Inspector (`1:stream`). When Stage 1 completes, Stage 2 Blind Review starts automatically (toggle with `a`).
4. **Inspect Verdict & Diff**: Switch Inspector tabs (`2`/`d` for Diff, `3`/`b` for Blind Verdict, `4` for Verify output).
   - If the verdict is `CHANGES_REQUESTED` or `FAIL`, the task enters `NEEDS_FIX`. Pressing `Enter` runs the next fix cycle with the blind reviewer's findings injected into the worker prompt.
   - If the verdict is `PASS`, the task enters `REVIEW_PASSED`.
5. **Safe Slice Commit**: Press `F6` (or `c` in the Task Board) to stage only the task's `owned_files` and commit locally.

## TUI Keybindings

### Global Keys

| Key | Action |
|---|---|
| `Tab` | Cycle focus across panes (Chat Input -> Task Board -> Inspector -> Chat Log) |
| `F2` | Open **Create Task** modal |
| `F3` / `u` | Toggle detailed **Usage & Telemetry** modal |
| `F4` | Force-refresh Google AI Plan + OpenRouter usage and git state |
| `F5` / `Ctrl+S` | Open **Switch Orchestrator** modal (mid-session `agy` <-> `omp` handoff) |
| `F6` | Open **Safe Slice Commit** modal for the selected task |
| `F7` | Run verification command for the selected task (or project default) |
| `Ctrl+X` | Abort active orchestrator turn |
| `Ctrl+Q` | Quit TUI (cleanly cancels active subprocess trees) |

### Task Board & Inspector Keys

| Key | Scope | Action |
|---|---|---|
| `Up` / `Down` / `PgUp` / `PgDn` / `Home` / `End` | Task Board | Select task (mouse click & scroll also supported) |
| `Enter` / `r` | Task Board | Launch Stage 1 Worker (or Stage 2 Blind Review if `ready_for_review`) |
| `w` | Task Board | Toggle Stage 1 Worker engine (`agy` <-> `omp`) |
| `v` | Task Board | Toggle Stage 2 Blind Reviewer engine (`agy` <-> `omp`) |
| `s` | Task Board | Change selected task status (`ready`, `ready_for_review`, `review_passed`, `needs_fix`, `done`, `failed`, `cancelled`) |
| `a` | Task Board | Toggle Stage 2 auto-start (`ON` / `OFF`) |
| `k` | Task Board | Kill active worker/reviewer process tree (or reset orphaned task) |
| `n` | Task Board | Create new task |
| `c` | Task Board | Safe slice commit for selected task |
| `1` | Non-input | Inspector tab: Live Stream |
| `2` / `d` | Non-input | Inspector tab: Captured Git Diff |
| `3` / `b` | Non-input | Inspector tab: Blind Review Verdict & Audit |
| `4` | Non-input | Inspector tab: Verification Output |
| `5` / `t` | Non-input | Inspector tab: Full Task Details (untruncated spec, criteria, files) |

## Control CLI (`orchctl`)

The harness starts an in-process localhost HTTP bridge and exports `ORCH_CTL_URL` to the orchestrator agent so it can inspect state and queue tasks:

```bash
orchctl usage
orchctl tasks
orchctl locks
orchctl task-show <task_id>
orchctl task-status <task_id> <status>
orchctl task-create --title "..." --desc "..." --criteria "..." \
  --files "src/a.py,tests/test_a.py" --suggest omp --reason "..." --verify "pytest tests/test_a.py"
orchctl verify --cmd "pytest"
```

## Project Configuration (`.orchestrator.toml`)

The harness works zero-config by auto-detecting your repository name, documentation files (`AGENTS.md`, `CLAUDE.md`, `README.md`, etc.), and test runner (`pytest`, `unittest`, `npm test`, `cargo test`, `go test`). To customize rules, test commands, read-only reference directories, quota thresholds, or mechanical diff policies, create `.orchestrator.toml` in your target repository root (see [`.orchestrator.toml.example`](.orchestrator.toml.example) or run `orchestrator --init-config`).

Runtime state (SQLite DB, OMP sessions, and raw NDJSON run logs) is stored in `<repo>/.orchestrator/` by default (add `.orchestrator/` to your project's `.gitignore`, or override via `ORCH_STATE_DIR`).

## Documentation

- [Architecture & Internals](docs/architecture.md)
- [Two-Stage Pipeline & Zero-Context Blind Review](docs/blind-review-pipeline.md)
- [Configuration & Policy Guardrails](docs/configuration.md)
- [Engine Adapters & Usage Telemetry](docs/adapters-and-telemetry.md)

## Running Tests

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```
