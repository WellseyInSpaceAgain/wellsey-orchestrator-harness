"""Full-screen prompt_toolkit TUI for the Coding Orchestration Harness."""
from __future__ import annotations

import threading
import time
from typing import Any

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout.containers import (
    ConditionalContainer,
    Float,
    FloatContainer,
    HSplit,
    ScrollOffsets,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension as D
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.margins import ScrollbarMargin
from prompt_toolkit.mouse_events import MouseEvent, MouseEventType
from prompt_toolkit.styles import Style
from prompt_toolkit.widgets import Frame, TextArea

from orchestrator.conductor import Conductor
from orchestrator.config import HarnessConfig, load_config
from orchestrator.ctl import ControlBridge
from orchestrator.pipeline import TaskPipeline
from orchestrator.store import MANUAL_TASK_STATUSES, Store, opposite_runner
from orchestrator.tui.header import render_header_fragments, render_usage_plain
from orchestrator.tui.modals import format_blind_verdict, format_task_detail
from orchestrator.usage.openrouter_bridge import UsageHub
from orchestrator.verify import capture_git_state, run_verify_cmd, slice_commit

TUI_STYLE = Style.from_dict(
    {
        "header": "bg:#141826 #e6edf3",
        "hdr.brand": "bg:#2b4c7e #ffffff bold",
        "hdr.brand2": "bg:#5a3286 #ffffff bold",
        "hdr.label": "#8fb3ff bold",
        "sep": "#556078",
        "ok": "#4ee48a bold",
        "warn": "#ffd166 bold",
        "err": "#ff5c77 bold",
        "accent": "#c9a9ff bold",
        "dim": "#8b949e",
        "frame.border": "#3c465c",
        "frame.label": "#c9a9ff bold",
        "focused.border": "#7c9dff",
        "task.sel": "bg:#263352 #ffffff bold",
        "task.ready": "#7cc6ff bold",
        "task.working": "#ffd166 bold",
        "task.reviewing": "#c9a9ff bold",
        "task.pass": "#4ee48a bold",
        "task.fix": "#ff7b72 bold",
        "task.done": "#6e7681",
        "status.bar": "bg:#1c2233 #d0d7de",
        "modal.bg": "bg:#10141f #e6edf3",
        "modal.title": "bg:#2b4c7e #ffffff bold",
    }
)


class OrchestratorTUI:
    """Interactive 3-pane TUI: Orchestrator Chat | Task Board | Live Stream / Diff / Blind Verdict."""

    def __init__(
        self,
        store: Store,
        session_id: str,
        usage_hub: UsageHub,
        config: HarnessConfig | None = None,
        pt_input=None,
        pt_output=None,
    ):
        self.store = store
        self.session_id = session_id
        self.usage_hub = usage_hub
        self.config = config or load_config()
        self._pt_input = pt_input
        self._pt_output = pt_output

        # Recover any tasks left in working/reviewing from a prior TUI exit/crash
        recovered = self.store.recover_orphaned_tasks(self.session_id)

        self._git_state: dict[str, Any] = capture_git_state(self.config.repo_root)
        self._selected_idx: int = 0
        self._inspector_tab: str = "stream"  # stream | diff | verdict | verify | task
        self._verify_output: str = (
            f"(Press F7 to run verification: {self.config.test_cmd})"
        )
        self._toast: str = (
            f"Recovered orphaned task(s) {recovered} -> ready. Press Enter to run."
            if recovered
            else "Ready. Tab switches pane; F3 opens full Usage; F5 switches Orchestrator."
        )
        self._toast_at: float = time.monotonic()

        # Overlay modal state: None | "usage" | "switch" | "new_task" | "commit" | "status" | "confirm_quota"
        self._modal: str | None = None
        self._pending_quota_task_id: int | None = None
        self._status_choice_idx: int = 0
        self._modal_scroll_buf = Buffer(read_only=True)

        # Form inputs for modals
        self._new_title = TextArea(multiline=False, height=1, prompt="Title    : ")
        self._new_desc = TextArea(multiline=False, height=1, prompt="Spec     : ")
        self._new_files = TextArea(multiline=False, height=1, prompt="Files    : ")
        self._new_verify = TextArea(multiline=False, height=1, prompt="Verify   : ")
        self._new_runner: str = "omp"

        self._commit_msg = TextArea(multiline=False, height=1, prompt="Commit msg: ")

        self._switch_engine: str = "omp"
        self._switch_model = TextArea(multiline=False, height=1, prompt="Model (blank=default): ")
        self._switch_effort = TextArea(
            multiline=False, height=1, prompt="Effort (blank/low/med/high/xhigh): "
        )

        # Start local control HTTP bridge for agy/omp orchestrator CLI calls
        self.bridge = ControlBridge(
            store=self.store,
            usage_hub=self.usage_hub,
            session_id_getter=lambda: self.session_id,
            config=self.config,
            on_tasks_changed=self._invalidate,
            is_task_running=lambda tid: self.pipeline.is_running(tid),
        )
        self.ctl_url = self.bridge.start()

        self.conductor = Conductor(
            store=self.store,
            session_id=self.session_id,
            ctl_url=self.ctl_url,
            config=self.config,
            usage_hub=self.usage_hub,
            on_update=self._schedule_stream_repaint,
        )
        self.pipeline = TaskPipeline(
            store=self.store,
            usage_hub=self.usage_hub,
            config=self.config,
            on_update=self._on_pipeline_update,
            on_stream_event=self._schedule_stream_repaint,
        )

        # Hook UsageHub refreshes into UI invalidation
        self.usage_hub._on_update = lambda _snap: self._schedule_stream_repaint()

        # Coalesced ~25 FPS background repaint loop so high-speed streams never block stdout
        self._repaint_wake = threading.Event()
        self._repaint_stop = threading.Event()
        self._repaint_thread = threading.Thread(
            target=self._repaint_loop, name="TUIRepaint", daemon=True
        )
        self._repaint_thread.start()

        # Main scrollable pane buffers
        self._chat_buf = Buffer(read_only=True)
        self._inspector_buf = Buffer(read_only=True)
        self._input_area = TextArea(
            height=3,
            multiline=False,
            wrap_lines=True,
            prompt="> ",
            accept_handler=self._on_chat_submit,
        )

        self._app: Application[Any] | None = None
        self._build_app()

    # -- Helpers --

    def _set_toast(self, msg: str) -> None:
        self._toast = msg
        self._toast_at = time.monotonic()
        self._invalidate()

    def _invalidate(self) -> None:
        if self._app is not None:
            try:
                self._refresh_buffers()
                self._app.invalidate()
            except Exception:
                pass

    def _schedule_stream_repaint(self) -> None:
        """Non-blocking signal for the 25 FPS repaint loop; never blocks agent stdout."""
        self._repaint_wake.set()

    def _repaint_loop(self) -> None:
        while not self._repaint_stop.is_set():
            self._repaint_wake.wait(0.25)
            if self._repaint_stop.is_set():
                break
            if not self._repaint_wake.is_set():
                continue
            self._repaint_wake.clear()
            self._invalidate()
            self._repaint_stop.wait(0.04)

    def _on_pipeline_update(self) -> None:
        """Called ONLY on task stage transitions (not per-token); refresh git asynchronously."""
        self._schedule_stream_repaint()

        def _refresh_git() -> None:
            self._git_state = capture_git_state(self.config.repo_root)
            self._schedule_stream_repaint()

        threading.Thread(target=_refresh_git, name="GitRefresh", daemon=True).start()

    def _tasks(self) -> list[dict[str, Any]]:
        return self.store.list_tasks(self.session_id)

    def _selected_task(self) -> dict[str, Any] | None:
        tasks = self._tasks()
        if not tasks:
            self._selected_idx = 0
            return None
        self._selected_idx = max(0, min(self._selected_idx, len(tasks) - 1))
        return tasks[self._selected_idx]

    def _session(self) -> dict[str, Any]:
        return self.store.get_session(self.session_id) or {}

    def _set_readonly_text(self, buf: Buffer, text: str, keep_end: bool = True) -> None:
        if buf.text == text:
            return
        pos = len(text) if keep_end else min(buf.cursor_position, len(text))
        buf.set_document(Document(text, cursor_position=pos), bypass_readonly=True)

    def _refresh_buffers(self) -> None:
        # 1. Orchestrator chat transcript + live streaming output
        msgs = self.store.list_chat(self.session_id, limit=80)
        chat_lines: list[str] = []
        if not msgs:
            sess = self._session()
            chat_lines.append(
                f"Connected to {sess.get('orchestrator_engine', '?').upper()} orchestrator "
                f"(model={sess.get('orchestrator_model') or 'default'}).\n"
                f"Describe what you want to build or fix in `{self.config.project_name}`.\n"
                "The orchestrator will queue tasks in READY with a runner suggestion (agy vs omp).\n"
            )
        for m in msgs:
            role = m["role"]
            eng = m.get("engine") or ""
            if role == "user":
                chat_lines.append(f"[YOU] {m['content']}\n")
            elif role == "orchestrator":
                chat_lines.append(f"[ORCH:{eng}] {m['content']}\n")
            elif role == "handoff":
                chat_lines.append(f"--- {m['content']} ---\n")
            else:
                chat_lines.append(f"[SYS] {m['content']}\n")
        if self.conductor.busy:
            live = self.conductor.live_stream_text or "...thinking..."
            chat_lines.append(f"[ORCH LIVE]\n{live}\n")
        self._set_readonly_text(self._chat_buf, "\n".join(chat_lines), keep_end=True)

        # 2. Inspector pane (depends on selected task + active tab)
        task = self._selected_task()
        if self._inspector_tab == "verify":
            self._set_readonly_text(self._inspector_buf, self._verify_output, keep_end=True)
        elif task is None:
            self._set_readonly_text(
                self._inspector_buf,
                "No tasks yet.\nAsk the orchestrator to break down work, or press F2 / 'n' to add one.",
                keep_end=False,
            )
        elif self._inspector_tab == "diff":
            diff = task.get("last_diff") or "(No diff captured yet for this task.)"
            self._set_readonly_text(self._inspector_buf, diff, keep_end=False)
        elif self._inspector_tab == "verdict":
            self._set_readonly_text(self._inspector_buf, format_blind_verdict(task), keep_end=False)
        elif self._inspector_tab == "task":
            self._set_readonly_text(self._inspector_buf, format_task_detail(task), keep_end=False)
        else:
            lines = [
                f"Task #{task['id']} [{task['status'].upper()}] {task['title']}",
                f"Owned: {', '.join(task['owned_files']) or '(unspecified)'}",
                f"Suggest: {task['suggested_runner']} ({task.get('suggestion_reason') or 'n/a'})",
                f"Assigned -> Worker: {task['worker_runner']}  |  Blind Reviewer: {task['reviewer_runner']}",
                "─" * 64,
            ]
            if task.get("last_error"):
                lines.append(f"ERROR: {task['last_error']}")
            live_lines = self.pipeline.get_live_lines(task["id"])
            if live_lines is not None:
                lines.extend(live_lines[-250:])
            else:
                events = self.store.list_events(self.session_id, task_id=task["id"], limit=150)
                for ev in events:
                    st = ev["stage"][:3].upper()
                    k = ev["kind"]
                    txt = (ev["payload"].get("text") or "").replace("\r", "")
                    if not txt and k == "usage":
                        txt = str(ev["payload"].get("data") or "")
                    if txt:
                        lines.append(f"[{st}:{k}] {txt[:220]}")
                if not events:
                    lines.append("(Waiting in READY. Focus Tasks pane: [w] Worker, [v] Reviewer, [Enter] Run)")
            self._set_readonly_text(self._inspector_buf, "\n".join(lines), keep_end=True)

        # 3. Usage modal text if open
        if self._modal == "usage":
            self._set_readonly_text(
                self._modal_scroll_buf,
                render_usage_plain(self.usage_hub.snapshot(), self._tasks()),
                keep_end=False,
            )

    # -- Renderers --

    def _render_header(self) -> list[tuple[str, str]]:
        tasks = self._tasks()
        active = sum(1 for t in tasks if t["status"] in ("working", "reviewing"))
        return render_header_fragments(
            self.usage_hub.snapshot(),
            self._session(),
            self._git_state,
            busy_orch=self.conductor.busy,
            active_workers=active,
            config=self.config,
        )

    def _task_cursor_pos(self) -> Point:
        """Keep the selected 3-line task card scrolled into view (middle line + ScrollOffsets=1)."""
        tasks = self._tasks()
        if not tasks:
            return Point(x=0, y=0)
        idx = max(0, min(self._selected_idx, len(tasks) - 1))
        return Point(x=0, y=idx * 3 + 1)

    def _make_task_mouse_handler(self, idx: int):
        def _handler(mouse_event: MouseEvent):
            tasks = self._tasks()
            if not tasks:
                return NotImplemented
            if mouse_event.event_type == MouseEventType.MOUSE_UP:
                self._selected_idx = max(0, min(idx, len(tasks) - 1))
                if self._app is not None and self._modal is None:
                    self._app.layout.focus(self._tasks_win)
                self._invalidate()
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_UP:
                if self._selected_idx > 0:
                    self._selected_idx -= 1
                    self._invalidate()
                return None
            if mouse_event.event_type == MouseEventType.SCROLL_DOWN:
                if self._selected_idx < len(tasks) - 1:
                    self._selected_idx += 1
                    self._invalidate()
                return None
            return NotImplemented

        return _handler

    def _render_task_list(self) -> list[tuple[Any, ...]]:
        tasks = self._tasks()
        if not tasks:
            return [("class:dim", "  No tasks queued yet. Chat with orchestrator or press F2 to add one.")]
        out: list[tuple[Any, ...]] = []
        status_cls = {
            "ready": "class:task.ready",
            "working": "class:task.working",
            "ready_for_review": "class:task.reviewing",
            "reviewing": "class:task.reviewing",
            "review_passed": "class:task.pass",
            "needs_fix": "class:task.fix",
            "done": "class:task.done",
            "failed": "class:err",
            "cancelled": "class:dim",
        }
        for idx, t in enumerate(tasks):
            mh = self._make_task_mouse_handler(idx)
            sel = idx == self._selected_idx
            pref = "▸ " if sel else "  "
            base = "class:task.sel" if sel else ""
            st = t["status"].upper()
            st_style = "class:task.sel" if sel else status_cls.get(t["status"], "")
            verdict = (t.get("last_review") or {}).get("verdict", "")
            v_badge = f" [{verdict}]" if verdict else ""
            out.append((base, f"{pref}#{t['id']} ", mh))
            out.append((st_style, f"[{st}]", mh))
            out.append((base, f" {t['title'][:36]}{v_badge}\n", mh))
            reason = (t.get("suggestion_reason") or "")[:44]
            sug = f"sug:{t['suggested_runner']}" + (f" ({reason})" if reason else "")
            files_s = ", ".join(t["owned_files"][:3])
            if len(t["owned_files"]) > 3:
                files_s += f" +{len(t['owned_files']) - 3}"
            out.append(
                (
                    "class:dim",
                    f"    W:[{t['worker_runner']}] R:[{t['reviewer_runner']}] | {sug}\n"
                    f"    files: {files_s or '(any)'}\n",
                    mh,
                )
            )
        return out

    def _render_status_bar(self) -> list[tuple[str, str]]:
        return [
            ("class:status.bar", f" {self._toast} "),
            (
                "class:dim",
                " │ [Tab]Pane [F2]NewTask [F3]Usage [F4]Refresh [F5]SwitchOrch [F6]Commit [F7]Test [Ctrl+Q]Quit ",
            ),
        ]

    # -- Actions --

    def _on_chat_submit(self, buff: Buffer) -> bool:
        text = buff.text.strip()
        if not text:
            return False
        ok, msg = self.conductor.send_user_message_async(text)
        self._set_toast(msg if not ok else "Sent to orchestrator...")
        return False

    def _check_quota_guard(self, runner: str) -> str | None:
        snap = self.usage_hub.snapshot()
        if runner == "agy":
            g = snap.get("google_ai") or {}
            if g.get("guard") == "guard":
                pct = (g.get("min_gemini_fraction") or 0.0) * 100.0
                return f"Google AI quota is critically low ({pct:.1f}% remaining)!"
        else:
            o = snap.get("openrouter") or {}
            if o.get("guard") == "guard":
                rem = float((o.get("credits") or {}).get("remaining") or 0.0)
                return f"OpenRouter balance is critically low (${rem:.2f} remaining)!"
        return None

    def _launch_selected_task(self, ignore_quota_guard: bool = False) -> None:
        task = self._selected_task()
        if not task:
            self._set_toast("No task selected.")
            return

        if task["status"] == "ready_for_review":
            ok, msg = self.pipeline.start_blind_review_async(task["id"])
            self._set_toast(msg)
            return

        if task["status"] not in ("ready", "needs_fix", "failed", "cancelled"):
            self._set_toast(f"Task #{task['id']} is in state `{task['status']}`.")
            return

        if not ignore_quota_guard:
            warn = self._check_quota_guard(task["worker_runner"])
            if warn:
                self._pending_quota_task_id = task["id"]
                self._modal = "confirm_quota"
                self._set_toast(warn + " Press y to proceed anyway or Esc to cancel.")
                return

        auto_review = bool(self._session().get("auto_review", 1))
        ok, msg = self.pipeline.start_task_async(task["id"], auto_review=auto_review)
        self._inspector_tab = "stream"
        self._set_toast(msg)

    def _toggle_worker_runner(self) -> None:
        task = self._selected_task()
        if not task or task["status"] in ("working", "reviewing", "done"):
            return
        nxt = opposite_runner(task["worker_runner"])
        self.store.update_task(task["id"], worker_runner=nxt)
        self._set_toast(f"Task #{task['id']} Stage 1 Worker -> {nxt}")

    def _toggle_reviewer_runner(self) -> None:
        task = self._selected_task()
        if not task or task["status"] in ("reviewing", "done"):
            return
        nxt = opposite_runner(task["reviewer_runner"])
        self.store.update_task(task["id"], reviewer_runner=nxt)
        self._set_toast(f"Task #{task['id']} Stage 2 Blind Reviewer -> {nxt}")

    def _toggle_auto_review(self) -> None:
        cur = bool(self._session().get("auto_review", 1))
        self.store.update_session(self.session_id, auto_review=not cur)
        self._set_toast(f"Stage 2 Blind Review auto-start: {'ON' if not cur else 'OFF'}")

    def _run_quick_verify(self) -> None:
        task = self._selected_task()
        cmd = (task.get("verify_cmd") or "") if task else ""
        eff = cmd or self.config.test_cmd
        self._inspector_tab = "verify"
        self._verify_output = f"Running verification: {eff}..."
        self._set_toast("Running verification command...")

        def _work() -> None:
            res = run_verify_cmd(
                self.config.repo_root,
                cmd=cmd,
                default_cmd=self.config.test_cmd,
            )
            status = "PASS" if res["ok"] else f"FAIL (rc={res['returncode']})"
            self._verify_output = f"Command: {res['cmd']}\nResult : {status}\n\n{res['output']}"
            self._set_toast(f"Verification {status}")

        threading.Thread(target=_work, daemon=True).start()

    def _open_commit_modal(self) -> None:
        task = self._selected_task()
        if not task:
            self._set_toast("No task selected.")
            return
        if not task.get("owned_files"):
            self._set_toast(f"Task #{task['id']} has no declared owned_files to stage safely.")
            return
        self._commit_msg.text = f"feat: {task['title'].lower()}"
        self._modal = "commit"
        assert self._app is not None
        self._app.layout.focus(self._commit_msg)
        self._invalidate()

    def _do_slice_commit(self) -> None:
        task = self._selected_task()
        if not task:
            self._close_modal()
            return
        msg = self._commit_msg.text.strip()
        res = slice_commit(
            self.config.repo_root,
            task["owned_files"],
            msg,
            git_user_name=self.config.git_user_name,
            git_user_email=self.config.git_user_email,
        )
        self._close_modal()
        if res.get("ok"):
            self.store.update_task(task["id"], status="done", commit_sha=res["sha"])
            self._git_state = capture_git_state(self.config.repo_root)
            self._set_toast(f"Committed slice {res['sha']} ({len(res['staged'])} files) locally.")
        else:
            self._set_toast(f"Commit refused/failed: {res.get('error')}")

    def _open_switch_modal(self) -> None:
        cur = self._session().get("orchestrator_engine", "agy")
        self._switch_engine = opposite_runner(cur)
        self._switch_model.text = ""
        self._switch_effort.text = ""
        self._modal = "switch"
        assert self._app is not None
        self._app.layout.focus(self._switch_model)
        self._invalidate()

    def _do_switch_orchestrator(self) -> None:
        self.conductor.switch_engine(
            self._switch_engine,
            new_model=self._switch_model.text.strip(),
            new_effort=self._switch_effort.text.strip(),
        )
        self._close_modal()
        self._set_toast(f"Switched orchestrator to {self._switch_engine} with handoff digest.")

    def _open_new_task_modal(self) -> None:
        self._new_title.text = ""
        self._new_desc.text = ""
        self._new_files.text = ""
        self._new_verify.text = ""
        self._new_runner = "omp"
        self._modal = "new_task"
        assert self._app is not None
        self._app.layout.focus(self._new_title)
        self._invalidate()

    def _do_create_task(self) -> None:
        title = self._new_title.text.strip()
        desc = self._new_desc.text.strip() or title
        if not title:
            self._set_toast("Task title is required.")
            return
        files = [f.strip() for f in self._new_files.text.split(",") if f.strip()]
        t = self.store.create_task(
            session_id=self.session_id,
            title=title,
            description=desc,
            owned_files=files,
            verify_cmd=self._new_verify.text.strip(),
            suggested_runner=self._new_runner,
            suggestion_reason="manual task",
        )
        self._close_modal()
        self._selected_idx = max(0, len(self._tasks()) - 1)
        self._set_toast(
            f"Queued Task #{t['id']} in READY (W:{t['worker_runner']} R:{t['reviewer_runner']})."
        )

    def _open_status_modal(self) -> None:
        task = self._selected_task()
        if not task:
            self._set_toast("No task selected.")
            return
        if self.pipeline.is_running(task["id"]):
            self._set_toast(f"Task #{task['id']} is actively running — press [k] to kill it first.")
            return
        cur = task.get("status", "ready")
        self._status_choice_idx = (
            MANUAL_TASK_STATUSES.index(cur) if cur in MANUAL_TASK_STATUSES else 0
        )
        self._modal = "status"
        self._invalidate()

    def _do_set_task_status(self, new_status: str | None = None) -> None:
        task = self._selected_task()
        if not task:
            self._close_modal()
            return
        if self.pipeline.is_running(task["id"]):
            self._close_modal()
            self._set_toast(f"Task #{task['id']} is actively running — press [k] to kill it first.")
            return
        target = new_status or MANUAL_TASK_STATUSES[self._status_choice_idx]
        if target not in MANUAL_TASK_STATUSES:
            self._close_modal()
            return
        old = task["status"]
        updates: dict[str, Any] = {"status": target}
        if target in ("ready", "ready_for_review", "review_passed", "done"):
            updates["last_error"] = ""
        self.store.update_task(task["id"], **updates)
        self._close_modal()
        self._set_toast(f"Task #{task['id']} status: {old} -> {target}")

    def _render_status_modal(self) -> list[tuple[str, str]]:
        task = self._selected_task()
        if not task:
            return [("class:dim", "No task selected.")]
        out: list[tuple[str, str]] = [
            ("class:hdr.label", f"Task #{task['id']}: "),
            ("", f"{task['title'][:52]}\n"),
            ("class:dim", f"Current status: {task['status'].upper()}\n\n"),
        ]
        for idx, st in enumerate(MANUAL_TASK_STATUSES):
            sel = idx == self._status_choice_idx
            pref = "▸ " if sel else "  "
            style = "class:task.sel" if sel else ""
            cur_tag = " (current)" if st == task["status"] else ""
            out.append((style, f"{pref}[{idx + 1}] {st.upper():<17}{cur_tag}\n"))
        out.append(("class:dim", "\n [Up/Down] Select   [Enter / 1-7] Apply   [Esc] Cancel "))
        return out

    def _close_modal(self) -> None:
        self._modal = None
        self._pending_quota_task_id = None
        if self._app is not None:
            self._app.layout.focus(self._tasks_win)
        self._invalidate()

    # -- Layout & Keybindings --

    def _build_app(self) -> None:
        self._chat_win = Window(
            content=BufferControl(buffer=self._chat_buf, focusable=True),
            wrap_lines=True,
            right_margins=[ScrollbarMargin(display_arrows=True)],
        )
        self._tasks_ctrl = FormattedTextControl(
            text=self._render_task_list,
            get_cursor_position=self._task_cursor_pos,
            focusable=True,
            show_cursor=False,
        )
        self._tasks_win = Window(
            content=self._tasks_ctrl,
            wrap_lines=False,
            scroll_offsets=ScrollOffsets(top=1, bottom=1),
            right_margins=[ScrollbarMargin(display_arrows=True)],
            always_hide_cursor=True,
        )
        self._inspector_win = Window(
            content=BufferControl(buffer=self._inspector_buf, focusable=True),
            wrap_lines=True,
            right_margins=[ScrollbarMargin(display_arrows=True)],
        )

        focus_ring = [self._input_area, self._tasks_win, self._inspector_win, self._chat_win]

        def _is_tasks_focused() -> bool:
            return (
                self._app is not None
                and self._app.layout.has_focus(self._tasks_win)
                and self._modal is None
            )

        def _no_modal() -> bool:
            return self._modal is None

        def _in_modal(name: str) -> Condition:
            return Condition(lambda: self._modal == name)

        header = Window(
            content=FormattedTextControl(text=self._render_header),
            height=2,
            style="class:header",
        )
        status_bar = Window(
            content=FormattedTextControl(text=self._render_status_bar),
            height=1,
            style="class:status.bar",
        )

        left_pane = HSplit(
            [
                Frame(self._chat_win, title="Orchestrator Chat (Ctrl+X abort)"),
                Frame(self._input_area, title="Message Orchestrator (Enter to send)", height=5),
            ],
            width=D(weight=48),
        )
        right_pane = HSplit(
            [
                Frame(
                    self._tasks_win,
                    title="Task Board ([w]Worker [v]Reviewer [s]Status [Enter]Run [k]Kill [a]AutoStg2)",
                    height=D(weight=45),
                ),
                Frame(
                    self._inspector_win,
                    title=lambda: (
                        "Inspector: "
                        + " ".join(
                            f"[{i}:{lbl.upper()}]" if self._inspector_tab == lbl else f" {i}:{lbl} "
                            for i, lbl in [
                                (1, "stream"),
                                (2, "diff"),
                                (3, "verdict"),
                                (4, "verify"),
                                (5, "task"),
                            ]
                        )
                    ),
                    height=D(weight=55),
                ),
            ],
            width=D(weight=52),
        )

        body = HSplit([header, VSplit([left_pane, right_pane]), status_bar])

        usage_modal = ConditionalContainer(
            Frame(
                HSplit(
                    [
                        Window(
                            content=BufferControl(buffer=self._modal_scroll_buf, focusable=True),
                            wrap_lines=True,
                        ),
                        Window(
                            content=FormattedTextControl(
                                [("class:dim", " [F4] Refresh Now   [Esc] Close ")]
                            ),
                            height=1,
                        ),
                    ]
                ),
                title="Google AI Plan + OpenRouter Usage Details",
                style="class:modal.bg",
                width=D(min=60, preferred=96, max=115),
                height=D(min=16, preferred=28, max=38),
            ),
            filter=_in_modal("usage"),
        )

        new_task_modal = ConditionalContainer(
            Frame(
                HSplit(
                    [
                        self._new_title,
                        self._new_desc,
                        self._new_files,
                        self._new_verify,
                        Window(
                            content=FormattedTextControl(
                                lambda: [
                                    ("class:hdr.label", f"Default Worker: [{self._new_runner}] "),
                                    ("class:dim", "(Ctrl+T toggle agy/omp | Enter create | Esc cancel)"),
                                ]
                            ),
                            height=1,
                        ),
                    ]
                ),
                title="Create Task (lands in READY)",
                style="class:modal.bg",
                width=D(min=56, preferred=78),
                height=8,
            ),
            filter=_in_modal("new_task"),
        )

        commit_modal = ConditionalContainer(
            Frame(
                HSplit(
                    [
                        Window(
                            content=FormattedTextControl(
                                lambda: [
                                    (
                                        "class:dim",
                                        f"Stages ONLY owned files: "
                                        f"{(self._selected_task() or {}).get('owned_files', [])}\n"
                                        "Creates a local git commit only — NEVER pushes.",
                                    )
                                ]
                            ),
                            height=2,
                        ),
                        self._commit_msg,
                        Window(
                            content=FormattedTextControl(
                                [("class:dim", " [Enter] Commit Slice   [Esc] Cancel ")]
                            ),
                            height=1,
                        ),
                    ]
                ),
                title="Safe Slice Commit",
                style="class:modal.bg",
                width=D(min=56, preferred=76),
                height=7,
            ),
            filter=_in_modal("commit"),
        )

        switch_modal = ConditionalContainer(
            Frame(
                HSplit(
                    [
                        Window(
                            content=FormattedTextControl(
                                lambda: [
                                    ("class:accent", f"Target Orchestrator: {self._switch_engine.upper()} "),
                                    ("class:dim", "(Ctrl+T toggle agy/omp)"),
                                ]
                            ),
                            height=1,
                        ),
                        self._switch_model,
                        self._switch_effort,
                        Window(
                            content=FormattedTextControl(
                                [("class:dim", " [Enter] Switch with Handoff   [Esc] Cancel ")]
                            ),
                            height=1,
                        ),
                    ]
                ),
                title="Switch Orchestrator (with Handoff)",
                style="class:modal.bg",
                width=D(min=56, preferred=76),
                height=7,
            ),
            filter=_in_modal("switch"),
        )

        quota_modal = ConditionalContainer(
            Frame(
                HSplit(
                    [
                        Window(
                            content=FormattedTextControl(
                                lambda: [
                                    ("class:err", "Low quota / balance guard triggered!\n"),
                                    ("class:dim", "Press [y] to run anyway, or [Esc] to cancel and switch runner."),
                                ]
                            ),
                            height=3,
                        )
                    ]
                ),
                title="Quota Guard Warning",
                style="class:modal.bg",
                width=66,
                height=5,
            ),
            filter=_in_modal("confirm_quota"),
        )

        status_modal = ConditionalContainer(
            Frame(
                Window(
                    content=FormattedTextControl(text=self._render_status_modal),
                ),
                title="Change Task Status",
                style="class:modal.bg",
                width=D(min=56, preferred=68),
                height=14,
            ),
            filter=_in_modal("status"),
        )

        root = FloatContainer(
            content=body,
            floats=[
                Float(content=usage_modal),
                Float(content=new_task_modal),
                Float(content=commit_modal),
                Float(content=switch_modal),
                Float(content=status_modal),
                Float(content=quota_modal),
            ],
        )

        kb = KeyBindings()

        @kb.add("c-q")
        def _quit(event) -> None:
            event.app.exit()

        @kb.add("escape", filter=Condition(lambda: self._modal is not None))
        def _esc_modal(event) -> None:
            self._close_modal()

        @kb.add("tab", filter=Condition(_no_modal))
        def _next_pane(event) -> None:
            cur = event.app.layout.current_window
            for i, w in enumerate(focus_ring):
                target_w = w.window if hasattr(w, "window") else w
                if cur == target_w:
                    nxt = focus_ring[(i + 1) % len(focus_ring)]
                    event.app.layout.focus(nxt)
                    return
            event.app.layout.focus(self._tasks_win)

        @kb.add("tab", filter=_in_modal("new_task"))
        def _new_task_tab(event) -> None:
            fields = [self._new_title, self._new_desc, self._new_files, self._new_verify]
            cur = event.app.layout.current_window
            for i, f in enumerate(fields):
                if cur == f.window:
                    event.app.layout.focus(fields[(i + 1) % len(fields)])
                    return
            event.app.layout.focus(fields[0])

        @kb.add("tab", filter=_in_modal("switch"))
        def _switch_tab(event) -> None:
            fields = [self._switch_model, self._switch_effort]
            cur = event.app.layout.current_window
            event.app.layout.focus(fields[1] if cur == fields[0].window else fields[0])

        @kb.add("c-t", filter=_in_modal("new_task"))
        def _toggle_new_runner(event) -> None:
            self._new_runner = opposite_runner(self._new_runner)
            self._invalidate()

        @kb.add("c-t", filter=_in_modal("switch"))
        def _toggle_switch_engine(event) -> None:
            self._switch_engine = opposite_runner(self._switch_engine)
            self._invalidate()

        @kb.add("c-j", filter=_in_modal("new_task"))
        @kb.add("enter", filter=_in_modal("new_task"))
        def _submit_new_task(event) -> None:
            self._do_create_task()

        @kb.add("enter", filter=_in_modal("commit"))
        def _submit_commit(event) -> None:
            self._do_slice_commit()

        @kb.add("c-j", filter=_in_modal("switch"))
        @kb.add("enter", filter=_in_modal("switch"))
        def _submit_switch(event) -> None:
            self._do_switch_orchestrator()

        @kb.add("y", filter=_in_modal("confirm_quota"))
        def _confirm_quota_yes(event) -> None:
            self._close_modal()
            self._launch_selected_task(ignore_quota_guard=True)

        @kb.add("up", filter=_in_modal("status"))
        def _status_up(event) -> None:
            self._status_choice_idx = (self._status_choice_idx - 1) % len(MANUAL_TASK_STATUSES)
            self._invalidate()

        @kb.add("down", filter=_in_modal("status"))
        def _status_down(event) -> None:
            self._status_choice_idx = (self._status_choice_idx + 1) % len(MANUAL_TASK_STATUSES)
            self._invalidate()

        @kb.add("enter", filter=_in_modal("status"))
        def _status_enter(event) -> None:
            self._do_set_task_status()

        for _idx, _st in enumerate(MANUAL_TASK_STATUSES, 1):
            def _make_status_shortcut(target_status: str):
                def _pick(event) -> None:
                    self._do_set_task_status(target_status)

                return _pick

            kb.add(str(_idx), filter=_in_modal("status"))(_make_status_shortcut(_st))

        @kb.add("f2", filter=Condition(_no_modal))
        def _f2_new_task(event) -> None:
            self._open_new_task_modal()

        @kb.add("f3")
        def _f3_usage(event) -> None:
            if self._modal == "usage":
                self._close_modal()
            else:
                self._modal = "usage"
                self._refresh_buffers()
                event.app.layout.focus(self._modal_scroll_buf)
                self._invalidate()

        @kb.add("f4")
        def _f4_refresh(event) -> None:
            self.usage_hub.trigger_refresh("all")
            self._git_state = capture_git_state(self.config.repo_root)
            self._set_toast("Refreshing Google AI Plan + OpenRouter usage...")

        @kb.add("f5", filter=Condition(_no_modal))
        @kb.add("c-s", filter=Condition(_no_modal))
        def _f5_switch(event) -> None:
            self._open_switch_modal()

        @kb.add("f6", filter=Condition(_no_modal))
        def _f6_commit(event) -> None:
            self._open_commit_modal()

        @kb.add("f7", filter=Condition(_no_modal))
        def _f7_verify(event) -> None:
            self._run_quick_verify()

        @kb.add("c-x", filter=Condition(_no_modal))
        def _abort_orch(event) -> None:
            if self.conductor.cancel():
                self._set_toast("Aborted active orchestrator turn.")
            else:
                self._set_toast("No active orchestrator turn.")

        tasks_cond = Condition(_is_tasks_focused)
        non_input_cond = Condition(
            lambda: self._app is not None
            and not self._app.layout.has_focus(self._input_area)
            and self._modal is None
        )

        @kb.add("up", filter=tasks_cond)
        def _task_up(event) -> None:
            if self._selected_idx > 0:
                self._selected_idx -= 1
                self._invalidate()

        @kb.add("down", filter=tasks_cond)
        def _task_down(event) -> None:
            tasks = self._tasks()
            if self._selected_idx < len(tasks) - 1:
                self._selected_idx += 1
                self._invalidate()

        @kb.add("pageup", filter=tasks_cond)
        def _task_pgup(event) -> None:
            if self._selected_idx > 0:
                self._selected_idx = max(0, self._selected_idx - 4)
                self._invalidate()

        @kb.add("pagedown", filter=tasks_cond)
        def _task_pgdn(event) -> None:
            tasks = self._tasks()
            if tasks and self._selected_idx < len(tasks) - 1:
                self._selected_idx = min(len(tasks) - 1, self._selected_idx + 4)
                self._invalidate()

        @kb.add("home", filter=tasks_cond)
        def _task_home(event) -> None:
            if self._selected_idx != 0:
                self._selected_idx = 0
                self._invalidate()

        @kb.add("end", filter=tasks_cond)
        def _task_end(event) -> None:
            tasks = self._tasks()
            if tasks and self._selected_idx != len(tasks) - 1:
                self._selected_idx = len(tasks) - 1
                self._invalidate()

        @kb.add("w", filter=tasks_cond)
        def _task_w(event) -> None:
            self._toggle_worker_runner()

        @kb.add("v", filter=tasks_cond)
        def _task_v(event) -> None:
            self._toggle_reviewer_runner()

        @kb.add("s", filter=tasks_cond)
        def _task_s(event) -> None:
            self._open_status_modal()

        @kb.add("a", filter=tasks_cond)
        def _task_a(event) -> None:
            self._toggle_auto_review()

        @kb.add("enter", filter=tasks_cond)
        @kb.add("r", filter=tasks_cond)
        def _task_run(event) -> None:
            self._launch_selected_task()

        @kb.add("k", filter=tasks_cond)
        def _task_kill(event) -> None:
            t = self._selected_task()
            if t and self.pipeline.cancel_task(t["id"]):
                self._set_toast(f"Killed active process tree for Task #{t['id']}.")
            elif t and t["status"] in ("working", "reviewing"):
                nxt = "ready_for_review" if t["status"] == "reviewing" else "ready"
                self.store.update_task(
                    t["id"], status=nxt, last_error="Reset orphaned status by user"
                )
                self._set_toast(f"Reset orphaned Task #{t['id']} -> {nxt}.")
            else:
                self._set_toast("Selected task is not running.")

        @kb.add("n", filter=tasks_cond)
        def _task_new(event) -> None:
            self._open_new_task_modal()

        @kb.add("c", filter=tasks_cond)
        def _task_commit(event) -> None:
            self._open_commit_modal()

        @kb.add("u", filter=non_input_cond)
        def _task_usage(event) -> None:
            self._modal = "usage"
            self._refresh_buffers()
            event.app.layout.focus(self._modal_scroll_buf)
            self._invalidate()

        @kb.add("1", filter=non_input_cond)
        def _tab_stream(event) -> None:
            self._inspector_tab = "stream"
            self._invalidate()

        @kb.add("2", filter=non_input_cond)
        @kb.add("d", filter=non_input_cond)
        def _tab_diff(event) -> None:
            self._inspector_tab = "diff"
            self._invalidate()

        @kb.add("3", filter=non_input_cond)
        @kb.add("b", filter=non_input_cond)
        def _tab_verdict(event) -> None:
            self._inspector_tab = "verdict"
            self._invalidate()

        @kb.add("4", filter=non_input_cond)
        def _tab_verify(event) -> None:
            self._inspector_tab = "verify"
            self._invalidate()

        @kb.add("5", filter=non_input_cond)
        @kb.add("t", filter=non_input_cond)
        def _tab_task(event) -> None:
            self._inspector_tab = "task"
            self._invalidate()

        self._refresh_buffers()
        self._app = Application(
            layout=Layout(root, focused_element=self._input_area),
            key_bindings=kb,
            style=TUI_STYLE,
            full_screen=True,
            mouse_support=True,
            input=self._pt_input,
            output=self._pt_output,
        )

    def run(self) -> None:
        assert self._app is not None
        try:
            self._app.run()
        finally:
            self._repaint_stop.set()
            self._repaint_wake.set()
            self.conductor.cancel()
            self.pipeline.cancel_all()
            self.bridge.stop()
            self.usage_hub.stop()
