from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import test_mock_platform as baseline
from core.agents import MockAgent
from core.service import APIError, Platform
from core.storage import DemoDatabaseError, DemoStore, StoreUnavailable
from worker.worker import pai_worker as worker


def deferred_fault_table(conn):
    conn.execute("CREATE TABLE parent(id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE child(parent REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED)")


class AlternateMock(MockAgent):
    agent_id = "mock-alternate"


class FixTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def make_platform(self, **options):
        platform = Platform(self.root, **options)
        self.addCleanup(platform.close)
        return platform

    def test_normal_commit_and_rollback(self):
        platform = self.make_platform()
        store = platform.engine.store
        kept, _ = platform.submit("normal-001", "noop")
        with self.assertRaisesRegex(RuntimeError, "abort"):
            with store.transaction():
                platform.submit("normal-002", "noop")
                raise RuntimeError("abort")
        self.assertEqual(store.list_task_ids(), [kept["task_id"]])
        self.assertFalse(store._conn.in_transaction)

    def test_repeated_failed_commit_preserves_same_connection(self):
        platform = self.make_platform()
        store = platform.engine.store
        conn = store._conn
        deferred_fault_table(conn)
        for count in range(3):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "FOREIGN KEY"):
                with store.transaction():
                    conn.execute("INSERT INTO child VALUES (1)")
                    platform.submit(f"fault-{count:04d}", "noop")
            self.assertIs(store._conn, conn)
            self.assertFalse(conn.in_transaction)
            self.assertEqual(store.list_task_ids(), [])
        task, _ = platform.submit("usable-001", "noop")
        self.assertEqual(platform.task(task["task_id"]), task)
        self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_rollback_failure_discards_connection_and_preserves_original_error(self):
        platform = self.make_platform()
        store = platform.engine.store
        conn = store._conn
        conn.set_authorizer(lambda action, arg, *_:
                            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION
                            and arg == "ROLLBACK" else sqlite3.SQLITE_OK)
        with self.assertRaisesRegex(RuntimeError, "original failure"):
            with store.transaction():
                platform.submit("abort-0001", "noop")
                raise RuntimeError("original failure")
        with self.assertRaises(StoreUnavailable):
            platform.submit("abort-0002", "noop")
        with self.assertRaises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
        reopened = self.make_platform()
        self.assertEqual(reopened.engine.store.list_task_ids(), [])

    def test_external_worker_database_refused_without_modification(self):
        db_path = self.root / "v22-mock.sqlite3"
        store = worker.pai_storage.SqliteStore(self.root, db_path)
        engine = worker.Engine(self.root, store=store)
        try:
            task, _ = engine.create({"request_key": "foreign-0001", "action": {
                "kind": "demo.noop", "target_scope": ["repo:another"],
                "params": {"note": "noop"}, "inputs_digest": "sha256:" + "0" * 64}})
            engine.enqueue(task["task_id"])
            engine.run(task["task_id"], worker.Broker())
        finally:
            engine.close()
        before = db_path.read_bytes()
        with self.assertRaisesRegex(DemoDatabaseError, "IDENTITY_MISMATCH"):
            self.make_platform()
        self.assertEqual(db_path.read_bytes(), before)

    def test_registered_ownership_controls_every_task_operation(self):
        platform = self.make_platform()
        visible, _ = platform.submit("visible-0001", "noop")
        foreign, _ = platform.submit("foreign-0001", "noop")
        foreign_id = foreign["task_id"]
        store = platform.engine.store
        with store.transaction():
            store._conn.execute("UPDATE demo_tasks SET project = ? WHERE task_id = ?",
                                ("another", foreign_id))
        self.assertEqual(platform.task(visible["task_id"]), visible)
        for operation in (platform.task, platform.result, platform.audit, platform.cancel,
                          lambda tid: platform.approval(tid, True, 1),
                          lambda tid: platform.dispatch_next("foreign-dispatch", task_id=tid)):
            with self.assertLogs(level="WARNING") as logged:
                with self.assertRaises(APIError) as error:
                    operation(foreign_id)
            self.assertEqual(error.exception.status, 404)
            self.assertNotIn(foreign_id, "\n".join(logged.output))
        self.assertEqual(platform.dispatch_next("owned-dispatch")["task_id"], visible["task_id"])
        self.assertIsNone(platform.dispatch_next("empty-dispatch"))
        self.assertEqual(platform.engine.get(foreign_id)["state"], "QUEUED")

    def test_db_project_binds_dispatch_namespace(self):
        one = DemoStore(self.root / "one", "demo")
        two = DemoStore(self.root / "two", "another")
        self.addCleanup(one.close)
        self.addCleanup(two.close)
        for store in (one, two):
            with store.transaction():
                store.save_dispatch_receipt("mock-local", "same-key", "digest", store.project)
        for store in (one, two):
            with store.transaction():
                self.assertEqual(store.dispatch_receipt("mock-local", "same-key")["response"],
                                 '"' + store.project + '"')
        with self.assertRaisesRegex(DemoDatabaseError, "IDENTITY_MISMATCH"):
            DemoStore(self.root / "one", "another")

    def test_concurrent_same_key_replays_same_task(self):
        first = self.make_platform()
        second = self.make_platform()
        for n in range(2):
            first.submit(f"pending-{n:04d}", "noop")
        with ThreadPoolExecutor(2) as pool:
            calls = [pool.submit(platform.dispatch_next, "parallel-key")
                     for platform in (first, second)]
            result, replay = (call.result() for call in calls)
        self.assertEqual(result, replay)
        states = [first.task(tid)["state"] for tid in first.engine.store.list_task_ids()]
        self.assertCountEqual(states, ["SUCCEEDED", "QUEUED"])

    def test_same_key_different_agents_are_independent(self):
        platform = self.make_platform(extra_adapters=(AlternateMock(),))
        for n in range(2):
            platform.submit(f"pending-{n:04d}", "noop")
        first = platform.dispatch_next("agent-key-1")
        second = platform.dispatch_next("agent-key-1", "mock-alternate")
        self.assertNotEqual(first["task_id"], second["task_id"])
        self.assertEqual(platform.result(second["task_id"])["agent_id"], "mock-alternate")
        self.assertEqual(platform.dispatch_next("agent-key-1"), first)

    def test_failed_dispatch_commit_rolls_back_receipt_and_approval(self):
        platform = self.make_platform()
        task, _ = platform.submit("review-0001", "review")
        tid = task["task_id"]
        platform.approval(tid, True, task["revision"])
        before = platform.audit(tid)
        conn = platform.engine.store._conn
        deferred_fault_table(conn)
        execute = platform.engine.adapter.execute

        def broken_commit(work):
            conn.execute("INSERT INTO child VALUES (1)")
            return execute(work)

        with patch.object(platform.engine.adapter, "execute", side_effect=broken_commit):
            with self.assertRaises(sqlite3.IntegrityError):
                platform.dispatch_next("commit-key", task_id=tid)
        self.assertEqual(platform.task(tid)["state"], "QUEUED")
        self.assertEqual(platform.audit(tid), before)
        outcome = platform.dispatch_next("commit-key", task_id=tid)
        self.assertEqual(outcome["state"], "SUCCEEDED")
        self.assertEqual(outcome["attempt"], 1)
        self.assertEqual(platform.dispatch_next("commit-key", task_id=tid), outcome)


class FixedHTTPTest(unittest.TestCase):
    def setUp(self):
        server = baseline.HTTPTest()
        self.addCleanup(server.doCleanups)
        server.setUp()
        self.server = server

    def test_replay_survives_restart_and_rejects_changed_selector(self):
        server = self.server
        first, _ = server.submit(key="replay-first")
        second, second_path = server.submit(key="replay-second")
        key = "dispatch-replay"
        options = {"task_id": first["task_id"]}
        initial = server.request("POST", "/v1/dispatch", options, key=key)
        self.assertEqual(initial[0], 200)
        self.assertEqual(server.request("POST", "/v1/dispatch", options, key=key), initial)
        server.stop_server()
        server.start_server()
        self.assertEqual(server.request("POST", "/v1/dispatch", options, key=key), initial)
        self.assertEqual(server.request("POST", "/v1/dispatch", {"task_id": second["task_id"]}, key=key),
                         (409, {"error": "IDEMPOTENCY_CONFLICT"}))
        self.assertEqual(server.request("GET", second_path)[1]["state"], "QUEUED")

    def test_empty_dispatch_is_also_replayed(self):
        server = self.server
        self.assertEqual(server.request("POST", "/v1/dispatch", key="empty-key"), (204, None))
        server.submit()
        self.assertEqual(server.request("POST", "/v1/dispatch", key="empty-key"), (204, None))
        self.assertEqual(server.request("POST", "/v1/dispatch", key="next-key-01")[1]["state"],
                         "SUCCEEDED")

    def test_http_rejects_external_project_path_and_db_selector(self):
        server = self.server
        _, path = server.submit()
        with self.assertLogs(level="WARNING"):
            self.assertEqual(server.request("GET", path.replace("/demo/", "/other/") + "/result")[0], 404)
        self.assertEqual(server.request("GET", "/v1/projects/demo/tasks/%2e%2e%2fprivate")[0], 404)
        self.assertEqual(server.request("POST", "/v1/dispatch", {"db_path": "external.sqlite3"},
                                        key="blocked-db")[0], 400)
        self.assertEqual(server.request("POST", "/v1/dispatch", key="")[0], 400)
        self.assertEqual(server.request("GET", path, role=None)[0], 401)
