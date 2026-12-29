"""Entrypoint: `orchestrator [--repo PATH] [--orchestrator agy|omp] [--usage-only]`."""
from __future__ import annotations

import argparse
import pathlib
import sys

from orchestrator.config import ensure_state_dirs, load_config, render_starter_config
from orchestrator.store import Store
from orchestrator.tui.app import OrchestratorTUI
from orchestrator.tui.header import render_usage_plain
from orchestrator.tui.modals import run_launch_gate
from orchestrator.usage.openrouter_bridge import UsageHub


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="orchestrator",
        description="Coding Orchestration Harness (Antigravity + OMP Dual-Engine TUI)",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Target git repository root (defaults to current working directory or ORCH_REPO_ROOT)",
    )
    parser.add_argument(
        "--init-config",
        action="store_true",
        help="Write a starter .orchestrator.toml in the target repository and exit",
    )
    parser.add_argument(
        "--orchestrator",
        choices=["agy", "omp"],
        default=None,
        help="Skip Launch Gate engine prompt and start directly with agy or omp",
    )
    parser.add_argument("--model", default="", help="Model override for orchestrator")
    parser.add_argument("--effort", default="", help="Reasoning/thinking effort override")
    parser.add_argument("--resume", action="store_true", help="Resume the most recent session")
    parser.add_argument(
        "--no-auto-review",
        action="store_true",
        help="Pause after Stage 1 worker instead of auto-starting Stage 2 Blind Reviewer",
    )
    parser.add_argument(
        "--usage-only",
        action="store_true",
        help="Print live Google AI Plan + OpenRouter usage and exit",
    )
    args = parser.parse_args(argv)

    cfg = load_config(args.repo)

    if args.init_config:
        target = cfg.repo_root / ".orchestrator.toml"
        if target.exists():
            print(f"Config already exists: {target}", file=sys.stderr)
            return 1
        target.write_text(render_starter_config(cfg.repo_root), encoding="utf-8")
        print(f"Created {target}")
        return 0

    ensure_state_dirs(cfg)
    store = Store(cfg.db_path)
    usage_hub = UsageHub(store=store, config=cfg)

    if args.usage_only:
        usage_hub.google_ai.refresh(force=True)
        usage_hub.openrouter.refresh(force=True)
        print(render_usage_plain(usage_hub.snapshot()))
        store.close()
        return 0

    try:
        if args.resume:
            sess = store.latest_session()
            if not sess:
                print("No prior session found; opening Launch Gate...", file=sys.stderr)
                gate = run_launch_gate(store, usage_hub, config=cfg)
                if gate is None:
                    return 0
                if gate["mode"] == "resume":
                    sess = gate["session"]
                else:
                    sess = store.create_session(
                        orchestrator_engine=gate["engine"],
                        orchestrator_model=gate["model"],
                        orchestrator_effort=gate["effort"],
                        auto_review=gate["auto_review"],
                    )
        elif args.orchestrator:
            sess = store.create_session(
                orchestrator_engine=args.orchestrator,
                orchestrator_model=args.model,
                orchestrator_effort=args.effort,
                auto_review=not args.no_auto_review,
            )
        else:
            gate = run_launch_gate(store, usage_hub, config=cfg)
            if gate is None:
                return 0
            if gate["mode"] == "resume":
                sess = gate["session"]
            else:
                sess = store.create_session(
                    orchestrator_engine=gate["engine"],
                    orchestrator_model=gate["model"],
                    orchestrator_effort=gate["effort"],
                    auto_review=gate["auto_review"],
                )

        usage_hub.start()
        tui = OrchestratorTUI(
            store=store,
            session_id=sess["id"],
            usage_hub=usage_hub,
            config=cfg,
        )
        tui.run()
        return 0
    finally:
        usage_hub.stop()
        store.close()


if __name__ == "__main__":
    sys.exit(main())
