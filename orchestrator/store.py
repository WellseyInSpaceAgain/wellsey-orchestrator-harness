"""SQLite persistence for sessions, chat, tasks, events, and usage history."""
from __future__ import annotations

import datetime
import json
import pathlib
import sqlite3
import threading
import uuid
from typing import Any

from orchestrator.config import load_config

TASK_STATUSES = (
    "ready",
    "working",
    "ready_for_review",
    "reviewing",
    "review_passed",
    "needs_fix",
    "done",
    "failed",
    "cancelled",
)

# Statuses that may be assigned manually from the TUI or `orchctl task-status`
# (excludes live execution states `working` and `reviewing` to avoid phantom file locks)
MANUAL_TASK_STATUSES = (
    "ready",
    "ready_for_review",
    "review_passed",
    "needs_fix",
    "done",
    "failed",
    "cancelled",
)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def opposite_runner(runner: str) -> str:
    return "agy" if runner == "omp" else "omp"


class Store:
    """Thread-safe SQLite store (WAL mode, plain dicts in/out)."""

    def __init__(self, db_path: pathlib.Path | str | None = None):
        if db_path is None:
            db_path = load_config().db_path
        self.db_path = pathlib.Path(db_path) if str(db_path) != ":memory:" else pathlib.Path(":memory:")
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            if str(db_path) != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                id TEXT PRIMARY KEY,
                orchestrator_engine TEXT NOT NULL,
                orchestrator_model TEXT NOT NULL DEFAULT '',
                orchestrator_effort TEXT NOT NULL DEFAULT '',
                engine_session_id TEXT NOT NULL DEFAULT '',
                auto_review INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                role TEXT NOT NULL,
                engine TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                acceptance_criteria TEXT NOT NULL DEFAULT '',
                owned_files_json TEXT NOT NULL DEFAULT '[]',
                verify_cmd TEXT NOT NULL DEFAULT '',
                suggested_runner TEXT NOT NULL DEFAULT 'omp',
                suggestion_reason TEXT NOT NULL DEFAULT '',
                worker_runner TEXT NOT NULL DEFAULT 'omp',
                worker_model TEXT NOT NULL DEFAULT '',
                worker_effort TEXT NOT NULL DEFAULT '',
                reviewer_runner TEXT NOT NULL DEFAULT 'agy',
                reviewer_model TEXT NOT NULL DEFAULT '',
                reviewer_effort TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ready',
                cycle INTEGER NOT NULL DEFAULT 1,
                worker_tokens_json TEXT NOT NULL DEFAULT '{}',
                reviewer_tokens_json TEXT NOT NULL DEFAULT '{}',
                worker_duration_s REAL NOT NULL DEFAULT 0.0,
                reviewer_duration_s REAL NOT NULL DEFAULT 0.0,
                last_diff TEXT NOT NULL DEFAULT '',
                last_audit_json TEXT NOT NULL DEFAULT '{}',
                last_review_json TEXT NOT NULL DEFAULT '{}',
                last_error TEXT NOT NULL DEFAULT '',
                commit_sha TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY(session_id) REFERENCES sessions(id)
            );

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                task_id INTEGER,
                stage TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS usage_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                snapshot_json TEXT NOT NULL,
                sampled_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_tasks_session ON tasks(session_id);
            CREATE INDEX IF NOT EXISTS idx_events_task ON events(task_id, id);
            CREATE INDEX IF NOT EXISTS idx_usage_provider ON usage_samples(provider, id);
            """
        )
        self._conn.commit()

    # -- Sessions --

    def create_session(
        self,
        orchestrator_engine: str,
        orchestrator_model: str = "",
        orchestrator_effort: str = "",
        auto_review: bool = True,
    ) -> dict[str, Any]:
        sid = uuid.uuid4().hex[:12]
        now = utc_now()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO sessions
                (id, orchestrator_engine, orchestrator_model, orchestrator_effort,
                 engine_session_id, auto_review, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, '', ?, 'active', ?, ?)
                """,
                (
                    sid,
                    orchestrator_engine,
                    orchestrator_model,
                    orchestrator_effort,
                    1 if auto_review else 0,
                    now,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_session(sid)  # type: ignore[return-value]

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
        return dict(row) if row else None

    def latest_session(self) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    def update_session(self, session_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return self.get_session(session_id)
        allowed = {
            "orchestrator_engine",
            "orchestrator_model",
            "orchestrator_effort",
            "engine_session_id",
            "auto_review",
            "status",
        }
        clean = {k: v for k, v in fields.items() if k in allowed}
        if "auto_review" in clean:
            clean["auto_review"] = 1 if clean["auto_review"] else 0
        clean["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in clean)
        vals = list(clean.values()) + [session_id]
        with self._lock:
            self._conn.execute(f"UPDATE sessions SET {cols} WHERE id = ?", vals)
            self._conn.commit()
        return self.get_session(session_id)

    # -- Chat --

    def add_chat(
        self,
        session_id: str,
        role: str,
        content: str,
        engine: str = "",
        meta: dict[str, Any] | None = None,
    ) -> int:
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO chat_messages (session_id, role, engine, content, meta_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, role, engine, content, json.dumps(meta or {}), now),
            )
            self._conn.execute(
                "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_chat(self, session_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM chat_messages
                WHERE session_id = ?
                ORDER BY id DESC LIMIT ?
                """,
                (session_id, limit),
            ).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["meta"] = json.loads(d.pop("meta_json") or "{}")
            out.append(d)
        return out

    # -- Tasks --

    def _hydrate_task(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        d = dict(row)
        d["owned_files"] = json.loads(d.pop("owned_files_json") or "[]")
        d["worker_tokens"] = json.loads(d.pop("worker_tokens_json") or "{}")
        d["reviewer_tokens"] = json.loads(d.pop("reviewer_tokens_json") or "{}")
        d["last_audit"] = json.loads(d.pop("last_audit_json") or "{}")
        d["last_review"] = json.loads(d.pop("last_review_json") or "{}")
        return d

    def create_task(
        self,
        session_id: str,
        title: str,
        description: str,
        owned_files: list[str] | None = None,
        acceptance_criteria: str = "",
        verify_cmd: str = "",
        suggested_runner: str = "omp",
        suggestion_reason: str = "",
        worker_runner: str | None = None,
        reviewer_runner: str | None = None,
        worker_model: str = "",
        worker_effort: str = "",
        reviewer_model: str = "",
        reviewer_effort: str = "",
    ) -> dict[str, Any]:
        suggested = suggested_runner if suggested_runner in ("agy", "omp") else "omp"
        w_runner = worker_runner if worker_runner in ("agy", "omp") else suggested
        r_runner = (
            reviewer_runner
            if reviewer_runner in ("agy", "omp")
            else opposite_runner(w_runner)
        )
        files = [f.strip().replace("\\", "/") for f in (owned_files or []) if f.strip()]
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO tasks (
                    session_id, title, description, acceptance_criteria, owned_files_json,
                    verify_cmd, suggested_runner, suggestion_reason,
                    worker_runner, worker_model, worker_effort,
                    reviewer_runner, reviewer_model, reviewer_effort,
                    status, cycle, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', 1, ?, ?)
                """,
                (
                    session_id,
                    title.strip(),
                    description.strip(),
                    acceptance_criteria.strip(),
                    json.dumps(files),
                    verify_cmd.strip(),
                    suggested,
                    suggestion_reason.strip(),
                    w_runner,
                    worker_model,
                    worker_effort,
                    r_runner,
                    reviewer_model,
                    reviewer_effort,
                    now,
                    now,
                ),
            )
            self._conn.commit()
            tid = int(cur.lastrowid)
        return self.get_task(tid)  # type: ignore[return-value]

    def get_task(self, task_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
        return self._hydrate_task(row)

    def list_tasks(self, session_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if session_id:
                rows = self._conn.execute(
                    "SELECT * FROM tasks WHERE session_id = ? ORDER BY id ASC",
                    (session_id,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM tasks ORDER BY id ASC").fetchall()
        return [self._hydrate_task(r) for r in rows if r is not None]  # type: ignore[misc]

    def recover_orphaned_tasks(self, session_id: str) -> list[int]:
        """Reset tasks left in `working`/`reviewing` after a prior TUI exit or crash."""
        recovered: list[int] = []
        now = utc_now()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, status FROM tasks WHERE session_id = ? AND status IN ('working', 'reviewing')",
                (session_id,),
            ).fetchall()
            for r in rows:
                tid = int(r["id"])
                nxt = "ready_for_review" if r["status"] == "reviewing" else "ready"
                msg = f"Recovered orphaned `{r['status']}` task on TUI startup -> `{nxt}`"
                self._conn.execute(
                    "UPDATE tasks SET status = ?, last_error = ?, updated_at = ? WHERE id = ?",
                    (nxt, msg, now, tid),
                )
                recovered.append(tid)
            if recovered:
                self._conn.commit()
        return recovered

    def update_task(self, task_id: int, **fields: Any) -> dict[str, Any] | None:
        json_map = {
            "owned_files": "owned_files_json",
            "worker_tokens": "worker_tokens_json",
            "reviewer_tokens": "reviewer_tokens_json",
            "last_audit": "last_audit_json",
            "last_review": "last_review_json",
        }
        allowed = {
            "title",
            "description",
            "acceptance_criteria",
            "verify_cmd",
            "suggested_runner",
            "suggestion_reason",
            "worker_runner",
            "worker_model",
            "worker_effort",
            "reviewer_runner",
            "reviewer_model",
            "reviewer_effort",
            "status",
            "cycle",
            "worker_duration_s",
            "reviewer_duration_s",
            "last_diff",
            "last_error",
            "commit_sha",
        }
        clean: dict[str, Any] = {}
        for k, v in fields.items():
            if k in json_map:
                clean[json_map[k]] = json.dumps(v)
            elif k in allowed:
                clean[k] = v
        if not clean:
            return self.get_task(task_id)
        clean["updated_at"] = utc_now()
        cols = ", ".join(f"{k} = ?" for k in clean)
        vals = list(clean.values()) + [task_id]
        with self._lock:
            self._conn.execute(f"UPDATE tasks SET {cols} WHERE id = ?", vals)
            self._conn.commit()
        return self.get_task(task_id)

    # -- Events --

    def add_event(
        self,
        session_id: str,
        stage: str,
        kind: str,
        payload: dict[str, Any],
        task_id: int | None = None,
    ) -> int:
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO events (session_id, task_id, stage, kind, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (session_id, task_id, stage, kind, json.dumps(payload), now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def list_events(
        self,
        session_id: str,
        task_id: int | None = None,
        stage: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses = ["session_id = ?"]
        params: list[Any] = [session_id]
        if task_id is not None:
            clauses.append("task_id = ?")
            params.append(task_id)
        if stage is not None:
            clauses.append("stage = ?")
            params.append(stage)
        where = " AND ".join(clauses)
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE {where} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        out = []
        for r in reversed(rows):
            d = dict(r)
            d["payload"] = json.loads(d.pop("payload_json") or "{}")
            out.append(d)
        return out

    # -- Usage samples --

    def record_usage(self, provider: str, snapshot: dict[str, Any]) -> int:
        now = utc_now()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO usage_samples (provider, snapshot_json, sampled_at) VALUES (?, ?, ?)",
                (provider, json.dumps(snapshot), now),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def recent_usage(self, provider: str, limit: int = 60) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM usage_samples
                WHERE provider = ?
                ORDER BY id DESC LIMIT ?
                """,
                (provider, limit),
            ).fetchall()
        out = []
        for r in reversed(rows):
            out.append(
                {
                    "id": r["id"],
                    "provider": r["provider"],
                    "sampled_at": r["sampled_at"],
                    "snapshot": json.loads(r["snapshot_json"] or "{}"),
                }
            )
        return out
