"""Oh My Pi (`omp`) CLI adapter for orchestrator, worker, and blind reviewer roles."""
from __future__ import annotations

import json
import pathlib
import subprocess
import threading
import time
import uuid
from typing import Any

from orchestrator.adapters.base import (
    AgentAdapter,
    AgentEvent,
    AgentSpec,
    EventCallback,
    HandleCallback,
    RunResult,
    RunningHandle,
)
from orchestrator.config import ensure_state_dirs, resolve_binary


def parse_omp_json_line(line: str) -> tuple[list[AgentEvent], dict[str, Any]]:
    """Parse one NDJSON line from `omp -p --mode json` into normalized events + meta."""
    text = line.strip()
    if not text:
        return [], {}
    if not text.startswith("{"):
        return [AgentEvent(kind="status", text=text)], {}
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return [AgentEvent(kind="status", text=text)], {}

    events: list[AgentEvent] = []
    meta: dict[str, Any] = {}
    etype = str(obj.get("type") or "").lower()

    if etype == "session" and obj.get("id"):
        meta["session_id"] = str(obj["id"])

    elif etype == "message_update":
        ame = obj.get("assistantMessageEvent") or {}
        atype = str(ame.get("type") or "").lower()
        delta = str(ame.get("delta") or "")
        if atype == "text_delta" and delta:
            meta["text_chunk"] = delta
            events.append(AgentEvent(kind="text", text=delta))
        elif atype == "thinking_delta" and delta:
            events.append(AgentEvent(kind="thought", text=delta))
        elif atype == "toolcall_start":
            tc = ame.get("toolCall") or {}
            name = str(tc.get("name") or "tool")
            events.append(AgentEvent(kind="tool_call", text=name, data=tc))

    elif etype == "tool_execution_start":
        name = str(obj.get("toolName") or obj.get("name") or "tool")
        args = obj.get("args") or {}
        if name == "yield" and isinstance(args, dict) and args:
            meta["yield_data"] = args
        events.append(AgentEvent(kind="tool_call", text=name, data={"name": name, "args": args}))

    elif etype == "tool_execution_end":
        name = str(obj.get("toolName") or obj.get("name") or "tool")
        res = obj.get("result")
        out = ""
        if isinstance(res, dict):
            content = res.get("content")
            if isinstance(content, list):
                out = " ".join(str(c.get("text") or "") for c in content if isinstance(c, dict))
            else:
                out = str(res)
        elif res is not None:
            out = str(res)
        events.append(AgentEvent(kind="tool_result", text=out[:500], data={"name": name}))

    elif etype in ("message_end", "turn_end"):
        msg = obj.get("message") or {}
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            if isinstance(msg.get("usage"), dict):
                meta["usage"] = msg["usage"]
                events.append(AgentEvent(kind="usage", data=msg["usage"]))
            content = msg.get("content")
            if isinstance(content, list):
                texts = [
                    str(b.get("text") or "")
                    for b in content
                    if isinstance(b, dict) and b.get("type") == "text"
                ]
                joined = "".join(texts).strip()
                if joined:
                    meta["final_text"] = joined
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "toolCall" and b.get("name") == "yield":
                        args = b.get("arguments") or {}
                        if args:
                            meta["yield_data"] = args

    elif etype == "agent_end":
        msgs = obj.get("messages") or []
        for m in reversed(msgs):
            if isinstance(m, dict) and m.get("role") == "assistant":
                if isinstance(m.get("usage"), dict):
                    meta["usage"] = m["usage"]
                content = m.get("content")
                if isinstance(content, list):
                    texts = [
                        str(b.get("text") or "")
                        for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    ]
                    joined = "".join(texts).strip()
                    if joined:
                        meta["final_text"] = joined
                    for b in content:
                        if isinstance(b, dict) and b.get("type") == "toolCall" and b.get("name") == "yield":
                            args = b.get("arguments") or {}
                            if args:
                                meta["yield_data"] = args
                break

    elif etype == "error" or obj.get("error"):
        err = str(obj.get("error") or obj.get("message") or "omp error")
        meta["error"] = err
        events.append(AgentEvent(kind="error", text=err))

    return events, meta


class OmpAdapter(AgentAdapter):
    """Runs `omp` headlessly with `-p --mode json` (defaults to user's configured model)."""

    engine = "omp"

    def _dirs(self, spec: AgentSpec) -> tuple[pathlib.Path, pathlib.Path]:
        if spec.run_logs_dir is not None and spec.omp_sessions_dir is not None:
            spec.run_logs_dir.mkdir(parents=True, exist_ok=True)
            spec.omp_sessions_dir.mkdir(parents=True, exist_ok=True)
            return spec.run_logs_dir, spec.omp_sessions_dir
        cfg = ensure_state_dirs()
        logs_dir = spec.run_logs_dir or cfg.run_logs_dir
        sess_dir = spec.omp_sessions_dir or cfg.omp_sessions_dir
        logs_dir.mkdir(parents=True, exist_ok=True)
        sess_dir.mkdir(parents=True, exist_ok=True)
        return logs_dir, sess_dir

    def build_command(self, spec: AgentSpec) -> tuple[list[str], str | None]:
        logs_dir, sess_dir = self._dirs(spec)
        omp_bin = resolve_binary("omp")
        rid = spec.run_id or uuid.uuid4().hex[:10]

        cmd = [
            omp_bin,
            "-p",
            "--mode",
            "json",
            "--no-pty",
            "--no-title",
            "--auto-approve",
            "--cwd",
            str(spec.cwd),
        ]

        for d in spec.add_dirs:
            if pathlib.Path(d).exists():
                cmd.extend(["--add-dir", str(d)])

        # Omit --model when blank so omp uses the user's configured default model
        if spec.model:
            cmd.extend(["--model", spec.model])
        if spec.effort:
            cmd.extend(["--thinking", spec.effort])

        if spec.system_prompt:
            sp_file = logs_dir / f"omp_sys_{spec.role}_{rid}.md"
            sp_file.write_text(spec.system_prompt, encoding="utf-8")
            cmd.extend(["--append-system-prompt", str(sp_file)])

        # Session & tool isolation by role
        if spec.role == "orchestrator":
            sid = spec.session_id or str(uuid.uuid4())
            cmd.extend(["--session-dir", str(sess_dir), "--session-id", sid])
        elif spec.role == "reviewer":
            # CRITICAL ISOLATION INVARIANT:
            # Ephemeral zero-context session + read-only tools (no edit/write).
            cmd.extend(["--no-session", "--tools", "read,grep,glob,bash"])
        else:
            cmd.append("--no-session")

        if spec.json_schema_path and spec.json_schema_path.exists():
            cmd.extend(
                [
                    "--output-schema",
                    str(spec.json_schema_path),
                    "--output-schema-mode",
                    "permissive",
                ]
            )

        # Feed prompt via stdin (supported natively by `omp -p`, avoids argv limits)
        return cmd, spec.prompt

    def run(
        self,
        spec: AgentSpec,
        on_event: EventCallback | None = None,
        on_handle: HandleCallback | None = None,
    ) -> RunResult:
        if spec.role == "orchestrator" and not spec.session_id:
            spec.session_id = str(uuid.uuid4())

        cmd, stdin_text = self.build_command(spec)
        t0 = time.monotonic()

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(spec.cwd),
                env=spec.env or None,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            return RunResult(ok=False, returncode=-1, error=f"Failed to launch omp: {exc}")

        handle = RunningHandle(proc)
        if on_handle:
            on_handle(handle)

        try:
            assert proc.stdin is not None
            if stdin_text:
                proc.stdin.write(stdin_text)
            proc.stdin.close()
        except OSError:
            pass

        stderr_lines: list[str] = []

        def _drain_stderr() -> None:
            assert proc.stderr is not None
            for raw in proc.stderr:
                s = raw.rstrip()
                if s:
                    stderr_lines.append(s)

        t_err = threading.Thread(target=_drain_stderr, daemon=True)
        t_err.start()

        chunks: list[str] = []
        final_text = ""
        yield_data: Any = None
        session_id = spec.session_id if spec.role == "orchestrator" else ""
        usage: dict[str, Any] = {}
        last_error = ""

        logs_dir, _ = self._dirs(spec)
        rid = spec.run_id or uuid.uuid4().hex[:10]
        raw_log_path = logs_dir / f"raw_omp_{spec.role}_{rid}.jsonl"

        assert proc.stdout is not None
        with raw_log_path.open("w", encoding="utf-8", errors="replace") as raw_f:
            for raw_line in proc.stdout:
                raw_f.write(raw_line)
                raw_f.flush()
                events, meta = parse_omp_json_line(raw_line)
                if meta.get("session_id") and spec.role == "orchestrator":
                    session_id = meta["session_id"]
                if meta.get("usage"):
                    usage = meta["usage"]
                if meta.get("final_text"):
                    final_text = meta["final_text"]
                if meta.get("yield_data") is not None:
                    yield_data = meta["yield_data"]
                if meta.get("text_chunk"):
                    chunks.append(meta["text_chunk"])
                if meta.get("error"):
                    last_error = meta["error"]
                if on_event:
                    for ev in events:
                        on_event(ev)

        rc = proc.wait()
        t_err.join(timeout=2.0)
        if stderr_lines:
            try:
                with raw_log_path.open("a", encoding="utf-8", errors="replace") as raw_f:
                    for s in stderr_lines:
                        raw_f.write(f"[stderr] {s}\n")
            except OSError:
                pass
        duration = round(time.monotonic() - t0, 2)

        if yield_data is not None:
            payload = (
                yield_data.get("data", yield_data) if isinstance(yield_data, dict) else yield_data
            )
            final_text = json.dumps(payload, indent=2)
        elif not final_text and chunks:
            final_text = "".join(chunks)

        if handle.cancelled:
            if on_event:
                on_event(AgentEvent(kind="done", text="cancelled"))
            return RunResult(
                ok=False,
                returncode=rc,
                final_text=final_text,
                session_id=session_id,
                usage=usage,
                duration_s=duration,
                error="Cancelled by user",
                cancelled=True,
            )

        ok = rc == 0 and not last_error
        if not ok and not last_error:
            last_error = "\n".join(stderr_lines[-10:]) or f"omp exited with code {rc}"

        if on_event:
            on_event(AgentEvent(kind="done", text="ok" if ok else last_error))

        return RunResult(
            ok=ok,
            returncode=rc,
            final_text=final_text.strip(),
            session_id=session_id,
            usage=usage,
            duration_s=duration,
            error=last_error,
        )
