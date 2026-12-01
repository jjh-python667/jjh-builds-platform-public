"""Synthetic V2.4 persistent relay coverage (SQLite-backed, no network/git).

Every case uses a temporary synthetic database and the real
``PlatformV24`` gateway; nothing is mocked at the relay layer. The tests cover
detection, the 13-field package, offer/accept/reject/fallback semantics,
workspace-lock arbitration, append-only history and the safety boundaries.
"""
import ast
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v24_relay import (
    CONTINUATION_ERRORS,
    PACKAGE_FIELDS,
    RESTRICTIONS,
    RelayService,
)


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "x" * 40)[:40]
          for subject in SUBJECTS}
AGENT_IDS = ("agent-codex", "agent-deepseek", "agent-claude-cage", "agent-mock")
MODULE_PATH = Path(__file__).resolve().parents[1] / "core" / "v24_relay.py"


class RelayFixture(unittest.TestCase):
    """Temp SQLite database + real gateway + relay service with a fake clock."""

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.now = [5000.0]
        self.clock = lambda: self.now[0]
        self.platform = Platform(self.root)
        self.addCleanup(self._close_platform)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.clock,
                              timeout=15)
        self.relay = RelayService(self.gw, tokens=TOKENS, clock=self.clock)

    def _close_platform(self):
        try:
            self.platform.close()
        except Exception:
            pass

    # ------------------------------------------------------------- helpers
    def submit(self, key, title="Synthetic relay task"):
        task, _created = self.gw.submit_task(
            TOKENS["grokbot"], {"title": title}, key)
        return task["task_id"]

    def state(self, task_id):
        return self.gw.get_task(TOKENS["grokbot"], task_id)["state"]

    def detail(self, task_id):
        return self.gw.get_task(TOKENS["grokbot"], task_id)

    def task_count(self):
        return len(self.gw.admin_tasks(TOKENS["operator"], 200))

    def finish(self, subject, error=None, accepted=False, output="", effect=None):
        work = self.gw.claim_step(TOKENS[subject])
        self.assertIsNotNone(work, "no claimable work for " + subject)
        if effect:
            self.gw.record_effect(TOKENS[subject], work["attempt_id"],
                                  work["generation"], effect, "external.deploy",
                                  idempotent=False)
        return self.gw.finish_step(TOKENS[subject], work["attempt_id"],
                                   work["generation"], output=output,
                                   accepted=accepted, error=error or "")

    def set_agents(self, status):
        for agent_id in AGENT_IDS:
            self.gw.set_agent_status(TOKENS["operator"], agent_id, status)

    def make_failed(self, key="relay-failed-0001"):
        task_id = self.submit(key, "Relay failed task")
        self.finish("mock-agent", error="MOCK_FAILURE")
        self.finish("mock-agent", error="MOCK_FAILURE")
        self.assertEqual(self.state(task_id), "failed")
        return task_id

    def make_awaiting_reassignment(self, key="relay-reassign-0001"):
        task_id = self.submit(key, "Relay reassignment task")
        self.finish("mock-agent", output="code v1")
        self.finish("chatgpt-review", accepted=False)
        self.assertEqual(self.state(task_id), "rework")
        self.set_agents("offline")
        self.gw.trigger_workflow(TOKENS["grokbot"])
        self.assertEqual(self.state(task_id), "awaiting_reassignment")
        return task_id

    def make_needs_reconciliation(self, key="relay-recon-0001"):
        task_id = self.submit(key, "Relay reconciliation task")
        self.finish("mock-agent", error="ADAPTER_ERROR", effect="deploy-1")
        self.assertEqual(self.state(task_id), "needs_reconciliation")
        return task_id

    def make_stalled_running(self, key="relay-stall-0001"):
        task_id = self.submit(key, "Relay stalled task")
        work = self.gw.claim_step(TOKENS["mock-agent"])
        self.assertIsNotNone(work)
        self.now[0] += 60.0
        return task_id

    def make_succeeded(self, key="relay-ok-0001"):
        task_id = self.submit(key, "Relay succeeded task")
        self.finish("mock-agent", output="code final")
        self.finish("chatgpt-review", accepted=True)
        self.assertEqual(self.state(task_id), "succeeded")
        return task_id

    def manual_handoff(self, task_id, to_subject="deepseek"):
        package = {
            "task_id": task_id,
            "to_subject": to_subject,
            "reason": "RELAY_MANUAL",
            "completed_work": ["synthetic work"],
            "pending_work": ["synthetic pending work"],
            "modified_files": [],
            "test_results": {"command": "mock:v24-task-evidence", "passed": 1,
                             "failed": 0, "evidence_ids": ["task:" + task_id]},
            "restrictions": ["no network"],
        }
        return self.gw.create_handoff(TOKENS["codex"], package)

    def assert_api_error(self, status, code, call, *args, **kwargs):
        with self.assertRaises(APIError) as raised:
            call(*args, **kwargs)
        self.assertEqual((raised.exception.status, raised.exception.code),
                         (status, code))
        return raised.exception


class DetectionTests(RelayFixture):
    def test_detects_failed_task_for_continuation(self):
        task_id = self.make_failed()
        candidates = self.relay.detect_candidates()
        self.assertEqual(len(candidates), 1)
        candidate = candidates[0]
        self.assertEqual(candidate["task_id"], task_id)
        self.assertEqual(candidate["state"], "failed")
        self.assertEqual(candidate["reason"], "failure_continuation")
        self.assertEqual(candidate["action"], "continue")
        self.assertTrue(candidate["eligible"])
        self.assertFalse(candidate["requires_approval"])
        self.assertEqual(candidate["error"], "MOCK_FAILURE")
        self.assertIn(candidate["error"], CONTINUATION_ERRORS)
        self.assertIsNotNone(candidate["latest_attempt_id"])
        self.assertEqual(candidate["source_subject"], "mock-agent")

    def test_detects_awaiting_reassignment(self):
        task_id = self.make_awaiting_reassignment()
        candidates = self.relay.detect_candidates()
        self.assertEqual([item["task_id"] for item in candidates], [task_id])
        candidate = candidates[0]
        self.assertEqual(candidate["reason"], "agent_unavailable")
        self.assertEqual(candidate["action"], "reassign")
        self.assertTrue(candidate["eligible"])
        self.assertFalse(candidate["requires_approval"])
        self.assertEqual(candidate["writer_agent_id"], "agent-mock")

    def test_detects_needs_reconciliation_as_requires_approval(self):
        task_id = self.make_needs_reconciliation()
        candidate = self.relay.detect_candidates()[0]
        self.assertEqual(candidate["task_id"], task_id)
        self.assertEqual(candidate["reason"], "reconciliation_required")
        self.assertEqual(candidate["action"], "blocked")
        self.assertFalse(candidate["eligible"])
        self.assertTrue(candidate["requires_approval"])

    def test_detects_stalled_running_lease(self):
        task_id = self.make_stalled_running()
        candidates = self.relay.detect_candidates()
        self.assertEqual([item["task_id"] for item in candidates], [task_id])
        candidate = candidates[0]
        self.assertEqual(candidate["reason"], "stalled_lease")
        self.assertEqual(candidate["action"], "recover")
        self.assertTrue(candidate["requires_approval"])
        self.assertFalse(candidate["eligible"])
        self.assertEqual(candidate["lease_state"], "leased")
        self.assertGreaterEqual(candidate["blocked_for_seconds"], 45)

    def test_ignores_healthy_succeeded_and_queued_tasks(self):
        self.make_succeeded()
        self.submit("relay-queued-0001", "Relay queued task")
        self.assertEqual(self.relay.detect_candidates(), [])

    def test_failed_with_ineligible_error_is_ignored(self):
        task_id = self.make_needs_reconciliation()
        self.gw.api.resolve_reconciliation(task_id, "applied")
        self.assertEqual(self.state(task_id), "failed")
        self.assertEqual(self.detail(task_id)["error"], "EXTERNAL_EFFECT_APPLIED")
        self.assertNotIn("EXTERNAL_EFFECT_APPLIED", CONTINUATION_ERRORS)
        self.assertEqual(self.relay.detect_candidates(), [])


class PackageTests(RelayFixture):
    def test_package_has_exactly_thirteen_fields(self):
        task_id = self.make_failed()
        package = self.relay.build_package(task_id, to_subject="deepseek")
        self.assertEqual(len(package), 13)
        self.assertEqual(tuple(package), PACKAGE_FIELDS)
        self.assertEqual(package["task_id"], task_id)
        self.assertEqual(package["project_id"], "demo")
        self.assertEqual(package["source_agent"], "mock-agent")
        self.assertEqual(package["target_agent"], "deepseek")
        self.assertEqual(package["handoff_reason"], "failure_continuation")
        self.assertIsInstance(package["created_at"], int)
        self.assertEqual(package["modified_files"], [])
        self.assertEqual(len(package["restrictions"]), len(RESTRICTIONS))
        self.assertEqual(set(package["test_results"]),
                         {"command", "passed", "failed", "evidence_ids"})
        self.assertEqual(package["test_results"]["failed"], 0)
        self.assertTrue(package["test_results"]["evidence_ids"])

    def test_package_is_deterministic_and_json_serializable(self):
        task_id = self.make_failed()
        first = self.relay.build_package(task_id, to_subject="deepseek")
        second = self.relay.build_package(task_id, to_subject="deepseek")
        self.assertEqual(first, second)
        self.assertIsInstance(json.dumps(first, sort_keys=True), str)
        self.assertTrue(first["pending_work"])
        self.assertIsNotNone(first["current_attempt_id"])

    def test_package_records_commit_from_environment(self):
        task_id = self.make_failed()
        os.environ.pop("JJH_V24_COMMIT", None)
        self.addCleanup(os.environ.pop, "JJH_V24_COMMIT", None)
        os.environ["JJH_V24_COMMIT"] = "0123456789abcdef0123456789abcdef01234567"
        self.assertEqual(
            self.relay.build_package(task_id)["current_commit"],
            "0123456789abcdef0123456789abcdef01234567")
        os.environ["JJH_V24_COMMIT"] = "NOT-A-COMMIT"
        self.assertIsNone(self.relay.build_package(task_id)["current_commit"])
        os.environ.pop("JJH_V24_COMMIT", None)
        self.assertIsNone(self.relay.build_package(task_id)["current_commit"])

    def test_package_for_awaiting_reassignment_has_resume_work(self):
        task_id = self.make_awaiting_reassignment()
        package = self.relay.build_package(task_id, to_subject="deepseek")
        self.assertEqual(package["source_agent"], "mock-agent")
        self.assertTrue(any("resume" in item for item in package["pending_work"]))


class OfferTests(RelayFixture):
    def test_offer_persists_and_is_idempotent(self):
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        self.assertEqual(handoff["state"], "offered")
        self.assertEqual(handoff["from_subject"], "codex")
        self.assertEqual(handoff["to_subject"], "deepseek")
        again = self.relay.offer(task_id, "deepseek")
        self.assertEqual(again["handoff_id"], handoff["handoff_id"])
        self.assertEqual(len(self.gw.list_handoffs(TOKENS["grokbot"], task_id)), 1)
        offered = [item for item in self.relay.history(task_id)["events"]
                   if item["type"] == "relay.offered"]
        self.assertEqual(len(offered), 1)

    def test_offer_rejects_self_handoff(self):
        task_id = self.make_failed()
        self.assert_api_error(409, "SELF_HANDOFF_DENIED",
                              self.relay.offer, task_id, "codex")
        # The task's own writer is also an invalid receiver.
        self.assert_api_error(409, "SELF_HANDOFF_DENIED",
                              self.relay.offer, task_id, "mock-agent")

    def test_offer_rejects_unknown_or_offline_target(self):
        task_id = self.make_failed()
        self.assert_api_error(404, "NOT_FOUND",
                              self.relay.offer, task_id, "ghost-agent")
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "offline")
        self.assert_api_error(403, "TARGET_NOT_ELIGIBLE",
                              self.relay.offer, task_id, "deepseek")

    def test_offer_respects_workspace_lock(self):
        task_id = self.make_failed()
        holder = self.submit("relay-lock-holder-0001", "Workspace lock holder")
        work = self.gw.claim_step(TOKENS["mock-agent"])
        self.assertIsNotNone(work)
        self.assertEqual(work["task_id"], holder)
        try:
            self.assert_api_error(409, "WORKSPACE_LOCKED",
                                  self.relay.offer, task_id, "deepseek")
        finally:
            self.gw.finish_step(TOKENS["mock-agent"], work["attempt_id"],
                                work["generation"], accepted=False)
        self.assertEqual(self.relay.offer(task_id, "deepseek")["state"], "offered")

    def test_offer_rejects_second_target_while_one_is_offered(self):
        task_id = self.make_failed()
        self.relay.offer(task_id, "deepseek")
        self.assert_api_error(409, "HANDOFF_ALREADY_OFFERED",
                              self.relay.offer, task_id, "claude-cage")

    def test_offer_rejects_terminal_task(self):
        task_id = self.make_succeeded()
        self.assert_api_error(409, "TASK_NOT_RELAYABLE",
                              self.relay.offer, task_id, "deepseek")


class AcceptTests(RelayFixture):
    def test_accept_by_wrong_subject_is_forbidden(self):
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        self.assert_api_error(403, "FORBIDDEN",
                              self.relay.accept, handoff["handoff_id"],
                              TOKENS["codex"])
        self.assertEqual(
            self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]["state"],
            "offered")

    def test_accept_reassigns_blocked_rework_task(self):
        task_id = self.make_awaiting_reassignment()
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        handoff = self.relay.offer(task_id, "deepseek")
        result = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(result["action"], "reassigned")
        self.assertEqual(result["task"]["state"], "rework")
        self.assertIsNone(result["continuation_task_id"])
        self.assertEqual(
            self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]["state"],
            "accepted")
        self.assertIsNone(self.detail(task_id)["blocker"])
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.accepted", events)

    def test_accept_failed_task_creates_linked_continuation(self):
        task_id = self.make_failed()
        before = self.task_count()
        handoff = self.relay.offer(task_id, "deepseek")
        result = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(result["action"], "continued")
        self.assertTrue(result["continuation_created"])
        continuation_id = result["continuation_task_id"]
        self.assertNotEqual(continuation_id, task_id)
        self.assertEqual(self.task_count(), before + 1)
        continuation = self.detail(continuation_id)
        self.assertEqual(continuation["state"], "queued")
        self.assertTrue(continuation["title"].startswith("Relay continuation:"))
        # The source task keeps its own terminal history.
        self.assertEqual(self.state(task_id), "failed")
        self.assertEqual(self.detail(task_id)["error"], "MOCK_FAILURE")
        # The continuation id is persisted in the handoff detail and in events.
        accepted = self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted["detail"]["relay"]["continuation_task_id"],
                         continuation_id)
        events = self.relay.history(task_id)["events"]
        continued = [item for item in events if item["type"] == "relay.continued"]
        self.assertEqual(len(continued), 1)
        self.assertEqual(continued[0]["payload"]["continuation_task_id"],
                         continuation_id)

    def test_second_accept_does_not_duplicate_continuation(self):
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        after_first = self.task_count()
        replay = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertTrue(replay["replayed"])
        self.assertFalse(replay["continuation_created"])
        self.assertEqual(replay["continuation_task_id"],
                         self.relay._handoff(handoff["handoff_id"])["detail"]["relay"]["continuation_task_id"])
        self.assertEqual(self.task_count(), after_first)

    def test_accept_reuses_preexisting_continuation(self):
        """Crash-window recovery: the idempotency key derived from handoff_id wins."""
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        detail = self.detail(task_id)
        title = ("Relay continuation: " + str(detail["title"]))[:120].strip()
        envelope = {
            "project": "demo", "title": title, "task_type": "python",
            "approval_required": False, "scenario": "standard",
            "priority": int(detail.get("priority", 50)), "channel": "api",
            "goal": "pre-created continuation for crash-window test",
        }
        preexisting, replayed = self.gw.submit_relay_task(
            TOKENS["grokbot"], envelope, "relay-" + handoff["handoff_id"])
        self.assertFalse(replayed)
        self.assertEqual(self.state(preexisting["task_id"]), "queued")
        result = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(result["continuation_task_id"], preexisting["task_id"])
        self.assertFalse(result["continuation_created"])

    def test_needs_reconciliation_is_not_auto_continued(self):
        task_id = self.make_needs_reconciliation()
        before = self.task_count()
        handoff = self.relay.offer(task_id, "deepseek")
        self.assert_api_error(409, "RELAY_REQUIRES_HUMAN",
                              self.relay.accept, handoff["handoff_id"],
                              TOKENS["deepseek"])
        self.assertEqual(self.state(task_id), "needs_reconciliation")
        self.assertEqual(self.task_count(), before)
        remained = self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]
        self.assertEqual(remained["state"], "offered")
        self.assertTrue(remained["detail"]["relay"]["requires_human"])
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.blocked", events)

    def test_accept_rejects_non_relayable_state(self):
        task_id = self.make_succeeded()
        handoff = self.manual_handoff(task_id)
        self.assert_api_error(409, "TASK_NOT_RELAYABLE",
                              self.relay.accept, handoff["handoff_id"],
                              TOKENS["deepseek"])

    def test_accept_stalled_running_requires_human(self):
        task_id = self.submit("relay-stall-accept-0001", "Stalled accept task")
        handoff = self.manual_handoff(task_id)     # offered while still queued
        work = self.gw.claim_step(TOKENS["mock-agent"])
        self.assertEqual(work["task_id"], task_id)
        self.assertEqual(self.state(task_id), "running")
        self.now[0] += 60.0                        # lease deadline passes
        self.assert_api_error(409, "RELAY_REQUIRES_HUMAN",
                              self.relay.accept, handoff["handoff_id"],
                              TOKENS["deepseek"])
        self.assertEqual(self.state(task_id), "running")
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.blocked", events)

    def test_accept_reassignment_keeps_offer_when_target_goes_offline(self):
        task_id = self.make_awaiting_reassignment()
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        handoff = self.relay.offer(task_id, "deepseek")
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "offline")
        self.assert_api_error(409, "TARGET_AGENT_INELIGIBLE",
                              self.relay.accept, handoff["handoff_id"],
                              TOKENS["deepseek"])
        self.assertEqual(self.state(task_id), "awaiting_reassignment")
        self.assertEqual(
            self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]["state"],
            "offered")
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.accept_failed", events)


class FallbackTests(RelayFixture):
    def test_reject_offers_next_ordered_candidate(self):
        task_id = self.make_failed()
        first = self.relay.offer(task_id, "claude-cage")
        result = self.relay.reject(first["handoff_id"], TOKENS["claude-cage"],
                                   "NOT_AVAILABLE")
        self.assertFalse(result["blocked"])
        self.assertEqual(result["handoff"]["state"], "rejected")
        self.assertEqual(result["next_handoff"]["to_subject"], "deepseek")
        self.assertEqual(result["next_handoff"]["state"], "offered")
        self.assertTrue(any("claude_cage" in item or "claude-cage" in item
                            for item in result["candidates_tried"]))
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.rejected", events)
        self.assertIn("relay.fallback_offered", events)

    def test_reject_without_candidates_blocks(self):
        task_id = self.make_failed()
        first = self.relay.offer(task_id, "claude-cage")
        self.set_agents("offline")
        result = self.relay.reject(first["handoff_id"], TOKENS["claude-cage"],
                                   "NOT_AVAILABLE")
        self.assertTrue(result["blocked"])
        self.assertIsNone(result["next_handoff"])
        self.assertEqual(result["handoff"]["state"], "blocked")
        events = [item for item in self.relay.history(task_id)["events"]
                  if item["type"] == "relay.blocked"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["reason"], "NO_RELAY_TARGET")

    def test_fallback_supersedes_old_offer_and_offers_next(self):
        task_id = self.make_failed()
        first = self.relay.offer(task_id, "deepseek")
        result = self.relay.fallback(first["handoff_id"])
        self.assertFalse(result["blocked"])
        self.assertEqual(result["handoff"]["state"], "superseded")
        self.assertEqual(result["next_handoff"]["to_subject"], "claude-cage")
        self.assertEqual(result["next_handoff"]["state"], "offered")
        self.assertEqual(self.state(task_id), "failed")
        events = [item["type"] for item in self.relay.history(task_id)["events"]]
        self.assertIn("relay.superseded", events)
        self.assertIn("relay.fallback_offered", events)

    def test_fallback_without_candidates_blocks(self):
        task_id = self.make_failed()
        first = self.relay.offer(task_id, "claude-cage")
        self.set_agents("offline")
        result = self.relay.fallback(first["handoff_id"])
        self.assertTrue(result["blocked"])
        self.assertIsNone(result["next_handoff"])
        self.assertEqual(result["handoff"]["state"], "blocked")

    def test_fallback_rejects_accepted_handoff(self):
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assert_api_error(409, "HANDOFF_ALREADY_ACCEPTED",
                              self.relay.fallback, handoff["handoff_id"])


class ViewTests(RelayFixture):
    def test_history_is_append_only_prefix(self):
        task_id = self.make_failed()
        before = self.relay.history(task_id)
        handoff = self.relay.offer(task_id, "deepseek")
        self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        after = self.relay.history(task_id)
        self.assertGreater(len(after["events"]), len(before["events"]))
        self.assertEqual(after["events"][:len(before["events"])], before["events"])
        event_ids = [item["event_id"] for item in after["events"]]
        self.assertEqual(len(event_ids), len(set(event_ids)))
        self.assertTrue(after["append_only"])
        self.assertEqual(len(after["handoffs"]), 1)

    def test_pending_lists_candidates_and_open_offers(self):
        task_id = self.make_failed()
        pending = self.relay.pending()
        self.assertEqual([item["task_id"] for item in pending["needs_offer"]],
                         [task_id])
        self.assertEqual(pending["offered"], [])
        self.relay.offer(task_id, "deepseek")
        pending = self.relay.pending()
        self.assertEqual(pending["needs_offer"], [])
        self.assertEqual(len(pending["offered"]), 1)
        self.assertEqual(pending["offered"][0]["task_id"], task_id)

    def test_history_unknown_task_is_404(self):
        self.assert_api_error(404, "NOT_FOUND",
                              self.relay.history, "tsk_missing")

    def test_events_are_append_only_in_database(self):
        self.make_failed()
        with self.assertRaises(Exception) as raised:
            with self.gw.transaction() as conn:
                conn.execute("UPDATE v24_events SET type='tampered'")
        self.assertIn("V24_EVENTS_APPEND_ONLY", str(raised.exception))
        with self.assertRaises(Exception) as raised:
            with self.gw.transaction() as conn:
                conn.execute("DELETE FROM v24_events")
        self.assertIn("V24_EVENTS_APPEND_ONLY", str(raised.exception))


class SafetyTests(unittest.TestCase):
    def test_module_has_no_network_git_or_process_imports(self):
        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module.split(".")[0])
        self.assertEqual(modules, {"json", "os", "re", "uuid", "service",
                                   "v23_agents"})
        forbidden = {"socket", "urllib", "http", "subprocess", "ssl",
                     "requests", "shutil", "git", "asyncio"}
        self.assertFalse(modules & forbidden)

    def test_module_declares_safety_boundaries(self):
        text = MODULE_PATH.read_text(encoding="utf-8")
        self.assertIn("no network", text)
        self.assertIn("no git", text)
        self.assertIn("v24_workspace_locks", text)
        self.assertIn("append-only", text)


if __name__ == "__main__":
    unittest.main()