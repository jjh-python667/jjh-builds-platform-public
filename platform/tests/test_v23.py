"""Independent synthetic coverage of the registry, scheduler and schema upgrade."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from contextlib import closing
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from core.service import APIError, Platform
from core.v23_adapter import MockAdapter, Outcome
from core.v23_orchestrator import Orchestrator
from core import migrate, v23_schema
from test_v222_migration import seed_old_database


class V23Tests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.platform = Platform(self.root)
        self.addCleanup(self.platform.close)
        self.clock = 1000
        self.api = Orchestrator(self.platform, clock=lambda: self.clock)

    def create(self, key="workflow-1", **fields):
        return self.api.create(key, {"title": "Develop a Python project", **fields})[0]

    def test_generated_identity_and_registration_validation(self):
        with self.api.transaction() as conn:
            new = self.api.agents.create(conn, {"name": "Third", "capabilities": ["python.write"]})
            self.assertRegex(new["agent_id"], r"^agt_[a-f0-9]{32}$")
            with self.assertRaisesRegex(APIError, "INVALID_AGENT"):
                self.api.agents.create(conn, {"name": "Spoof", "agent_id": new["agent_id"]})
            with self.assertRaisesRegex(APIError, "INVALID_AGENT_SCOPE"):
                self.api.agents.create(conn, {"name": "Cross", "capabilities": [], "project_permissions": ["other"]})

    def test_review_rework_and_result(self):
        task_id = self.create()["task_id"]
        results = [self.api.step() for _ in range(4)]
        self.assertEqual([item["state"] for item in results],
                         ["awaiting_review", "rework", "awaiting_review", "succeeded"])
        steps = results[-1]["executions"]
        self.assertEqual([item["phase"] for item in steps], ["write", "review", "write", "review"])
        self.assertEqual(steps[0]["agent_id"], steps[2]["agent_id"])
        self.assertEqual(steps[1]["agent_id"], steps[3]["agent_id"])
        self.assertNotEqual(steps[0]["agent_id"], steps[1]["agent_id"])
        self.assertIn("subtracts", steps[1]["output"])
        self.assertIn("a + b", results[-1]["result"])
        self.assertIsNone(self.api.step())
        events = [item["event"] for item in self.api.audit() if item["task_id"] == task_id]
        self.assertEqual(events.count("workflow.handoff"), 2)
        self.assertIn("workflow.rework_requested", events)
        self.assertIn("workflow.succeeded", events)

    def test_offline_disabled_scope_and_independent_review(self):
        self.create()
        with self.api.transaction() as conn:
            self.api.agents.update(conn, "mock-v23-writer", {"status": "offline"})
        self.assertIsNone(self.api.step())
        with self.api.transaction() as conn:
            self.api.agents.update(conn, "mock-v23-writer", {"status": "online", "project_permissions": []})
        self.assertIsNone(self.api.step())
        with self.api.transaction() as conn:
            self.api.agents.update(conn, "mock-v23-writer", {"project_permissions": ["demo"],
                                   "capabilities": ["python.write", "python.review"]})
            self.api.agents.update(conn, "mock-v23-reviewer", {"status": "disabled"})
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.assertIsNone(self.api.step())
        with self.api.transaction() as conn:
            self.api.agents.update(conn, "mock-v23-reviewer", {"status": "online"})
        self.assertEqual(self.api.step()["state"], "rework")

    def test_failure_retry_and_terminal_failure(self):
        self.create(scenario="failure_once")
        self.assertEqual(self.api.step()["executions"][0]["error"], "MOCK_FAILURE")
        self.assertEqual(self.api.step()["executions"][1]["attempt"], 2)
        for _ in range(3):
            self.api.step()
        failed = self.create("workflow-2")
        with patch.object(self.api.adapter, "execute", side_effect=RuntimeError("private detail")):
            self.api.step()
            result = self.api.step()
        self.assertEqual(result["task_id"], failed["task_id"])
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"], "ADAPTER_ERROR")
        self.assertNotIn("private detail", str(result))

    def test_timeout_restart_and_late_completion_fence(self):
        task_id = self.create()["task_id"]
        abandoned = self.api._claim()
        self.assertEqual(self.api.detail(task_id)["state"], "running")
        self.platform.close()
        self.clock += 16
        restarted_platform = Platform(self.root)
        self.addCleanup(restarted_platform.close)
        restored = Orchestrator(restarted_platform, clock=lambda: self.clock)
        result = restored.step()
        self.assertEqual([step["state"] for step in result["executions"]], ["timed_out", "succeeded"])
        restored._finish(abandoned, Outcome(output="stale"))
        self.assertEqual(restored.detail(task_id), result)

    def test_two_connections_and_busy_agent(self):
        self.create()
        self.create("workflow-2")
        reached, release = Event(), Event()

        class Blocking(MockAdapter):
            def execute(self, work):
                reached.set()
                if not release.wait(5):
                    raise TimeoutError()
                return super().execute(work)

        self.api.adapter = Blocking()
        other = Platform(self.root)
        self.addCleanup(other.close)
        concurrent = Orchestrator(other)
        with ThreadPoolExecutor(max_workers=2) as pool:
            work = pool.submit(self.api.step)
            try:
                self.assertTrue(reached.wait(5))
                concurrent.clock = self.api.clock
                with concurrent.transaction() as conn:
                    self.assertEqual(concurrent.agents.get(conn, "mock-v23-writer")["status"], "busy")
                    with self.assertRaisesRegex(APIError, "AGENT_BUSY"):
                        concurrent.agents.update(conn, "mock-v23-writer", {"status": "disabled"})
                self.assertIsNone(pool.submit(concurrent.step).result(timeout=5))
            finally:
                release.set()
            task = work.result(timeout=5)
        self.assertEqual(len(task["executions"]), 1)

    def test_user_approval_and_legacy_routes_cannot_claim(self):
        task = self.create(approval_required=True)
        task_id = task["task_id"]
        self.assertIsNone(self.api.step())
        self.assertIsNone(self.platform.dispatch_next("legacy-key"))
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.platform.dispatch_next("legacy-key-2", task_id=task_id)
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.platform.approval(task_id, True, task["revision"])
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.platform.cancel(task_id)
        self.api.approve(task_id, True, task["revision"])
        with self.assertRaisesRegex(APIError, "NOT_AWAITING_APPROVAL"):
            self.api.approve(task_id, True, task["revision"])
        for _ in range(4):
            result = self.api.step()
        self.assertEqual(result["state"], "succeeded")
        denied = self.create("workflow-2", approval_required=True)
        result = self.api.approve(denied["task_id"], False, denied["revision"])
        self.assertEqual(result["error"], "APPROVAL_REJECTED")

    def test_idempotency_and_moved_task(self):
        task = self.create()
        self.assertEqual(self.create()["task_id"], task["task_id"])
        with self.assertRaisesRegex(APIError, "IDEMPOTENCY_CONFLICT"):
            self.create(approval_required=True)
        claimed = self.api._claim()
        with self.api.transaction() as conn:
            conn.execute("UPDATE demo_tasks SET project='other' WHERE task_id=?", (task["task_id"],))
        self.api._finish(claimed, Outcome(output="forbidden"))
        for operation in (self.create, lambda: self.api.detail(task["task_id"])):
            with self.assertRaisesRegex(APIError, "NOT_FOUND"):
                operation()
        self.assertEqual(self.api.listing(), [])
        self.assertIsNone(self.api.step())
        self.assertTrue(all(event["task_id"] is None for event in self.api.audit()))

    def test_hard_process_exit_recovers_claim(self):
        task_id = self.create()["task_id"]
        snippet = """
import os
import sys
from pathlib import Path
from core.service import Platform
from core.v23_orchestrator import Orchestrator
platform = Platform(Path(sys.argv[1]))
claim = Orchestrator(platform, clock=lambda: 1000)._claim()
os._exit(77 if claim is not None else 78)
"""
        proc = subprocess.run([sys.executable, "-B", "-c", snippet, str(self.root)], timeout=10)
        self.assertEqual(proc.returncode, 77)
        self.clock += 16
        result = self.api.step()
        self.assertEqual(result["task_id"], task_id)
        self.assertEqual(result["executions"][0]["state"], "timed_out")
        self.assertEqual(result["executions"][1]["attempt"], 2)

    def test_v22_migration_can_revalidate_after_v23_workflow(self):
        source = seed_old_database(self.root / "legacy-migrated", "demo", 1)
        target = self.root / "migrated-destination"
        self.assertEqual(migrate.migrate(source, target)["status"], "applied")
        migrated = Platform(target)
        try:
            api = Orchestrator(migrated)
            api.create("migrated-v23", {"title": "New workflow"})
            for _ in range(4):
                result = api.step()
            self.assertEqual(result["state"], "succeeded")
            self.assertEqual(migrate.migrate(source, target)["status"], "already_applied")
        finally:
            migrated.close()

    def test_migration_preserves_legacy_history_and_rolls_back_ddl(self):
        root = self.root / "legacy"
        old = Platform(root)
        self.addCleanup(old.close)
        task, _ = old.submit("legacy-key", "noop")
        task_id = task["task_id"]
        old.dispatch_next("legacy-dispatch")
        original = old.audit(task_id)
        with patch.dict(v23_schema.DDL, {"v23_failure": "CREATE FAIL"}):
            with self.assertRaises(sqlite3.OperationalError):
                Orchestrator(old)
        with old.engine.store.transaction():
            self.assertEqual(v23_schema.extension_objects(old.engine.store._conn), {})
        Orchestrator(old)
        Orchestrator(old)
        self.assertEqual(old.audit(task_id), original)
        self.assertEqual(old.dispatch_next("legacy-dispatch")["task_id"], task_id)
        self.assertTrue(old.result(task_id)["simulated"])
        with old.engine.store.transaction():
            conn = old.engine.store._conn
            row = conn.execute("SELECT backup_name FROM v23_migration").fetchone()
        with closing(sqlite3.connect(root / row[0])) as snapshot:
            self.assertEqual(v23_schema.extension_objects(snapshot), {})
            self.assertEqual(snapshot.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
