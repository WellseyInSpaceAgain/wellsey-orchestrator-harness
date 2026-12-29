"""Unit tests for Google AI Plan usage parsing, burn-rate, OpenRouter summary, and TUI header."""
import datetime
import unittest

from orchestrator.config import HarnessConfig
from orchestrator.tui.header import render_header_fragments, render_usage_plain
from orchestrator.usage.google_ai import (
    compute_burn_rate_pct_per_hr,
    parse_agy_usage_payload,
)
from orchestrator.usage.openrouter_bridge import make_sparkline, summarize_openrouter

LIVE_AGY_SAMPLE = {
    "conversation_id": "",
    "status": "SUCCESS",
    "response": (
        "Gemini Models\tWeekly Limit Remaining\t94%\t2027-01-03T13:51:01Z\n"
        "Gemini Models\tFive Hour Limit Remaining\t84%\t2026-12-29T14:39:41Z\n"
        "Claude and GPT models\tWeekly Limit Remaining\t100%\t\n"
        "Claude and GPT models\tFive Hour Limit Remaining\t100%\t\n"
    ),
    "command": {
        "name": "usage",
        "data": {
            "description": "Shared quota info",
            "groups": [
                {
                    "name": "Gemini Models",
                    "description": "Gemini Neon, Carbon, Helium, Hydrogen",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.9361,
                            "reset_time": "2027-01-03T13:51:01Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.8367,
                            "reset_time": "2026-12-29T14:39:41Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {"id": "3p-weekly", "name": "Weekly Limit Remaining", "window": "weekly", "remaining_fraction": 1.0},
                        {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1.0},
                    ],
                },
            ],
        },
    },
}


class UsageParsingTests(unittest.TestCase):
    def test_parse_live_agy_usage_schema(self):
        now = datetime.datetime(2026, 12, 29, 11, 54, 41, tzinfo=datetime.timezone.utc)
        parsed = parse_agy_usage_payload(LIVE_AGY_SAMPLE, now=now)
        self.assertTrue(parsed["ok"])
        self.assertEqual(parsed["guard"], "ok")
        self.assertAlmostEqual(parsed["gemini_5h"]["remaining_pct"], 83.7, places=1)
        self.assertEqual(parsed["gemini_5h"]["reset_in"], "2h45m")
        self.assertAlmostEqual(parsed["gemini_weekly"]["remaining_pct"], 93.6, places=1)
        self.assertEqual(parsed["gemini_weekly"]["reset_in"], "5d1h")
        self.assertEqual(parsed["third_party_5h"]["remaining_pct"], 100.0)

    def test_quota_guard_triggers_when_low(self):
        low = {
            "status": "SUCCESS",
            "command": {
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-5h", "name": "5h", "window": "5h", "remaining_fraction": 0.08}
                            ],
                        }
                    ]
                }
            },
        }
        parsed = parse_agy_usage_payload(low)
        self.assertEqual(parsed["guard"], "guard")

    def test_burn_rate_and_reset_boundary(self):
        samples = [
            {"snapshot": {"fetched_at": 1000.0, "gemini_5h": {"remaining_fraction": 0.50}}},
            {"snapshot": {"fetched_at": 2000.0, "gemini_5h": {"remaining_fraction": 1.00}}},
            {"snapshot": {"fetched_at": 3800.0, "gemini_5h": {"remaining_fraction": 0.90}}},
        ]
        rate = compute_burn_rate_pct_per_hr(samples, "gemini_5h")
        self.assertAlmostEqual(rate, 20.0, places=1)

    def test_openrouter_summary_and_header_rendering(self):
        raw_or = {
            "configured": True,
            "credits": {"total_credits": 25.0, "total_usage": 10.5, "remaining": 14.5},
            "key": {"label": "dev-key", "usage": 10.5, "limit": 25.0},
            "activity": [
                {"date": "2026-12-27", "model": "deepseek/deepseek-flash", "usage": 0.4, "requests": 40, "prompt_tokens": 10000, "completion_tokens": 3000},
                {"date": "2026-12-28", "model": "deepseek/deepseek-flash", "usage": 1.2, "requests": 95, "prompt_tokens": 25000, "completion_tokens": 8000},
            ],
        }
        or_sum = summarize_openrouter(raw_or)
        self.assertEqual(or_sum["guard"], "ok")
        self.assertEqual(len(or_sum["sparkline"]), 2)
        self.assertEqual(or_sum["top_models"][0]["model"], "deepseek/deepseek-flash")
        self.assertEqual(len(make_sparkline([0.1, 0.5, 1.0])), 3)

        snap = {"google_ai": parse_agy_usage_payload(LIVE_AGY_SAMPLE), "openrouter": or_sum}
        cfg = HarnessConfig(repo_root=".", project_name="demo-repo")
        frags = render_header_fragments(
            snap,
            {"orchestrator_engine": "omp", "orchestrator_model": "", "auto_review": 1},
            {"head": "01c1369", "dirty_count": 0},
            config=cfg,
        )
        flat = "".join(t for _, t in frags)
        self.assertIn("Google AI", flat)
        self.assertIn("OpenRouter", flat)
        self.assertIn("$14.50", flat)
        self.assertIn("demo-repo@01c1369", flat)

        plain = render_usage_plain(snap)
        self.assertIn("GOOGLE AI PLAN USAGE", plain)
        self.assertIn("OPENROUTER USAGE", plain)
        self.assertIn("deepseek/deepseek-flash", plain)

    def test_tui_instantiation_headless(self):
        from prompt_toolkit.input.defaults import DummyInput
        from prompt_toolkit.layout.mouse_handlers import MouseHandlers
        from prompt_toolkit.layout.screen import Screen, WritePosition
        from prompt_toolkit.output.defaults import DummyOutput
        from orchestrator.store import Store
        from orchestrator.tui.app import OrchestratorTUI
        from orchestrator.usage.openrouter_bridge import UsageHub

        store = Store(":memory:")
        sess = store.create_session("agy", auto_review=True)
        store.create_task(
            sess["id"],
            "Sample task",
            "Verify TUI renders",
            owned_files=["orchestrator/config.py"],
            suggested_runner="omp",
            suggestion_reason="Focused config tweak",
        )
        hub = UsageHub(store=store)
        tui = OrchestratorTUI(
            store=store,
            session_id=sess["id"],
            usage_hub=hub,
            pt_input=DummyInput(),
            pt_output=DummyOutput(),
        )
        try:
            tui._refresh_buffers()
            self.assertTrue(len(tui._render_header()) > 0)
            self.assertTrue(len(tui._render_task_list()) > 0)
            self.assertTrue(len(tui._render_status_bar()) > 0)

            for i in range(10):
                store.create_task(
                    sess["id"], f"Task {i + 2}", "Desc", owned_files=[f"f{i}.py"]
                )

            tui._selected_idx = 10
            self.assertEqual(tui._task_cursor_pos().y, 31)
            scr = Screen(default_char=None)
            tui._tasks_win.write_to_screen(
                scr,
                MouseHandlers(),
                WritePosition(xpos=0, ypos=0, width=60, height=9),
                parent_style="",
                erase_bg=False,
                z_index=None,
            )
            self.assertGreater(tui._tasks_win.vertical_scroll, 0)
        finally:
            tui._repaint_stop.set()
            tui._repaint_wake.set()
            tui.bridge.stop()
            store.close()


if __name__ == "__main__":
    unittest.main()
