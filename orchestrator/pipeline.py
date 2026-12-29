"""Two-stage task execution pipeline: Stage 1 Worker -> Stage 2 zero-context Blind Reviewer."""
from __future__ import annotations

import collections
import json
import pathlib
import re
import threading
from typing import Any, Callable

from orchestrator.adapters import AgentEvent, AgentSpec, RunningHandle, get_adapter
from orchestrator.config import (
    HarnessConfig,
    ensure_state_dirs,
    env_with_orch,
    load_config,
    project_ground_rules,
)
from orchestrator.locks import audit_changes, find_lock_conflicts, git_diff_text, git_status_files
from orchestrator.verify import check_diff_policies

BLIND_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["verdict", "summary", "tests_run", "contract_checks", "findings"],
    "properties": {
        "verdict": {"type": "string", "enum": ["PASS", "CHANGES_REQUESTED", "FAIL"]},
        "summary": {"type": "string"},
        "tests_run": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["cmd", "passed", "detail"],
                "properties": {
                    "cmd": {"type": "string"},
                    "passed": {"type": "boolean"},
                    "detail": {"type": "string"},
                },
            },
        },
        "contract_checks": {
            "type": "object",
            "required": ["owned_files_only", "policy_checks_ok", "code_quality_ok"],
            "properties": {
                "owned_files_only": {"type": "boolean"},
                "policy_checks_ok": {"type": "boolean"},
                "code_quality_ok": {"type": "boolean"},
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["severity", "file", "line", "issue", "suggested_fix"],
                "properties": {
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "file": {"type": "string"},
                    "line": {"type": "integer"},
                    "issue": {"type": "string"},
                    "suggested_fix": {"type": "string"},
                },
            },
        },
    },
}


def ensure_review_schema_file(run_logs_dir: pathlib.Path) -> pathlib.Path:
    run_logs_dir.mkdir(parents=True, exist_ok=True)
    path = run_logs_dir / "blind_review_schema.json"
    schema_text = json.dumps(BLIND_REVIEW_SCHEMA, indent=2)
    if not path.exists() or path.read_text(encoding="utf-8", errors="replace") != schema_text:
        path.write_text(schema_text, encoding="utf-8")
    return path


def build_worker_prompt(
    task: dict[str, Any],
    cfg: HarnessConfig,
    previous_findings: list[dict[str, Any]] | None = None,
) -> str:
    """Build Stage 1 Worker prompt (direct repo edits, owned files strictly enforced)."""
    files = task.get("owned_files") or []
    files_str = (
        "\n".join(f"  - {f}" for f in files)
        if files
        else "  (not explicitly restricted — stay minimal)"
    )
    criteria = task.get("acceptance_criteria") or "All requirements satisfied and tests pass."
    verify_cmd = task.get("verify_cmd") or cfg.test_cmd

    fix_block = ""
    if previous_findings:
        lines = ["=== FIX CYCLE: FINDINGS FROM INDEPENDENT BLIND REVIEW ==="]
        for idx, f in enumerate(previous_findings, 1):
            lines.append(
                f"{idx}. [{f.get('severity', 'medium').upper()}] {f.get('file', '?')}:{f.get('line', 0)} — "
                f"{f.get('issue', '')} | Fix: {f.get('suggested_fix', '')}"
            )
        lines.append("Address EVERY finding above cleanly and re-verify.\n")
        fix_block = "\n".join(lines) + "\n"

    return (
        project_ground_rules(cfg)
        + "\n=== STAGE 1: IMPLEMENTATION WORKER ===\n"
        f"Task #{task['id']} (Cycle {task.get('cycle', 1)}): {task['title']}\n\n"
        f"Specification:\n{task['description']}\n\n"
        f"Acceptance Criteria:\n{criteria}\n\n"
        f"Owned Files (ONLY modify these files; keep edits focused):\n{files_str}\n\n"
        f"Verification Command:\n  {verify_cmd}\n\n"
        + fix_block
        + "Instructions:\n"
        "1. Read the relevant repository files and project documentation before editing.\n"
        "2. Implement clean, minimal, well-tested changes in your owned files only.\n"
        "3. Run the verification command and ensure all tests pass.\n"
        "4. Do NOT commit (the harness handles safe slice commits after independent blind review).\n"
        "5. Finish with a concise summary of what changed and what tests you ran.\n"
    )


def build_blind_review_prompt(
    *,
    task_id: int,
    title: str,
    description: str,
    acceptance_criteria: str,
    owned_files: list[str],
    verify_cmd: str,
    diff_text: str,
    audit: dict[str, Any],
    policy_scan: dict[str, Any],
    cfg: HarnessConfig,
) -> str:
    """Build Stage 2 Blind Reviewer prompt from OBJECTIVE GROUND TRUTH ONLY.

    By construction, this function does NOT accept any worker chat history,
    worker thoughts, worker tool logs, or worker self-reported summary.
    """
    files_str = "\n".join(f"  - {f}" for f in owned_files) if owned_files else "  (unspecified)"
    out_of_slice = audit.get("out_of_slice") or []
    ref_dirty = audit.get("reference_dirty") or []
    policy_viols = policy_scan.get("violations") or []

    audit_lines = [
        f"- In-slice modified files: {audit.get('in_slice') or []}",
        f"- Out-of-slice modified files (MUST BE EMPTY): {out_of_slice}",
    ]
    if cfg.existing_reference_dirs or ref_dirty:
        audit_lines.append(f"- Read-only reference dirs dirty files (MUST BE EMPTY): {ref_dirty}")
    audit_lines.append(
        "- Automated diff policy scan: "
        + ("PASS (0 violations)" if policy_scan.get("ok") else f"FAIL ({policy_viols})")
    )
    audit_summary = "\n".join(audit_lines)

    eff_verify = verify_cmd or cfg.test_cmd
    return (
        project_ground_rules(cfg)
        + "\n=== STAGE 2: INDEPENDENT BLIND REVIEWER & VERIFIER ===\n"
        "You have ZERO prior context from the implementing agent and MUST NOT assume anything works.\n"
        "Your job is to objectively verify the actual repository diff against the task spec, "
        "repository standards, and live test execution.\n"
        "DO NOT edit or modify repository files — you are strictly a read-only reviewer & verifier.\n\n"
        f"Task #{task_id}: {title}\n\n"
        f"Original Specification:\n{description}\n\n"
        f"Acceptance Criteria:\n{acceptance_criteria or 'All requirements met and verified by tests.'}\n\n"
        f"Declared Owned Files:\n{files_str}\n\n"
        f"Automated Harness Audit:\n{audit_summary}\n\n"
        f"Suggested Verification Command:\n  {eff_verify}\n\n"
        "=== ACTUAL GIT DIFF (GROUND TRUTH) ===\n"
        f"{diff_text or '(EMPTY DIFF — no changes detected!)'}\n"
        "=== END DIFF ===\n\n"
        "Review Protocol:\n"
        "1. Inspect the diff carefully and read surrounding repository files for context.\n"
        "2. Independently run the verification command and inspect real test results.\n"
        "3. Verify every acceptance criterion, edge case, error handling, code quality, "
        "project policies, and owned-file discipline.\n"
        "4. Return ONLY a single valid JSON object matching this exact schema (no extra prose outside JSON):\n"
        + json.dumps(BLIND_REVIEW_SCHEMA, indent=2)
        + "\n"
    )


def parse_blind_verdict(raw_text: str) -> dict[str, Any]:
    """Extract and normalize the structured JSON verdict from the blind reviewer's response."""
    text = (raw_text or "").strip()
    parsed: dict[str, Any] | None = None

    # 1. Direct JSON
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and "verdict" in obj:
            parsed = obj
    except json.JSONDecodeError:
        pass

    # 2. Fenced ```json ... ``` blocks (prefer the last block containing "verdict")
    if parsed is None:
        for m in reversed(list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL))):
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict):
                    parsed = obj
                    if "verdict" in obj:
                        break
            except json.JSONDecodeError:
                continue

    # 3. Scan every embedded JSON object via raw_decode (handles prose + multiple JSON objects)
    if parsed is None:
        decoder = json.JSONDecoder()
        candidates: list[dict[str, Any]] = []
        idx = 0
        while True:
            pos = text.find("{", idx)
            if pos < 0:
                break
            try:
                obj, end = decoder.raw_decode(text, pos)
                if isinstance(obj, dict):
                    candidates.append(obj)
                idx = max(pos + 1, end)
            except json.JSONDecodeError:
                idx = pos + 1
        for cand in reversed(candidates):
            if "verdict" in cand:
                parsed = cand
                break
        if parsed is None and candidates:
            parsed = candidates[-1]

    if parsed is None:
        return {
            "verdict": "FAIL",
            "summary": "Blind reviewer did not return parseable JSON verdict.",
            "tests_run": [],
            "contract_checks": {
                "owned_files_only": False,
                "policy_checks_ok": False,
                "code_quality_ok": False,
            },
            "findings": [
                {
                    "severity": "high",
                    "file": "",
                    "line": 0,
                    "issue": "Unparseable reviewer output",
                    "suggested_fix": "Inspect raw blind review log and re-run review.",
                }
            ],
            "raw_excerpt": text[:1500],
        }

    verdict = str(parsed.get("verdict") or "FAIL").upper()
    if verdict not in ("PASS", "CHANGES_REQUESTED", "FAIL"):
        verdict = "CHANGES_REQUESTED"

    checks = parsed.get("contract_checks") or {}
    return {
        "verdict": verdict,
        "summary": str(parsed.get("summary") or ""),
        "tests_run": list(parsed.get("tests_run") or []),
        "contract_checks": {
            "owned_files_only": bool(checks.get("owned_files_only", True)),
            "policy_checks_ok": bool(checks.get("policy_checks_ok", True)),
            "code_quality_ok": bool(checks.get("code_quality_ok", True)),
        },
        "findings": list(parsed.get("findings") or []),
    }


def apply_mechanical_guardrails(
    verdict: dict[str, Any],
    audit: dict[str, Any],
    policy_scan: dict[str, Any],
) -> dict[str, Any]:
    """Enforce hard mechanical checks even if an LLM reviewer overlooked them."""
    out = dict(verdict)
    findings = list(out.get("findings") or [])
    checks = dict(out.get("contract_checks") or {})

    if not audit.get("owned_files_ok", True):
        checks["owned_files_only"] = False
        for p in audit.get("out_of_slice") or []:
            findings.append(
                {
                    "severity": "high",
                    "file": p,
                    "line": 0,
                    "issue": "Modified file outside declared owned_files slice.",
                    "suggested_fix": f"Revert `{p}` or update task ownership explicitly.",
                }
            )
        for p in audit.get("reference_dirty") or []:
            findings.append(
                {
                    "severity": "high",
                    "file": p,
                    "line": 0,
                    "issue": "Read-only reference directory was modified.",
                    "suggested_fix": f"Revert changes in reference directory ({p}).",
                }
            )
        if out.get("verdict") == "PASS":
            out["verdict"] = "CHANGES_REQUESTED"

    if not policy_scan.get("ok", True):
        checks["policy_checks_ok"] = False
        for v in policy_scan.get("violations") or []:
            findings.append(
                {
                    "severity": "high",
                    "file": v.get("file", ""),
                    "line": 0,
                    "issue": f"Policy violation: {v.get('reason')} ({v.get('line')})",
                    "suggested_fix": "Remove or refactor the violating line to satisfy repository policy.",
                }
            )
        if out.get("verdict") == "PASS":
            out["verdict"] = "CHANGES_REQUESTED"

    out["contract_checks"] = checks
    out["findings"] = findings
    return out


class _TaskStreamBuffer:
    """Fast in-memory ring buffer coalescing streaming thought/text deltas per task."""

    def __init__(self, max_lines: int = 400):
        self.lines: collections.deque[str] = collections.deque(maxlen=max_lines)
        self._active_key: tuple[str, str] | None = None
        self._db_stage: str = ""
        self._db_kind: str = ""
        self._db_chunks: list[str] = []
        self._db_len: int = 0

    def append_status(self, stage: str, text: str) -> None:
        self._active_key = None
        self.lines.append(f"[{stage[:3].upper()}:status] {text}")

    def push(self, stage: str, ev: AgentEvent) -> list[tuple[str, str, dict[str, Any]]]:
        """Update live lines immediately and return 0+ coalesced records ready for SQLite."""
        to_persist: list[tuple[str, str, dict[str, Any]]] = []
        tag = stage[:3].upper()

        if ev.kind in ("thought", "text") and ev.text and not ev.data.get("final"):
            chunk = ev.text.replace("\r", "")
            key = (stage, ev.kind)
            prefix = f"[{tag}:{ev.kind}] "

            if self._db_chunks and (self._db_stage, self._db_kind) != key:
                to_persist.extend(self.flush_db())

            self._db_stage, self._db_kind = stage, ev.kind
            self._db_chunks.append(chunk)
            self._db_len += len(chunk)

            parts = chunk.split("\n")
            for idx, part in enumerate(parts):
                if idx == 0 and self._active_key == key and self.lines:
                    cur = self.lines[-1] + part
                    while len(cur) > 200:
                        self.lines[-1] = cur[:200]
                        cur = prefix + cur[200:]
                        self.lines.append(cur)
                    self.lines[-1] = cur
                else:
                    if part or idx > 0:
                        cur = prefix + part
                        while len(cur) > 200:
                            self.lines.append(cur[:200])
                            cur = prefix + cur[200:]
                        self.lines.append(cur)
            self._active_key = key

            if self._db_len >= 400 or "\n" in chunk:
                to_persist.extend(self.flush_db())
            return to_persist

        to_persist.extend(self.flush_db())
        self._active_key = None

        txt = (ev.text or "").replace("\r", "")
        if ev.kind == "tool_call":
            args = (ev.data or {}).get("args") or {}
            brief = ""
            if isinstance(args, dict):
                for k in ("command", "cmd", "path", "Path", "file_path", "pattern", "query"):
                    if args.get(k):
                        brief = f" {str(args[k])[:120]}"
                        break
            line = f"[{tag}:tool_call] {txt}{brief}"
        elif ev.kind == "usage":
            line = f"[{tag}:usage] {ev.data}" if ev.data else ""
        else:
            line = f"[{tag}:{ev.kind}] {txt[:220]}" if txt else ""

        if line:
            self.lines.append(line)
        to_persist.append((stage, ev.kind, {"text": ev.text, "data": ev.data}))
        return to_persist

    def flush_db(self) -> list[tuple[str, str, dict[str, Any]]]:
        if not self._db_chunks:
            return []
        joined = "".join(self._db_chunks)
        rec = (self._db_stage, self._db_kind, {"text": joined, "data": {}})
        self._db_chunks = []
        self._db_len = 0
        return [rec]


class TaskPipeline:
    """Runs Stage 1 Worker and auto-starts Stage 2 zero-context Blind Reviewer."""

    def __init__(
        self,
        store,
        usage_hub=None,
        config: HarnessConfig | None = None,
        repo_root: pathlib.Path | None = None,
        reference_dirs: list[pathlib.Path] | None = None,
        adapter_factory: Callable[[str], Any] = get_adapter,
        on_update: Callable[[], None] | None = None,
        on_stream_event: Callable[[], None] | None = None,
    ):
        self.store = store
        self.usage_hub = usage_hub
        if config is not None:
            self.config = config
        else:
            self.config = load_config(repo_root)
            if reference_dirs is not None:
                self.config.reference_dirs = list(reference_dirs)
        self.repo_root = self.config.repo_root
        self.reference_dirs = self.config.reference_dirs
        self._adapter_factory = adapter_factory
        self._on_update = on_update
        self._on_stream_event = on_stream_event
        self._lock = threading.Lock()
        self._handles: dict[int, RunningHandle] = {}
        self._streams: dict[int, _TaskStreamBuffer] = {}

    def _notify(self) -> None:
        if self._on_update:
            try:
                self._on_update()
            except Exception:
                pass

    def _notify_stream(self) -> None:
        cb = self._on_stream_event or self._on_update
        if cb:
            try:
                cb()
            except Exception:
                pass

    def _stream_for(self, task_id: int) -> _TaskStreamBuffer:
        with self._lock:
            buf = self._streams.get(task_id)
            if buf is None:
                buf = _TaskStreamBuffer()
                self._streams[task_id] = buf
            return buf

    def get_live_lines(self, task_id: int) -> list[str] | None:
        """Fast O(1) snapshot of coalesced in-memory stream lines for a task."""
        with self._lock:
            buf = self._streams.get(task_id)
            if buf is None:
                return None
            return list(buf.lines)

    def _refresh_usage(self, engine: str) -> None:
        if not self.usage_hub:
            return
        provider = "google_ai" if engine == "agy" else "openrouter"
        self.usage_hub.trigger_refresh(provider)

    def is_running(self, task_id: int) -> bool:
        with self._lock:
            return task_id in self._handles

    def cancel_task(self, task_id: int) -> bool:
        with self._lock:
            handle = self._handles.get(task_id)
        if handle:
            handle.cancel()
            return True
        return False

    def cancel_all(self) -> None:
        with self._lock:
            items = list(self._handles.items())
        for tid, h in items:
            h.cancel()
            try:
                self.store.update_task(tid, status="cancelled", last_error="Cancelled on TUI exit")
            except Exception:
                pass

    def start_task_async(self, task_id: int, auto_review: bool = True) -> tuple[bool, str]:
        """Launch Stage 1 (Worker) in a background thread, auto-chaining Stage 2 (Blind Review)."""
        task = self.store.get_task(task_id)
        if not task:
            return False, f"Task #{task_id} not found."
        if task["status"] in ("working", "reviewing"):
            return False, f"Task #{task_id} is already {task['status']}."

        # Enforce one-owner-per-file across active tasks
        all_tasks = self.store.list_tasks(task["session_id"])
        conflicts = find_lock_conflicts(task["owned_files"], all_tasks, exclude_task_id=task_id)
        if conflicts:
            c = conflicts[0]
            return (
                False,
                f"File lock conflict with #{c['task_id']} ({c['task_title']}): "
                f"{c['requested']} overlaps {c['held_by']}",
            )

        t = threading.Thread(
            target=self.run_task_sync,
            args=(task_id, auto_review),
            name=f"TaskPipe-{task_id}",
            daemon=True,
        )
        t.start()
        return True, f"Started Task #{task_id} on {task['worker_runner']}."

    def start_blind_review_async(self, task_id: int) -> tuple[bool, str]:
        """Manually launch (or re-run) Stage 2 Blind Review in a background thread."""
        task = self.store.get_task(task_id)
        if not task:
            return False, f"Task #{task_id} not found."
        if task["status"] in ("working", "reviewing"):
            return False, f"Task #{task_id} is already {task['status']}."
        t = threading.Thread(
            target=self.run_blind_review_sync,
            args=(task_id, None),
            name=f"BlindReview-{task_id}",
            daemon=True,
        )
        t.start()
        return True, f"Started Blind Review for Task #{task_id} on {task['reviewer_runner']}."

    def run_task_sync(self, task_id: int, auto_review: bool = True) -> dict[str, Any]:
        """Execute Stage 1 Worker synchronously, then auto-start Stage 2 Blind Review if enabled."""
        ensure_state_dirs(self.config)
        task = self.store.get_task(task_id)
        assert task is not None
        sid = task["session_id"]
        baseline = git_status_files(self.repo_root)

        prev_findings = None
        if task["status"] == "needs_fix":
            prev_findings = (task.get("last_review") or {}).get("findings") or []
            task = self.store.update_task(task_id, cycle=int(task.get("cycle", 1)) + 1)
            assert task is not None

        self.store.update_task(task_id, status="working", last_error="")
        start_msg = f"Stage 1 Worker started ({task['worker_runner']}, cycle {task['cycle']})"
        sbuf = self._stream_for(task_id)
        with self._lock:
            sbuf.append_status("worker", start_msg)
        self.store.add_event(
            sid,
            stage="worker",
            kind="status",
            payload={"text": start_msg},
            task_id=task_id,
        )
        self._notify()

        prompt = build_worker_prompt(task, self.config, previous_findings=prev_findings)
        adapter = self._adapter_factory(task["worker_runner"])
        spec = AgentSpec(
            engine=task["worker_runner"],
            role="worker",
            prompt=prompt,
            cwd=self.repo_root,
            add_dirs=self.config.existing_reference_dirs,
            model=task.get("worker_model") or "",
            effort=task.get("worker_effort") or "",
            session_id="",  # Workers always start fresh
            env=env_with_orch(),
            run_id=f"t{task_id}_c{task['cycle']}_w",
            run_logs_dir=self.config.run_logs_dir,
            omp_sessions_dir=self.config.omp_sessions_dir,
        )

        def _on_event(ev: AgentEvent) -> None:
            with self._lock:
                recs = sbuf.push("worker", ev)
            for st, kd, pl in recs:
                self.store.add_event(sid, stage=st, kind=kd, payload=pl, task_id=task_id)
            self._notify_stream()

        def _on_handle(h: RunningHandle) -> None:
            with self._lock:
                self._handles[task_id] = h

        try:
            res = adapter.run(spec, on_event=_on_event, on_handle=_on_handle)
        finally:
            with self._lock:
                self._handles.pop(task_id, None)
                rem = sbuf.flush_db()
            for st, kd, pl in rem:
                self.store.add_event(sid, stage=st, kind=kd, payload=pl, task_id=task_id)

        self._refresh_usage(task["worker_runner"])

        audit = audit_changes(
            self.repo_root,
            task["owned_files"],
            baseline_status=baseline,
            reference_dirs=self.config.existing_reference_dirs,
            extra_ignored_prefixes=self.config.ignored_paths,
        )
        diff_paths = sorted(set((audit.get("in_slice") or []) + (audit.get("out_of_slice") or [])))
        diff_text = git_diff_text(
            self.repo_root,
            paths=diff_paths or task["owned_files"] or None,
            extra_ignored_prefixes=self.config.ignored_paths,
        )

        self.store.update_task(
            task_id,
            worker_tokens=res.usage,
            worker_duration_s=res.duration_s,
            last_diff=diff_text,
            last_audit=audit,
        )

        if res.cancelled:
            self.store.update_task(task_id, status="cancelled", last_error="Cancelled by user")
            self._notify()
            return self.store.get_task(task_id)  # type: ignore[return-value]

        if not res.ok:
            self.store.update_task(task_id, status="failed", last_error=res.error or "Worker failed")
            self._notify()
            return self.store.get_task(task_id)  # type: ignore[return-value]

        if auto_review:
            return self.run_blind_review_sync(task_id, baseline_status=baseline)

        self.store.update_task(task_id, status="ready_for_review")
        self._notify()
        return self.store.get_task(task_id)  # type: ignore[return-value]

    def run_blind_review_sync(
        self, task_id: int, baseline_status: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Stage 2: Spawn a strictly context-isolated Blind Reviewer & Verifier."""
        ensure_state_dirs(self.config)
        task = self.store.get_task(task_id)
        assert task is not None
        sid = task["session_id"]

        self.store.update_task(task_id, status="reviewing", last_error="")
        rev_start_msg = (
            f"Stage 2 Blind Reviewer auto-started ({task['reviewer_runner']}, ZERO worker context)"
        )
        sbuf = self._stream_for(task_id)
        with self._lock:
            sbuf.append_status("reviewer", rev_start_msg)
        self.store.add_event(
            sid,
            stage="reviewer",
            kind="status",
            payload={"text": rev_start_msg},
            task_id=task_id,
        )
        self._notify()

        audit = task.get("last_audit") or audit_changes(
            self.repo_root,
            task["owned_files"],
            baseline_status=baseline_status,
            reference_dirs=self.config.existing_reference_dirs,
            extra_ignored_prefixes=self.config.ignored_paths,
        )
        diff_paths = sorted(set((audit.get("in_slice") or []) + (audit.get("out_of_slice") or [])))
        diff_text = git_diff_text(
            self.repo_root,
            paths=diff_paths or task["owned_files"] or None,
            extra_ignored_prefixes=self.config.ignored_paths,
        )
        if not diff_text and task.get("last_diff"):
            diff_text = task["last_diff"]
        policy_scan = check_diff_policies(diff_text, rules=self.config.forbidden_patterns)

        # Build strictly blind prompt (NO worker transcript/thoughts/summary passed!)
        review_prompt = build_blind_review_prompt(
            task_id=task["id"],
            title=task["title"],
            description=task["description"],
            acceptance_criteria=task.get("acceptance_criteria") or "",
            owned_files=task["owned_files"],
            verify_cmd=task.get("verify_cmd") or "",
            diff_text=diff_text,
            audit=audit,
            policy_scan=policy_scan,
            cfg=self.config,
        )

        adapter = self._adapter_factory(task["reviewer_runner"])
        schema_path = ensure_review_schema_file(self.config.run_logs_dir)
        spec = AgentSpec(
            engine=task["reviewer_runner"],
            role="reviewer",
            prompt=review_prompt,
            cwd=self.repo_root,
            add_dirs=self.config.existing_reference_dirs,
            model=task.get("reviewer_model") or "",
            effort=task.get("reviewer_effort") or "",
            session_id="",  # HARD INVARIANT: never reuse any session
            read_only=True,
            json_schema_path=schema_path,
            env=env_with_orch(),
            run_id=f"t{task_id}_c{task['cycle']}_r",
            run_logs_dir=self.config.run_logs_dir,
            omp_sessions_dir=self.config.omp_sessions_dir,
        )

        def _on_event(ev: AgentEvent) -> None:
            with self._lock:
                recs = sbuf.push("reviewer", ev)
            for st, kd, pl in recs:
                self.store.add_event(sid, stage=st, kind=kd, payload=pl, task_id=task_id)
            self._notify_stream()

        def _on_handle(h: RunningHandle) -> None:
            with self._lock:
                self._handles[task_id] = h

        try:
            res = adapter.run(spec, on_event=_on_event, on_handle=_on_handle)
        finally:
            with self._lock:
                self._handles.pop(task_id, None)
                rem = sbuf.flush_db()
            for st, kd, pl in rem:
                self.store.add_event(sid, stage=st, kind=kd, payload=pl, task_id=task_id)

        self._refresh_usage(task["reviewer_runner"])

        if res.cancelled:
            self.store.update_task(task_id, status="cancelled", last_error="Blind review cancelled")
            self._notify()
            return self.store.get_task(task_id)  # type: ignore[return-value]

        if not res.ok and not res.final_text:
            self.store.update_task(
                task_id,
                status="failed",
                reviewer_tokens=res.usage,
                reviewer_duration_s=res.duration_s,
                last_error=f"Blind reviewer error: {res.error}",
            )
            self._notify()
            return self.store.get_task(task_id)  # type: ignore[return-value]

        verdict = parse_blind_verdict(res.final_text)
        verdict = apply_mechanical_guardrails(verdict, audit, policy_scan)
        verdict["reviewer_engine"] = task["reviewer_runner"]
        verdict["cycle"] = task.get("cycle", 1)

        next_status = "review_passed" if verdict["verdict"] == "PASS" else "needs_fix"
        self.store.update_task(
            task_id,
            status=next_status,
            reviewer_tokens=res.usage,
            reviewer_duration_s=res.duration_s,
            last_diff=diff_text,
            last_audit=audit,
            last_review=verdict,
            last_error="",
        )
        verdict_msg = f"Blind Review verdict: {verdict['verdict']} — {verdict.get('summary', '')}"
        with self._lock:
            sbuf.append_status("reviewer", verdict_msg)
        self.store.add_event(
            sid,
            stage="reviewer",
            kind="status",
            payload={"text": verdict_msg},
            task_id=task_id,
        )
        self._notify()
        return self.store.get_task(task_id)  # type: ignore[return-value]
