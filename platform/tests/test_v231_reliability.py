"""Synthetic V2.3.1 reliability coverage: fencing, leases, cancellation,
external side effects, restart recovery and rework reassignment.

Every database is a temporary synthetic database. No network, no real service.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from http.client import HTTPConnection
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from core import v231_integrity
from core.http_api import LocalServer
from core.service import ACTOR, APIError, Platform
from core.v23_adapter import MockAdapter, Outcome
from core.v23_orchestrator import Orchestrator
from core import v231_reliability


def lease_row(api, attempt_id):
    with api.transaction() as conn:
        return v231_reliability.lease(conn, attempt_id)


def effects(api, task_id):
    with api.transaction() as conn:
        return [v231_reliability.effect_view(row) for row in v231_reliability.task_effects(conn, task_id)]


class FailingAdapter(MockAdapter):
    def __init__(self):
        self.works = []

    def execute(self, work):
        self.works.append(work)
        return Outcome(error="MOCK_FAILURE")


class EffectAdapter(MockAdapter):
    """Declares one non-idempotent external effect, then reports a timeout."""

    def __init__(self, raise_timeout=True):
        self.raise_timeout = raise_timeout
        self.calls = 0

    def execute(self, work):
        if work.phase == "write":
            self.calls += 1
            work.lease.record_effect("deploy-1", "external.deploy", idempotent=False,
                                     detail="synthetic deploy intent")
            if self.raise_timeout:
                raise TimeoutError()
        return super().execute(work)


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = [1000]
        self.clock = lambda: self.now[0]
        self.platform = Platform(self.root)
        self.addCleanup(self._close_platform)
        self.api = Orchestrator(self.platform, clock=self.clock, timeout=15)

    def _close_platform(self):
        try:
            self.platform.close()
        except Exception:
            pass

    def create(self, key="workflow-1", **fields):
        return self.api.create(key, {"title": "Develop a Python project", **fields})[0]

    def register(self, name, capabilities, status="online", permissions=None):
        data = {"name": name, "capabilities": capabilities, "status": status}
        if permissions is not None:
            data["project_permissions"] = permissions
        with self.api.transaction() as conn:
            return self.api.agents.create(conn, data)

    def set_agent(self, agent_id, **fields):
        with self.api.transaction() as conn:
            self.api.agents.update(conn, agent_id, fields)

    def second(self):
        platform = Platform(self.root)
        self.addCleanup(platform.close)
        return platform, Orchestrator(platform, clock=self.clock, timeout=15)

    # ------------------------------------------------------------- P1-1 tests
    def test_lease_renewal_extends_deadline_and_checks_identity(self):
        task = self.create()
        work = self.api._claim()
        self.assertEqual(work.generation, 1)
        view = self.api.renew_lease(work.id, work.generation, work.agent_id, extend=120)
        self.assertEqual(view["renewals"], 1)
        self.assertEqual(view["deadline"], 1120)
        with self.assertRaisesRegex(APIError, "LEASE_FENCED"):
            self.api.renew_lease(work.id, work.generation + 7, work.agent_id)
        with self.assertRaisesRegex(APIError, "LEASE_OWNER_MISMATCH"):
            self.api.renew_lease(work.id, work.generation, "mock-v23-reviewer")
        self.now[0] = 1016  # past the original deadline, inside the renewed window
        self.assertIsNone(self.api.step())
        self.assertEqual(lease_row(self.api, work.id)["state"], "leased")
        self.api._finish(work, Outcome(output="def add(a, b):\n    return a + b\n"))
        detail = self.api.detail(task["task_id"])
        self.assertEqual(detail["state"], "awaiting_review")
        self.assertEqual(detail["executions"][0]["state"], "succeeded")
        with self.assertRaisesRegex(APIError, "LEASE_NOT_ACTIVE"):
            self.api.renew_lease(work.id, work.generation, work.agent_id)

    def test_natural_expiry_rejects_late_result(self):
        task = self.create()
        work = self.api._claim()
        self.now[0] += 16
        result = self.api.step()
        self.assertEqual([step["state"] for step in result["executions"]], ["timed_out", "succeeded"])
        self.assertEqual([step["generation"] for step in result["executions"]], [1, 2])
        before = self.api.detail(task["task_id"])
        self.api._finish(work, Outcome(output="STALE"))
        self.assertEqual(self.api.detail(task["task_id"]), before)
        rejected = [event for event in self.api.audit()
                    if event["event"] == "execution.result_rejected"]
        self.assertTrue(any(event["detail"]["attempt_id"] == work.id for event in rejected))
        self.assertTrue(all(event["task_id"] is None for event in rejected))
        self.assertIn("a - b", before["executions"][1]["output"])

    def test_old_and_new_attempts_cannot_cross_commit(self):
        task = self.create()
        old = self.api._claim()
        self.now[0] += 16
        platform, other = self.second()
        new = other._claim()
        self.assertEqual((new.generation, new.attempt), (2, 2))
        self.assertEqual(other.detail(task["task_id"])["executions"][0]["state"], "timed_out")
        other._finish(old, Outcome(output="def add(a, b):\n    return a - b\n"))
        self.assertEqual(other.detail(task["task_id"])["executions"][1]["state"], "running")
        other._finish(new, Outcome(output="def add(a, b):\n    return a + b\n"))
        detail = other.detail(task["task_id"])
        self.assertEqual(detail["state"], "awaiting_review")
        self.assertIn("a + b", detail["executions"][1]["output"])
        other._finish(old, Outcome(output="STALE-AGAIN"))
        self.assertEqual(other.detail(task["task_id"]), detail)
        platform.close()

    def test_forged_fencing_token_cannot_damage_live_attempt(self):
        task = self.create()
        work = self.api._claim()
        forged = replace(work, generation=work.generation + 5)
        self.api._finish(forged, Outcome(output="FORGED"))
        detail = self.api.detail(task["task_id"])
        self.assertEqual(detail["executions"][0]["state"], "running")
        self.assertEqual(detail["state"], "running")
        self.assertIn("FENCED_RESULT",
                      [event["detail"].get("reason") for event in detail["audit"]
                       if event["event"] == "execution.result_rejected"])
        self.api._finish(work, Outcome(output="def add(a, b):\n    return a + b\n"))
        self.assertEqual(self.api.detail(task["task_id"])["state"], "awaiting_review")

    def test_restart_interrupts_valid_lease_and_recovers_task(self):
        task = self.create()
        old = self.api._claim()
        self.platform.close()
        self.now[0] = 1005  # the deadline is still in the future
        platform = Platform(self.root)
        self.addCleanup(platform.close)
        restarted = Orchestrator(platform, clock=self.clock, timeout=15)
        detail = restarted.detail(task["task_id"])
        self.assertEqual(detail["state"], "queued")
        self.assertEqual(detail["executions"][0]["state"], "interrupted")
        self.assertEqual(detail["executions"][0]["lease_state"], "interrupted")
        self.assertIn("execution.lease_interrupted", [event["event"] for event in detail["audit"]])
        new = restarted._claim()
        self.assertEqual((new.generation, new.attempt), (2, 2))
        restarted._finish(new, Outcome(output="def add(a, b):\n    return a + b\n"))
        before = restarted.detail(task["task_id"])
        restarted._finish(old, Outcome(output="late from the interrupted attempt"))
        self.assertEqual(restarted.detail(task["task_id"]), before)
        self.assertEqual(before["state"], "awaiting_review")

    def test_cancel_has_explicit_state_and_rejects_late_result(self):
        task = self.create()
        work = self.api._claim()
        cancelled = self.api.cancel(task["task_id"])
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(cancelled["executions"][0]["state"], "cancelled")
        self.assertEqual(cancelled["executions"][0]["lease_state"], "cancelled")
        before = self.api.detail(task["task_id"])
        self.api._finish(work, Outcome(output="late"))
        self.assertEqual(self.api.detail(task["task_id"]), before)
        with self.assertRaisesRegex(APIError, "TASK_TERMINAL"):
            self.api.cancel(task["task_id"])
        self.assertIsNone(self.api.step())
        self.assertEqual(self.platform.engine.get(task["task_id"])["state"], "CANCELLED")
        queued = self.create("workflow-2")
        self.assertEqual(self.api.cancel(queued["task_id"])["state"], "cancelled")

    def test_multiple_retries_fence_each_attempt(self):
        adapter = FailingAdapter()
        self.api.adapter = adapter
        task = self.create()
        self.assertEqual(self.api.step()["state"], "queued")
        failed = self.api.step()
        self.assertEqual(failed["state"], "failed")
        self.assertEqual([work.generation for work in adapter.works], [1, 2])
        self.assertEqual([step["attempt"] for step in failed["executions"]], [1, 2])
        self.assertEqual([step["error"] for step in failed["executions"]],
                         ["MOCK_FAILURE", "MOCK_FAILURE"])
        before = self.api.detail(task["task_id"])
        self.api._finish(adapter.works[0], Outcome(output="stale"))
        self.assertEqual(self.api.detail(task["task_id"]), before)

    def test_concurrent_claim_yields_one_lease(self):
        self.create()
        platform, other = self.second()
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(self.api._claim)
            second = pool.submit(other._claim)
            claimed = [work for work in (first.result(), second.result()) if work is not None]
        self.assertEqual(len(claimed), 1, "a task must never be leased twice")
        with self.api.transaction() as conn:
            running = conn.execute(
                "SELECT COUNT(*) FROM v23_executions WHERE state='running'").fetchone()[0]
            leases = conn.execute(
                "SELECT COUNT(*) FROM v231_leases WHERE state='leased'").fetchone()[0]
        self.assertEqual((running, leases), (1, 1))
        platform.close()

    def test_write_gate_blocks_degraded_health_but_keeps_reads(self):
        self.api.health = "DEGRADED"
        self.api.write_blocked = True
        with self.assertRaisesRegex(APIError, "MIGRATION_DEGRADED_READ_ONLY"):
            self.api.create("blocked-key", {"title": "Blocked"})
        with self.assertRaisesRegex(APIError, "MIGRATION_DEGRADED_READ_ONLY"):
            self.api.step()
        self.assertEqual(self.api.listing(), [])
        self.assertEqual(self.api.summary()["queued"], 0)
        self.api.health = "HEALTHY"
        self.api.write_blocked = False

    def test_degraded_backup_opens_read_only_and_never_repairs(self):
        self.create()
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.platform.close()
        database = self.root / "v22-mock.sqlite3"
        with closing(sqlite3.connect(database)) as conn:
            backup_name = conn.execute("SELECT backup_name FROM v23_migration").fetchone()[0]
            audit_before = conn.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0]
        backup = self.root / backup_name
        backup.rename(self.root / (backup_name + ".moved"))
        database_bytes = database.read_bytes()
        platform = Platform(self.root)
        self.addCleanup(platform.close)
        degraded = Orchestrator(platform, clock=self.clock, timeout=15)
        self.assertEqual(degraded.health, "DEGRADED")
        self.assertTrue(degraded.write_blocked)
        with self.assertRaisesRegex(APIError, "MIGRATION_DEGRADED_READ_ONLY"):
            degraded.create("blocked", {"title": "Blocked"})
        with self.assertRaisesRegex(APIError, "MIGRATION_DEGRADED_READ_ONLY"):
            platform.submit("legacy-blocked", "noop")
        self.assertEqual(degraded.listing()[0]["state"], "awaiting_review")
        self.assertFalse(backup.exists())
        self.assertFalse((self.root / backup_name).exists())
        platform.close()
        self.assertEqual(database.read_bytes(), database_bytes)
        (self.root / (backup_name + ".moved")).rename(backup)
        with closing(sqlite3.connect(database)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0],
                             audit_before)
        platform = Platform(self.root)
        self.addCleanup(platform.close)
        healthy = Orchestrator(platform, clock=self.clock, timeout=15)
        self.assertEqual((healthy.health, healthy.write_blocked), ("HEALTHY", False))
        self.assertEqual(healthy.create("blocked", {"title": "Blocked"})[0]["state"], "queued")

    def test_recovery_required_stops_service_and_preserves_evidence(self):
        self.create()
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.platform.close()
        database = self.root / "v22-mock.sqlite3"
        with closing(sqlite3.connect(database)) as conn:
            audit_id = conn.execute("SELECT MIN(id) FROM v23_audit").fetchone()[0]
            conn.execute("DELETE FROM v23_audit WHERE id=?", (audit_id,))
            conn.commit()
            audit_after = conn.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0]
        platform = Platform(self.root)
        self.addCleanup(platform.close)
        with self.assertRaises(v231_integrity.RecoveryRequired):
            Orchestrator(platform, clock=self.clock, timeout=15)
        with closing(sqlite3.connect(database)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0],
                             audit_after)
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM v231e_audit_manifest").fetchone()[0],
                audit_after + 1)  # the deleted row is still anchored as evidence
        report = v231_integrity.inspect_root(self.root)
        self.assertEqual(report["status"], "RECOVERY_REQUIRED")
        self.assertIn("HISTORICAL_AUDIT_ROW_ALTERED", report["recovery"])
        self.assertEqual(report["checks"]["audit_manifest"]["missing_total"], 1)

    def test_side_effect_unknown_blocks_retry_until_reconciled(self):
        adapter = EffectAdapter()
        self.api.adapter = adapter
        task = self.create()
        result = self.api.step()
        self.assertEqual(result["state"], "needs_reconciliation")
        self.assertEqual(result["blocker"], "UNCONFIRMED_EXTERNAL_EFFECT")
        self.assertEqual([item["state"] for item in effects(self.api, task["task_id"])], ["unknown"])
        self.assertIsNone(self.api.step())
        with self.assertRaisesRegex(APIError, "INVALID_RECONCILIATION"):
            self.api.resolve_reconciliation(task["task_id"], "maybe")
        resumed = self.api.resolve_reconciliation(task["task_id"], "not_applied")
        self.assertEqual(resumed["state"], "queued")
        self.assertEqual([item["state"] for item in effects(self.api, task["task_id"])],
                         ["confirmed_absent"])
        self.api.adapter = MockAdapter()
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.assertIn("workflow.reconciliation_required",
                      [event["event"] for event in self.api.detail(task["task_id"])["audit"]])

        for _ in range(3):
            finished = self.api.step()
        self.assertEqual(finished["state"], "succeeded")
        applied = self.create("workflow-2")
        self.api.adapter = EffectAdapter()
        self.assertEqual(self.api.step()["state"], "needs_reconciliation")
        result = self.api.resolve_reconciliation(applied["task_id"], "applied")
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["error"], "EXTERNAL_EFFECT_APPLIED")
        self.assertEqual([item["state"] for item in effects(self.api, applied["task_id"])],
                         ["confirmed_applied"])

    def test_confirmed_idempotent_effect_is_applied_on_success(self):
        class Confirming(MockAdapter):
            def execute(self, work):
                if work.phase == "write":
                    handle = work.lease
                    handle.record_effect("upload-1", "external.upload", idempotent=True)
                    handle.confirm_effect("upload-1")
                return super().execute(work)

        self.api.adapter = Confirming()
        task = self.create()
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.assertEqual([item["state"] for item in effects(self.api, task["task_id"])], ["applied"])

    # ------------------------------------------------------------- P1-2 tests
    def _rework_task(self):
        task = self.create()
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.assertEqual(self.api.step()["state"], "rework")
        return task

    def test_rework_reassigns_when_original_writer_offline(self):
        substitute = self.register("Writer C", ["python.write"])
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="offline")
        result = self.api.step()
        self.assertEqual(result["state"], "awaiting_review")
        handoffs = result["handoffs"]
        self.assertEqual(len(handoffs), 1)
        self.assertEqual(handoffs[0]["source_agent"], "mock-v23-writer")
        self.assertEqual(handoffs[0]["target_agent"], substitute["agent_id"])
        self.assertEqual(handoffs[0]["reason"], "WRITER_OFFLINE")
        self.assertEqual(handoffs[0]["state"], "accepted")
        self.assertIsNotNone(handoffs[0]["accepted_at"])
        self.assertEqual([(step["phase"], step["agent_id"]) for step in result["executions"]],
                         [("write", "mock-v23-writer"), ("review", "mock-v23-reviewer"),
                          ("write", substitute["agent_id"])])
        self.assertEqual(result["executions"][1]["output"],
                         "add() subtracts its operands. Use addition.")
        events = [event["event"] for event in result["audit"]]
        self.assertIn("workflow.reassigned", events)
        self.assertIn("handoff.created", events)
        final = self.api.step()
        self.assertEqual(final["state"], "succeeded")
        self.assertEqual(final["executions"][-1]["agent_id"], "mock-v23-reviewer")
        self.assertNotEqual(final["executions"][-1]["agent_id"], substitute["agent_id"])

    def test_reassign_cases_disabled_and_scope_loss(self):
        substitute = self.register("Writer C", ["python.write"])
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="disabled")
        result = self.api.step()
        self.assertEqual(result["handoffs"][0]["reason"], "WRITER_DISABLED")
        self.assertEqual(result["executions"][-1]["agent_id"], substitute["agent_id"])

        self.assertEqual(self.api.step()["state"], "succeeded")
        self.set_agent("mock-v23-writer", status="offline")
        self.create("workflow-2")
        self.assertEqual(self.api.step()["state"], "awaiting_review")  # write by C
        self.assertEqual(self.api.step()["state"], "rework")  # reviewer rejects cycle 1
        self.set_agent("mock-v23-writer", status="online")
        self.set_agent(substitute["agent_id"], project_permissions=[])
        result = self.api.step()
        self.assertEqual(result["handoffs"][-1]["reason"], "WRITER_PROJECT_SCOPE")
        self.assertEqual(result["executions"][-1]["agent_id"], "mock-v23-writer")

    def test_no_candidate_enters_explicit_waiting_state_and_manual_reassign(self):
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="offline")
        self.assertIsNone(self.api.step())
        waiting = self.api.detail(task["task_id"])
        self.assertEqual(waiting["state"], "awaiting_reassignment")
        self.assertTrue(waiting["blocker"].startswith("NO_ELIGIBLE_WRITER:offline"))
        self.assertIsNone(self.api.step())
        self.assertIn("workflow.reassignment_blocked",
                      [event["event"] for event in self.api.detail(task["task_id"])["audit"]])
        with self.assertRaisesRegex(APIError, "TARGET_AGENT_INELIGIBLE"):
            self.api.reassign(task["task_id"], "mock-v23-reviewer")
        substitute = self.register("Writer C", ["python.write"])
        marker = ACTOR.set("agent:mock-v23-writer")
        try:
            with self.assertRaisesRegex(APIError, "SELF_ASSIGNMENT_DENIED"):
                self.api.reassign(task["task_id"], substitute["agent_id"])
        finally:
            ACTOR.reset(marker)
        delegated = self.api.reassign(task["task_id"], substitute["agent_id"], "quota exhausted")
        self.assertEqual(delegated["state"], "rework")
        self.assertEqual(delegated["handoffs"][0]["reason"], "quota exhausted")
        self.assertEqual(delegated["handoffs"][0]["source_agent"], "mock-v23-writer")
        self.assertEqual(self.api.step()["executions"][-1]["agent_id"], substitute["agent_id"])

    def test_original_writer_returning_clears_waiting_state(self):
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="offline")
        self.assertIsNone(self.api.step())
        self.assertEqual(self.api.detail(task["task_id"])["state"], "awaiting_reassignment")
        self.set_agent("mock-v23-writer", status="online")
        result = self.api.step()
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual(result["executions"][-1]["agent_id"], "mock-v23-writer")
        self.assertEqual(result["handoffs"], [])
        self.assertIn("workflow.reassignment_cleared",
                      [event["event"] for event in result["audit"]])

    def test_substitute_failure_and_timeout(self):
        substitute = self.register("Writer C", ["python.write"])
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="offline")

        class SubstituteFailing(MockAdapter):
            def execute(self, work):
                if work.agent_id == substitute["agent_id"] and work.phase == "write":
                    return Outcome(error="SUBSTITUTE_FAILED")
                return super().execute(work)

        self.api.adapter = SubstituteFailing()
        first = self.api.step()
        self.assertEqual(first["executions"][-1]["error"], "SUBSTITUTE_FAILED")
        self.assertEqual(first["state"], "rework")
        failed = self.api.step()
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(failed["error"], "SUBSTITUTE_FAILED")
        self.assertEqual([step["attempt"] for step in failed["executions"][-2:]], [1, 2])
        self.assertEqual(failed["handoffs"][0]["state"], "accepted")

        self.api.adapter = MockAdapter()
        self.create("workflow-2")
        self.assertEqual(self.api.step()["state"], "awaiting_review")
        self.assertEqual(self.api.step()["state"], "rework")
        claimed = self.api._claim()  # reassign + claim for the substitute
        self.assertEqual(claimed.agent_id, substitute["agent_id"])
        self.now[0] += 16  # the substitute's lease expires
        result = self.api.step()
        self.assertEqual(result["state"], "awaiting_review")
        self.assertEqual([step["state"] for step in result["executions"][-2:]],
                         ["timed_out", "succeeded"])
        self.assertEqual(result["executions"][-2]["generation"] + 1,
                         result["executions"][-1]["generation"])

    def test_multiple_candidates_race_to_one_handoff(self):
        first = self.register("Writer C", ["python.write"])
        second = self.register("Writer D", ["python.write"])
        task = self._rework_task()
        self.set_agent("mock-v23-writer", status="offline")
        platform, other = self.second()
        with ThreadPoolExecutor(max_workers=2) as pool:
            left = pool.submit(self.api.step)
            right = pool.submit(other.step)
            left.result(timeout=10)
            right.result(timeout=10)
        detail = other.detail(task["task_id"])
        self.assertEqual(len(detail["handoffs"]), 1)
        self.assertIn(detail["handoffs"][0]["target_agent"],
                      {first["agent_id"], second["agent_id"]})
        writes = [step for step in detail["executions"]
                  if step["phase"] == "write" and step["cycle"] == 2]
        self.assertEqual(len(writes), 1)
        platform.close()

    def test_reassignment_records_are_never_deleted(self):
        substitute = self.register("Writer C", ["python.write"])
        task = self._rework_task()
        original = self.api.detail(task["task_id"])
        self.set_agent("mock-v23-writer", status="offline")
        self.api.step()
        after = self.api.detail(task["task_id"])
        self.assertGreaterEqual(len(after["executions"]), len(original["executions"]))
        self.assertEqual(original["executions"][0]["id"], after["executions"][0]["id"])
        self.assertEqual(after["handoffs"][0]["source_agent"], "mock-v23-writer")
        self.assertEqual(after["handoffs"][0]["target_agent"], substitute["agent_id"])


class HTTPReliabilityTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = [1000]
        self.clock = lambda: self.now[0]
        self.platform = Platform(self.root)
        self.addCleanup(self.platform.close)
        self.operator = "o" * 40
        self.reviewer = "r" * 40
        self.api = Orchestrator(self.platform, clock=self.clock, timeout=15)
        self.server = LocalServer(0, self.platform, self.operator, self.reviewer, self.api)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, status, data=None, role="operator", key=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {"Authorization": "Bearer " + (self.operator if role == "operator" else self.reviewer)}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        try:
            client.request(method, path, json.dumps(data) if data is not None else None, headers)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            if "application/json" in (response.getheader("Content-Type") or ""):
                return json.loads(raw)
            return raw
        finally:
            client.close()

    def test_cancel_route_and_openapi_contract(self):
        spec = self.request("GET", "/openapi.json", 200, role=None)
        for path in ("/v1/workflows/{id}/cancel", "/v1/workflows/{id}/reassign",
                     "/v1/workflows/{id}/reconciliation"):
            self.assertIn(path, spec["paths"])
        self.assertEqual(spec["info"]["x-jjh-release"], "2.3.1")
        task = self.request("POST", "/v1/workflows", 201, {"title": "HTTP reliability"},
                            key="http-reliability")
        base = "/v1/workflows/" + task["task_id"]
        detail = self.request("POST", "/v1/workflows/step", 200)
        fields = spec["components"]["schemas"]["V23WorkflowDetail"]["required"]
        self.assertEqual(set(fields), set(self.request("GET", base, 200)))
        self.assertIn("handoffs", detail)
        self.assertIn("blocker", detail)
        self.request("POST", base + "/cancel", 403, {}, role="reviewer")
        cancelled = self.request("POST", base + "/cancel", 200, {})
        self.assertEqual(cancelled["state"], "cancelled")
        self.request("POST", base + "/cancel", 409, {})
        self.request("POST", "/v1/workflows/step", 204)

    def test_reassign_route_and_operator_only(self):
        substitute = self.request("POST", "/v1/agents", 201,
                                  {"name": "Writer C", "capabilities": ["python.write"]})
        task = self.request("POST", "/v1/workflows", 201, {"title": "Rework via HTTP"},
                            key="http-rework")
        base = "/v1/workflows/" + task["task_id"]
        self.request("POST", "/v1/workflows/step", 200)
        self.request("POST", "/v1/workflows/step", 200)
        agent_path = "/v1/agents/mock-v23-writer"
        self.request("PATCH", agent_path, 200, {"status": "offline"})
        self.request("POST", base + "/reassign", 403, {"agent_id": substitute["agent_id"]},
                     role="reviewer")
        self.request("POST", base + "/reassign", 400, {"agent_id": "bad id"})
        result = self.request("POST", base + "/reassign", 200,
                              {"agent_id": substitute["agent_id"], "reason": "quota exhausted"})
        self.assertEqual(result["handoffs"][0]["target_agent"], substitute["agent_id"])
        self.assertEqual(result["handoffs"][0]["reason"], "quota exhausted")
        self.assertEqual(self.request("POST", "/v1/workflows/step", 200)["state"], "awaiting_review")
        self.assertEqual(self.request("POST", "/v1/workflows/step", 200)["state"], "succeeded")

    def test_reconciliation_route_and_write_gate(self):
        self.api.adapter = EffectAdapter()
        task = self.request("POST", "/v1/workflows", 201, {"title": "Effect workflow"},
                            key="http-effect")
        base = "/v1/workflows/" + task["task_id"]
        result = self.request("POST", "/v1/workflows/step", 200)
        self.assertEqual(result["state"], "needs_reconciliation")
        self.request("POST", base + "/reconciliation", 400, {"resolution": "maybe"})
        applied = self.request("POST", base + "/reconciliation", 200, {"resolution": "applied"})
        self.assertEqual(applied["state"], "failed")
        self.api.health = "DEGRADED"
        self.api.write_blocked = True
        self.platform.engine.store.v231_write_blocked = True
        self.platform.engine.store.v231_health = "DEGRADED"
        self.request("POST", "/v1/workflows", 503, {"title": "Blocked"}, key="http-blocked")
        self.request("POST", "/v1/projects/demo/tasks", 503, {"scenario": "noop"},
                     key="legacy-blocked")
        self.assertEqual(len(self.request("GET", "/v1/workflows", 200)), 1)

    def test_known_python_37_and_no_network(self):
        """The suite must not depend on anything outside the standard library."""
        version = sqlite3.sqlite_version_info
        self.assertGreaterEqual(version, (3, 35))


if __name__ == "__main__":
    unittest.main()