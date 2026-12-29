"""Unit tests for agy/omp adapters, strict blind-reviewer isolation, conductor handoff, and ctl API."""
import json
import pathlib
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request

from orchestrator.adapters.agy import AgyAdapter, parse_agy_stream_line
from orchestrator.adapters.base import AgentEvent, AgentSpec, RunResult
from orchestrator.adapters.omp import OmpAdapter, parse_omp_json_line
from orchestrator.conductor import Conductor
from orchestrator.config import HarnessConfig
from orchestrator.ctl import ControlBridge
from orchestrator.pipeline import (
    TaskPipeline,
    apply_mechanical_guardrails,
    parse_blind_verdict,
)
from orchestrator.store import Store


class _FakeAdapter:
    """Deterministic fake adapter recording every AgentSpec it receives."""

    def __init__(self, engine: str, handler):
        self.engine = engine
        self._handler = handler
        self.calls: list[AgentSpec] = []

    def run(self, spec: AgentSpec, on_event=None, on_handle=None) -> RunResult:
        self.calls.append(spec)
        return self._handler(spec, on_event)


class AdapterAndPipelineTests(unittest.TestCase):
    def test_agy_and_omp_command_builders_and_isolation_flags(self):
        agy = AgyAdapter()
        omp = OmpAdapter()
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            ref_dir = root / "ref-docs"
            ref_dir.mkdir()
            logs_dir = root / ".orchestrator" / "runs"
            sess_dir = root / ".orchestrator" / "omp_sessions"

            # Reviewer on agy must NEVER receive --conversation even if session_id somehow passed
            rev_agy = AgentSpec(
                engine="agy",
                role="reviewer",
                prompt="Review diff",
                cwd=root,
                add_dirs=[ref_dir],
                session_id="should-never-leak",
                read_only=True,
                run_logs_dir=logs_dir,
            )
            cmd_agy, _ = agy.build_command(rev_agy)
            self.assertNotIn("--conversation", cmd_agy)
            self.assertIn("--add-dir", cmd_agy)
            self.assertIn(str(ref_dir), cmd_agy)

            # Reviewer on omp must use --no-session, read-only tools, and omit --model when default
            rev_omp = AgentSpec(
                engine="omp",
                role="reviewer",
                prompt="Review diff",
                cwd=root,
                add_dirs=[ref_dir],
                model="",
                session_id="should-never-leak",
                read_only=True,
                run_logs_dir=logs_dir,
                omp_sessions_dir=sess_dir,
            )
            cmd_omp, stdin_omp = omp.build_command(rev_omp)
            self.assertIn("--no-session", cmd_omp)
            self.assertIn("--tools", cmd_omp)
            self.assertIn("read,grep,glob,bash", cmd_omp)
            self.assertNotIn("--model", cmd_omp)
            self.assertNotIn("--session-id", cmd_omp)
            self.assertEqual(stdin_omp, "Review diff")
            self.assertIn("--add-dir", cmd_omp)
            self.assertIn(str(ref_dir), cmd_omp)

    def test_stream_parsers(self):
        evs, meta = parse_agy_stream_line(
            json.dumps(
                {
                    "conversation_id": "conv-123",
                    "type": "result",
                    "response": "Done!",
                    "usage": {"total_tokens": 420},
                }
            )
        )
        self.assertEqual(meta["session_id"], "conv-123")
        self.assertEqual(meta["final_text"], "Done!")
        self.assertEqual(meta["usage"]["total_tokens"], 420)
        self.assertTrue(any(e.kind == "text" for e in evs))

        # Native agy --output-format stream-json nested envelopes (step_update + result)
        evs_tc, _ = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-native",
                        "step_index": 2,
                        "state": "ACTIVE",
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "tool_info": {"name": "read_file", "parameters": {"Path": "README.md"}},
                    },
                }
            )
        )
        self.assertEqual(evs_tc[0].kind, "tool_call")
        self.assertEqual(evs_tc[0].text, "read_file")

        evs_tr, _ = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-native",
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "tool",
                        "tool_name": "read_file",
                        "tool_info": {"name": "read_file", "output": "270 lines"},
                    },
                }
            )
        )
        self.assertEqual(evs_tr[0].kind, "tool_result")
        self.assertIn("270 lines", evs_tr[0].text)

        evs_td, meta_td = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-native",
                        "step_index": 3,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "hello ",
                    },
                }
            )
        )
        self.assertEqual(meta_td["text_chunk"], "hello ")
        self.assertEqual(evs_td[0].kind, "text")

        verdict_obj = {
            "verdict": "PASS",
            "summary": "All checks passed.",
            "tests_run": [{"cmd": "pytest", "passed": True, "detail": "ok"}],
            "contract_checks": {
                "owned_files_only": True,
                "policy_checks_ok": True,
                "code_quality_ok": True,
            },
            "findings": [],
        }
        evs_res, meta_res = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-native",
                        "status": "SUCCESS",
                        "response": json.dumps(verdict_obj) + "\n",
                        "structured_output": verdict_obj,
                        "usage": {"input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
                    },
                }
            )
        )
        self.assertEqual(meta_res["session_id"], "conv-native")
        self.assertEqual(meta_res["usage"]["total_tokens"], 150)
        parsed = parse_blind_verdict(meta_res["final_text"])
        self.assertEqual(parsed["verdict"], "PASS")
        self.assertTrue(any(e.kind == "usage" for e in evs_res))
        self.assertTrue(any(e.kind == "text" and e.data.get("final") for e in evs_res))

        evs_err, meta_err = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "result",
                    "result": {"status": "ERROR", "error": "quota exceeded"},
                }
            )
        )
        self.assertEqual(meta_err["error"], "quota exceeded")
        self.assertTrue(any(e.kind == "error" for e in evs_err))

        evs_serr, meta_serr = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "ERROR",
                        "error": "stream interrupted",
                    },
                }
            )
        )
        self.assertEqual(meta_serr["error"], "stream interrupted")
        self.assertTrue(any(e.kind == "error" for e in evs_serr))

        _, meta_fb = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "structured_output": {},
                        "response": json.dumps(verdict_obj),
                    },
                }
            )
        )
        self.assertEqual(parse_blind_verdict(meta_fb["final_text"])["verdict"], "PASS")

        _, meta_str_so = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "structured_output": json.dumps(verdict_obj),
                    },
                }
            )
        )
        self.assertEqual(parse_blind_verdict(meta_str_so["final_text"])["verdict"], "PASS")

        _, meta_dict_resp = parse_agy_stream_line(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "response": verdict_obj,
                    },
                }
            )
        )
        self.assertEqual(parse_blind_verdict(meta_dict_resp["final_text"])["verdict"], "PASS")

        prose_multi = 'Checked {"unrelated": 1} first.\nThen final:\n' + json.dumps(verdict_obj)
        self.assertEqual(parse_blind_verdict(prose_multi)["verdict"], "PASS")

        _, ometa_yield = parse_omp_json_line(
            json.dumps(
                {
                    "type": "tool_execution_start",
                    "toolName": "yield",
                    "args": {"data": verdict_obj},
                }
            )
        )
        self.assertEqual(ometa_yield["yield_data"]["data"]["verdict"], "PASS")

        oevs, ometa = parse_omp_json_line(
            json.dumps(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "hello"},
                }
            )
        )
        self.assertEqual(ometa["text_chunk"], "hello")
        self.assertEqual(oevs[0].kind, "text")

    def test_strict_blind_review_zero_worker_context_and_autostart(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
            (repo / "worker.py").write_text("def run():\n    pass\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "worker.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            store = Store(":memory:")
            sess = store.create_session("agy", auto_review=True)
            task = store.create_task(
                session_id=sess["id"],
                title="Add process call",
                description="Call process() inside worker.py",
                acceptance_criteria="worker.py calls process()",
                owned_files=["worker.py"],
                suggested_runner="omp",
                reviewer_runner="agy",
            )

            secret_canary = "WORKER_PRIVATE_CANARY_98765"
            adapters: dict[str, _FakeAdapter] = {}

            def _omp_worker(spec: AgentSpec, on_event):
                (repo / "worker.py").write_text("def run():\n    process()\n", encoding="utf-8")
                if on_event:
                    on_event(AgentEvent(kind="thought", text=f"Secret reasoning: {secret_canary}"))
                    on_event(AgentEvent(kind="text", text=f"Worker claims: {secret_canary}"))
                return RunResult(
                    ok=True,
                    returncode=0,
                    final_text=f"Summary: {secret_canary}",
                    usage={"total_tokens": 111},
                    duration_s=1.2,
                )

            def _agy_reviewer(spec: AgentSpec, on_event):
                verdict = {
                    "verdict": "PASS",
                    "summary": "Verified diff and tests cleanly.",
                    "tests_run": [{"cmd": "unittest", "passed": True, "detail": "1 ok"}],
                    "contract_checks": {
                        "owned_files_only": True,
                        "policy_checks_ok": True,
                        "code_quality_ok": True,
                    },
                    "findings": [],
                }
                return RunResult(
                    ok=True,
                    returncode=0,
                    final_text=json.dumps(verdict),
                    usage={"total_tokens": 222},
                    duration_s=0.9,
                )

            adapters["omp"] = _FakeAdapter("omp", _omp_worker)
            adapters["agy"] = _FakeAdapter("agy", _agy_reviewer)

            cfg = HarnessConfig(repo_root=repo)
            pipe = TaskPipeline(
                store=store,
                config=cfg,
                adapter_factory=lambda eng: adapters[eng],
            )
            final_task = pipe.run_task_sync(task["id"], auto_review=True)

            self.assertEqual(final_task["status"], "review_passed")
            self.assertEqual(final_task["last_review"]["verdict"], "PASS")
            self.assertEqual(len(adapters["omp"].calls), 1)
            self.assertEqual(len(adapters["agy"].calls), 1)

            # HARD ISOLATION CHECK: Blind reviewer received ZERO worker context
            rev_spec = adapters["agy"].calls[0]
            self.assertEqual(rev_spec.role, "reviewer")
            self.assertEqual(rev_spec.session_id, "")
            self.assertTrue(rev_spec.read_only)
            self.assertNotIn(secret_canary, rev_spec.prompt)
            self.assertIn("process()", rev_spec.prompt)

            live = pipe.get_live_lines(task["id"])
            self.assertIsNotNone(live)
            self.assertTrue(any("Stage 1 Worker started" in ln for ln in live))
            self.assertTrue(any("Blind Review verdict: PASS" in ln for ln in live))
            store.close()

    def test_streaming_deltas_coalesce_without_triggering_state_updates(self):
        with tempfile.TemporaryDirectory() as td:
            repo = pathlib.Path(td)
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True, capture_output=True)
            (repo / "a.py").write_text("x=1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            store = Store(":memory:")
            sess = store.create_session("agy", auto_review=False)
            task = store.create_task(
                sess["id"], "Stream speed", "Test", owned_files=["a.py"], suggested_runner="omp"
            )

            state_updates = 0
            stream_events = 0

            def _worker(spec, on_event):
                for tok in ["Checking", " ", "worker.py", " ", "main", " ", "loop"]:
                    on_event(AgentEvent(kind="thought", text=tok))
                return RunResult(ok=True, returncode=0, final_text="done", duration_s=0.1)

            def _on_state():
                nonlocal state_updates
                state_updates += 1

            def _on_stream():
                nonlocal stream_events
                stream_events += 1

            pipe = TaskPipeline(
                store=store,
                config=HarnessConfig(repo_root=repo),
                adapter_factory=lambda _e: _FakeAdapter("omp", _worker),
                on_update=_on_state,
                on_stream_event=_on_stream,
            )
            pipe.run_task_sync(task["id"], auto_review=False)

            self.assertEqual(stream_events, 7)
            self.assertLessEqual(state_updates, 2)
            live = pipe.get_live_lines(task["id"]) or []
            self.assertTrue(any("Checking worker.py main loop" in ln for ln in live))
            ev_rows = [
                e for e in store.list_events(sess["id"], task_id=task["id"]) if e["kind"] == "thought"
            ]
            self.assertEqual(len(ev_rows), 1)
            self.assertEqual(ev_rows[0]["payload"]["text"], "Checking worker.py main loop")
            store.close()

    def test_mechanical_guardrails_override_false_pass(self):
        verdict = parse_blind_verdict(
            '```json\n{"verdict":"PASS","summary":"looks fine","tests_run":[],'
            '"contract_checks":{"owned_files_only":true,"policy_checks_ok":true,"code_quality_ok":true},'
            '"findings":[]}\n```'
        )
        guarded = apply_mechanical_guardrails(
            verdict,
            audit={"owned_files_ok": False, "out_of_slice": ["other.py"], "reference_dirty": []},
            policy_scan={
                "ok": False,
                "violations": [
                    {"file": "src/app.py", "reason": "Leftover breakpoint()", "line": "breakpoint()"}
                ],
            },
        )
        self.assertEqual(guarded["verdict"], "CHANGES_REQUESTED")
        self.assertFalse(guarded["contract_checks"]["owned_files_only"])
        self.assertFalse(guarded["contract_checks"]["policy_checks_ok"])
        self.assertEqual(len(guarded["findings"]), 2)

    def test_control_bridge_and_conductor_switch(self):
        store = Store(":memory:")
        sess = store.create_session("agy", "gemini-4-neon-high")
        bridge = ControlBridge(store, usage_hub=None, session_id_getter=lambda: sess["id"])
        url = bridge.start()
        try:
            req = urllib.request.Request(
                url + "/api/tasks",
                data=json.dumps(
                    {
                        "title": "Extract auth helper",
                        "description": "Deduplicate token validation helpers",
                        "owned_files": ["src/auth/tokens.py"],
                        "suggested_runner": "omp",
                        "suggestion_reason": "Focused single-file refactor",
                    }
                ).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(body["ok"])
            self.assertEqual(body["task"]["status"], "ready")
            self.assertEqual(body["task"]["worker_runner"], "omp")
            self.assertEqual(body["task"]["reviewer_runner"], "agy")
            tid = body["task"]["id"]

            # Update task status via ControlBridge API
            st_req = urllib.request.Request(
                f"{url}/api/tasks/{tid}/status",
                data=json.dumps({"status": "done"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(st_req, timeout=5) as resp:
                st_body = json.loads(resp.read().decode("utf-8"))
            self.assertTrue(st_body["ok"])
            self.assertEqual(st_body["task"]["status"], "done")

            # Reject invalid/live status via ControlBridge API
            bad_req = urllib.request.Request(
                f"{url}/api/tasks/{tid}/status",
                data=json.dumps({"status": "working"}).encode("utf-8"),
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            ctx.exception.close()

            cond = Conductor(store=store, session_id=sess["id"], ctl_url=url)
            handoff = cond.switch_engine("omp", new_model="", new_effort="medium")
            self.assertIn("agy -> omp", handoff)
            self.assertIn("Extract auth helper", handoff)
            updated = store.get_session(sess["id"])
            self.assertEqual(updated["orchestrator_engine"], "omp")
            self.assertEqual(updated["engine_session_id"], "")
        finally:
            bridge.stop()
            store.close()


if __name__ == "__main__":
    unittest.main()
