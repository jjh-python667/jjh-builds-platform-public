"""Independent synthetic coverage of the V2.4 AI handoff protocol mock.

Only stdlib and `core.v24_handoff` are used; the registry is a duck-typed
fake defined here so the protocol is verified without other teammates'
in-progress modules.
"""
import ast
import dataclasses
from json import loads
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Thread
import unittest

from core.v24_handoff import (
    CHECK_NAMES,
    RECORD_FIELDS,
    HandoffError,
    HandoffRecord,
    HandoffService,
    MockWorkspaceLock,
)

ROOT = Path(__file__).resolve().parents[1]
COMMIT = "0123456789abcdef0123456789abcdef01234567"
OTHER_COMMIT = "fedcba9876543210fedcba9876543210fedcba98"
WORKSPACE = "ws-handoff"
MODULE = "core"
PROJECT = "demo"


class FakeRegistry:
    """Minimal duck-typed registry: agents() plus baseline_commit()."""

    def __init__(self, baselines=None):
        self._agents = {}
        self._baselines = dict(baselines or {})

    def register(self, name, **spec):
        normalized = {
            "enabled": spec.get("enabled", True),
            "state": spec.get("state", "online"),
            "capabilities": list(spec.get("capabilities", ())),
            "project_grants": list(spec.get("project_grants", ())),
            "active_task": spec.get("active_task"),
            "modified_files": list(spec.get("modified_files", ())),
        }
        self._agents[name] = normalized
        return normalized

    def update(self, name, **changes):
        self._agents[name].update(changes)

    def agents(self):
        return {name: dict(spec) for name, spec in self._agents.items()}

    def baseline_commit(self, workspace):
        return self._baselines.get(workspace)

    def set_baseline(self, workspace, commit):
        self._baselines[workspace] = commit

    def clear_baseline(self, workspace):
        self._baselines.pop(workspace, None)


class HandoffFixture(unittest.TestCase):
    def setUp(self):
        self.clock = 500
        self.registry = FakeRegistry(baselines={WORKSPACE: COMMIT})
        self.registry.register("codex", state="quota_exhausted",
                               capabilities=["python.write", "python.review"],
                               project_grants=[PROJECT],
                               modified_files=["core/v24_handoff.py"])
        self.registry.register("deepseek", state="online",
                               capabilities=["python.write"],
                               project_grants=[PROJECT],
                               modified_files=["tests/test_v24_handoff.py"])
        self.registry.register("chatgpt-review", state="online",
                               capabilities=["architecture.review"],
                               project_grants=[PROJECT],
                               modified_files=[])
        self.service = HandoffService(self.registry, clock=self.tick)

    def tick(self):
        self.clock += 1
        return self.clock

    def record(self, **overrides):
        data = {
            "task_id": "tsk_handoff_001",
            "project_id": PROJECT,
            "source_agent": "codex",
            "target_agent": "deepseek",
            "handoff_reason": "quota_exhausted",
            "current_commit": COMMIT,
            "current_attempt_id": "att-1",
            "completed_work": ["gateway mock implemented"],
            "pending_work": ["handoff protocol"],
            "modified_files": ["core/v24_gateway.py", "tests/test_v24_gateway.py"],
            "test_results": {
                "command": "py -3 -X utf8 -B -m unittest discover -s tests "
                           "-p \"test_v24_gateway.py\" -v",
                "passed": 12,
                "failed": 0,
                "evidence_ids": ["grokbot-v24:run-1"],
            },
            "restrictions": ["no push or deploy"],
            "created_at": 1000,
        }
        data.update(overrides)
        return HandoffRecord.from_mapping(data)

    def request(self, **overrides):
        return self.service.request(
            self.record(**overrides), workspace=WORKSPACE, module=MODULE,
            required_capabilities=("python.write",))

    def reasons(self, **overrides):
        return self.service.check_pre_handoff(
            self.record(**overrides), workspace=WORKSPACE, module=MODULE,
            required_capabilities=("python.write",)).reasons

class RecordContractTests(HandoffFixture):
    """The 13-field handoff record contract."""

    def test_record_full_field_contract_and_immutability(self):
        record = self.record()
        payload = record.to_dict()
        self.assertEqual(list(payload), list(RECORD_FIELDS))
        self.assertEqual(payload["task_id"], "tsk_handoff_001")
        self.assertEqual(payload["pending_work"], ["handoff protocol"])
        self.assertEqual(payload["test_results"]["evidence_ids"], ["grokbot-v24:run-1"])
        self.assertEqual(len(payload), 13)
        self.assertEqual(len(record.digest()), 64)
        self.assertEqual(record.digest(), self.record().digest())
        self.assertIsInstance(record.completed_work, tuple)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            record.task_id = "other"

    def test_record_rejects_missing_unknown_and_extra_fields(self):
        data = self.record().to_dict()
        del data["restrictions"]
        with self.assertRaises(HandoffError) as caught:
            HandoffRecord.from_mapping(data)
        self.assertEqual(caught.exception.code, "INVALID_HANDOFF_RECORD")
        self.assertIn("missing fields", caught.exception.detail)

        data = self.record().to_dict()
        data["expected_output"] = "handover note"
        with self.assertRaises(HandoffError) as caught:
            HandoffRecord.from_mapping(data)
        self.assertEqual(caught.exception.code, "INVALID_HANDOFF_RECORD")
        self.assertIn("unknown fields", caught.exception.detail)

        with self.assertRaises(HandoffError):
            HandoffRecord.from_mapping(["not", "a", "mapping"])

    def test_record_rejects_invalid_values(self):
        cases = {
            "handoff_reason": {"handoff_reason": "lunch_break"},
            "created_at": {"created_at": "2026-11-17"},
            "modified_files": {"modified_files": ["../escape.py"]},
            "test_results": {"test_results": {"command": "x", "passed": 1,
                                              "failed": -1,
                                              "evidence_ids": ["e"]}},
            "pending_work": {"pending_work": []},
            "completed_work": {"completed_work": "gateway mock implemented"},
        }
        for field, overrides in cases.items():
            with self.subTest(field=field):
                with self.assertRaises(HandoffError) as caught:
                    self.record(**overrides)
                self.assertEqual(caught.exception.code, "INVALID_HANDOFF_RECORD")
                self.assertTrue(any(field in reason
                                    for reason in caught.exception.reasons),
                                caught.exception.reasons)
        with self.assertRaises(HandoffError):
            self.record(target_agent="codex")


class PreHandoffTests(HandoffFixture):
    def test_pre_handoff_clean_state_passes(self):
        result = self.service.check_pre_handoff(
            self.record(), workspace=WORKSPACE, module=MODULE,
            required_capabilities=("python.write",))
        self.assertTrue(result.ok)
        self.assertFalse(result.waiting)
        self.assertEqual(result.reasons, ())
        self.assertEqual(tuple(check.name for check in result.checks), CHECK_NAMES)
        self.assertTrue(all(check.ok for check in result.checks))
        view = self.request()
        self.assertEqual(view["state"], "pending_acceptance")
        self.assertEqual(self.service.task_owner("tsk_handoff_001"), view["handoff_id"])
        audit = self.service.snapshot()["audit"]
        self.assertEqual([entry["event"] for entry in audit], ["handoff.requested"])
        self.assertEqual(audit[0]["seq"], 1)

    def test_source_state_checks(self):
        self.registry.update("codex", state="online")
        self.assertIn("SOURCE_STATE_MISMATCH", self.reasons())
        self.registry.update("codex", state="quota_exhausted", enabled=False)
        self.assertIn("SOURCE_DISABLED", self.reasons())
        self.registry.update("codex", enabled=True, active_task="tsk_other")
        self.assertIn("SOURCE_STILL_RUNNING", self.reasons())
        self.registry.update("codex", active_task=None)
        self.assertIn("SOURCE_UNKNOWN", self.reasons(source_agent="ghost"))
        self.registry.update("codex", state="online")
        self.assertIn("SOURCE_STATE_MISMATCH",
                      self.reasons(handoff_reason="agent_unavailable",
                                   source_agent="codex"))

    def test_test_evidence_checks(self):
        results = dict(self.record().test_results)
        results["evidence_ids"] = []
        self.assertIn("TEST_EVIDENCE_MISSING", self.reasons(test_results=results))
        results = dict(self.record().test_results)
        results["failed"] = 2
        self.assertIn("TEST_EVIDENCE_FAILING", self.reasons(test_results=results))

    def test_target_state_and_scope_checks(self):
        self.registry.update("deepseek", state="offline")
        self.assertEqual(self.reasons(), ("TARGET_OFFLINE",))
        self.registry.update("deepseek", state="quota_exhausted")
        self.assertEqual(self.reasons(), ("TARGET_QUOTA_EXHAUSTED",))
        self.registry.update("deepseek", state="busy", active_task="tsk_other")
        self.assertEqual(tuple(self.reasons()), ("TARGET_BUSY",))
        self.registry.update("deepseek", state="online", active_task=None,
                             project_grants=[])
        self.assertIn("TARGET_NOT_GRANTED", self.reasons())
        self.registry.update("deepseek", project_grants=[PROJECT])
        self.assertIn("TARGET_CAPABILITY_MISSING",
                      self.service.check_pre_handoff(
                          self.record(), workspace=WORKSPACE, module=MODULE,
                          required_capabilities=("python.review",)).reasons)
        self.registry.update("deepseek", enabled=False)
        self.assertIn("TARGET_DISABLED", self.reasons())
        self.assertIn("TARGET_UNKNOWN", self.reasons(target_agent="ghost"))

    def test_duplicate_development_blocked(self):
        first = self.request()
        with self.assertRaises(HandoffError) as caught:
            self.request(current_attempt_id="att-2")
        self.assertEqual(caught.exception.code, "PRE_HANDOFF_BLOCKED")
        self.assertIn("DUPLICATE_DEVELOPMENT", caught.exception.reasons)
        self.assertEqual(len(self.service.snapshot()["handoffs"]), 1)
        self.assertEqual(self.service.task_owner("tsk_handoff_001"),
                         first["handoff_id"])
        self.assertIn("handoff.check_failed",
                      [entry["event"] for entry in self.service.snapshot()["audit"]])

    def test_duplicate_attempt_id_blocked(self):
        self.request()
        other = self.record(task_id="tsk_handoff_002", source_agent="chatgpt-review",
                            target_agent="deepseek",
                            handoff_reason="planned_rotation")
        with self.assertRaises(HandoffError) as caught:
            self.service.request(other, workspace="ws-other", module="docs",
                                 required_capabilities=("python.write",))
        self.assertIn("DUPLICATE_ATTEMPT", caught.exception.reasons)

    def test_registry_agent_already_on_task_blocks_duplicate(self):
        self.registry.update("chatgpt-review", active_task="tsk_handoff_001")
        self.assertIn("DUPLICATE_DEVELOPMENT", self.reasons())


class WorkspaceLockTests(HandoffFixture):
    def test_workspace_lock_single_writer_at_a_time(self):
        lock = MockWorkspaceLock()
        token = lock.acquire(WORKSPACE, MODULE, "codex", "tsk_1")
        self.assertEqual(lock.owner(WORKSPACE, MODULE).owner, "codex")
        self.assertFalse(lock.is_free(WORKSPACE, MODULE))
        with self.assertRaises(HandoffError) as caught:
            lock.acquire(WORKSPACE, MODULE, "deepseek", "tsk_1")
        self.assertEqual(caught.exception.code, "WORKSPACE_LOCK_DENIED")
        self.assertIn("WORKSPACE_OWNED_BY_OTHER", caught.exception.reasons)
        # Same owner and task is idempotent rather than a second writer.
        self.assertEqual(lock.acquire(WORKSPACE, MODULE, "codex", "tsk_1").token_id,
                         token.token_id)
        lock.release(token)
        self.assertTrue(lock.is_free(WORKSPACE, MODULE))
        with self.assertRaises(HandoffError):
            lock.release(token)

    def test_workspace_lock_race_allows_exactly_one_writer(self):
        lock = MockWorkspaceLock()
        barrier = Barrier(8)
        results = []
        errors = []

        def contender(index):
            barrier.wait()
            try:
                lock.acquire(WORKSPACE, MODULE, "agent-%d" % index,
                             "tsk-%d" % index)
                results.append(index)
            except HandoffError as error:
                errors.append(error)

        threads = [Thread(target=contender, args=(index,)) for index in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 7)
        self.assertTrue(all("WORKSPACE_OWNED_BY_OTHER" in error.reasons
                            for error in errors))

    def test_handoff_blocked_when_workspace_owned(self):
        token = self.service.workspace_lock.acquire(
            WORKSPACE, MODULE, "chatgpt-review", "tsk_other")
        with self.assertRaises(HandoffError) as caught:
            self.request()
        self.assertIn("WORKSPACE_OWNED_BY_OTHER", caught.exception.reasons)
        self.assertEqual(self.service.snapshot()["handoffs"], [])
        self.service.workspace_lock.release(token)
        self.assertEqual(self.request()["state"], "pending_acceptance")


class ReceiverTests(HandoffFixture):
    def test_receiver_accept_complete_and_lock_transfer(self):
        view = self.request()
        handoff_id = view["handoff_id"]
        accepted = self.service.accept(
            handoff_id, verifier_evidence=("deepseek-v24:receiver-check",))
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["attempts"][0]["state"], "accepted")
        holder = self.service.workspace_lock.owner(WORKSPACE, MODULE)
        self.assertEqual((holder.owner, holder.task_id), ("deepseek", "tsk_handoff_001"))
        with self.assertRaises(HandoffError) as caught:
            self.service.accept(handoff_id)
        self.assertEqual(caught.exception.code, "INVALID_TRANSITION")
        completed = self.service.complete(handoff_id,
                                          evidence_ids=("deepseek-v24:work-complete",))
        self.assertEqual(completed["state"], "completed")
        self.assertEqual(completed["attempts"][0]["state"], "completed")
        self.assertTrue(self.service.workspace_lock.is_free(WORKSPACE, MODULE))
        self.assertIsNone(self.service.task_owner("tsk_handoff_001"))
        audit = self.service.snapshot()["audit"]
        self.assertEqual([entry["event"] for entry in audit],
                         ["handoff.requested", "handoff.accepted", "handoff.completed"])
        self.assertIn("deepseek-v24:receiver-check", audit[1]["evidence_ids"])
        self.assertTrue(all(entry["evidence_ids"] for entry in audit))

    def test_receiver_rejects_overlapping_modified_files(self):
        self.registry.update("deepseek", modified_files=["core/v24_gateway.py"])
        handoff_id = self.request()["handoff_id"]
        with self.assertRaises(HandoffError) as caught:
            self.service.accept(handoff_id)
        self.assertEqual(caught.exception.code, "RECEIVER_VERIFICATION_FAILED")
        self.assertIn("OVERLAPPING_MODIFIED_FILES", caught.exception.reasons)
        view = self.service.view(handoff_id)
        self.assertEqual(view["state"], "failed_retryable")
        self.assertEqual(view["attempts"][0]["state"], "rejected")
        self.assertTrue(self.service.workspace_lock.is_free(WORKSPACE, MODULE))
        rejected = [entry for entry in self.service.snapshot()["audit"]
                    if entry["event"] == "handoff.rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["reasons"], ["OVERLAPPING_MODIFIED_FILES"])

    def test_receiver_rejects_baseline_change_after_request(self):
        handoff_id = self.request()["handoff_id"]
        self.registry.set_baseline(WORKSPACE, OTHER_COMMIT)
        with self.assertRaises(HandoffError) as caught:
            self.service.accept(handoff_id)
        self.assertIn("BASELINE_MISMATCH", caught.exception.reasons)
        # Restore the baseline to queue a second task, then remove it so the
        # receiver verification sees a missing workspace baseline.
        self.registry.set_baseline(WORKSPACE, COMMIT)
        other = self.service.request(
            self.record(task_id="tsk_handoff_002", current_attempt_id="att-2"),
            workspace=WORKSPACE, module=MODULE,
            required_capabilities=("python.write",))
        self.registry.clear_baseline(WORKSPACE)
        with self.assertRaises(HandoffError) as caught:
            self.service.accept(other["handoff_id"])
        self.assertIn("BASELINE_MISSING", caught.exception.reasons)

    def test_explicit_reject_then_reassign(self):
        handoff_id = self.request()["handoff_id"]
        rejected = self.service.reject(
            handoff_id, "CAPABILITY_MISMATCH",
            detail="deepseek is not the right reviewer",
            evidence_ids=("deepseek-v24:decline",))
        self.assertEqual(rejected["state"], "failed_retryable")
        self.assertEqual(rejected["attempts"][0]["state"], "rejected")
        with self.assertRaises(HandoffError) as caught:
            self.service.reassign(handoff_id, self.record(
                source_agent="deepseek", target_agent="chatgpt-review",
                current_attempt_id="att-2"))
        # A rejection keeps the original source; only a failed takeover moves
        # the chain source to the failed executor.
        self.assertIn("SOURCE_AGENT_MISMATCH", caught.exception.reasons)
        second = self.record(target_agent="chatgpt-review", current_attempt_id="att-2",
                             handoff_reason="review_takeover")
        reassigned = self.service.reassign(
            handoff_id, second, required_capabilities=("architecture.review",))
        self.assertEqual(reassigned["handoff_id"], handoff_id)
        self.assertEqual(reassigned["state"], "pending_acceptance")
        self.assertEqual(len(reassigned["attempts"]), 2)
        self.service.accept(handoff_id)
        done = self.service.complete(handoff_id)
        self.assertEqual(done["state"], "completed")
        events = [entry["event"] for entry in self.service.snapshot()["audit"]]
        self.assertEqual(events, ["handoff.requested", "handoff.rejected",
                                  "handoff.reassigned", "handoff.accepted",
                                  "handoff.completed"])

    def test_invalid_reject_reason_and_transitions(self):
        handoff_id = self.request()["handoff_id"]
        with self.assertRaises(HandoffError) as caught:
            self.service.reject(handoff_id, "BECAUSE_I_SAID_NO")
        self.assertEqual(caught.exception.code, "INVALID_REJECTION_REASON")
        with self.assertRaises(HandoffError):
            self.service.complete(handoff_id)
        self.service.accept(handoff_id)
        with self.assertRaises(HandoffError):
            self.service.reject(handoff_id, "CAPABILITY_MISMATCH")
        with self.assertRaises(HandoffError) as caught:
            self.service.fail_takeover(handoff_id, "NOT_A_REAL_FAILURE")
        self.assertEqual(caught.exception.code, "INVALID_TAKEOVER_FAILURE")
        with self.assertRaises(HandoffError) as caught:
            self.service.view("hof_missing")
        self.assertEqual(caught.exception.code, "HANDOFF_NOT_FOUND")


class UnavailableTargetTests(HandoffFixture):
    def test_target_unavailable_blocks_then_reassignment_waits_and_resumes(self):
        self.registry.update("deepseek", state="offline")
        view = self.service.request(self.record(), workspace=WORKSPACE,
                                    module=MODULE,
                                    required_capabilities=("python.write",))
        self.assertEqual(view["state"], "blocked_waiting")
        self.assertEqual(view["attempts"][0]["state"], "pending_acceptance")
        blocked = [entry for entry in self.service.snapshot()["audit"]
                   if entry["event"] == "handoff.blocked"]
        self.assertEqual(blocked[0]["reasons"], ["TARGET_OFFLINE"])
        handoff_id = view["handoff_id"]
        # A blocked request is retargeted at the same chain while the
        # original source still owns the request.
        replacement = self.record(target_agent="chatgpt-review",
                                  current_attempt_id="att-2",
                                  handoff_reason="review_takeover")
        resumed = self.service.reassign(handoff_id, replacement,
                                        required_capabilities=("architecture.review",))
        self.assertEqual(resumed["state"], "pending_acceptance")
        self.assertEqual(len(resumed["attempts"]), 2)
        self.service.accept(handoff_id)
        self.assertEqual(self.service.complete(handoff_id)["state"], "completed")


class TakeoverFailureTests(HandoffFixture):
    def test_takeover_failure_then_reassignment_same_chain(self):
        handoff_id = self.request()["handoff_id"]
        self.service.accept(handoff_id)
        failed = self.service.fail_takeover(handoff_id, "TEST_FAILURE")
        self.assertEqual(failed["handoff_id"], handoff_id)
        self.assertEqual(failed["state"], "failed_retryable")
        self.assertEqual(failed["attempts"][0]["state"], "failed")
        self.assertTrue(self.service.workspace_lock.is_free(WORKSPACE, MODULE))
        self.assertEqual(self.service.task_owner("tsk_handoff_001"), handoff_id)
        second = self.record(source_agent="deepseek", target_agent="chatgpt-review",
                             handoff_reason="review_takeover",
                             current_attempt_id="att-2")
        reassigned = self.service.reassign(handoff_id, second,
                                           required_capabilities=("architecture.review",))
        self.assertEqual(reassigned["handoff_id"], handoff_id)
        self.assertEqual([attempt["state"] for attempt in reassigned["attempts"]],
                         ["failed", "pending_acceptance"])
        self.service.accept(handoff_id)
        self.assertEqual(self.service.complete(handoff_id)["state"], "completed")
        self.assertIsNone(self.service.task_owner("tsk_handoff_001"))
        audit = self.service.snapshot()["audit"]
        self.assertEqual([entry["event"] for entry in audit],
                         ["handoff.requested", "handoff.accepted",
                          "handoff.takeover_failed", "handoff.reassigned",
                          "handoff.accepted", "handoff.completed"])
        self.assertEqual([entry["seq"] for entry in audit], [1, 2, 3, 4, 5, 6])
        self.assertEqual(audit[2]["reasons"], ["TEST_FAILURE"])

    def test_reassign_chain_guards(self):
        handoff_id = self.request()["handoff_id"]
        with self.assertRaises(HandoffError) as caught:
            self.service.reassign(handoff_id, self.record(current_attempt_id="att-2"))
        self.assertEqual(caught.exception.code, "INVALID_TRANSITION")
        self.service.accept(handoff_id)
        self.service.fail_takeover(handoff_id, "AGENT_CRASH")
        wrong_task = self.record(source_agent="deepseek",
                                 target_agent="chatgpt-review",
                                 task_id="tsk_handoff_999",
                                 current_attempt_id="att-2")
        with self.assertRaises(HandoffError) as caught:
            self.service.reassign(handoff_id, wrong_task)
        self.assertIn("TASK_OR_PROJECT_CHANGED", caught.exception.reasons)
        wrong_source = self.record(source_agent="codex",
                                   current_attempt_id="att-2")
        with self.assertRaises(HandoffError) as caught:
            self.service.reassign(handoff_id, wrong_source)
        self.assertIn("SOURCE_AGENT_MISMATCH", caught.exception.reasons)
        duplicate_attempt = self.record(source_agent="deepseek",
                                        target_agent="chatgpt-review",
                                        current_attempt_id="att-1")
        with self.assertRaises(HandoffError) as caught:
            self.service.reassign(handoff_id, duplicate_attempt)
        self.assertIn("DUPLICATE_ATTEMPT", caught.exception.reasons)

    def test_non_retryable_takeover_failure_closes_chain(self):
        handoff_id = self.request()["handoff_id"]
        self.service.accept(handoff_id)
        view = self.service.fail_takeover(handoff_id, "CAPABILITY_GAP",
                                          retryable=False)
        self.assertEqual(view["state"], "closed")
        self.assertIsNone(self.service.task_owner("tsk_handoff_001"))
        self.assertTrue(self.service.workspace_lock.is_free(WORKSPACE, MODULE))
        with self.assertRaises(HandoffError):
            self.service.reassign(handoff_id, self.record(
                source_agent="deepseek", current_attempt_id="att-2"))


class AuditAndStateTests(HandoffFixture):
    def test_audit_is_append_only_and_complete(self):
        log = self.service.audit
        self.assertFalse(hasattr(log, "update"))
        self.assertFalse(hasattr(log, "delete"))
        self.assertFalse(hasattr(log, "remove"))
        self.assertFalse(hasattr(log, "pop"))
        self.assertFalse(hasattr(log, "clear"))
        handoff_id = self.request()["handoff_id"]
        self.service.accept(handoff_id)
        self.service.complete(handoff_id)
        entries = log.entries()
        self.assertEqual(len(entries), 3)
        self.assertEqual([entry["seq"] for entry in entries], [1, 2, 3])
        self.assertTrue(all(entry["evidence_ids"] for entry in entries))
        self.assertTrue(all(entry["handoff_id"] == handoff_id for entry in entries))
        # Returned rows are copies: mutating them must not rewrite history.
        entries[0]["event"] = "handoff.tampered"
        entries[0]["evidence_ids"].append("forged")
        self.assertEqual(log.entries()[0]["event"], "handoff.requested")
        self.assertNotIn("forged", log.entries()[0]["evidence_ids"])
        self.assertEqual(log.count(handoff_id), 3)
        self.assertEqual(len(log), 3)
        with self.assertRaises(HandoffError):
            log.append(handoff_id, "handoff.requested", actor="system:handoff",
                       at=1, evidence_ids=())

    def test_snapshot_saves_state_and_lock_tokens(self):
        handoff_id = self.request()["handoff_id"]
        self.service.accept(handoff_id)
        snapshot = self.service.snapshot()
        self.assertEqual(len(snapshot["handoffs"]), 1)
        saved = snapshot["handoffs"][0]
        self.assertEqual(saved["handoff_id"], handoff_id)
        self.assertEqual(saved["state"], "accepted")
        self.assertEqual(list(saved["attempts"][0]["record"]), list(RECORD_FIELDS))
        self.assertEqual(saved["attempts"][0]["record"]["task_id"], "tsk_handoff_001")
        self.assertEqual(snapshot["task_owners"], {"tsk_handoff_001": handoff_id})
        self.assertEqual(len(snapshot["workspace_locks"]), 1)
        self.assertEqual(snapshot["workspace_locks"][0]["owner"], "deepseek")
        self.assertEqual(snapshot["audit"][-1]["event"], "handoff.accepted")

    def test_close_releases_claim_and_lock(self):
        handoff_id = self.request()["handoff_id"]
        self.service.accept(handoff_id)
        closed = self.service.close(handoff_id, reason="owner_cancelled")
        self.assertEqual(closed["state"], "closed")
        self.assertEqual(closed["attempts"][0]["state"], "failed")
        self.assertIsNone(self.service.task_owner("tsk_handoff_001"))
        self.assertTrue(self.service.workspace_lock.is_free(WORKSPACE, MODULE))
        with self.assertRaises(HandoffError):
            self.service.close(handoff_id, reason="again")


class DemoAndSafetyTests(HandoffFixture):
    def test_demo_cli_prints_synthetic_relay(self):
        command = [sys.executable, "-X", "utf8", "-B", "-m",
                   "core.v24_handoff", "--demo"]
        result = subprocess.run(command, cwd=str(ROOT), capture_output=True,
                                text=True, encoding="utf-8", timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = loads(result.stdout)
        self.assertEqual(payload["schema"], "v2.4-handoff-demo/1")
        self.assertEqual(payload["mode"], "synthetic-mock")
        relay = payload["relay"]
        self.assertEqual(len(relay), 2)
        self.assertEqual([item["state"] for item in relay],
                         ["completed", "completed"])
        first = relay[0]["attempts"][0]["record"]
        second = relay[1]["attempts"][0]["record"]
        self.assertEqual((first["source_agent"], first["target_agent"]),
                         ("codex", "deepseek"))
        self.assertEqual((second["source_agent"], second["target_agent"]),
                         ("deepseek", "chatgpt-review"))
        self.assertEqual(first["handoff_reason"], "quota_exhausted")
        self.assertEqual(second["handoff_reason"], "review_takeover")
        self.assertEqual(set(first), set(RECORD_FIELDS))
        self.assertEqual(len(first), 13)
        self.assertEqual(payload["summary"]["paid_calls"], 0)
        self.assertEqual(payload["summary"]["network_calls"], 0)
        self.assertEqual(payload["summary"]["git_commands"], 0)
        self.assertEqual(payload["summary"]["files_written"], 0)
        self.assertEqual([entry["seq"] for entry in payload["audit"]],
                         [1, 2, 3, 4, 5, 6])
        self.assertEqual([entry["event"] for entry in payload["audit"]],
                         ["handoff.requested", "handoff.accepted",
                          "handoff.completed", "handoff.requested",
                          "handoff.accepted", "handoff.completed"])
        self.assertNotIn("Bearer", result.stdout)
        self.assertNotIn("api_key", result.stdout.lower())
        self.assertNotIn("@", result.stdout)

    def test_demo_requires_explicit_flag(self):
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "core.v24_handoff"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
            timeout=120)
        self.assertEqual(result.returncode, 2)

    def test_module_has_no_network_or_git_imports(self):
        source = (ROOT / "core" / "v24_handoff.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0])
        forbidden = {"socket", "http", "urllib", "requests", "subprocess",
                     "os", "shutil", "ftplib", "ssl", "asyncio"}
        self.assertEqual(modules & forbidden, set())


if __name__ == "__main__":
    unittest.main()
