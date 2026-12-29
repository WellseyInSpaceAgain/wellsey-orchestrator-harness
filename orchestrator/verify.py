"""Verification helpers: diff policy checks, test command runner, git state, safe slice commit."""
from __future__ import annotations

import pathlib
import re
import subprocess
from typing import Any


def check_diff_policies(
    diff_text: str,
    rules: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Scan added lines in a unified diff against optional project regex policy rules.

    Each rule dict supports:
      - ``pattern``: regex matched against added lines (comments starting with `#` or `//` skipped)
      - ``reason``: human-readable explanation
      - ``path_prefix``: optional repo-relative path prefix restriction
    """
    compiled: list[tuple[re.Pattern[str], str, str]] = []
    for rule in rules or []:
        pat = rule.get("pattern")
        if not pat:
            continue
        compiled.append(
            (
                re.compile(pat),
                str(rule.get("reason") or f"matched forbidden pattern `{pat}`"),
                str(rule.get("path_prefix") or "").replace("\\", "/").lstrip("./").lower(),
            )
        )

    if not compiled:
        return {"ok": True, "violations": []}

    violations: list[dict[str, Any]] = []
    cur_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:].strip()
            continue
        if not line.startswith("+") or line.startswith("+++"):
            continue
        added = line[1:]
        stripped = added.lstrip()
        if stripped.startswith("#") or stripped.startswith("//"):
            continue
        norm_file = cur_file.replace("\\", "/").lower()
        for pat, reason, prefix in compiled:
            if prefix and not norm_file.startswith(prefix):
                continue
            if pat.search(added):
                violations.append(
                    {"file": cur_file, "reason": reason, "line": added.strip()[:160]}
                )

    return {"ok": len(violations) == 0, "violations": violations}


def capture_git_state(repo_root: pathlib.Path) -> dict[str, Any]:
    """Return branch, HEAD short sha/subject, and dirty file count for `repo_root`."""

    def _git(*args: str) -> str:
        try:
            p = subprocess.run(
                ["git", "-C", str(repo_root), *args],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
            return p.stdout.strip() if p.returncode == 0 else ""
        except OSError:
            return ""

    branch = _git("rev-parse", "--abbrev-ref", "HEAD") or "?"
    head = _git("rev-parse", "--short", "HEAD") or "(no commits)"
    subject = _git("log", "-1", "--pretty=%s")
    porcelain = _git("status", "--porcelain=v1")
    dirty = [ln for ln in porcelain.splitlines() if ln.strip()]
    return {
        "branch": branch,
        "head": head,
        "subject": subject,
        "dirty_count": len(dirty),
        "dirty_files": dirty[:30],
    }


def run_verify_cmd(
    repo_root: pathlib.Path,
    cmd: str = "",
    default_cmd: str = "",
    timeout_s: int = 180,
) -> dict[str, Any]:
    """Execute a verification/test command inside `repo_root`."""
    eff_cmd = (cmd or "").strip() or (default_cmd or "").strip()
    if not eff_cmd:
        return {
            "ok": False,
            "returncode": -1,
            "cmd": "",
            "output": "No verification command configured.",
        }
    try:
        proc = subprocess.run(
            eff_cmd,
            cwd=str(repo_root),
            shell=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "cmd": eff_cmd,
            "output": output.strip()[-8000:],
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "returncode": -1,
            "cmd": eff_cmd,
            "output": f"Timed out after {timeout_s}s",
        }
    except OSError as exc:
        return {
            "ok": False,
            "returncode": -1,
            "cmd": eff_cmd,
            "output": f"Failed to run command: {exc}",
        }


def slice_commit(
    repo_root: pathlib.Path,
    files_to_stage: list[str],
    message: str,
    git_user_name: str = "",
    git_user_email: str = "",
) -> dict[str, Any]:
    """Stage ONLY explicitly listed files (never `git add -A`) and commit locally (never push)."""
    clean_files = [f.strip().replace("\\", "/") for f in files_to_stage if f.strip()]
    if not clean_files:
        return {"ok": False, "error": "No owned files specified to stage."}
    if not message.strip():
        return {"ok": False, "error": "Commit message cannot be empty."}

    for f in clean_files:
        if f in (".", "*", "-A", "--all") or f.startswith("-"):
            return {"ok": False, "error": f"Refusing unsafe stage target: {f!r}"}

    add = subprocess.run(
        ["git", "-C", str(repo_root), "add", "--", *clean_files],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    if add.returncode != 0:
        return {"ok": False, "error": (add.stderr or add.stdout).strip()}

    diff_cached = subprocess.run(
        ["git", "-C", str(repo_root), "diff", "--cached", "--name-only"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
    )
    staged = [ln.strip() for ln in diff_cached.stdout.splitlines() if ln.strip()]
    if not staged:
        return {"ok": False, "error": "Nothing staged for those files."}

    commit_cmd = ["git", "-C", str(repo_root)]
    if git_user_name.strip():
        commit_cmd.extend(["-c", f"user.name={git_user_name.strip()}"])
    if git_user_email.strip():
        commit_cmd.extend(["-c", f"user.email={git_user_email.strip()}"])
    commit_cmd.extend(["commit", "-m", message.strip()])

    commit = subprocess.run(
        commit_cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )
    if commit.returncode != 0:
        return {"ok": False, "error": (commit.stderr or commit.stdout).strip()}

    sha_proc = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
    )
    sha = sha_proc.stdout.strip()
    return {
        "ok": True,
        "sha": sha,
        "staged": staged,
        "output": (commit.stdout or "").strip(),
    }
