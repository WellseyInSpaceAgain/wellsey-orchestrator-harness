"""OpenRouter usage poller + combined UsageHub for Google AI Plan & OpenRouter."""
from __future__ import annotations

import pathlib
import threading
import time
from typing import Any, Callable

from orchestrator.config import (
    GOOGLE_AI_GUARD_FRACTION,
    GOOGLE_AI_WARN_FRACTION,
    OPENROUTER_GUARD_USD,
    OPENROUTER_WARN_USD,
    USAGE_POLL_SECONDS,
)
from orchestrator.usage import openrouter as or_client
from orchestrator.usage.google_ai import GoogleAIUsagePoller

SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def make_sparkline(values: list[float], width: int = 14) -> str:
    """Render a compact Unicode sparkline for recent daily usage values."""
    if not values:
        return "─" * min(width, 7)
    tail = values[-width:]
    hi = max(tail)
    if hi <= 0:
        return SPARK_BLOCKS[0] * len(tail)
    chars = []
    for v in tail:
        idx = int(round((max(0.0, v) / hi) * (len(SPARK_BLOCKS) - 1)))
        chars.append(SPARK_BLOCKS[max(0, min(len(SPARK_BLOCKS) - 1, idx))])
    return "".join(chars)


def summarize_openrouter(
    raw: dict[str, Any],
    warn_usd: float = OPENROUTER_WARN_USD,
    guard_usd: float = OPENROUTER_GUARD_USD,
) -> dict[str, Any]:
    """Enrich an OpenRouter snapshot with sparkline, top models, and guard level."""
    out = dict(raw)
    if not raw.get("configured") or raw.get("error"):
        out.setdefault("guard", "unknown")
        out.setdefault("sparkline", "")
        out.setdefault("top_models", [])
        return out

    credits = raw.get("credits") or {}
    remaining = float(credits.get("remaining") or 0.0)
    guard = "ok"
    if remaining <= guard_usd:
        guard = "guard"
    elif remaining <= warn_usd:
        guard = "warn"

    activity = raw.get("activity") or []
    by_day: dict[str, float] = {}
    by_model: dict[str, dict[str, Any]] = {}
    for row in activity:
        d = str(row.get("date") or "")
        u = float(row.get("usage") or 0.0)
        if d:
            by_day[d] = by_day.get(d, 0.0) + u
        m = str(row.get("model") or "unknown")
        agg = by_model.setdefault(
            m,
            {"model": m, "usage": 0.0, "requests": 0, "prompt_tokens": 0, "completion_tokens": 0},
        )
        agg["usage"] += u
        agg["requests"] += int(row.get("requests") or 0)
        agg["prompt_tokens"] += int(row.get("prompt_tokens") or 0)
        agg["completion_tokens"] += int(row.get("completion_tokens") or 0)

    daily_vals = [by_day[k] for k in sorted(by_day)]
    top_models = sorted(by_model.values(), key=lambda r: r["usage"], reverse=True)[:8]

    out["guard"] = guard
    out["sparkline"] = make_sparkline(daily_vals, width=14)
    out["daily_points"] = len(daily_vals)
    out["top_models"] = top_models
    return out


class OpenRouterUsagePoller:
    """Thread-safe poller over standalone `orchestrator.usage.openrouter`."""

    def __init__(
        self,
        store=None,
        repo_root: pathlib.Path | None = None,
        ttl_s: float = USAGE_POLL_SECONDS,
        warn_usd: float = OPENROUTER_WARN_USD,
        guard_usd: float = OPENROUTER_GUARD_USD,
    ):
        self._store = store
        self._repo_root = repo_root
        self._ttl_s = ttl_s
        self._warn_usd = warn_usd
        self._guard_usd = guard_usd
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = {"configured": False, "loading": True, "guard": "unknown"}
        self._cached_at: float = 0.0

    def get_cached(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._cache)

    def refresh(self, force: bool = False) -> dict[str, Any]:
        with self._lock:
            if not force and self._cached_at > 0 and (time.monotonic() - self._cached_at) < self._ttl_s:
                return dict(self._cache)
        raw = or_client.snapshot(repo_root=self._repo_root, force=force, ttl_s=self._ttl_s)
        snap = summarize_openrouter(raw, warn_usd=self._warn_usd, guard_usd=self._guard_usd)
        if snap.get("configured") and not snap.get("error") and self._store is not None:
            try:
                self._store.record_usage(
                    "openrouter",
                    {
                        "credits": snap.get("credits"),
                        "fetched_at": snap.get("fetched_at", time.time()),
                    },
                )
            except Exception:
                pass
        with self._lock:
            self._cache = snap
            self._cached_at = time.monotonic()
            return dict(self._cache)


class UsageHub:
    """Background poller coordinating both Google AI Plan and OpenRouter usage."""

    def __init__(
        self,
        store=None,
        config=None,
        poll_interval_s: float | None = None,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ):
        interval = (
            poll_interval_s
            if poll_interval_s is not None
            else (config.usage_poll_seconds if config else USAGE_POLL_SECONDS)
        )
        self.google_ai = GoogleAIUsagePoller(
            store=store,
            ttl_s=interval,
            warn_fraction=config.google_ai_warn_fraction if config else GOOGLE_AI_WARN_FRACTION,
            guard_fraction=config.google_ai_guard_fraction if config else GOOGLE_AI_GUARD_FRACTION,
        )
        self.openrouter = OpenRouterUsagePoller(
            store=store,
            repo_root=config.repo_root if config else None,
            ttl_s=interval,
            warn_usd=config.openrouter_warn_usd if config else OPENROUTER_WARN_USD,
            guard_usd=config.openrouter_guard_usd if config else OPENROUTER_GUARD_USD,
        )
        self._interval = interval
        self._on_update = on_update
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def snapshot(self) -> dict[str, Any]:
        return {
            "google_ai": self.google_ai.get_cached(),
            "openrouter": self.openrouter.get_cached(),
        }

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="UsageHub", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def trigger_refresh(self, provider: str = "all") -> None:
        """Schedule an immediate non-blocking refresh (e.g. after an agy/omp turn)."""

        def _run() -> None:
            if provider in ("all", "google_ai"):
                self.google_ai.refresh(force=True)
            if provider in ("all", "openrouter"):
                self.openrouter.refresh(force=True)
            if self._on_update:
                try:
                    self._on_update(self.snapshot())
                except Exception:
                    pass

        threading.Thread(target=_run, name=f"UsageRefresh-{provider}", daemon=True).start()

    def _loop(self) -> None:
        first = True
        while not self._stop.is_set():
            self.google_ai.refresh(force=first)
            self.openrouter.refresh(force=first)
            first = False
            if self._on_update:
                try:
                    self._on_update(self.snapshot())
                except Exception:
                    pass
            self._wake.wait(self._interval)
            self._wake.clear()
