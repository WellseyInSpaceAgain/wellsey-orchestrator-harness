# Two-Stage Pipeline & Zero-Context Blind Review

A core design principle of this harness is separating **implementation** from **verification** so that an agent reviewing code cannot be anchored by the implementing agent's reasoning, excuses, or partial claims.

## Task Lifecycle

```mermaid
stateDiagram-v2
    [*] --> ready
    ready --> working: User launches (Enter / r)
    working --> reviewing: auto_review=ON
    working --> ready_for_review: auto_review=OFF
    ready_for_review --> reviewing: User launches review
    reviewing --> review_passed: Verdict == PASS (and guardrails pass)
    reviewing --> needs_fix: Verdict == CHANGES_REQUESTED / FAIL
    needs_fix --> working: Next fix cycle (cycle += 1)
    review_passed --> done: Safe Slice Commit (F6 / c)
    working --> failed: Subprocess error
    working --> cancelled: User kills (k)
    reviewing --> cancelled: User kills (k)
```

## Stage 1: Implementation Worker

1. **File-Lock Gate**: Before launching, `TaskPipeline.start_task_async()` checks `find_lock_conflicts()` across all tasks in `working` or `reviewing` state. If any declared `owned_files` path or glob overlaps an active task, launch is refused.
2. **Baseline Capture**: Records `git status --porcelain=v1 -uall` before the worker runs so pre-existing dirty files outside the task aren't misattributed.
3. **Fresh Worker Session**: Workers always run with `session_id=""` (`--no-session` on `omp`; no `--conversation` on `agy`).
4. **Fix Cycles**: When re-running a task in `needs_fix` state, `cycle` increments and the structured `findings` from the previous blind review are injected into the worker prompt.
5. **Ground-Truth Capture**: After Stage 1 finishes, the harness runs `audit_changes()` and `git_diff_text()` (including synthetic diffs for newly created untracked files) directly from Git.

## Stage 2: Zero-Context Blind Reviewer

### Strict Isolation Invariants

1. **No Worker Context in Prompt**: `build_blind_review_prompt()` only accepts the original task specification, acceptance criteria, declared `owned_files`, `verify_cmd`, objective git diff, automated file audit, and diff policy scan. It has **no parameter** for worker chat history, thoughts, tool logs, or final summary.
2. **Ephemeral Session**: Both `AgyAdapter` and `OmpAdapter` enforce fresh sessions for `role="reviewer"` even if a `session_id` were mistakenly populated on `AgentSpec`.
3. **Read-Only Tool Enforcement**:
   - `OmpAdapter` restricts reviewer tools with `--tools read,grep,glob,bash` (no edit/write tools) and `--no-session`.
   - `AgyAdapter` passes `--json-schema` and explicit read-only instructions (and never attaches `--conversation`).
4. **Cross-Engine Default**: Creating a task automatically sets `reviewer_runner` to the opposite engine from `worker_runner` (`omp` worker -> `agy` reviewer, or `agy` worker -> `omp` reviewer), though either can be toggled (`w` / `v`) before running.

### Structured Verdict Schema

The blind reviewer must output a single JSON object matching `BLIND_REVIEW_SCHEMA`:

```json
{
  "verdict": "PASS | CHANGES_REQUESTED | FAIL",
  "summary": "Concise summary of verification results",
  "tests_run": [
    {
      "cmd": "pytest tests/test_auth.py",
      "passed": true,
      "detail": "12 passed in 0.41s"
    }
  ],
  "contract_checks": {
    "owned_files_only": true,
    "policy_checks_ok": true,
    "code_quality_ok": true
  },
  "findings": [
    {
      "severity": "high | medium | low",
      "file": "src/auth.py",
      "line": 42,
      "issue": "Missing null check on expired token payload",
      "suggested_fix": "Guard against None before indexing claims['sub']"
    }
  ]
}
```

`parse_blind_verdict()` gracefully extracts the verdict from raw JSON, fenced ` ```json ` blocks, `omp` `yield` tool calls, `agy` `structured_output`, or mixed prose containing multiple JSON objects.

### Mechanical Guardrails

Even if an LLM reviewer erroneously returns `PASS`, `apply_mechanical_guardrails()` deterministically downgrades the verdict to `CHANGES_REQUESTED` and appends high-severity findings whenever:

- Any modified/new file falls outside the task's `owned_files` (`out_of_slice` non-empty).
- Any configured read-only `reference_dirs` git repo became dirty (`reference_dirty` non-empty).
- Any added diff line matches a configured `[[policy.forbidden_patterns]]` rule.

## Safe Slice Commits

When a task passes blind review (`review_passed`), pressing `F6` (or `c`) opens the Safe Slice Commit modal:

- Calls `git add -- <owned_files>` with explicit file paths only.
- Refuses unsafe stage targets (`.`, `*`, `-A`, `--all`, or leading `-`).
- Verifies at least one file is staged (`git diff --cached --name-only`).
- Creates a local commit only—**never pushes** to any remote.
