"""Agent engine adapters for Antigravity (agy) and Oh My Pi (omp)."""
from orchestrator.adapters.agy import AgyAdapter
from orchestrator.adapters.base import AgentAdapter, AgentEvent, AgentSpec, RunResult, RunningHandle
from orchestrator.adapters.omp import OmpAdapter


def get_adapter(engine: str) -> AgentAdapter:
    if engine == "agy":
        return AgyAdapter()
    if engine == "omp":
        return OmpAdapter()
    raise ValueError(f"Unsupported engine: {engine!r} (expected 'agy' or 'omp')")


__all__ = [
    "AgentAdapter",
    "AgentEvent",
    "AgentSpec",
    "AgyAdapter",
    "OmpAdapter",
    "RunResult",
    "RunningHandle",
    "get_adapter",
]
