"""Shared adapter types and cross-platform process-tree management (psutil)."""
from __future__ import annotations

import dataclasses
import pathlib
import subprocess
import threading
from typing import Any, Callable

import psutil


@dataclasses.dataclass
class AgentEvent:
    kind: str  # thought | tool_call | tool_result | text | usage | status | error | done
    text: str = ""
    data: dict[str, Any] = dataclasses.field(default_factory=dict)


@dataclasses.dataclass
class AgentSpec:
    engine: str  # "agy" | "omp"
    role: str  # "orchestrator" | "worker" | "reviewer"
    prompt: str
    cwd: pathlib.Path
    system_prompt: str = ""
    add_dirs: list[pathlib.Path] = dataclasses.field(default_factory=list)
    model: str = ""
    effort: str = ""
    session_id: str = ""  # Only used for orchestrator; NEVER passed for reviewer
    read_only: bool = False
    json_schema_path: pathlib.Path | None = None
    env: dict[str, str] = dataclasses.field(default_factory=dict)
    run_id: str = ""
    run_logs_dir: pathlib.Path | None = None
    omp_sessions_dir: pathlib.Path | None = None


@dataclasses.dataclass
class RunResult:
    ok: bool
    returncode: int
    final_text: str = ""
    session_id: str = ""
    usage: dict[str, Any] = dataclasses.field(default_factory=dict)
    duration_s: float = 0.0
    error: str = ""
    cancelled: bool = False


def kill_process_tree(pid: int, timeout_s: float = 2.0) -> None:
    """Terminate a process and all its descendants cleanly across Linux, macOS, and Windows."""
    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return
    try:
        children = parent.children(recursive=True)
    except psutil.Error:
        children = []
    procs = children + [parent]
    for p in procs:
        try:
            p.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(procs, timeout=timeout_s)
    for p in alive:
        try:
            p.kill()
        except psutil.Error:
            pass


class RunningHandle:
    """Handle to an in-flight subprocess agent turn supporting clean cancellation."""

    def __init__(self, proc: subprocess.Popen[str]):
        self.proc = proc
        self._cancelled = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def cancel(self) -> None:
        self._cancelled.set()
        if self.proc.poll() is None:
            kill_process_tree(self.proc.pid)


EventCallback = Callable[[AgentEvent], None]
HandleCallback = Callable[[RunningHandle], None]


class AgentAdapter:
    """Common interface implemented by AgyAdapter and OmpAdapter."""

    engine: str = ""

    def build_command(self, spec: AgentSpec) -> tuple[list[str], str | None]:
        """Return (argv, optional_stdin_text)."""
        raise NotImplementedError

    def run(
        self,
        spec: AgentSpec,
        on_event: EventCallback | None = None,
        on_handle: HandleCallback | None = None,
    ) -> RunResult:
        raise NotImplementedError
