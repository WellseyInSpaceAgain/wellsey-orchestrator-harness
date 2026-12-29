"""Antigravity (`agy`) CLI adapter for orchestrator, worker, and blind reviewer roles."""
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

# Keep inline CLI argv safely bounded across all OSes (including Windows 32K CreateProcess limit)
MAX_INLINE_PROMPT_CHARS = 6000


def parse_agy_stream_line(line: str) -> tuple[list[AgentEvent], dict[str, Any]]:
    """Parse one NDJSON line from `agy --output-format stream-json` into normalized events + meta."""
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

    if obj.get("conversation_id"):
        meta["session_id"] = str(obj["conversation_id"])
    if isinstance(obj.get("usage"), dict) and any(obj["usage"].values()):
        meta["usage"] = obj["usage"]
        events.append(AgentEvent(kind="usage", data=obj["usage"]))

    etype = str(obj.get("event") or obj.get("type") or "").lower()

    # Native `agy --output-format stream-json` nested `step_update` envelope
    su = obj.get("step_update")
    if etype == "step_update" and isinstance(su, dict):
        if su.get("conversation_id"):
            meta["session_id"] = str(su["conversation_id"])
        if isinstance(su.get("usage"), dict) and any(su["usage"].values()):
            meta["usage"] = su["usage"]
            events.append(AgentEvent(kind="usage", data=su["usage"]))
        stype = str(su.get("step_type") or "").lower()
        state = str(su.get("state") or "").upper()
        if stype == "agent_response":
            thought = str(
                su.get("thought_delta")
                or su.get("thinking_delta")
                or su.get("thought")
                or ""
            )
            if thought:
                events.append(AgentEvent(kind="thought", text=thought))
            delta = str(su.get("text_delta") or su.get("delta") or su.get("text") or "")
            if delta:
                meta["text_chunk"] = delta
                events.append(AgentEvent(kind="text", text=delta))
        elif stype in ("thought", "thinking", "reasoning"):
            thought = str(
                su.get("thought_delta")
                or su.get("thinking_delta")
                or su.get("text_delta")
                or su.get("text")
                or ""
            )
            if thought:
                events.append(AgentEvent(kind="thought", text=thought))
        elif stype == "tool":
            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            name = str(su.get("tool_name") or info.get("name") or "tool")
            if state == "ACTIVE":
                args = info.get("parameters") or info.get("args") or info.get("input") or {}
                events.append(
                    AgentEvent(kind="tool_call", text=name, data={"name": name, "args": args})
                )
            elif state == "ERROR" or info.get("error"):
                err = str(info.get("error") or su.get("error") or f"tool {name} error")
                events.append(AgentEvent(kind="error", text=err))
            elif state == "DONE" or "output" in info:
                out = str(info.get("output") or info.get("result") or "")
                events.append(AgentEvent(kind="tool_result", text=out[:500], data={"name": name}))
        if stype != "tool" and (stype == "error" or state == "ERROR" or su.get("error")):
            err = str(su.get("error") or su.get("message") or "agy step error")
            meta["error"] = err
            events.append(AgentEvent(kind="error", text=err))
        return events, meta

    # Native `agy --output-format stream-json` nested `result` envelope
    res = obj.get("result")
    if etype == "result" and isinstance(res, dict):
        if res.get("conversation_id"):
            meta["session_id"] = str(res["conversation_id"])
        if isinstance(res.get("usage"), dict) and any(res["usage"].values()):
            meta["usage"] = res["usage"]
            events.append(AgentEvent(kind="usage", data=res["usage"]))
        structured = res.get("structured_output")
        resp = res.get("response")
        final = ""
        if isinstance(structured, (dict, list)) and structured:
            final = json.dumps(structured)
        elif isinstance(structured, str) and structured.strip():
            final = structured.strip()
        elif isinstance(resp, (dict, list)) and resp:
            final = json.dumps(resp)
        elif isinstance(resp, str) and resp.strip():
            final = resp.strip()
        if final:
            meta["final_text"] = final
            events.append(AgentEvent(kind="text", text=final, data={"final": True}))
        status = str(res.get("status") or "").upper()
        if res.get("error") or (status and status not in ("SUCCESS", "OK")):
            err = str(res.get("error") or res.get("message") or f"agy result status={status}")
            meta["error"] = err
            events.append(AgentEvent(kind="error", text=err))
        return events, meta

    if "response" in obj and isinstance(obj["response"], str) and obj["response"]:
        meta["final_text"] = obj["response"]
        if etype in ("", "result", "final", "done", "response"):
            events.append(AgentEvent(kind="text", text=obj["response"], data={"final": True}))

    if etype in ("thought", "thinking", "thought_delta", "reasoning"):
        chunk = str(obj.get("delta") or obj.get("text") or obj.get("content") or "")
        if chunk:
            events.append(AgentEvent(kind="thought", text=chunk))
    elif etype in ("tool_call", "tool_use", "function_call"):
        name = str(obj.get("name") or obj.get("tool") or "tool")
        args = obj.get("args") or obj.get("arguments") or obj.get("input") or {}
        events.append(AgentEvent(kind="tool_call", text=name, data={"name": name, "args": args}))
    elif etype in ("tool_result", "function_response"):
        name = str(obj.get("name") or obj.get("tool") or "tool")
        out = str(obj.get("output") or obj.get("result") or obj.get("content") or "")
        events.append(AgentEvent(kind="tool_result", text=out[:500], data={"name": name}))
    elif etype in ("text", "text_delta", "message", "assistant", "content_delta"):
        chunk = str(obj.get("delta") or obj.get("text") or obj.get("content") or "")
        if chunk:
            meta["text_chunk"] = chunk
            events.append(AgentEvent(kind="text", text=chunk))
    elif etype == "error" or obj.get("status") == "ERROR" or obj.get("error"):
        err = str(obj.get("error") or obj.get("message") or obj.get("response") or "agy error")
        meta["error"] = err
        events.append(AgentEvent(kind="error", text=err))

    msg = obj.get("message")
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "").lower()
                if btype in ("thinking", "thought") and block.get("text"):
                    events.append(AgentEvent(kind="thought", text=str(block["text"])))
                elif btype in ("tool_use", "tool_call"):
                    name = str(block.get("name") or "tool")
                    events.append(
                        AgentEvent(
                            kind="tool_call",
                            text=name,
                            data={"name": name, "args": block.get("input") or {}},
                        )
                    )
                elif btype == "text" and block.get("text"):
                    chunk = str(block["text"])
                    meta["text_chunk"] = chunk
                    events.append(AgentEvent(kind="text", text=chunk))
        elif isinstance(content, str) and content and not events:
            meta["text_chunk"] = content
            events.append(AgentEvent(kind="text", text=content))

    return events, meta


class AgyAdapter(AgentAdapter):
    """Runs `agy` headlessly with `--output-format stream-json`."""

    engine = "agy"

    def _run_logs_dir(self, spec: AgentSpec) -> pathlib.Path:
        if spec.run_logs_dir is not None:
            spec.run_logs_dir.mkdir(parents=True, exist_ok=True)
            return spec.run_logs_dir
        return ensure_state_dirs().run_logs_dir

    def _prepare_prompt_arg(self, spec: AgentSpec) -> str:
        full_prompt = spec.prompt
        if spec.system_prompt:
            if spec.role != "orchestrator" or not spec.session_id:
                full_prompt = spec.system_prompt.strip() + "\n\n---\n\n" + full_prompt

        if len(full_prompt) <= MAX_INLINE_PROMPT_CHARS:
            return full_prompt

        logs_dir = self._run_logs_dir(spec)
        rid = spec.run_id or uuid.uuid4().hex[:10]
        packet = logs_dir / f"agy_{spec.role}_{rid}.md"
        packet.write_text(full_prompt, encoding="utf-8")
        return (
            f"Read the complete instructions and context from `{packet}` and follow them exactly. "
            "Do not modify that temporary prompt file."
        )

    def build_command(self, spec: AgentSpec) -> tuple[list[str], str | None]:
        agy_bin = resolve_binary("agy")
        prompt_arg = self._prepare_prompt_arg(spec)

        cmd = [
            agy_bin,
            "-p",
            prompt_arg,
            "--output-format",
            "stream-json",
            "--dangerously-skip-permissions",
        ]

        for d in spec.add_dirs:
            if pathlib.Path(d).exists():
                cmd.extend(["--add-dir", str(d)])

        if spec.model:
            cmd.extend(["--model", spec.model])
        if spec.effort:
            cmd.extend(["--effort", spec.effort])

        # CRITICAL ISOLATION INVARIANT:
        # Only orchestrator may attach to an existing conversation_id.
        # Workers and especially Blind Reviewers ALWAYS start brand-new sessions.
        if spec.role == "orchestrator" and spec.session_id:
            cmd.extend(["--conversation", spec.session_id])

        if spec.json_schema_path and spec.json_schema_path.exists():
            cmd.extend(["--json-schema", str(spec.json_schema_path)])

        return cmd, None

    def run(
        self,
        spec: AgentSpec,
        on_event: EventCallback | None = None,
        on_handle: HandleCallback | None = None,
    ) -> RunResult:
        cmd, _ = self.build_command(spec)
        t0 = time.monotonic()

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(spec.cwd),
                env=spec.env or None,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            return RunResult(ok=False, returncode=-1, error=f"Failed to launch agy: {exc}")

        handle = RunningHandle(proc)
        if on_handle:
            on_handle(handle)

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
        session_id = spec.session_id if spec.role == "orchestrator" else ""
        usage: dict[str, Any] = {}
        last_error = ""

        logs_dir = self._run_logs_dir(spec)
        rid = spec.run_id or uuid.uuid4().hex[:10]
        raw_log_path = logs_dir / f"raw_agy_{spec.role}_{rid}.jsonl"

        assert proc.stdout is not None
        with raw_log_path.open("w", encoding="utf-8", errors="replace") as raw_f:
            for raw_line in proc.stdout:
                raw_f.write(raw_line)
                raw_f.flush()
                events, meta = parse_agy_stream_line(raw_line)
                if meta.get("session_id") and spec.role == "orchestrator":
                    session_id = meta["session_id"]
                if meta.get("usage"):
                    usage = meta["usage"]
                if meta.get("final_text"):
                    final_text = meta["final_text"]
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

        if not final_text and chunks:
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
            last_error = "\n".join(stderr_lines[-10:]) or f"agy exited with code {rc}"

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
