"""Formatting for the 2-line Google AI + OpenRouter telemetry header and Usage Detail modal."""
from __future__ import annotations

from typing import Any

from orchestrator.config import (
    GOOGLE_AI_GUARD_FRACTION,
    GOOGLE_AI_WARN_FRACTION,
    OPENROUTER_GUARD_USD,
    OPENROUTER_WARN_USD,
    HarnessConfig,
)


def progress_bar(fraction: float | None, width: int = 10) -> str:
    if fraction is None:
        return "░" * width
    f = max(0.0, min(1.0, float(fraction)))
    filled = int(round(f * width))
    return "█" * filled + "░" * (width - filled)


def frac_style(
    fraction: float | None,
    warn_fraction: float = GOOGLE_AI_WARN_FRACTION,
    guard_fraction: float = GOOGLE_AI_GUARD_FRACTION,
) -> str:
    if fraction is None:
        return "class:dim"
    if fraction <= guard_fraction:
        return "class:err"
    if fraction <= warn_fraction:
        return "class:warn"
    return "class:ok"


def _fmt_bucket_short(
    label: str,
    bucket: dict[str, Any] | None,
    warn_fraction: float = GOOGLE_AI_WARN_FRACTION,
    guard_fraction: float = GOOGLE_AI_GUARD_FRACTION,
) -> list[tuple[str, str]]:
    if not bucket:
        return [("class:dim", f"{label} --")]
    frac = bucket.get("remaining_fraction")
    pct = bucket.get("remaining_pct")
    reset_in = bucket.get("reset_in") or ""
    st = frac_style(frac, warn_fraction=warn_fraction, guard_fraction=guard_fraction)
    bar = progress_bar(frac, width=8)
    pct_s = f"{pct:.0f}%" if pct is not None else "?"
    rst = f"({reset_in})" if reset_in else ""
    return [
        ("class:hdr.label", f"{label} "),
        (st, f"[{bar}] {pct_s}"),
        ("class:dim", f" {rst}".rstrip()),
    ]


def render_header_fragments(
    usage_snap: dict[str, Any],
    session: dict[str, Any] | None,
    git_state: dict[str, Any],
    busy_orch: bool = False,
    active_workers: int = 0,
    config: HarnessConfig | None = None,
) -> list[tuple[str, str]]:
    """Return prompt_toolkit formatted text tuples for the 2-line persistent top header."""
    g = usage_snap.get("google_ai") or {}
    o = usage_snap.get("openrouter") or {}

    g_warn = config.google_ai_warn_fraction if config else GOOGLE_AI_WARN_FRACTION
    g_guard = config.google_ai_guard_fraction if config else GOOGLE_AI_GUARD_FRACTION
    o_warn = config.openrouter_warn_usd if config else OPENROUTER_WARN_USD
    o_guard = config.openrouter_guard_usd if config else OPENROUTER_GUARD_USD

    frags: list[tuple[str, str]] = []

    # -- Line 1: Google AI Plan Usage --
    frags.append(("class:hdr.brand", " Google AI "))
    frags.append(("class:sep", "│ "))
    if g.get("loading"):
        frags.append(("class:dim", "fetching agy usage..."))
    elif g.get("ok"):
        frags.extend(_fmt_bucket_short("Gem 5h", g.get("gemini_5h"), g_warn, g_guard))
        frags.append(("class:sep", " │ "))
        frags.extend(_fmt_bucket_short("Gem Wk", g.get("gemini_weekly"), g_warn, g_guard))
        tp5 = g.get("third_party_5h")
        if tp5 and tp5.get("remaining_pct") is not None:
            frags.append(("class:sep", " │ "))
            frags.append(("class:hdr.label", "3P 5h "))
            frags.append(
                (
                    frac_style(tp5.get("remaining_fraction"), g_warn, g_guard),
                    f"{tp5['remaining_pct']:.0f}%",
                )
            )
        burn = g.get("burn_5h_pct_per_hr")
        if burn is not None:
            frags.append(("class:sep", " │ "))
            frags.append(("class:dim", f"Burn -{burn:.1f}%/h"))
        if g.get("guard") == "guard":
            frags.append(("class:err", " [LOW QUOTA!]"))
        elif g.get("guard") == "warn":
            frags.append(("class:warn", " [WARN]"))
        if g.get("stale"):
            frags.append(("class:warn", " (stale)"))
    else:
        err = str(g.get("error") or "unavailable")[:60]
        frags.append(("class:err", f"agy usage unavailable: {err}"))

    frags.append(("", "\n"))

    # -- Line 2: OpenRouter Usage + Orchestrator / Repo Status --
    frags.append(("class:hdr.brand2", " OpenRouter"))
    frags.append(("class:sep", "│ "))
    if o.get("loading"):
        frags.append(("class:dim", "fetching credits..."))
    elif o.get("configured") and not o.get("error"):
        cred = o.get("credits") or {}
        rem = float(cred.get("remaining") or 0.0)
        tot = float(cred.get("total_credits") or 0.0)
        used = float(cred.get("total_usage") or 0.0)
        ost = (
            "class:err"
            if rem <= o_guard
            else ("class:warn" if rem <= o_warn else "class:ok")
        )
        frags.append((ost, f"Rem ${rem:.2f}"))
        frags.append(("class:dim", f"/${tot:.2f} (Used ${used:.2f})"))
        spark = o.get("sparkline") or ""
        if spark:
            frags.append(("class:sep", " │ "))
            frags.append(("class:hdr.label", "30d "))
            frags.append(("class:accent", spark))
    elif o.get("configured") and o.get("error"):
        frags.append(("class:err", f"error: {str(o['error'])[:36]}"))
    else:
        frags.append(("class:dim", "not configured"))

    # Session & Repo metadata
    frags.append(("class:sep", " │ "))
    if session:
        eng = session.get("orchestrator_engine", "?")
        mod = session.get("orchestrator_model") or "default"
        auto_r = "ON" if session.get("auto_review", 1) else "OFF"
        spin = " *" if busy_orch else ""
        frags.append(("class:hdr.label", "Orch: "))
        frags.append(("class:accent", f"{eng}({mod}){spin}"))
        frags.append(("class:sep", " │ "))
        frags.append(("class:hdr.label", "Stg2: "))
        frags.append(("class:ok" if auto_r == "ON" else "class:warn", f"Auto-{auto_r}"))
    if active_workers:
        frags.append(("class:sep", " │ "))
        frags.append(("class:warn", f"Active:{active_workers}"))
    if config and config.reference_dirs:
        frags.append(("class:sep", " │ "))
        n_ok = len(config.existing_reference_dirs)
        n_tot = len(config.reference_dirs)
        frags.append(
            ("class:ok" if n_ok == n_tot else "class:warn", f"Refs:{n_ok}/{n_tot}")
        )
    frags.append(("class:sep", " │ "))
    proj = config.project_name if config else "repo"
    head = git_state.get("head", "?")
    dirty = git_state.get("dirty_count", 0)
    frags.append(("class:dim", f"{proj}@{head}" + (f" ({dirty}m)" if dirty else "")))

    return frags


def render_usage_plain(usage_snap: dict[str, Any], tasks: list[dict[str, Any]] | None = None) -> str:
    """Render detailed multi-line plain text summary for the Usage Modal and `--usage-only` CLI."""
    g = usage_snap.get("google_ai") or {}
    o = usage_snap.get("openrouter") or {}
    lines: list[str] = []

    lines.append("═══ GOOGLE AI PLAN USAGE (via `agy usage --json`) ═══")
    if g.get("ok"):
        lines.append(f"  Fetched: {g.get('fetched_iso', '')}  |  Guard: {str(g.get('guard', 'ok')).upper()}")
        if g.get("burn_5h_pct_per_hr") is not None or g.get("burn_weekly_pct_per_hr") is not None:
            b5 = g.get("burn_5h_pct_per_hr")
            bw = g.get("burn_weekly_pct_per_hr")
            lines.append(
                f"  Burn Rate: 5h={f'-{b5:.2f}%/hr' if b5 is not None else '--'}  "
                f"weekly={f'-{bw:.2f}%/hr' if bw is not None else '--'}"
            )
        for grp in g.get("groups") or []:
            lines.append(f"\n  [{grp['name']}]")
            if grp.get("description"):
                lines.append(f"    {grp['description']}")
            for b in grp.get("buckets") or []:
                bar = progress_bar(b.get("remaining_fraction"), width=18)
                pct = f"{b['remaining_pct']:5.1f}%" if b.get("remaining_pct") is not None else "    ?%"
                rst = f"  resets in {b['reset_in']} ({b['reset_time']})" if b.get("reset_time") else ""
                lines.append(f"    {b['name']:<26} [{bar}] {pct}{rst}")
                if b.get("description"):
                    lines.append(f"      {b['description']}")
        if g.get("credits"):
            lines.append(f"\n  AI Credits: {g['credits']}")
    else:
        lines.append(f"  Unavailable: {g.get('error', 'loading...')}")

    lines.append("\n═══ OPENROUTER USAGE (for `omp`) ═══")
    if o.get("configured") and not o.get("error"):
        cred = o.get("credits") or {}
        key = o.get("key") or {}
        rem = float(cred.get("remaining") or 0.0)
        tot = float(cred.get("total_credits") or 0.0)
        used = float(cred.get("total_usage") or 0.0)
        used_frac = (used / tot) if tot > 0 else 0.0
        rem_frac = max(0.0, 1.0 - used_frac) if tot > 0 else 0.0
        lines.append(
            f"  Remaining: ${rem:.4f} / ${tot:.2f}  (Used: ${used:.4f})  [{progress_bar(rem_frac, 16)}]"
        )
        if key:
            lbl = key.get("label") or "(unnamed)"
            lim = key.get("limit")
            k_used = key.get("usage")
            lines.append(
                f"  Key: {lbl}  |  Key Usage: ${float(k_used or 0):.4f}  |  "
                f"Key Limit: {f'${float(lim):.2f}' if lim is not None else 'none'}"
            )
        if o.get("sparkline"):
            lines.append(f"  30-Day Activity ({o.get('daily_points', 0)} active days): {o['sparkline']}")
        top = o.get("top_models") or []
        if top:
            lines.append("\n  Top Models (30d):")
            for m in top:
                lines.append(
                    f"    {m['model']:<42} ${m['usage']:7.4f}  "
                    f"reqs={m['requests']:<5} in={m['prompt_tokens']} out={m['completion_tokens']}"
                )
        else:
            lines.append("  30-Day per-model activity: (requires OpenRouter management key)")
    elif o.get("configured") and o.get("error"):
        lines.append(f"  Error: {o['error']}")
    else:
        lines.append("  Not configured (set OPENROUTER_API_KEY or config.local.json).")

    if tasks:
        lines.append("\n═══ SESSION TASK TELEMETRY ═══")
        for t in tasks:
            wt = t.get("worker_tokens") or {}
            rt = t.get("reviewer_tokens") or {}
            wt_tot = wt.get("total_tokens") or wt.get("totalTokens") or "-"
            rt_tot = rt.get("total_tokens") or rt.get("totalTokens") or "-"
            lines.append(
                f"  #{t['id']:<2} [{t['status']:<13}] {t['title'][:36]:<36} "
                f"W:{t['worker_runner']}({t['worker_duration_s']:.1f}s,tok={wt_tot}) "
                f"R:{t['reviewer_runner']}({t['reviewer_duration_s']:.1f}s,tok={rt_tot})"
            )

    return "\n".join(lines)
