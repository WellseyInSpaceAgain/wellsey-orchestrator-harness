"""Startup Launch Gate and formatted detail helpers for the Coding Orchestrator TUI."""
from __future__ import annotations

from typing import Any

from prompt_toolkit.shortcuts import button_dialog, input_dialog, radiolist_dialog

from orchestrator.config import (
    DEFAULT_OMP_MODELS,
    EFFORT_LEVELS,
    HarnessConfig,
    load_config,
)
from orchestrator.usage.google_ai import fetch_agy_models
from orchestrator.verify import capture_git_state


def _preflight_banner(
    usage_snap: dict[str, Any], git_state: dict[str, Any], cfg: HarnessConfig
) -> str:
    g = usage_snap.get("google_ai") or {}
    o = usage_snap.get("openrouter") or {}

    if g.get("ok"):
        g5 = g.get("gemini_5h") or {}
        gw = g.get("gemini_weekly") or {}
        g_line = (
            f"Google AI Plan : Gemini 5h {g5.get('remaining_pct', '?')}% "
            f"(resets {g5.get('reset_in', '?')}) | Weekly {gw.get('remaining_pct', '?')}% "
            f"(resets {gw.get('reset_in', '?')})"
        )
    else:
        g_line = f"Google AI Plan : {g.get('error', 'fetching...')}"

    if o.get("configured") and not o.get("error"):
        c = o.get("credits") or {}
        o_line = (
            f"OpenRouter     : Remaining ${float(c.get('remaining') or 0):.2f} / "
            f"${float(c.get('total_credits') or 0):.2f} (Used ${float(c.get('total_usage') or 0):.2f})"
        )
    elif o.get("configured"):
        o_line = f"OpenRouter     : error ({o.get('error')})"
    else:
        o_line = "OpenRouter     : not configured"

    lines = [
        f"Repo           : {cfg.project_name} ({git_state['branch']}@{git_state['head']}, "
        f"{git_state['dirty_count']} dirty)",
        f"Path           : {cfg.repo_root}",
        f"Test Cmd       : {cfg.test_cmd}",
    ]
    if cfg.reference_dirs:
        n_ok = len(cfg.existing_reference_dirs)
        lines.append(f"Reference Dirs : {n_ok}/{len(cfg.reference_dirs)} available")
    lines.extend([g_line, o_line, ""])
    return "\n".join(lines)


def run_launch_gate(
    store,
    usage_hub,
    config: HarnessConfig | None = None,
) -> dict[str, Any] | None:
    """Interactive startup flow letting the user pick Orchestrator (`agy` vs `omp`), model, and session."""
    cfg = config or load_config()
    usage_hub.google_ai.refresh(force=True)
    usage_hub.openrouter.refresh(force=True)
    snap = usage_hub.snapshot()
    git_state = capture_git_state(cfg.repo_root)
    banner = _preflight_banner(snap, git_state, cfg)

    latest = store.latest_session()
    if latest:
        choice = button_dialog(
            title=f"Coding Orchestrator ({cfg.project_name}) — Session Gate",
            text=(
                banner
                + "\nPrevious session found:\n"
                + f"  ID: {latest['id']}  |  Orchestrator: {latest['orchestrator_engine']} "
                + f"({latest['orchestrator_model'] or 'default'})  |  Updated: {latest['updated_at']}\n\n"
                + "Resume previous session or start a new one?"
            ),
            buttons=[
                ("New Session", "new"),
                (f"Resume ({latest['id']})", "resume"),
                ("Quit", None),
            ],
        ).run()
        if choice is None:
            return None
        if choice == "resume":
            return {"mode": "resume", "session": latest}

    engine = radiolist_dialog(
        title=f"Coding Orchestrator ({cfg.project_name}) — Choose Engine",
        text=(
            banner
            + "\nWhich agent should orchestrate this session?\n"
            "(Tasks still wait in READY so you choose `agy` or `omp` per task, "
            "and Stage 2 Blind Review auto-starts.)"
        ),
        values=[
            ("agy", "Antigravity (agy) — Google AI Plan (Gemini / Claude frontier reasoning)"),
            ("omp", "Oh My Pi (omp)    — OpenRouter / configured default (fast & low cost)"),
        ],
    ).run()
    if not engine:
        return None

    if engine == "agy":
        models = fetch_agy_models()
        model_values = [("", "AGY Default (active CLI setting)")] + [
            (mid, f"{label} [{mid}]") for mid, label in models
        ]
    else:
        model_values = list(DEFAULT_OMP_MODELS) + [("__custom__", "Custom model string...")]

    model = radiolist_dialog(
        title=f"Choose {engine.upper()} Orchestrator Model",
        text="Select model (or keep default):",
        values=model_values,
    ).run()
    if model is None:
        return None
    if model == "__custom__":
        custom = input_dialog(
            title="Custom Model",
            text=f"Enter exact model ID for {engine}:",
        ).run()
        if custom is None:
            return None
        model = custom.strip()

    effort = radiolist_dialog(
        title=f"Choose {engine.upper()} Reasoning / Thinking Effort",
        text="Select effort level (default lets the model preset decide):",
        values=[(e, e or "(default)") for e in EFFORT_LEVELS],
    ).run()
    if effort is None:
        return None

    return {
        "mode": "new",
        "engine": engine,
        "model": model,
        "effort": effort,
        "auto_review": True,
    }


def format_blind_verdict(task: dict[str, Any]) -> str:
    """Format Stage 2 Blind Reviewer verdict & audit for the TUI Inspector / Modal."""
    rev = task.get("last_review") or {}
    audit = task.get("last_audit") or {}
    lines: list[str] = [
        f"Task #{task['id']}: {task['title']}  (Cycle {task.get('cycle', 1)})",
        f"Worker: {task['worker_runner']} ({task['worker_duration_s']:.1f}s)  |  "
        f"Blind Reviewer: {task['reviewer_runner']} ({task['reviewer_duration_s']:.1f}s)",
        "─" * 72,
    ]
    if audit:
        lines.append(
            f"Owned-file audit : {'PASS' if audit.get('owned_files_ok') else 'VIOLATION'}  "
            f"| in_slice={audit.get('in_slice') or []}  out_of_slice={audit.get('out_of_slice') or []}"
        )
        if audit.get("reference_dirty"):
            lines.append(f"Reference dirs   : DIRTY VIOLATION ({audit['reference_dirty']})")

    if not rev:
        if task.get("last_error"):
            lines.append(f"\nError: {task['last_error']}")
        else:
            lines.append("\n(No blind review verdict recorded yet.)")
        return "\n".join(lines)

    verdict = rev.get("verdict", "?")
    lines.append(f"\nBLIND VERDICT : {verdict}  (reviewer={rev.get('reviewer_engine', '?')})")
    if rev.get("summary"):
        lines.append(f"Summary       : {rev['summary']}")

    checks = rev.get("contract_checks") or {}
    lines.append(
        "Checks        : "
        f"owned_files_only={checks.get('owned_files_only')}  "
        f"policy_checks_ok={checks.get('policy_checks_ok')}  "
        f"code_quality_ok={checks.get('code_quality_ok')}"
    )

    tests = rev.get("tests_run") or []
    if tests:
        lines.append("\nIndependent Verification Commands Run by Blind Reviewer:")
        for t in tests:
            mark = "PASS" if t.get("passed") else "FAIL"
            lines.append(f"  [{mark}] {t.get('cmd', '')}")
            if t.get("detail"):
                lines.append(f"         {t['detail']}")

    findings = rev.get("findings") or []
    if findings:
        lines.append(f"\nFindings ({len(findings)}):")
        for idx, f in enumerate(findings, 1):
            sev = str(f.get("severity", "medium")).upper()
            loc = f"{f.get('file', '?')}:{f.get('line', 0)}"
            lines.append(f"  {idx}. [{sev}] {loc}")
            lines.append(f"     Issue: {f.get('issue', '')}")
            if f.get("suggested_fix"):
                lines.append(f"     Fix  : {f.get('suggested_fix', '')}")
    else:
        lines.append("\nFindings: None — clean pass.")

    if rev.get("raw_excerpt"):
        lines.append("\nRaw Excerpt:\n" + rev["raw_excerpt"])

    return "\n".join(lines)


def format_task_detail(task: dict[str, Any]) -> str:
    """Format the full, untruncated details of a task for the Inspector `5:task` tab."""
    w_meta = task["worker_runner"]
    if task.get("worker_model"):
        w_meta += f" ({task['worker_model']})"
    if task.get("worker_effort"):
        w_meta += f" [effort={task['worker_effort']}]"

    r_meta = task["reviewer_runner"]
    if task.get("reviewer_model"):
        r_meta += f" ({task['reviewer_model']})"
    if task.get("reviewer_effort"):
        r_meta += f" [effort={task['reviewer_effort']}]"

    lines: list[str] = [
        f"Task #{task['id']} [{task['status'].upper()}]  (Cycle {task.get('cycle', 1)})",
        f"Title    : {task['title']}",
        f"Worker   : {w_meta}",
        f"Reviewer : {r_meta}",
        f"Suggest  : {task.get('suggested_runner', '?')}"
        + (f" — {task['suggestion_reason']}" if task.get("suggestion_reason") else ""),
    ]
    if task.get("commit_sha"):
        lines.append(f"Commit   : {task['commit_sha']}")
    if task.get("created_at") or task.get("updated_at"):
        lines.append(
            f"Updated  : {task.get('updated_at', '')}  (created {task.get('created_at', '')})"
        )

    lines.append("─" * 72)

    lines.append("Specification:")
    lines.append(task.get("description") or "(none)")

    lines.append("\nAcceptance Criteria:")
    lines.append(task.get("acceptance_criteria") or "(not specified)")

    files = task.get("owned_files") or []
    lines.append(f"\nOwned Files ({len(files)}):")
    if files:
        for f in files:
            lines.append(f"  - {f}")
    else:
        lines.append("  (unspecified)")

    lines.append("\nVerification Command:")
    lines.append(f"  {task.get('verify_cmd') or '(project default)'}")

    if task.get("worker_duration_s") or task.get("reviewer_duration_s"):
        wt = task.get("worker_tokens") or {}
        rt = task.get("reviewer_tokens") or {}
        wt_tot = wt.get("total_tokens") or wt.get("totalTokens") or "-"
        rt_tot = rt.get("total_tokens") or rt.get("totalTokens") or "-"
        lines.append("\nExecution Telemetry:")
        lines.append(
            f"  Worker: {task.get('worker_duration_s', 0.0):.1f}s (tokens={wt_tot})  |  "
            f"Reviewer: {task.get('reviewer_duration_s', 0.0):.1f}s (tokens={rt_tot})"
        )

    rev = task.get("last_review") or {}
    if rev.get("verdict"):
        lines.append(
            f"\nLatest Blind Review: {rev['verdict']} — {rev.get('summary') or '(no summary)'}"
        )

    if task.get("last_error"):
        lines.append(f"\nLast Error:\n{task['last_error']}")

    return "\n".join(lines)
