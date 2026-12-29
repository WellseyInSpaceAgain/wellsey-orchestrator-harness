"""Google AI Plan Usage poller via `agy usage --json` + burn-rate & quota guard."""
from __future__ import annotations

import datetime
import json
import subprocess
import threading
import time
from typing import Any

from orchestrator.config import (
    DEFAULT_AGY_MODELS,
    GOOGLE_AI_GUARD_FRACTION,
    GOOGLE_AI_WARN_FRACTION,
    USAGE_POLL_SECONDS,
    resolve_binary,
)


def parse_iso_utc(ts: str | None) -> datetime.datetime | None:
    if not ts:
        return None
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


def format_countdown(reset_time: str | None, now: datetime.datetime | None = None) -> str:
    dt = parse_iso_utc(reset_time)
    if dt is None:
        return ""
    cur = now or datetime.datetime.now(datetime.timezone.utc)
    delta = int((dt - cur).total_seconds())
    if delta <= 0:
        return "now"
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days}d{hours}h"
    if hours > 0:
        return f"{hours}h{mins:02d}m"
    return f"{mins}m"


def _extract_json_blob(raw: str) -> dict[str, Any]:
    """Extract the JSON object from `agy usage --json` stdout (tolerating any log noise)."""
    text = raw.strip()
    if not text:
        raise ValueError("Empty output from `agy usage --json`")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                return json.loads(s)
        i = text.find("{")
        j = text.rfind("}")
        if i >= 0 and j > i:
            return json.loads(text[i : j + 1])
        raise


def parse_agy_usage_payload(
    payload: dict[str, Any],
    now: datetime.datetime | None = None,
    warn_fraction: float = GOOGLE_AI_WARN_FRACTION,
    guard_fraction: float = GOOGLE_AI_GUARD_FRACTION,
) -> dict[str, Any]:
    """Normalize `agy usage --json` payload into a clean display & guard dict."""
    cur = now or datetime.datetime.now(datetime.timezone.utc)
    cmd_data = (payload.get("command") or {}).get("data") or {}
    raw_groups = cmd_data.get("groups") or []
    groups: list[dict[str, Any]] = []

    for g in raw_groups:
        buckets: list[dict[str, Any]] = []
        for b in g.get("buckets") or []:
            frac = b.get("remaining_fraction")
            try:
                frac_f = max(0.0, min(1.0, float(frac))) if frac is not None else None
            except (TypeError, ValueError):
                frac_f = None
            reset_time = b.get("reset_time") or ""
            buckets.append(
                {
                    "id": str(b.get("id") or ""),
                    "name": str(b.get("name") or ""),
                    "window": str(b.get("window") or ""),
                    "description": str(b.get("description") or ""),
                    "remaining_fraction": frac_f,
                    "remaining_pct": round(frac_f * 100.0, 1) if frac_f is not None else None,
                    "reset_time": reset_time,
                    "reset_in": format_countdown(reset_time, cur),
                }
            )
        groups.append(
            {
                "name": str(g.get("name") or "Unknown"),
                "description": str(g.get("description") or ""),
                "buckets": buckets,
            }
        )

    if not groups and isinstance(payload.get("response"), str):
        by_group: dict[str, list[dict[str, Any]]] = {}
        for line in payload["response"].splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                gname, bname, pct_s = parts[0].strip(), parts[1].strip(), parts[2].strip().rstrip("%")
                reset = parts[3].strip() if len(parts) >= 4 else ""
                try:
                    frac_f = max(0.0, min(1.0, float(pct_s) / 100.0))
                except ValueError:
                    frac_f = None
                win = (
                    "5h"
                    if "five" in bname.lower() or "5h" in bname.lower()
                    else ("weekly" if "week" in bname.lower() else "")
                )
                by_group.setdefault(gname, []).append(
                    {
                        "id": f"{gname.lower()}-{win}",
                        "name": bname,
                        "window": win,
                        "description": "",
                        "remaining_fraction": frac_f,
                        "remaining_pct": round(frac_f * 100.0, 1) if frac_f is not None else None,
                        "reset_time": reset,
                        "reset_in": format_countdown(reset, cur),
                    }
                )
        for gname, buckets in by_group.items():
            groups.append({"name": gname, "description": "", "buckets": buckets})

    gemini_5h = None
    gemini_weekly = None
    third_party_5h = None
    third_party_weekly = None
    for g in groups:
        gl = g["name"].lower()
        for b in g["buckets"]:
            win = b["window"].lower()
            if "gemini" in gl:
                if win in ("5h", "five_hour"):
                    gemini_5h = b
                elif win == "weekly":
                    gemini_weekly = b
            else:
                if win in ("5h", "five_hour"):
                    third_party_5h = b
                elif win == "weekly":
                    third_party_weekly = b

    fracs = [
        b["remaining_fraction"]
        for b in (gemini_5h, gemini_weekly)
        if b and b["remaining_fraction"] is not None
    ]
    min_frac = min(fracs) if fracs else None
    guard = "ok"
    if min_frac is not None:
        if min_frac <= guard_fraction:
            guard = "guard"
        elif min_frac <= warn_fraction:
            guard = "warn"

    return {
        "ok": True,
        "status": str(payload.get("status") or "SUCCESS"),
        "description": str(cmd_data.get("description") or ""),
        "groups": groups,
        "gemini_5h": gemini_5h,
        "gemini_weekly": gemini_weekly,
        "third_party_5h": third_party_5h,
        "third_party_weekly": third_party_weekly,
        "credits": cmd_data.get("credits"),
        "guard": guard,
        "min_gemini_fraction": min_frac,
        "fetched_at": time.time(),
        "fetched_iso": cur.isoformat(timespec="seconds"),
    }


def compute_burn_rate_pct_per_hr(
    samples: list[dict[str, Any]], bucket_key: str = "gemini_5h"
) -> float | None:
    """Estimate consumption rate (percentage points / hour, positive = burning quota)."""
    points: list[tuple[float, float]] = []
    for s in samples:
        snap = s.get("snapshot") or {}
        b = snap.get(bucket_key)
        ts = snap.get("fetched_at")
        if b and b.get("remaining_fraction") is not None and isinstance(ts, (int, float)):
            points.append((float(ts), float(b["remaining_fraction"]) * 100.0))
    if len(points) < 2:
        return None
    t1, v1 = points[-1]
    for t0, v0 in reversed(points[:-1]):
        if v1 > v0 + 1.0:
            break
        dt_hr = (t1 - t0) / 3600.0
        if dt_hr >= (2.0 / 60.0):
            return round(max(0.0, (v0 - v1) / dt_hr), 2)
    return None


def fetch_google_ai_usage(
    timeout_s: int = 20,
    warn_fraction: float = GOOGLE_AI_WARN_FRACTION,
    guard_fraction: float = GOOGLE_AI_GUARD_FRACTION,
) -> dict[str, Any]:
    """Invoke `agy usage --json` once and return normalized snapshot (never raises)."""
    agy = resolve_binary("agy")
    try:
        proc = subprocess.run(
            [agy, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
            return {"ok": False, "error": err[-400:], "fetched_at": time.time(), "guard": "unknown"}
        payload = _extract_json_blob(proc.stdout)
        return parse_agy_usage_payload(
            payload, warn_fraction=warn_fraction, guard_fraction=guard_fraction
        )
    except Exception as exc:
        return {"ok": False, "error": str(exc), "fetched_at": time.time(), "guard": "unknown"}


def fetch_agy_models(timeout_s: int = 15) -> list[tuple[str, str]]:
    """Fetch available models from `agy models` (falls back to DEFAULT_AGY_MODELS)."""
    agy = resolve_binary("agy")
    try:
        proc = subprocess.run(
            [agy, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        if proc.returncode != 0:
            return list(DEFAULT_AGY_MODELS)
        out: list[tuple[str, str]] = []
        for line in proc.stdout.splitlines():
            if "\t" in line:
                mid, label = line.split("\t", 1)
                mid, label = mid.strip(), label.strip()
                if mid and label:
                    out.append((mid, label))
        return out or list(DEFAULT_AGY_MODELS)
    except Exception:
        return list(DEFAULT_AGY_MODELS)


class GoogleAIUsagePoller:
    """Thread-safe cached poller for Google AI Plan usage."""

    def __init__(
        self,
        store=None,
        ttl_s: float = USAGE_POLL_SECONDS,
        warn_fraction: float = GOOGLE_AI_WARN_FRACTION,
        guard_fraction: float = GOOGLE_AI_GUARD_FRACTION,
    ):
        self._store = store
        self._ttl_s = ttl_s
        self._warn_fraction = warn_fraction
        self._guard_fraction = guard_fraction
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {"ok": False, "loading": True, "guard": "unknown"}
        self._cached_at: float = 0.0

    def get_cached(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._cache)

    def refresh(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force and self._cached_at > 0 and (time.monotonic() - self._cached_at) < self._ttl_s:
                return dict(self._cache)
        snap = fetch_google_ai_usage(
            warn_fraction=self._warn_fraction,
            guard_fraction=self._guard_fraction,
        )
        if snap.get("ok") and self._store is not None:
            try:
                self._store.record_usage("google_ai", snap)
                samples = self._store.recent_usage("google_ai", limit=40)
                snap["burn_5h_pct_per_hr"] = compute_burn_rate_pct_per_hr(samples, "gemini_5h")
                snap["burn_weekly_pct_per_hr"] = compute_burn_rate_pct_per_hr(samples, "gemini_weekly")
            except Exception:
                pass
        with self._lock:
            if not snap.get("ok") and self._cache.get("ok"):
                merged = dict(self._cache)
                merged["stale"] = True
                merged["last_error"] = snap.get("error", "")
                self._cache = merged
            else:
                self._cache = snap
            self._cached_at = time.monotonic()
            return dict(self._cache)
