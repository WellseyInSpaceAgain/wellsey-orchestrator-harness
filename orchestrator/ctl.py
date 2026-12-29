"""Local HTTP control bridge + CLI (`orchctl` / `python -m orchestrator.ctl`)."""
from __future__ import annotations

import argparse
import http.server
import json
import os
import socketserver
import sys
import threading
import urllib.error
import urllib.request
from typing import Any, Callable

from orchestrator.config import HarnessConfig, load_config
from orchestrator.locks import ACTIVE_LOCK_STATUSES, find_lock_conflicts
from orchestrator.store import MANUAL_TASK_STATUSES
from orchestrator.verify import run_verify_cmd


class _ThreadedHTTP(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ControlBridge:
    """In-process localhost HTTP server exposing task/lock/usage endpoints to orchestrator agents."""

    def __init__(
        self,
        store,
        usage_hub,
        session_id_getter: Callable[[], str],
        config: HarnessConfig | None = None,
        on_tasks_changed: Callable[[], None] | None = None,
        is_task_running: Callable[[int], bool] | None = None,
        port: int = 0,
    ):
        self.store = store
        self.usage_hub = usage_hub
        self.config = config or load_config()
        self._get_session_id = session_id_getter
        self._on_tasks_changed = on_tasks_changed
        self._is_task_running = is_task_running
        self._server: _ThreadedHTTP | None = None
        self._thread: threading.Thread | None = None
        self.port = port

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> str:
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *args: Any) -> None:
                return  # silent inside TUI

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, indent=2).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0:
                    return {}
                raw = self.rfile.read(length)
                return json.loads(raw.decode("utf-8"))

            def do_GET(self) -> None:
                sid = bridge._get_session_id()
                path = self.path.split("?", 1)[0]
                if path == "/api/health":
                    self._send(
                        200,
                        {
                            "ok": True,
                            "session_id": sid,
                            "project": bridge.config.project_name,
                            "repo_root": str(bridge.config.repo_root),
                        },
                    )
                    return
                if path == "/api/usage":
                    snap = bridge.usage_hub.snapshot() if bridge.usage_hub else {}
                    self._send(200, {"ok": True, "usage": snap})
                    return
                if path == "/api/tasks":
                    tasks = bridge.store.list_tasks(sid)
                    self._send(200, {"ok": True, "tasks": tasks})
                    return
                if path.startswith("/api/tasks/"):
                    try:
                        tid = int(path.rsplit("/", 1)[1])
                    except ValueError:
                        self._send(400, {"ok": False, "error": "Invalid task id"})
                        return
                    task = bridge.store.get_task(tid)
                    if not task:
                        self._send(404, {"ok": False, "error": "Task not found"})
                        return
                    self._send(200, {"ok": True, "task": task})
                    return
                if path == "/api/locks":
                    tasks = bridge.store.list_tasks(sid)
                    active = [
                        {
                            "task_id": t["id"],
                            "title": t["title"],
                            "status": t["status"],
                            "owned_files": t["owned_files"],
                        }
                        for t in tasks
                        if t["status"] in ACTIVE_LOCK_STATUSES
                    ]
                    self._send(200, {"ok": True, "locks": active})
                    return
                self._send(404, {"ok": False, "error": f"Unknown path: {path}"})

            def do_POST(self) -> None:
                sid = bridge._get_session_id()
                path = self.path.split("?", 1)[0]
                try:
                    data = self._read_json()
                except Exception as exc:
                    self._send(400, {"ok": False, "error": f"Invalid JSON: {exc}"})
                    return

                if path == "/api/tasks":
                    title = str(data.get("title") or "").strip()
                    desc = str(data.get("description") or "").strip()
                    if not title or not desc:
                        self._send(400, {"ok": False, "error": "title and description are required"})
                        return
                    owned = data.get("owned_files") or []
                    if isinstance(owned, str):
                        owned = [p.strip() for p in owned.split(",") if p.strip()]
                    existing = bridge.store.list_tasks(sid)
                    conflicts = find_lock_conflicts(owned, existing)
                    task = bridge.store.create_task(
                        session_id=sid,
                        title=title,
                        description=desc,
                        owned_files=owned,
                        acceptance_criteria=str(data.get("acceptance_criteria") or ""),
                        verify_cmd=str(data.get("verify_cmd") or ""),
                        suggested_runner=str(data.get("suggested_runner") or "omp"),
                        suggestion_reason=str(data.get("suggestion_reason") or ""),
                        reviewer_runner=data.get("reviewer_runner"),
                    )
                    if bridge._on_tasks_changed:
                        try:
                            bridge._on_tasks_changed()
                        except Exception:
                            pass
                    self._send(200, {"ok": True, "task": task, "lock_warnings": conflicts})
                    return

                if path.startswith("/api/tasks/") and path.endswith("/status"):
                    parts = path.strip("/").split("/")
                    if len(parts) != 4:
                        self._send(400, {"ok": False, "error": "Invalid task status path"})
                        return
                    try:
                        tid = int(parts[2])
                    except ValueError:
                        self._send(400, {"ok": False, "error": "Invalid task id"})
                        return
                    existing_task = bridge.store.get_task(tid)
                    if not existing_task:
                        self._send(404, {"ok": False, "error": "Task not found"})
                        return
                    if bridge._is_task_running and bridge._is_task_running(tid):
                        self._send(
                            409,
                            {"ok": False, "error": f"Task #{tid} is currently running; kill it first."},
                        )
                        return
                    new_status = str(data.get("status") or "").strip().lower()
                    if new_status not in MANUAL_TASK_STATUSES:
                        self._send(
                            400,
                            {
                                "ok": False,
                                "error": (
                                    f"Invalid status {new_status!r}; allowed: "
                                    + ", ".join(MANUAL_TASK_STATUSES)
                                ),
                            },
                        )
                        return
                    updates: dict[str, Any] = {"status": new_status}
                    if "error" in data:
                        updates["last_error"] = str(data.get("error") or "")
                    elif new_status in ("ready", "ready_for_review", "review_passed", "done"):
                        updates["last_error"] = ""
                    updated = bridge.store.update_task(tid, **updates)
                    if bridge._on_tasks_changed:
                        try:
                            bridge._on_tasks_changed()
                        except Exception:
                            pass
                    self._send(200, {"ok": True, "task": updated})
                    return

                if path == "/api/verify":
                    cmd = str(data.get("cmd") or data.get("targets") or "")
                    res = run_verify_cmd(
                        bridge.config.repo_root,
                        cmd=cmd,
                        default_cmd=bridge.config.test_cmd,
                    )
                    self._send(200, res)
                    return

                self._send(404, {"ok": False, "error": f"Unknown path: {path}"})

        self._server = _ThreadedHTTP(("127.0.0.1", self.port), Handler)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=self._server.serve_forever, name="ControlBridge", daemon=True
        )
        self._thread.start()
        return self.url

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None


# -- CLI client (`orchctl` / `python -m orchestrator.ctl`) --


def _request(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    base = os.environ.get("ORCH_CTL_URL", "").rstrip("/")
    if not base:
        raise SystemExit(
            "ORCH_CTL_URL is not set (must be invoked from an active orchestrator session)."
        )
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        raise SystemExit(f"HTTP {err.code}: {raw}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="orchctl", description="Coding orchestrator control CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("usage", help="Show live Google AI Plan + OpenRouter usage")
    sub.add_parser("tasks", help="List tasks in the current session")
    sub.add_parser("locks", help="List currently locked files held by active tasks")

    p_show = sub.add_parser("task-show", help="Show full task details and blind review verdict")
    p_show.add_argument("task_id", type=int)

    p_status = sub.add_parser("task-status", help="Change a task's status")
    p_status.add_argument("task_id", type=int)
    p_status.add_argument("status", choices=list(MANUAL_TASK_STATUSES))
    p_status.add_argument("--error", default=None, help="Optional error note to record on the task")

    p_create = sub.add_parser("task-create", help="Queue a new task in READY state")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--desc", required=True)
    p_create.add_argument("--criteria", default="")
    p_create.add_argument("--files", default="", help="Comma-separated owned repo-relative paths")
    p_create.add_argument("--suggest", choices=["agy", "omp"], default="omp")
    p_create.add_argument("--reason", default="")
    p_create.add_argument("--reviewer", choices=["agy", "omp"], default=None)
    p_create.add_argument("--verify", default="", help="Verification command e.g. 'pytest tests/test_foo.py'")

    p_verify = sub.add_parser("verify", help="Run a verification/test command")
    p_verify.add_argument("--cmd", default="", help="Shell verification command (defaults to project test_cmd)")

    args = parser.parse_args(argv)
    if args.cmd == "usage":
        res = _request("GET", "/api/usage")
    elif args.cmd == "tasks":
        res = _request("GET", "/api/tasks")
    elif args.cmd == "locks":
        res = _request("GET", "/api/locks")
    elif args.cmd == "task-show":
        res = _request("GET", f"/api/tasks/{args.task_id}")
    elif args.cmd == "task-status":
        body: dict[str, Any] = {"status": args.status}
        if args.error is not None:
            body["error"] = args.error
        res = _request("POST", f"/api/tasks/{args.task_id}/status", body)
    elif args.cmd == "task-create":
        files = [f.strip() for f in args.files.split(",") if f.strip()]
        res = _request(
            "POST",
            "/api/tasks",
            {
                "title": args.title,
                "description": args.desc,
                "acceptance_criteria": args.criteria,
                "owned_files": files,
                "suggested_runner": args.suggest,
                "suggestion_reason": args.reason,
                "reviewer_runner": args.reviewer,
                "verify_cmd": args.verify,
            },
        )
    elif args.cmd == "verify":
        res = _request("POST", "/api/verify", {"cmd": args.cmd})
    else:
        return 1

    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
