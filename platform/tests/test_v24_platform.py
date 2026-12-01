"""V2.4 unified gateway integration tests: persistence, identity, execution,
fencing, locks, recovery, notifications, GrokBot mock end-to-end and HTTP.

Synthetic temporary databases only; no network, no real channel.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from core import v24_schema
from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_agents import (GrokBotClient, LocalGatewayCall, MockAgentExecutor,
                             make_adapter, BlockedAdapterError)
from core.v24_openapi_v2 import OPERATIONS, build_document
from core.v24_platform import PlatformV24


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "k" * 40)[:40] for subject in SUBJECTS}


def close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


class V24Base(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v24-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now,
                              timeout=15, lock_ttl=60)

    def reopen(self, clock=None):
        close_platform(self.platform)
        self.platform = Platform(self.root)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=clock or self.now,
                              timeout=15, lock_ttl=60)
        return self.gw

    # ------------------------------------------------------------ helpers
    def submit(self, key="task-0001", **fields):
        envelope = {"title": "Develop a Python project", **fields}
        task, replay = self.gw.submit_task(TOKENS["grokbot"], envelope, key)
        return task, replay

    def claim(self, subject="mock-agent", workspace=None):
        return self.gw.claim_step(TOKENS[subject], workspace)

    def finish(self, subject, work, output="", accepted=False, error=""):
        return self.gw.finish_step(TOKENS[subject], work["attempt_id"], work["generation"],
                                   output=output, accepted=accepted, error=error)

    def run_to_success(self):
        task, _ = self.submit()
        work = self.claim()
        self.finish("mock-agent", work, output="def add(a, b):\n    return a + b\n")
        review = self.claim("chatgpt-review")
        final = self.finish("chatgpt-review", review, output="approved", accepted=True)
        self.assertEqual(final["state"], "succeeded")
        return task

    # -------------------------------------------------------- persistence
    def test_migration_persists_and_reopens(self):
        task, _ = self.submit()
        self.assertEqual(self.gw.health()["status"], "HEALTHY")
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT step,checksum,backup_name FROM v24_migration").fetchone()
            self.assertEqual(row["step"], "0005")
            self.assertEqual(row["checksum"], v24_schema.CHECKSUM)
            self.assertTrue((self.root / row["backup_name"]).exists())
            subjects = conn.execute("SELECT COUNT(*) FROM v24_subjects").fetchone()[0]
        self.assertEqual(subjects, len(SUBJECTS))
        self.reopen()
        self.assertEqual(self.gw.get_task(TOKENS["grokbot"], task["task_id"])["task_id"],
                         task["task_id"])
        self.assertEqual(self.gw.list_tasks(TOKENS["grokbot"])[0]["task_id"], task["task_id"])
        with self.gw.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM v24_subjects").fetchone()[0],
                             len(SUBJECTS))

    def test_migration_rollback_and_evidence_validation(self):
        close_platform(self.platform)
        broken = dict(v24_schema.ALL_DDL)
        broken["v24_failure"] = "CREATE FAIL"
        with patch.dict(v24_schema.ALL_DDL, broken):
            failed = Platform(self.root / "rollback")
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    PlatformV24(failed, tokens=TOKENS)
            finally:
                close_platform(failed)
        check = Platform(self.root / "rollback")
        try:
            with check.engine.store.transaction():
                objects = v24_schema.schema_objects(check.engine.store._conn)
            self.assertEqual(objects, {})
        finally:
            check.close()
        good = Platform(self.root / "rollback")
        try:
            PlatformV24(good, tokens=TOKENS)
        finally:
            good.close()

        # Backup missing -> reopen must refuse (no silent repair).
        root = self.root / "backup-check"
        p = Platform(root)
        PlatformV24(p, tokens=TOKENS)
        with p.engine.store.transaction():
            name = p.engine.store._conn.execute(
                "SELECT backup_name FROM v24_migration").fetchone()[0]
        close_platform(p)
        (root / name).unlink()
        p = Platform(root)
        with self.assertRaises(ValueError) as caught:
            PlatformV24(p, tokens=TOKENS)
        self.assertIn("V24_BACKUP_MISSING", str(caught.exception))
        close_platform(p)

        # Catalog tamper -> reopen must refuse.
        root = self.root / "catalog-check"
        p = Platform(root)
        PlatformV24(p, tokens=TOKENS)
        close_platform(p)
        with closing(sqlite3.connect(root / "v22-mock.sqlite3")) as conn:
            conn.execute("DROP INDEX v24_task_project")
            conn.commit()
        p = Platform(root)
        with self.assertRaises(ValueError) as caught:
            PlatformV24(p, tokens=TOKENS)
        self.assertIn("V24_SCHEMA_MISMATCH", str(caught.exception))
        close_platform(p)

    def test_corrupted_database_is_rejected(self):
        close_platform(self.platform)
        db = self.root / "v22-mock.sqlite3"
        payload = bytearray(db.read_bytes())
        payload[:16] = b"\x00" * 16
        db.write_bytes(bytes(payload))
        with self.assertRaises(sqlite3.DatabaseError):
            Platform(self.root)

    # ----------------------------------------------------------- identity
    def test_auth_scopes_and_project_isolation(self):
        with self.assertRaisesRegex(APIError, "AUTH_REQUIRED"):
            self.gw.get_task("not-a-token", "tsk_" + "0" * 16)
        with self.assertRaisesRegex(APIError, "AUTH_REQUIRED"):
            self.gw.get_task(TOKENS["grokbot"][:-1] + "Z", "tsk_" + "0" * 16)
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.overview(TOKENS["grokbot"])
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.claim_step(TOKENS["grokbot"])
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.submit_task(TOKENS["codex"], {"title": "x"}, "codex-key-0001")
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.gw.submit_task(TOKENS["grokbot"], {"title": "x", "project": "other"},
                                "other-project-01")
        task, _ = self.submit()
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.decide_approval(TOKENS["grokbot"], task["task_id"], True, 1)

    def test_agent_status_toggle_blocks_and_recovers_claims(self):
        task, _ = self.submit()
        self.gw.set_agent_status(TOKENS["operator"], "agent-mock", "offline")
        with self.assertRaisesRegex(APIError, "AGENT_OFFLINE"):
            self.claim()
        self.gw.set_agent_status(TOKENS["operator"], "agent-mock", "online")
        work = self.claim()
        self.assertEqual(work["task_id"], task["task_id"])

    # -------------------------------------------------------- task lifecycle
    def test_submit_idempotency_and_conflict(self):
        first, replay = self.submit("idem-0001")
        self.assertFalse(replay)
        again, replay = self.submit("idem-0001")
        self.assertTrue(replay)
        self.assertEqual(first["task_id"], again["task_id"])
        with self.assertRaisesRegex(APIError, "IDEMPOTENCY_CONFLICT"):
            self.submit("idem-0001", approval_required=True)
        other, replay = self.gw.submit_task(
            TOKENS["operator"], {"title": "Same key different subject"}, "idem-0001")
        self.assertFalse(replay)
        self.assertNotEqual(other["task_id"], first["task_id"])

    def test_external_execution_success_and_reviewer_separation(self):
        task, _ = self.submit()
        work = self.claim()
        self.assertEqual(work["phase"], "write")
        view = self.finish("mock-agent", work,
                           output="def add(a, b):\n    return a + b\n")
        self.assertEqual(view["state"], "awaiting_review")
        self.assertIsNone(self.claim("mock-agent"), "writer must never review itself")
        self.assertIsNone(self.claim("codex"), "review requires python.review")
        review = self.claim("chatgpt-review")
        self.assertEqual(review["phase"], "review")
        self.assertNotEqual(review["agent_id"], work["agent_id"])
        final = self.finish("chatgpt-review", review, output="approved", accepted=True)
        self.assertEqual(final["state"], "succeeded")
        result = self.gw.get_result(TOKENS["grokbot"], task["task_id"])
        self.assertIn("a + b", result["result"])
        queued, _ = self.submit("result-pending-01", title="Not finished")
        with self.assertRaisesRegex(APIError, "RESULT_UNAVAILABLE"):
            self.gw.get_result(TOKENS["grokbot"], queued["task_id"])
        events = [row["type"] for row in self.gw.admin_audit(TOKENS["operator"])]
        self.assertIn("execution.claimed", events)
        self.assertIn("task.state_changed", events)

    def test_approval_flow_via_gateway(self):
        task, _ = self.submit("approval-0001", approval_required=True)
        self.assertEqual(task["state"], "awaiting_approval")
        self.assertIsNone(self.claim())
        current = self.gw.get_task(TOKENS["grokbot"], task["task_id"])
        approved = self.gw.decide_approval(TOKENS["chatgpt-review"], task["task_id"], True,
                                          current["revision"])
        self.assertEqual(approved["state"], "queued")
        self.run_one_write_and_review(task["task_id"])
        self.assertEqual(self.gw.get_task(TOKENS["grokbot"], task["task_id"])["state"],
                         "succeeded")
        events = [row["type"] for row in self.gw.admin_audit(TOKENS["operator"])]
        self.assertIn("approval.decided", events)

    def run_one_write_and_review(self, task_id):
        work = self.claim("mock-agent")
        self.assertIsNotNone(work)
        self.assertEqual(work["phase"], "write")
        self.finish("mock-agent", work, output="def add(a, b):\n    return a + b\n")
        review = self.claim("chatgpt-review")
        self.assertIsNotNone(review)
        self.assertEqual(review["phase"], "review")
        self.finish("chatgpt-review", review, output="approved", accepted=True)
        self.assertEqual(self.gw.get_task(TOKENS["grokbot"], task_id)["state"], "succeeded")

    def test_cancel_and_late_result_rejected(self):
        task, _ = self.submit()
        work = self.claim()
        cancelled = self.gw.cancel_task(TOKENS["grokbot"], task["task_id"], "USER_CANCELLED")
        self.assertEqual(cancelled["state"], "cancelled")
        late = self.finish("mock-agent", work, output="def add(a, b):\n    return a - b\n")
        self.assertEqual(late["state"], "cancelled")
        self.assertIsNone(self.claim())
        with self.assertRaisesRegex(APIError, "TASK_TERMINAL"):
            self.gw.cancel_task(TOKENS["grokbot"], task["task_id"])

    def test_fencing_owner_and_duplicate_finish(self):
        task, _ = self.submit()
        work = self.claim()
        with self.assertRaisesRegex(APIError, "LEASE_OWNER_MISMATCH"):
            self.gw.finish_step(TOKENS["codex"], work["attempt_id"], work["generation"],
                                output="hijack")
        with self.assertRaisesRegex(APIError, "LEASE_FENCED"):
            self.gw.finish_step(TOKENS["mock-agent"], work["attempt_id"],
                                work["generation"] + 5, output="forged")
        renewed = self.gw.renew_step(TOKENS["mock-agent"], work["attempt_id"],
                                     work["generation"], extend=120)
        self.assertEqual(renewed["renewals"], 1)
        with self.assertRaisesRegex(APIError, "LEASE_FENCED"):
            self.gw.renew_step(TOKENS["mock-agent"], work["attempt_id"],
                               work["generation"] + 3)
        first = self.finish("mock-agent", work,
                            output="def add(a, b):\n    return a + b\n")
        self.assertEqual(first["state"], "awaiting_review")
        duplicate = self.finish("mock-agent", work, output="duplicate")
        self.assertEqual(duplicate["state"], "awaiting_review")
        self.assertEqual(duplicate["executions"][0]["state"], "succeeded")
        self.assertIsNone(self.claim("mock-agent"))

    def test_workspace_lock_single_writer(self):
        first, _ = self.submit("lock-0001")
        self.clock[0] += 1
        second, _ = self.submit("lock-0002", title="Second task")
        work = self.claim()
        with self.assertRaisesRegex(APIError, "WORKSPACE_LOCKED"):
            self.claim("codex")
        self.finish("mock-agent", work, output="def add(a, b):\n    return a + b\n")
        review = self.claim("chatgpt-review")
        self.finish("chatgpt-review", review, output="ok", accepted=True)
        locked = self.gw.admin_locks(TOKENS["operator"])
        self.assertTrue(all(row["state"] in ("held", "released") for row in locked))
        next_work = self.claim("codex")
        self.assertIsNotNone(next_work)
        self.assertEqual(next_work["task_id"], second["task_id"])
        self.finish("codex", next_work, output="def add(a, b):\n    return a + b\n")

    def test_lease_expiry_and_recovery(self):
        task, _ = self.submit()
        work = self.claim()
        self.clock[0] += 20  # beyond the 15s lease
        self.gw.recover()
        with self.gw.transaction() as conn:
            evidence = conn.execute("SELECT state FROM v231_leases WHERE attempt_id=?",
                                    (work["attempt_id"],)).fetchone()
            self.assertEqual(evidence["state"], "timed_out")
        late = self.finish("mock-agent", work, output="late")
        self.assertEqual(late["state"], "queued")
        retry = self.claim()
        self.assertEqual(retry["generation"], work["generation"] + 1)
        self.finish("mock-agent", retry, output="def add(a, b):\n    return a + b\n")

    def test_crash_recovery_subprocess(self):
        close_platform(self.platform)
        root = self.root / "crash"
        snippet = """
import os, sys
from pathlib import Path
from core.service import Platform
from core.v24_platform import PlatformV24
TOKENS = {tokens!r}
p = Platform(Path(sys.argv[1]))
gw = PlatformV24(p, tokens=TOKENS, clock=lambda: 1000.0, timeout=15, lock_ttl=300)
task, _ = gw.submit_task(TOKENS['grokbot'], {{'title': 'crash task'}}, 'crash-0001')
work = gw.claim_step(TOKENS['mock-agent'])
os._exit(7 if work is not None else 8)
""".format(tokens=TOKENS)
        proc = subprocess.run([sys.executable, "-B", "-c", snippet, str(root)], timeout=30)
        self.assertEqual(proc.returncode, 7)
        self.clock[0] = 1016.0
        self.platform = Platform(root)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now,
                              timeout=15, lock_ttl=60)
        tasks = self.gw.list_tasks(TOKENS["grokbot"])
        self.assertEqual(len(tasks), 1)
        with self.gw.transaction() as conn:
            states = [row[0] for row in conn.execute(
                "SELECT state FROM v231_leases ORDER BY created_at")]
            locks = [row[0] for row in conn.execute(
                "SELECT state FROM v24_workspace_locks")]
        self.assertEqual(states[0], "timed_out")
        self.assertNotIn("held", locks)
        work = self.claim("mock-agent")
        self.assertIsNotNone(work)
        self.assertEqual(work["attempt"], 2)

    def test_concurrent_submissions_single_task(self):
        def submit_once(_):
            try:
                task, replay = self.gw.submit_task(TOKENS["grokbot"],
                                                   {"title": "Concurrent"}, "concurrent-01")
                return task["task_id"], replay
            except APIError as error:
                return ("ERR", error.code)

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit_once, range(6)))
        ids = {task_id for task_id, _ in results if task_id != "ERR"}
        self.assertEqual(len(ids), 1)
        errors = [code for task_id, code in results if task_id == "ERR"]
        self.assertEqual(errors, [])
        self.assertEqual(len(self.gw.list_tasks(TOKENS["grokbot"])), 1)

    def test_external_effect_reconciliation(self):
        task, _ = self.submit()
        work = self.claim()
        self.gw.record_effect(TOKENS["mock-agent"], work["attempt_id"], work["generation"],
                              "deploy-1", "external.deploy", idempotent=False)
        view = self.finish("mock-agent", work, error="EXECUTION_TIMEOUT")
        self.assertEqual(view["state"], "needs_reconciliation")
        self.assertIsNone(self.claim())
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.resolve_reconciliation(TOKENS["grokbot"], task["task_id"], "not_applied")
        resumed = self.gw.resolve_reconciliation(TOKENS["operator"], task["task_id"],
                                                 "not_applied")
        self.assertEqual(resumed["state"], "queued")
        retry = self.claim()
        self.assertIsNotNone(retry)
        self.finish("mock-agent", retry,
                    output="def add(a, b):\n    return a + b\n")
        applied, _ = self.submit("effect-applied-01")
        work2 = self.claim()
        self.gw.record_effect(TOKENS["mock-agent"], work2["attempt_id"],
                              work2["generation"], "deploy-2", "external.deploy",
                              idempotent=False)
        self.finish("mock-agent", work2, error="EXECUTION_TIMEOUT")
        final = self.gw.resolve_reconciliation(TOKENS["operator"], applied["task_id"],
                                               "applied")
        self.assertEqual(final["state"], "failed")
        self.assertEqual(final["error"], "EXTERNAL_EFFECT_APPLIED")

    # -------------------------------------------------------- notifications
    def test_outbox_retry_dead_letter_and_ack(self):
        self.run_to_success()
        notes = self.gw.notifications(TOKENS["grokbot"])
        self.assertEqual(len(notes), 2)  # qq + bilibili
        self.assertEqual({note["channel"] for note in notes}, {"qq", "bilibili"})
        self.gw.recover()  # repeated sweep must not duplicate notifications
        self.assertEqual(len(self.gw.notifications(TOKENS["grokbot"])), 2)
        first = notes[0]["notification_id"]
        self.assertEqual(self.gw.ack_notification(TOKENS["grokbot"], first)["state"],
                         "delivered")
        second = notes[1]["notification_id"]
        self.assertEqual(self.gw.fail_notification(second)["state"], "pending")
        self.assertEqual(self.gw.fail_notification(second)["attempts"], 2)
        self.assertEqual(self.gw.fail_notification(second)["state"], "dead")
        outcome = self.gw.dispatch_outbox()
        self.assertEqual(outcome["transport"], "MOCK")
        outbox = self.gw.admin_outbox(TOKENS["operator"])
        self.assertIn("dead", {row["state"] for row in outbox})

    # ------------------------------------------------------------ GrokBot
    def test_grokbot_mock_end_to_end(self):
        secret = secrets.token_urlsafe(32)
        client = GrokBotClient(LocalGatewayCall(TOKENS["grokbot"], self.gw), secret)
        message = "紧急：请实现 add 模块"
        body = json.dumps({"channel": "qq", "sender": "owner", "text": message},
                          ensure_ascii=False)
        signature = client.sign(secret, body)
        self.assertTrue(client.verify_signature(secret, body, signature))
        self.assertFalse(client.verify_signature(secret, body, "0" * 64))
        task, _ = client.submit_message("qq", "owner", message, "qq-request-01")
        self.assertEqual(task["channel"], "qq")
        self.assertEqual(task["priority"], 10)
        adapter = make_adapter("mock-agent", LocalGatewayCall(TOKENS["mock-agent"], self.gw))
        review = LocalGatewayCall(TOKENS["chatgpt-review"], self.gw)
        for _ in range(6):
            view = adapter.run_one()
            if view is None:
                # the reviewer completes the review phase
                MockAgentExecutor(review).run_one()
                view = self.gw.get_task(TOKENS["grokbot"], task["task_id"])
            if view["state"] == "succeeded":
                break
        final = client.status(task["task_id"])
        self.assertEqual(final["state"], "succeeded")
        self.assertIn("a + b", client.result(task["task_id"])["result"])
        notes = client.notifications()
        self.assertTrue(notes)
        self.assertEqual(client.acknowledge(notes[0]["notification_id"])["state"],
                         "delivered")
        with self.assertRaises(BlockedAdapterError):
            make_adapter("codex", LocalGatewayCall(TOKENS["codex"], self.gw)).claim()

    # -------------------------------------------------- agents / models / admin
    def test_agent_registry_and_model_labels(self):
        agents = self.gw.list_agents(TOKENS["operator"])
        self.assertEqual({row["subject_id"] for row in agents},
                         {"codex", "deepseek", "claude-cage", "mock-agent",
                          "chatgpt-review"})
        models = self.gw.admin_models(TOKENS["operator"])
        mock = [row for row in models if row["kind"] == "mock"]
        real = [row for row in models if row["kind"] == "real"]
        self.assertTrue(mock and real)
        self.assertTrue(all(row["quota_source"] == "mock" for row in mock))
        self.assertTrue(all(row["remaining_calls"] is None for row in models))
        self.assertTrue(all(row["label"].startswith(("MOCK", "REAL")) for row in models))
        candidates = self.gw.executor_candidates()
        self.assertEqual(candidates[0]["subject_id"], "mock-agent")
        self.assertNotIn("chatgpt-review",
                         {row["subject_id"] for row in candidates})

    def test_v22_format_revalidation_accepts_v24_extensions(self):
        from core import migrate

        self.run_to_success()
        self.assertIn("v24_", migrate.EXTENSION_PREFIXES)
        with closing(sqlite3.connect(self.root / "v22-mock.sqlite3")) as conn:
            migrate._check_format(conn, "demo", 2)  # must not raise
        self.assertTrue(self.gw.health()["status"] in ("HEALTHY", "DEGRADED"))

    def test_admin_views_and_openapi_contract(self):
        self.run_to_success()
        token = TOKENS["operator"]
        self.assertEqual(self.gw.overview(token)["tasks"]["succeeded"], 1)
        self.assertEqual(len(self.gw.admin_tasks(token)), 1)
        self.assertTrue(self.gw.admin_executions(token))
        self.assertIsInstance(self.gw.admin_approvals(token), list)
        self.assertEqual(self.gw.admin_cost(token)["cost_source"],
                         "MOCK/estimated only")
        self.assertTrue(self.gw.admin_audit(token))
        self.assertIsInstance(self.gw.admin_handoffs(token), list)
        self.assertIsInstance(self.gw.admin_outbox(token), list)
        self.assertEqual(self.gw.admin_config(token)["real_integrations"][:7], "BLOCKED")
        document = build_document()
        self.assertEqual(set(document["paths"]), set(OPERATIONS))
        for path, methods in document["paths"].items():
            for method, spec in methods.items():
                self.assertIn("operationId", spec)
                self.assertIn("x-permission", spec)
        self.assertTrue(document["x-mock-only"])
        self.assertIn("real QQ/Bilibili delivery", document["x-blocked"])
        committed = Path(__file__).resolve().parents[1] / "docs/architecture/V2.4-Platform-OpenAPI.json"
        self.assertTrue(committed.exists(), "committed OpenAPI contract missing")
        self.assertEqual(json.loads(committed.read_text(encoding="utf-8")), document,
                         "committed contract drifted from generator")

    def test_no_adapter_bypass_surface(self):
        call = LocalGatewayCall(TOKENS["mock-agent"], self.gw)
        forbidden = {"store", "api", "platform", "transaction", "execute", "_conn"}
        self.assertFalse(forbidden & set(dir(call)))
        client = GrokBotClient(LocalGatewayCall(TOKENS["grokbot"], self.gw))
        self.assertFalse({"store", "api", "transaction"} & set(dir(client)))
        allowed = {"submit_task", "get_task_status", "get_task_result", "cancel_task",
                   "claim_step", "renew_step", "finish_step", "record_effect",
                   "notifications", "ack_notification"}
        public = {name for name in dir(call) if not name.startswith("_")}
        self.assertEqual(public, allowed)


class V24HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v24-http-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=lambda: 1000.0)
        self.operator, self.reviewer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.server = LocalServer(0, self.platform, self.operator, self.reviewer,
                                  platform_v24=self.gw)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, status, token=None, data=None, key=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        try:
            client.request(method, path, json.dumps(data) if data is not None else None,
                           headers)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            if "application/json" in (response.getheader("Content-Type") or ""):
                return json.loads(raw)
            return raw
        finally:
            client.close()

    def test_http_task_execution_notification_and_admin(self):
        task = self.request("POST", "/v2/tasks", 201, TOKENS["grokbot"],
                            {"title": "HTTP task"}, key="http-v24-01")
        self.request("POST", "/v2/tasks", 200, TOKENS["grokbot"], {"title": "HTTP task"},
                     key="http-v24-01")
        self.request("GET", "/v2/tasks", 200, TOKENS["grokbot"])
        self.request("GET", "/v2/tasks/" + task["task_id"], 200, TOKENS["grokbot"])
        self.request("POST", "/v2/tasks", 401, None, {"title": "x"})
        self.request("GET", "/v2/admin/overview", 403, TOKENS["grokbot"])
        self.request("GET", "/v2/admin/overview", 200, TOKENS["operator"])
        work = self.request("POST", "/v2/execution/claim", 200, TOKENS["mock-agent"], {})
        finished = self.request("POST", "/v2/execution/" + work["attempt_id"] + "/finish",
                                200, TOKENS["mock-agent"],
                                {"generation": work["generation"],
                                 "output": "def add(a, b):\n    return a + b\n"})
        self.assertEqual(finished["state"], "awaiting_review")
        review = self.request("POST", "/v2/execution/claim", 200, TOKENS["chatgpt-review"],
                              {})
        self.request("POST", "/v2/execution/" + review["attempt_id"] + "/finish", 200,
                     TOKENS["chatgpt-review"],
                     {"generation": review["generation"], "accepted": True,
                      "output": "ok"})
        notes = self.request("GET", "/v2/notifications", 200, TOKENS["grokbot"])
        self.assertTrue(notes)
        self.request("POST", "/v2/notifications/" + notes[0]["notification_id"] + "/ack",
                     200, TOKENS["grokbot"], {})
        self.assertEqual(self.request("GET", "/v2/tasks/" + task["task_id"] + "/result",
                                      200, TOKENS["grokbot"])["state"], "succeeded")
        document = self.request("GET", "/v2/openapi.json", 200)
        self.assertEqual(document["info"]["version"], "2.4.0-mock")
        self.request("POST", "/v2/tasks/" + task["task_id"] + "/cancel", 409,
                     TOKENS["grokbot"], {})
        self.request("GET", "/v2/unknown", 404, TOKENS["grokbot"])


if __name__ == "__main__":
    unittest.main()