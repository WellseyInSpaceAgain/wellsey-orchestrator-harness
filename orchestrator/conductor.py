"""Orchestrator conductor: manages agy/omp conversation turns and mid-session handoffs."""
from __future__ import annotations

import pathlib
import threading
from typing import Any, Callable

from orchestrator.adapters import AgentEvent, AgentSpec, RunningHandle, get_adapter
from orchestrator.config import (
    HarnessConfig,
    env_with_orch,
    load_config,
    orchestrator_system_prompt,
)
from orchestrator.verify import capture_git_state


class Conductor:
    """Drives the user-chosen orchestrator agent (`agy` or `omp`) and supports mid-session switching."""

    def __init__(
        self,
        store,
        session_id: str,
        ctl_url: str,
        config: HarnessConfig | None = None,
        usage_hub=None,
        repo_root: pathlib.Path | None = None,
        reference_dirs: list[pathlib.Path] | None = None,
        adapter_factory: Callable[[str], Any] = get_adapter,
        on_update: Callable[[], None] | None = None,
    ):
        self.store = store
        self.session_id = session_id
        self.ctl_url = ctl_url
        self.usage_hub = usage_hub
        if config is not None:
            self.config = config
        else:
            self.config = load_config(repo_root)
            if reference_dirs is not None:
                self.config.reference_dirs = list(reference_dirs)
        self.repo_root = self.config.repo_root
        self._adapter_factory = adapter_factory
        self._on_update = on_update

        self._lock = threading.Lock()
        self._handle: RunningHandle | None = None
        self._busy = False
        self._live_stream: list[str] = []
        self._pending_handoff: str = ""

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    @property
    def live_stream_text(self) -> str:
        with self._lock:
            return "".join(self._live_stream)

    def _notify(self) -> None:
        if self._on_update:
            try:
                self._on_update()
            except Exception:
                pass

    def cancel(self) -> bool:
        with self._lock:
            h = self._handle
        if h:
            h.cancel()
            return True
        return False

    def switch_engine(self, new_engine: str, new_model: str = "", new_effort: str = "") -> str:
        """Switch orchestrator between `agy` and `omp` mid-session with a structured handoff."""
        if self.busy:
            self.cancel()
        sess = self.store.get_session(self.session_id)
        old_engine = sess["orchestrator_engine"] if sess else "?"

        git_state = capture_git_state(self.repo_root)
        tasks = self.store.list_tasks(self.session_id)
        recent_chat = self.store.list_chat(self.session_id, limit=8)

        task_lines = []
        for t in tasks:
            verdict = (t.get("last_review") or {}).get("verdict", "")
            v_str = f" | blind_review={verdict}" if verdict else ""
            task_lines.append(
                f"  - #{t['id']} [{t['status']}] {t['title']} "
                f"(W:{t['worker_runner']} R:{t['reviewer_runner']} files:{t['owned_files']}{v_str})"
            )
        chat_lines = [
            f"  [{m['role']}/{m.get('engine', '')}] {m['content'][:220].replace(chr(10), ' ')}"
            for m in recent_chat
            if m["role"] in ("user", "orchestrator")
        ]

        handoff = (
            f"=== ORCHESTRATOR HANDOFF ({old_engine} -> {new_engine}) ===\n"
            f"Repo: {self.config.project_name} ({git_state['branch']}@{git_state['head']}, "
            f"{git_state['dirty_count']} dirty)\n"
            "Tasks:\n"
            + ("\n".join(task_lines) if task_lines else "  (none)")
            + "\nRecent conversation:\n"
            + ("\n".join(chat_lines) if chat_lines else "  (none)")
            + "\n=== END HANDOFF ===\n"
        )

        # Reset engine_session_id so the incoming engine starts a fresh native session seeded with handoff
        self.store.update_session(
            self.session_id,
            orchestrator_engine=new_engine,
            orchestrator_model=new_model,
            orchestrator_effort=new_effort,
            engine_session_id="",
        )
        self.store.add_chat(
            self.session_id,
            role="handoff",
            engine=new_engine,
            content=f"Switched orchestrator: {old_engine} -> {new_engine} (model={new_model or 'default'})",
        )
        self._pending_handoff = handoff
        self._notify()
        return handoff

    def send_user_message_async(self, text: str) -> tuple[bool, str]:
        if not text.strip():
            return False, "Empty message."
        with self._lock:
            if self._busy:
                return False, "Orchestrator is already thinking (press Ctrl+X to abort)."
            self._busy = True
            self._live_stream = []

        self.store.add_chat(self.session_id, role="user", content=text.strip())
        self._notify()

        t = threading.Thread(
            target=self._run_turn,
            args=(text.strip(),),
            name="OrchestratorTurn",
            daemon=True,
        )
        t.start()
        return True, "Sent."

    def _run_turn(self, user_text: str) -> None:
        sess = self.store.get_session(self.session_id)
        assert sess is not None
        engine = sess["orchestrator_engine"]
        model = sess.get("orchestrator_model") or ""
        effort = sess.get("orchestrator_effort") or ""
        engine_sid = sess.get("engine_session_id") or ""

        prompt = user_text
        if self._pending_handoff:
            prompt = self._pending_handoff + "\nUser message:\n" + user_text
            self._pending_handoff = ""

        sys_prompt = orchestrator_system_prompt(self.ctl_url, engine, self.config)
        adapter = self._adapter_factory(engine)
        spec = AgentSpec(
            engine=engine,
            role="orchestrator",
            prompt=prompt,
            system_prompt=sys_prompt,
            cwd=self.repo_root,
            add_dirs=self.config.existing_reference_dirs,
            model=model,
            effort=effort,
            session_id=engine_sid,
            env=env_with_orch(self.ctl_url),
            run_id=f"orch_{self.session_id}",
            run_logs_dir=self.config.run_logs_dir,
            omp_sessions_dir=self.config.omp_sessions_dir,
        )

        def _on_event(ev: AgentEvent) -> None:
            if ev.kind not in ("text", "thought"):
                self.store.add_event(
                    self.session_id,
                    stage="orchestrator",
                    kind=ev.kind,
                    payload={"text": ev.text, "data": ev.data},
                )
            with self._lock:
                if ev.kind == "text" and ev.text:
                    if ev.data.get("final"):
                        self._live_stream = [ev.text]
                    else:
                        self._live_stream.append(ev.text)
                elif ev.kind == "tool_call":
                    self._live_stream.append(f"\n[tool: {ev.text}]\n")
                elif ev.kind == "thought" and ev.text:
                    if not self._live_stream or not self._live_stream[-1].startswith("..."):
                        self._live_stream.append("...thinking...\n")
            self._notify()

        def _on_handle(h: RunningHandle) -> None:
            with self._lock:
                self._handle = h

        try:
            res = adapter.run(spec, on_event=_on_event, on_handle=_on_handle)
        finally:
            with self._lock:
                self._handle = None
                self._busy = False
                self._live_stream = []

        if res.session_id:
            self.store.update_session(self.session_id, engine_session_id=res.session_id)

        if res.cancelled:
            self.store.add_chat(
                self.session_id, role="system", engine=engine, content="[Turn cancelled by user]"
            )
        elif res.ok:
            self.store.add_chat(
                self.session_id,
                role="orchestrator",
                engine=engine,
                content=res.final_text or "(no text response)",
                meta={"usage": res.usage, "duration_s": res.duration_s},
            )
        else:
            self.store.add_chat(
                self.session_id,
                role="system",
                engine=engine,
                content=f"[Orchestrator error ({engine})]: {res.error}",
            )

        if self.usage_hub:
            self.usage_hub.trigger_refresh("google_ai" if engine == "agy" else "openrouter")
        self._notify()
