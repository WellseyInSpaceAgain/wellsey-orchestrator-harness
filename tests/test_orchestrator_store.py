"""Unit tests for SQLite store, config loading, file-ownership locks, and verification helpers."""
import pathlib
import subprocess
import tempfile
import unittest

from orchestrator.config import load_config, render_starter_config
from orchestrator.locks import audit_changes, find_lock_conflicts, patterns_overlap
from orchestrator.store import Store
from orchestrator.verify import check_diff_policies, run_verify_cmd, slice_commit


class StoreAndLocksTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.sess = self.store.create_session("agy", "gemini-4-neon-high", "high", auto_review=True)

    def tearDown(self):
        self.store.close()

    def test_session_task_defaults_to_ready_and_opposite_reviewer(self):
        t1 = self.store.create_task(
            session_id=self.sess["id"],
            title="Fix worker retry loop",
            description="Add backoff inside worker loop",
            owned_files=["src/worker.py", "tests/test_worker.py"],
            suggested_runner="omp",
            suggestion_reason="Scoped Python fix",
        )
        self.assertEqual(t1["status"], "ready")
        self.assertEqual(t1["worker_runner"], "omp")
        self.assertEqual(t1["reviewer_runner"], "agy")
        self.assertEqual(t1["cycle"], 1)

        t2 = self.store.create_task(
            session_id=self.sess["id"],
            title="Redesign lock scheduler",
            description="Refactor distributed locking engine",
            owned_files=["src/scheduler.py"],
            suggested_runner="agy",
            suggestion_reason="Complex concurrency change",
        )
        self.assertEqual(t2["worker_runner"], "agy")
        self.assertEqual(t2["reviewer_runner"], "omp")

    def test_patterns_overlap_and_lock_conflicts(self):
        self.assertTrue(patterns_overlap("web/*", "web/app.js"))
        self.assertTrue(patterns_overlap("src\\api\\routes.py", "src/api/routes.py"))
        self.assertFalse(patterns_overlap("src/api/routes.py", "src/api/schemas.py"))

        t1 = self.store.create_task(
            self.sess["id"], "Task 1", "Desc", owned_files=["src/api/routes.py"]
        )
        self.store.update_task(t1["id"], status="working")

        tasks = self.store.list_tasks(self.sess["id"])
        conflicts = find_lock_conflicts(["src/api/routes.py"], tasks)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0]["task_id"], t1["id"])

        self.assertEqual(find_lock_conflicts(["src/db/models.py"], tasks), [])
        self.assertEqual(
            find_lock_conflicts(["src/api/routes.py"], tasks, exclude_task_id=t1["id"]),
            [],
        )

    def test_recover_orphaned_tasks_on_restart(self):
        t1 = self.store.create_task(self.sess["id"], "Orphan work", "Desc", owned_files=["a.py"])
        t2 = self.store.create_task(self.sess["id"], "Orphan rev", "Desc", owned_files=["b.py"])
        self.store.update_task(t1["id"], status="working")
        self.store.update_task(t2["id"], status="reviewing")

        recovered = self.store.recover_orphaned_tasks(self.sess["id"])
        self.assertEqual(sorted(recovered), sorted([t1["id"], t2["id"]]))
        self.assertEqual(self.store.get_task(t1["id"])["status"], "ready")
        self.assertEqual(self.store.get_task(t2["id"])["status"], "ready_for_review")

    def test_diff_policy_scanner(self):
        rules = [
            {"pattern": r"\bbreakpoint\s*\(", "reason": "Leftover debugger breakpoint()", "path_prefix": "src/"},
            {"pattern": r"\bTODO_REMOVE\b", "reason": "Temporary marker"},
        ]
        bad_diff = (
            "diff --git a/src/service.py b/src/service.py\n"
            "+++ b/src/service.py\n"
            "@@ -1,2 +1,5 @@\n"
            "+# comment mentioning breakpoint() is ignored\n"
            "+breakpoint()\n"
            "+x = 'TODO_REMOVE'\n"
        )
        res = check_diff_policies(bad_diff, rules=rules)
        self.assertFalse(res["ok"])
        self.assertEqual(len(res["violations"]), 2)

        # File outside path_prefix should not trigger the scoped rule
        other_diff = (
            "diff --git a/tests/test_debug.py b/tests/test_debug.py\n"
            "+++ b/tests/test_debug.py\n"
            "+breakpoint()\n"
        )
        self.assertTrue(check_diff_policies(other_diff, rules=rules)["ok"])

        # Empty rules always pass
        self.assertTrue(check_diff_policies(bad_diff, rules=[])["ok"])

    def test_toml_config_loading_and_starter_template(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            (root / ".orchestrator.toml").write_text(
                render_starter_config(root)
                + '\n[[policy.forbidden_patterns]]\npattern = "print\\\\("\nreason = "Use logger"\npath_prefix = "src/"\n',
                encoding="utf-8",
            )
            cfg = load_config(root)
            self.assertEqual(cfg.project_name, root.name)
            self.assertIn("README.md", cfg.context_files)
            self.assertEqual(len(cfg.forbidden_patterns), 1)
            self.assertEqual(cfg.forbidden_patterns[0]["path_prefix"], "src/")

    def test_run_verify_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            res = run_verify_cmd(root, cmd='python3 -c "print(42)"')
            self.assertTrue(res["ok"])
            self.assertIn("42", res["output"])

    def test_git_audit_and_safe_slice_commit(self):
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            subprocess.run(["git", "-C", str(root), "init"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-C", str(root), "config", "user.name", "Test"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(root), "config", "user.email", "test@example.com"],
                check=True,
                capture_output=True,
            )
            (root / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "b.py").write_text("y = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(root), "add", "a.py", "b.py"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(root), "commit", "-m", "init"], check=True, capture_output=True)

            (root / "a.py").write_text("x = 2\n", encoding="utf-8")
            (root / "b.py").write_text("y = 2\n", encoding="utf-8")

            audit = audit_changes(root, ["a.py"])
            self.assertEqual(audit["in_slice"], ["a.py"])
            self.assertEqual(audit["out_of_slice"], ["b.py"])
            self.assertFalse(audit["owned_files_ok"])

            bad = slice_commit(root, ["."], "nope")
            self.assertFalse(bad["ok"])

            good = slice_commit(root, ["a.py"], "fix: update a")
            self.assertTrue(good["ok"], good)
            self.assertEqual(good["staged"], ["a.py"])
            audit_after = audit_changes(root, ["a.py"])
            self.assertEqual(audit_after["in_slice"], [])
            self.assertEqual(audit_after["out_of_slice"], ["b.py"])


if __name__ == "__main__":
    unittest.main()
