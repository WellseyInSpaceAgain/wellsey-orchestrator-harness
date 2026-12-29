"""Standalone OpenRouter credits/key/activity fetcher (stdlib only, never raises)."""
from __future__ import annotations

import json
import os
import pathlib
import threading
import time
import urllib.request
from typing import Any

BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_TTL = 60.0

_lock = threading.Lock()
_cache: dict[str, Any] | None = None
_cached_at: float = 0.0


def _resolve_key(repo_root: pathlib.Path | None = None) -> str | None:
    """Resolve OpenRouter API key from env or optional local JSON config files."""
    key = os.environ.get("OPENROUTER_API_KEY")
    if key and key.strip():
        return key.strip()

    candidates: list[pathlib.Path] = []
    if repo_root is not None:
        candidates.append(pathlib.Path(repo_root) / "config.local.json")
    candidates.append(pathlib.Path.cwd() / "config.local.json")
    candidates.append(pathlib.Path.home() / ".config" / "orchestrator" / "config.json")

    for path in candidates:
        try:
            cfg = json.loads(path.read_text(encoding="utf-8"))
            found = (cfg.get("openrouter_api_key") or "").strip()
            if found:
                return found
        except (OSError, json.JSONDecodeError, AttributeError):
            continue
    return None


def _get_json(key: str, path: str) -> dict[str, Any]:
    req = urllib.request.Request(BASE_URL + path, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _num(v: Any) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _aggregate(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sum per-day per-model activity rows, sorted by date."""
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for r in rows:
        date = str(r.get("date") or "")
        model = str(r.get("model") or "")
        g = grouped.setdefault(
            (date, model),
            {
                "date": date,
                "model": model,
                "usage": 0.0,
                "requests": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
            },
        )
        g["usage"] += _num(r.get("usage"))
        g["requests"] += int(_num(r.get("requests")))
        g["prompt_tokens"] += int(_num(r.get("prompt_tokens")))
        g["completion_tokens"] += int(_num(r.get("completion_tokens")))
    return [grouped[k] for k in sorted(grouped)]


def _fetch_all(key: str) -> dict[str, Any]:
    credits = _get_json(key, "/credits").get("data") or {}
    keyinfo = _get_json(key, "/auth/key").get("data") or {}
    total_credits = _num(credits.get("total_credits"))
    total_usage = _num(credits.get("total_usage"))
    try:
        rows = _get_json(key, "/activity").get("data") or []
    except Exception:
        rows = []  # /activity requires a management key; credits/key are best-effort
    return {
        "configured": True,
        "credits": {
            "total_credits": total_credits,
            "total_usage": total_usage,
            "remaining": total_credits - total_usage,
        },
        "key": keyinfo,
        "activity": _aggregate(rows),
        "fetched_at": time.time(),
    }


def snapshot(
    repo_root: pathlib.Path | None = None,
    force: bool = False,
    ttl_s: float = DEFAULT_TTL,
) -> dict[str, Any]:
    """Cached (thread-safe) OpenRouter snapshot. No key -> {'configured': False}."""
    global _cache, _cached_at
    key = _resolve_key(repo_root=repo_root)
    if not key:
        return {"configured": False}
    with _lock:
        if not force and _cache is not None and (time.monotonic() - _cached_at) < ttl_s:
            return _cache
        try:
            data = _fetch_all(key)
        except Exception as exc:
            data = {"configured": True, "error": str(exc)}
        _cache = data
        _cached_at = time.monotonic()
        return data
