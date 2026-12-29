# Configuration & Policy Guardrails

The harness works out of the box with zero configuration, and can be tailored per repository via `.orchestrator.toml` (or `orchestrator.toml`) in the target repo root.

## Generating a Starter Config

```bash
orchestrator --repo /path/to/repo --init-config
```

This auto-detects your project name, top-level docs, and test runner and writes `.orchestrator.toml`.

## Zero-Config Auto-Detection

When `.orchestrator.toml` is absent (or fields are left blank):

- **Project name**: Target repository directory name.
- **Context files**: Auto-detects any existing top-level `AGENTS.md`, `CLAUDE.md`, `CONTRACTS.md`, `ARCHITECTURE.md`, `CONTRIBUTING.md`, and `README.md`.
- **Test command (`test_cmd`)**:
  1. `pytest` (if `pyproject.toml` or `pytest.ini` exists and `pytest` is on `PATH`)
  2. `<python> -m unittest discover -s tests -p 'test_*.py'` (if `tests/` exists)
  3. `npm test` (if `package.json` exists)
  4. `cargo test` (if `Cargo.toml` exists)
  5. `go test ./...` (if `go.mod` exists)
  6. Fallback to Python `unittest` discovery.
- **State directory**: `<repo_root>/.orchestrator/` (holding `state.db`, `omp_sessions/`, and `runs/`).

## `.orchestrator.toml` Schema Reference

### `[project]`

| Key | Type | Default | Description |
|---|---|---|---|
| `name` | string | repo folder name | Display name shown in TUI header and agent prompts |
| `test_cmd` | string | auto-detected | Default verification command for workers, reviewers, and `F7` |
| `context_files` | list[string] | auto-detected | Repo-relative docs agents are instructed to read first |
| `reference_dirs` | list[string] | `[]` | Optional read-only directories passed via `--add-dir` and audited for accidental writes |
| `state_dir` | string | `.orchestrator` | Directory for SQLite DB, OMP sessions, and raw run logs |
| `ignored_paths` | list[string] | `[]` | Extra repo-relative path prefixes ignored during out-of-slice file audits |
| `rules` | list[string] | `[]` | Custom project engineering rules appended to all agent prompts |

### `[git]`

| Key | Type | Default | Description |
|---|---|---|---|
| `user_name` | string | `""` | Optional commit author name override (blank uses existing git config) |
| `user_email` | string | `""` | Optional commit author email override (blank uses existing git config) |

### `[usage]`

| Key | Type | Default | Description |
|---|---|---|---|
| `poll_seconds` | float | `60.0` | Background polling interval for Google AI Plan & OpenRouter usage |
| `google_ai_warn_fraction` | float | `0.20` | Remaining fraction (20%) at which header turns yellow (`WARN`) |
| `google_ai_guard_fraction` | float | `0.10` | Remaining fraction (10%) at which launch confirmation modal triggers |
| `openrouter_warn_usd` | float | `2.00` | Remaining USD balance at which header turns yellow |
| `openrouter_guard_usd` | float | `0.50` | Remaining USD balance at which launch confirmation modal triggers |

### `[[policy.forbidden_patterns]]`

Define any number of mechanical diff rules checked against newly added lines (lines starting with `#` or `//` comments are ignored):

```toml
[[policy.forbidden_patterns]]
pattern = "\\bbreakpoint\\s*\\("
reason = "Leftover debugger breakpoint()"
path_prefix = "src/"
```

| Field | Required | Description |
|---|---|---|
| `pattern` | yes | Python regular expression matched against added lines |
| `reason` | no | Message reported in blind review findings |
| `path_prefix` | no | Restrict check to files under this repo-relative prefix (case-insensitive) |

## Environment Variables

| Variable | Description |
|---|---|
| `ORCH_REPO_ROOT` | Default target repository path when `--repo` is omitted |
| `ORCH_STATE_DIR` | Override harness state directory (`state.db`, logs, sessions) |
| `ORCH_CTL_URL` | Set automatically by the TUI for `orchctl` calls from orchestrator agents |
| `OPENROUTER_API_KEY` | OpenRouter API key (or management key for 30-day per-model activity) |

### OpenRouter Key Resolution Order

1. `OPENROUTER_API_KEY` environment variable
2. `<repo_root>/config.local.json` (`{"openrouter_api_key": "..."}`)
3. `<cwd>/config.local.json`
4. `~/.config/orchestrator/config.json`

Never commit `config.local.json` (it is listed in `.gitignore`).
