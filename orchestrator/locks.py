"""File-ownership lock manager and out-of-slice git change auditor."""
from __future__ import annotations

import fnmatch
import pathlib
import subprocess
from typing import Any

ACTIVE_LOCK_STATUSES = ("working", "reviewing")

# Standard runtime, cache, and build paths ignored when auditing worker edits
DEFAULT_IGNORED_PREFIXES = (
    ".orchestrator/",
    "logs/",
    "__pycache__/",
    ".git/",
    ".pytest_cache/",
    ".mypy_cache/",
    ".ruff_cache/",
    ".venv/",
    "venv/",
    "node_modules/",
    "dist/",
    "build/",
)


def norm_path(path: str) -> str:
    """Normalize repo-relative path to lowercase POSIX form (cross-platform conservative)."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.rstrip("/").lower()


def patterns_overlap(a: str, b: str) -> bool:
    """Return True if two repo-relative paths or glob patterns can match the same file."""
    na, nb = norm_path(a), norm_path(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    if fnmatch.fnmatch(na, nb) or fnmatch.fnmatch(nb, na):
        return True
    base_a = na.rstrip("*").rstrip("/")
    base_b = nb.rstrip("*").rstrip("/")
    if "*" in na and base_a and (nb == base_a or nb.startswith(base_a + "/")):
        return True
    if "*" in nb and base_b and (na == base_b or na.startswith(base_b + "/")):
        return True
    if nb.startswith(na + "/") or na.startswith(nb + "/"):
        return True
    return False


def matches_owned(file_path: str, owned_files: list[str]) -> bool:
    nf = norm_path(file_path)
    return any(patterns_overlap(nf, pat) for pat in owned_files)


def is_ignored_runtime_path(
    file_path: str,
    extra_prefixes: list[str] | tuple[str, ...] | None = None,
) -> bool:
    nf = norm_path(file_path)
    prefixes = list(DEFAULT_IGNORED_PREFIXES)
    for ep in extra_prefixes or []:
        np = norm_path(ep)
        if np:
            prefixes.append(np if np.endswith("/") else np + "/")
    if any(nf.startswith(pref) or nf == pref.rstrip("/") for pref in prefixes):
        return True
    if "/__pycache__/" in nf or nf.endswith(".pyc") or nf.endswith(".pyo"):
        return True
    return False


def find_lock_conflicts(
    candidate_files: list[str],
    tasks: list[dict[str, Any]],
    exclude_task_id: int | None = None,
) -> list[dict[str, Any]]:
    """Check if candidate_files overlap any currently active task's owned_files."""
    conflicts: list[dict[str, Any]] = []
    for t in tasks:
        if exclude_task_id is not None and t["id"] == exclude_task_id:
            continue
        if t.get("status") not in ACTIVE_LOCK_STATUSES:
            continue
        other_files = t.get("owned_files") or []
        for cf in candidate_files:
            for of in other_files:
                if patterns_overlap(cf, of):
                    conflicts.append(
                        {
                            "task_id": t["id"],
                            "task_title": t.get("title", ""),
                            "status": t.get("status", ""),
                            "requested": cf,
                            "held_by": of,
                        }
                    )
    return conflicts


def git_status_files(repo_root: pathlib.Path) -> dict[str, str]:
    """Return {repo_rel_posix_path: porcelain_xy} for modified/untracked files."""
    proc = subprocess.run(
        ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-uall"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        xy = line[:2]
        raw = line[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1].strip()
        raw = raw.strip('"').replace("\\", "/")
        out[raw] = xy
    return out


def git_diff_text(
    repo_root: pathlib.Path,
    paths: list[str] | None = None,
    max_chars: int = 120_000,
    extra_ignored_prefixes: list[str] | None = None,
) -> str:
    """Return combined tracked git diff + synthetic diff for untracked files."""
    cmd = ["git", "-C", str(repo_root), "diff", "HEAD", "--"]
    if paths:
        cmd.extend(paths)
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    parts: list[str] = []
    if proc.stdout:
        parts.append(proc.stdout)

    status = git_status_files(repo_root)
    for rel, xy in sorted(status.items()):
        if xy != "??" or is_ignored_runtime_path(rel, extra_ignored_prefixes):
            continue
        if paths and not matches_owned(rel, paths):
            continue
        full = repo_root / rel
        if not full.is_file():
            continue
        try:
            body = full.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = body.splitlines()
        preview = "\n".join("+" + ln for ln in lines[:400])
        if len(lines) > 400:
            preview += f"\n+... ({len(lines) - 400} more lines truncated)"
        parts.append(
            f"diff --git a/{rel} b/{rel}\nnew file\n--- /dev/null\n+++ b/{rel}\n{preview}\n"
        )

    combined = "\n".join(parts)
    if len(combined) > max_chars:
        combined = combined[:max_chars] + f"\n... [diff truncated at {max_chars} chars]"
    return combined


def audit_changes(
    repo_root: pathlib.Path,
    owned_files: list[str],
    baseline_status: dict[str, str] | None = None,
    reference_dirs: list[pathlib.Path] | None = None,
    extra_ignored_prefixes: list[str] | None = None,
) -> dict[str, Any]:
    """Compare current git status against declared owned_files and optional baseline."""
    current = git_status_files(repo_root)
    base = baseline_status or {}
    in_slice: list[str] = []
    out_of_slice: list[str] = []
    pre_existing: list[str] = []

    for rel, _xy in sorted(current.items()):
        if is_ignored_runtime_path(rel, extra_ignored_prefixes):
            continue
        if owned_files and matches_owned(rel, owned_files):
            in_slice.append(rel)
        elif rel in base:
            pre_existing.append(rel)
        else:
            out_of_slice.append(rel)

    reference_dirty: list[str] = []
    for ref_dir in reference_dirs or []:
        if ref_dir.exists() and (ref_dir / ".git").exists():
            rstat = git_status_files(ref_dir)
            for rel in sorted(rstat):
                if not is_ignored_runtime_path(rel, extra_ignored_prefixes):
                    reference_dirty.append(f"{ref_dir.name}/{rel}")

    return {
        "in_slice": in_slice,
        "out_of_slice": out_of_slice,
        "pre_existing": pre_existing,
        "reference_dirty": reference_dirty,
        "owned_files_ok": len(out_of_slice) == 0 and len(reference_dirty) == 0,
    }
