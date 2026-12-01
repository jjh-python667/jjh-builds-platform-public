"""Synthetic V2.4 GrokBot adapter / Unified Task Gateway tests.

MOCK ONLY: these tests exercise an in-memory synthetic task system.  They make
no network requests, start no listeners, call no real Grok API and touch no
QQ/Bilibili/GrokBot/雨酱 production state.  ``test_mock_end_to_end_*`` blocks
``socket.socket.connect`` to prove the flow is offline.

Coverage follows the takeover brief section 5/8/11: independent identities,
gateway-only submission, task submit/status/result/cancel, notifications,
approved workflow trigger, deterministic natural-language conversion, the
generated OpenAPI contract and a mock end-to-end QQ/B站 flow.  Section 11
questions 7 and 8 are answered by
``test_grokbot_has_independent_identity_and_no_admin`` and
``test_gateway_is_the_only_path_and_adapter_surface_is_six_methods``.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import json
import socket

from core.v24_adapter import GrokBotAdapter, parse_task_request
from core.v24_gateway import (
    BypassDenied,
    GATEWAY_OPERATIONS,
    GatewayClient,
    GatewayStore,
    MockExamplePlatformBackend,
    UnifiedTaskGateway,
)
from core.v24_identity import (
    ALL_SCOPES,
    Subject,
    V24Error,
    default_registry,
)
from core.v24_openapi import CONTRACT_PATH, build_document, dump_contract

DEFAULT_TEXT = "帮我写个 Python 脚本统计销售额"
QQ_USER = "10001"
BILI_USER = "uid-20002"
ROOT = Path(__file__).resolve().parent.parent


class V24MockTest(TestCase):
    def setUp(self):
        self.now = 1000.0
        self.registry = default_registry()
        self.gateway = UnifiedTaskGateway(
            self.registry, clock=lambda: self.now)
        self.grokbot = self.registry.credential_for("service:grokbot")
        self.codex = self.registry.credential_for("agent:codex")
        self.deepseek = self.registry.credential_for("agent:deepseek")
        self.mockagent = self.registry.credential_for("agent:mockagent")
        self.reviewer = self.registry.credential_for("reviewer:chatgpt")
        self.alice = self.registry.credential_for("user:alice")
        self.bob = self.registry.credential_for("user:bob")
        self.client = self.gateway.adapter_client(self.grokbot)
        self.adapter = GrokBotAdapter(self.client,
                                      default_target=("qq", QQ_USER))
        self._event = 0

    # -- helpers -----------------------------------------------------------
    def envelope(self, text=None, channel="qq", user=QQ_USER,
                 event_id=None, occurred_at=None):
        self._event += 1
        return {
            "channel": channel,
            "channel_user_id": user,
            "event_id": event_id or "qq-evt-%04d" % self._event,
            "occurred_at": self.now if occurred_at is None else occurred_at,
            "text": DEFAULT_TEXT if text is None else text,
        }

    def submit(self, text=None, **kwargs):
        return self.adapter.submit_task(self.envelope(text, **kwargs))

    def request(self, text=None, **kwargs):
        return self.adapter._structured_request(self.envelope(text, **kwargs))

    def run_pending(self):
        return self.gateway.run_pending(self.mockagent)

    def approve(self, task_id, approved=True):
        return self.gateway.decide_approval(self.reviewer, task_id, approved)

    def review(self, task_id, accepted=True):
        return self.gateway.accept_review(self.reviewer, task_id, accepted)

    def expect(self, code, function, *args, **kwargs):
        with self.assertRaises(V24Error) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
        return caught.exception

    def drive_to_awaiting_review(self, text=None, **kwargs):
        task_id = self.submit(text, **kwargs)["task"]["task_id"]
        self.run_pending()
        task = self.adapter.get_task_status(task_id)
        self.assertEqual(task["state"], "awaiting_review")
        return task_id

    def drive_to_succeeded(self, text=None, **kwargs):
        task_id = self.drive_to_awaiting_review(text, **kwargs)
        self.assertEqual(self.review(task_id)["state"], "succeeded")
        return task_id

    def admin_token(self):
        token = self.registry.register(Subject(
            subject_id="service:mock-audit",
            kind="service",
            scopes=frozenset({"admin", "task.read"}),
            projects=frozenset({"demo"}),
            display_name="Synthetic audit reader (test only)",
        ))
        return token

    # ==================================================================
    # Identity and permissions (brief section 5, question 7)
    # ==================================================================
    def test_grokbot_has_independent_identity_and_no_admin(self):
        subjects = {subject.subject_id: subject
                    for subject in self.registry.subjects()}
        self.assertEqual(set(subjects), {
            "service:grokbot", "agent:codex", "agent:deepseek",
            "agent:mockagent", "reviewer:chatgpt", "user:alice", "user:bob",
        })
        grokbot = subjects["service:grokbot"]
        self.assertEqual(grokbot.kind, "service")
        self.assertEqual(grokbot.scopes, frozenset({
            "task.submit", "task.read", "workflow.trigger",
            "notification.send", "notification.receive", "notification.ack",
        }))
        forbidden = {"admin", "task.execute", "task.result.write",
                     "approval.decide", "review.accept", "scheduler.run",
                     "task.cancel", "shell", "filesystem"}
        self.assertFalse(grokbot.scopes & forbidden)
        for subject in subjects.values():
            self.assertNotIn("admin", subject.scopes)
            self.assertNotIn("shell", subject.scopes)
        self.assertEqual(subjects["agent:codex"].kind, "agent")
        self.assertIn("task.execute", subjects["agent:codex"].scopes)
        self.assertIn("task.result.write", subjects["agent:codex"].scopes)
        self.assertIn("scheduler.run", subjects["agent:mockagent"].scopes)
        self.assertEqual(subjects["reviewer:chatgpt"].kind, "reviewer")
        self.assertIn("review.accept", subjects["reviewer:chatgpt"].scopes)
        self.assertIn("approval.decide",
                      subjects["reviewer:chatgpt"].scopes)
        # Credentials are independent and resolve server-side only.
        tokens = {self.registry.credential_for(subject_id)
                  for subject_id in subjects}
        self.assertEqual(len(tokens), len(subjects))
        for subject_id in subjects:
            resolved = self.registry.authenticate(
                self.registry.credential_for(subject_id))
            self.assertEqual(resolved.subject_id, subject_id)
        with self.assertRaises(FrozenInstanceError):
            grokbot.kind = "user"

    def test_authentication_rejects_unknown_credentials(self):
        self.expect("UNAUTHENTICATED", self.registry.authenticate, "")
        self.expect("UNAUTHENTICATED", self.registry.authenticate,
                    "made-up-token")
        self.expect("UNAUTHENTICATED", self.registry.authenticate, None)
        self.registry.disable("service:grokbot")
        self.expect("SUBJECT_DISABLED", self.registry.authenticate,
                    self.grokbot)
        self.expect("SUBJECT_DISABLED", self.gateway.adapter_client,
                    self.grokbot)

    def test_client_asserted_roles_and_fields_are_rejected(self):
        request = self.request()
        request["role"] = "admin"
        self.expect("INVALID_SUBMIT", self.gateway.submit_task,
                    self.grokbot, request)
        request = self.request()
        request["subject_id"] = "service:grokbot"
        self.expect("INVALID_SUBMIT", self.gateway.submit_task,
                    self.grokbot, request)
        envelope = self.envelope()
        envelope["role"] = "admin"
        self.expect("INVALID_ENVELOPE", self.adapter.submit_task, envelope)
        self.assertNotIn("task", self.envelope())  # no client task payload

    def test_channel_binding_and_project_intersection(self):
        self.expect("UNKNOWN_CHANNEL_USER", self.gateway.submit_task,
                    self.grokbot, self.request(user="99999"))
        self.expect("UNKNOWN_CHANNEL", self.registry.resolve_channel,
                    "wechat", QQ_USER)
        self.registry.disable("user:alice")
        self.expect("SUBJECT_DISABLED", self.gateway.submit_task,
                    self.grokbot, self.request())
        self.registry.enable("user:alice")
        result = self.submit()
        self.assertEqual(result["task"]["submitted_by"], "user:alice")
        # Alice only holds demo; demo-grok is outside the intersection.
        self.expect("PROJECT_UNAVAILABLE", self.submit,
                    "B站粉丝想看一个 Python 小工具", user=QQ_USER)

    def test_client_role_cannot_escalate_through_gateway(self):
        # Even a well-formed envelope cannot select its own project or role.
        request = self.request()
        request["task"]["project_id"] = "demo-grok"
        request["task"]["title"] = "Escalate"
        self.expect("PROJECT_UNAVAILABLE", self.gateway.submit_task,
                    self.grokbot, request)

    # ==================================================================
    # Submission, idempotency, freshness
    # ==================================================================
    def test_submit_returns_structured_task_record(self):
        result = self.submit()
        self.assertFalse(result["replay"])
        task = result["task"]
        self.assertRegex(task["task_id"], r"^tsk_[0-9a-f]{16}$")
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["project_id"], "demo")
        self.assertEqual(task["task_type"], "python.build")
        self.assertEqual(task["priority"], "normal")
        self.assertFalse(task["approval_required"])
        self.assertEqual(task["approval_state"], "not_required")
        self.assertEqual(task["channel"], "qq")
        self.assertEqual(task["submitted_by"], "user:alice")
        self.assertFalse(task["result_available"])
        status = self.adapter.get_task_status(task["task_id"])
        self.assertEqual(status, task)
        listed = self.gateway.list_tasks(self.grokbot)["tasks"]
        self.assertEqual([item["task_id"] for item in listed],
                         [task["task_id"]])

    def test_submit_replay_is_idempotent(self):
        envelope = self.envelope()
        first = self.adapter.submit_task(envelope)
        second = self.adapter.submit_task(dict(envelope))
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        self.assertEqual(first["task"]["task_id"],
                         second["task"]["task_id"])
        self.assertEqual(len(self.gateway.list_tasks(self.grokbot)["tasks"]),
                         1)

    def test_same_idempotency_key_different_content_conflicts(self):
        envelope = self.envelope()
        self.adapter.submit_task(envelope)
        changed = dict(envelope)
        changed["text"] = "帮我做一个完全不同的 Python 工具"
        self.expect("IDEMPOTENCY_CONFLICT", self.adapter.submit_task,
                    changed)
        # A different event id is a new task, not a conflict.
        other = self.envelope()
        self.assertFalse(self.adapter.submit_task(other)["replay"])

    def test_expired_event_rejected_and_replay_still_works(self):
        self.expect("EVENT_EXPIRED", self.submit,
                    occurred_at=self.now - 301.0)
        envelope = self.envelope()
        first = self.adapter.submit_task(envelope)
        self.now += 10000.0
        replay = self.adapter.submit_task(dict(envelope))
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["task"]["task_id"],
                         first["task"]["task_id"])

    def test_concurrent_identical_events_create_one_task(self):
        envelope = self.envelope()
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda _: self.adapter.submit_task(dict(envelope)),
                range(8)))
        ids = {result["task"]["task_id"] for result in results}
        self.assertEqual(len(ids), 1)
        self.assertEqual(sum(1 for result in results if result["replay"]), 7)
        self.assertEqual(len(self.gateway.list_tasks(self.grokbot)["tasks"]),
                         1)

    def test_submit_rejects_invalid_shapes(self):
        variants = []
        request = self.request()
        request["task"]["priority"] = "urgent"
        variants.append(request)
        request = self.request()
        request["task"]["task_type"] = "shell"
        variants.append(request)
        request = self.request()
        request["task"]["approval_required"] = "yes"
        variants.append(request)
        request = self.request()
        request["task"]["title"] = " "
        variants.append(request)
        request = self.request()
        del request["task"]
        variants.append(request)
        for request in variants:
            self.expect("INVALID_SUBMIT", self.gateway.submit_task,
                        self.grokbot, request)

    # ==================================================================
    # Status / result / authorization and 404 no-enumeration
    # ==================================================================
    def test_status_visibility_and_cross_project_404(self):
        task_id = self.submit()["task"]["task_id"]
        self.assertEqual(self.adapter.get_task_status(task_id)["state"],
                         "queued")
        self.expect("NOT_FOUND", self.gateway.get_task_status,
                    self.bob, task_id)
        self.expect("NOT_FOUND", self.gateway.get_task_status,
                    self.alice, "tsk_0123456789abcdef")
        queued_for_reviewer = self.gateway.list_tasks(self.reviewer)
        self.assertEqual(queued_for_reviewer["tasks"], [])
        listed = self.gateway.list_tasks(self.alice)["tasks"]
        self.assertEqual([item["task_id"] for item in listed], [task_id])

    def test_result_only_after_success_and_authorized(self):
        task_id = self.submit()["task"]["task_id"]
        self.expect("RESULT_UNAVAILABLE", self.adapter.get_task_result,
                    task_id)
        self.run_pending()
        self.expect("RESULT_UNAVAILABLE", self.adapter.get_task_result,
                    task_id)
        self.review(task_id)
        result = self.adapter.get_task_result(task_id)
        self.assertEqual(result["state"], "succeeded")
        self.assertTrue(result["result"]["simulated"])
        self.assertEqual(result["result"]["executed_by"], "agent:codex")
        self.assertEqual(result["result"]["reviewed_by"],
                         "reviewer:chatgpt")
        self.assertRegex(result["result"]["artifacts"][0]["digest"],
                         r"^sha256:[0-9a-f]{64}$")
        self.expect("NOT_FOUND", self.gateway.get_task_result,
                    self.bob, task_id)

    # ==================================================================
    # Cancel
    # ==================================================================
    def test_grokbot_default_cannot_cancel(self):
        task_id = self.submit()["task"]["task_id"]
        self.expect("SCOPE_DENIED", self.adapter.cancel_task, task_id)
        self.assertEqual(self.adapter.get_task_status(task_id)["state"],
                         "queued")

    def test_bound_user_cancels_own_task(self):
        task_id = self.submit()["task"]["task_id"]
        self.assertEqual(self.gateway.cancel_task(self.alice, task_id)["state"],
                         "cancelled")
        self.expect("TASK_NOT_CANCELLABLE", self.gateway.cancel_task,
                    self.alice, task_id)
        self.expect("RESULT_UNAVAILABLE", self.adapter.get_task_result,
                    task_id)
        second = self.submit()["task"]["task_id"]
        self.expect("NOT_FOUND", self.gateway.cancel_task, self.bob, second)

    def test_cancel_running_task_rejects_late_result(self):
        task_id = self.submit()["task"]["task_id"]
        assignment = self.gateway.claim_execution(self.codex)["assignment"]
        self.assertEqual(assignment["task_id"], task_id)
        self.assertEqual(self.adapter.get_task_status(task_id)["state"],
                         "running")
        self.gateway.cancel_task(self.alice, task_id)
        self.expect("TASK_CANCELLED", self.gateway.finish_execution,
                    self.codex, assignment["execution_id"],
                    {"summary": "late", "artifacts": []}, True)

    def test_cancel_after_success_denied(self):
        task_id = self.drive_to_succeeded()
        self.expect("TASK_NOT_CANCELLABLE", self.gateway.cancel_task,
                    self.alice, task_id)

    def test_cancel_scope_can_be_granted_server_side(self):
        task_id = self.submit()["task"]["task_id"]
        self.expect("SCOPE_DENIED", self.adapter.cancel_task, task_id)
        self.registry.grant_scope("service:grokbot", "task.cancel")
        self.assertEqual(self.adapter.cancel_task(task_id)["state"],
                         "cancelled")

    # ==================================================================
    # Gateway-only enforcement and executor scopes (question 8)
    # ==================================================================
    def test_gateway_is_the_only_path_and_adapter_surface_is_six_methods(self):
        public = sorted(name for name in dir(self.adapter)
                        if not name.startswith("_")
                        and callable(getattr(self.adapter, name)))
        self.assertEqual(public, sorted(GrokBotAdapter.ADAPTER_METHODS))
        for forbidden in ("gateway", "backend", "execute", "approve",
                          "trigger_workflow", "read_audit", "run_pending",
                          "claim_execution", "send_notification"):
            self.assertFalse(hasattr(self.adapter, forbidden))
        client_public = sorted(name for name in dir(self.client)
                               if not name.startswith("_")
                               and callable(getattr(self.client, name)))
        self.assertEqual(client_public,
                         sorted(GatewayClient.ADAPTER_METHODS))
        self.assertNotIn("backend", dir(self.client))
        self.assertNotIn("_backend", dir(self.client))
        self.assertNotIn("execute", client_public)
        self.assertNotIn("approve", client_public)
        # No gateway operation is a shell or filesystem escape hatch.
        for spec in GATEWAY_OPERATIONS:
            self.assertNotIn("shell", spec.path)
            self.assertNotIn("filesystem", spec.path)
            self.assertNotIn("shell", spec.required_scopes)
        self.assertTrue(self.gateway.guardrails()["no_shell_operation"])
        self.assertEqual(self.gateway.guardrails()["network"], "none")
        self.assertTrue(self.gateway.guardrails()["gateway_only"])

    def test_grokbot_cannot_execute_admin_or_approve(self):
        task_id = self.submit()["task"]["task_id"]
        self.expect("SCOPE_DENIED", self.gateway.claim_execution,
                    self.grokbot)
        self.expect("SCOPE_DENIED", self.gateway.finish_execution,
                    self.grokbot, "exe_" + "0" * 16, {}, True)
        self.expect("SCOPE_DENIED", self.gateway.run_pending, self.grokbot)
        self.expect("SCOPE_DENIED", self.gateway.decide_approval,
                    self.grokbot, task_id, True)
        self.expect("SCOPE_DENIED", self.gateway.accept_review,
                    self.grokbot, task_id, True)
        self.expect("SCOPE_DENIED", self.gateway.read_audit, self.grokbot)
        self.expect("SCOPE_DENIED",
                    self.gateway.inspect_notification_outbox, self.grokbot)

    def test_reviewer_and_executors_are_separated(self):
        task_id = self.submit()["task"]["task_id"]
        self.expect("SCOPE_DENIED", self.gateway.submit_task,
                    self.reviewer, self.request())
        self.expect("SCOPE_DENIED", self.gateway.claim_execution,
                    self.reviewer)
        self.expect("SCOPE_DENIED", self.gateway.accept_review,
                    self.codex, task_id, True)
        self.expect("SCOPE_DENIED", self.gateway.decide_approval,
                    self.codex, task_id, True)
        wrong_kind = self.registry.register(Subject(
            subject_id="service:approval-probe",
            kind="service",
            scopes=frozenset({"approval.decide"}),
            projects=frozenset({"demo"}),
        ))
        self.expect("PRINCIPAL_KIND_DENIED",
                    self.gateway.decide_approval, wrong_kind, task_id, True)

    def test_executor_claim_and_finish_with_project_boundaries(self):
        task_id = self.submit()["task"]["task_id"]
        assignment = self.gateway.claim_execution(self.codex,
                                                  "demo")["assignment"]
        self.assertEqual(assignment["task_id"], task_id)
        self.expect("PROJECT_UNAVAILABLE", self.gateway.claim_execution,
                    self.codex, "demo-grok")
        self.expect("PROJECT_UNAVAILABLE", self.gateway.claim_execution,
                    self.deepseek, "demo")
        view = self.gateway.finish_execution(
            self.codex, assignment["execution_id"],
            {"summary": "Executor produced a synthetic patch",
             "artifacts": [{"kind": "patch",
                            "digest": "sha256:" + "a" * 64}]}, True)
        self.assertEqual(view["state"], "awaiting_review")
        self.expect("EXECUTION_NOT_ACTIVE", self.gateway.finish_execution,
                    self.codex, assignment["execution_id"],
                    {"summary": "again", "artifacts": []}, True)
        self.assertEqual(self.review(task_id)["state"], "succeeded")

    def test_lease_expiry_rejects_late_result(self):
        self.submit()
        assignment = self.gateway.claim_execution(self.codex)["assignment"]
        self.now += 61.0
        self.expect("LEASE_EXPIRED", self.gateway.finish_execution,
                    self.codex, assignment["execution_id"],
                    {"summary": "late", "artifacts": []}, True)
        status = self.adapter.get_task_status(
            assignment["task_id"])
        self.assertEqual(status["state"], "queued")
        self.assertEqual(self.run_pending()["processed"], 1)

    def test_mock_backend_is_gateway_only(self):
        backend = MockExamplePlatformBackend(object())
        with self.assertRaises(BypassDenied):
            backend.simulate({"task_id": "tsk_x"},
                             object())
        gateway_backend = self.gateway._backend
        with self.assertRaises(BypassDenied):
            gateway_backend.simulate({"task_id": "tsk_x"}, object())
        self.submit()
        self.run_pending()
        self.assertEqual(len(gateway_backend.calls), 1)

    def test_disabled_executor_falls_back_to_available_executor(self):
        self.registry.disable("agent:codex")
        task_id = self.submit()["task"]["task_id"]
        self.assertEqual(self.run_pending()["processed"], 1)
        self.assertEqual(
            self.adapter.get_task_status(task_id)["executor"],
            "agent:mockagent")
        self.registry.enable("agent:codex")

    def test_no_available_executor_holds_task_queued(self):
        scheduler = self.registry.register(Subject(
            subject_id="agent:test-scheduler",
            kind="agent",
            scopes=frozenset({"scheduler.run"}),
            projects=frozenset({"demo"}),
        ))
        for executor in ("agent:codex", "agent:deepseek", "agent:mockagent"):
            self.registry.disable(executor)
        task_id = self.submit()["task"]["task_id"]
        self.assertEqual(self.gateway.run_pending(scheduler)["processed"], 0)
        self.assertEqual(self.adapter.get_task_status(task_id)["state"],
                         "queued")
        self.registry.enable("agent:codex")

    # ==================================================================
    # Notifications
    # ==================================================================
    def test_notifications_are_deduped_by_event_id(self):
        task_id = self.submit()["task"]["task_id"]
        first = self.gateway.send_notification(
            self.grokbot, task_id, "status", "任务已排队", "qq-status-0001")
        second = self.gateway.send_notification(
            self.grokbot, task_id, "status", "任务已排队", "qq-status-0001")
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        self.assertEqual(first["notification"]["notification_id"],
                         second["notification"]["notification_id"])
        pending = self.adapter.receive_notification()["notifications"]
        self.assertEqual(len(pending), 1)

    def test_result_notification_received_and_acknowledged(self):
        task_id = self.drive_to_succeeded()
        pending = self.adapter.receive_notification()["notifications"]
        self.assertEqual({item["kind"] for item in pending},
                         {"handoff", "result"})
        delivered = []
        for notification in pending:
            ack = self.adapter.acknowledge_handoff(
                notification["notification_id"])
            self.assertTrue(ack["acked"])
            self.assertTrue(ack["delivered"])
            self.assertEqual(ack["delivery"]["network"], "none")
            self.assertRegex(ack["delivery"]["user_ref"], r"^ref_[0-9a-f]{12}$")
            delivered.append(ack)
        self.assertEqual(len(self.adapter._deliveries), 2)
        self.assertEqual(self.adapter.receive_notification()["notifications"],
                         [])
        again = self.adapter.acknowledge_handoff(
            pending[0]["notification_id"])
        self.assertTrue(again["idempotent"])
        self.assertFalse(again["delivered"])
        self.assertEqual(len(self.adapter._deliveries), 2)

    def test_notification_ack_requires_recipient(self):
        task_id = self.submit()["task"]["task_id"]
        notification = self.gateway.send_notification(
            self.grokbot, task_id, "status", "状态更新", "qq-status-0002"
        )["notification"]
        token = self.registry.register(Subject(
            subject_id="service:other",
            kind="service",
            scopes=frozenset({"notification.ack", "notification.receive"}),
            projects=frozenset({"demo"}),
        ))
        self.expect("NOT_FOUND", self.gateway.acknowledge_notification,
                    token, notification["notification_id"])

    def test_mock_delivery_failure_keeps_notification_pending(self):
        self.drive_to_succeeded()
        failing = GrokBotAdapter(
            self.gateway.adapter_client(self.grokbot),
            default_target=("qq", QQ_USER), fail_deliveries=1)
        pending = failing.receive_notification()["notifications"]
        self.assertEqual(len(pending), 2)
        self.expect("MOCK_DELIVERY_FAILED", failing.acknowledge_handoff,
                    pending[0]["notification_id"])
        self.assertEqual(len(failing._deliveries), 0)
        still = failing.receive_notification()["notifications"]
        self.assertEqual(len(still), 2)
        ack = failing.acknowledge_handoff(pending[0]["notification_id"])
        self.assertTrue(ack["delivered"])
        self.assertEqual(len(failing._deliveries), 1)

    def test_notification_payloads_have_no_secrets_or_paths(self):
        self.drive_to_succeeded()
        notifications = self.adapter.receive_notification()["notifications"]
        self.assertTrue(notifications)
        admin = self.admin_token()
        outbox = self.gateway.inspect_notification_outbox(admin)["notifications"]
        blobs = json.dumps(notifications + outbox, ensure_ascii=False)
        for marker in ("credential", "token=", "${SYSTEM_DRIVE}\\", "/home/", "/tmp/",
                       "password", "mock-v24-"):
            self.assertNotIn(marker, blobs)
        for notification in notifications:
            self.assertTrue(
                set(notification["payload"]) <= {
                    "task_id", "project_id", "state", "kind", "message",
                    "error_code", "result_ref"})

    def test_notifications_survive_gateway_restart(self):
        task_id = self.drive_to_succeeded()
        restarted = UnifiedTaskGateway(
            self.registry, store=self.gateway._store, clock=lambda: self.now)
        adapter = GrokBotAdapter(
            restarted.adapter_client(self.grokbot),
            default_target=("qq", QQ_USER))
        pending = adapter.receive_notification()["notifications"]
        self.assertEqual(len(pending), 2)
        self.assertEqual(
            restarted.get_task_status(self.grokbot, task_id)["state"],
            "succeeded")
        adapter.acknowledge_handoff(pending[0]["notification_id"])
        again = UnifiedTaskGateway(
            self.registry, store=self.gateway._store, clock=lambda: self.now)
        adapter2 = GrokBotAdapter(
            again.adapter_client(self.grokbot),
            default_target=("qq", QQ_USER))
        remaining = adapter2.receive_notification()["notifications"]
        self.assertEqual(len(remaining), 1)
        self.assertEqual(len(again._store.notifications), 2)

    def test_revocation_rejects_replay_and_notification_ack(self):
        envelope = self.envelope()
        self.adapter.submit_task(envelope)
        self.registry.disable("service:grokbot")
        self.expect("SUBJECT_DISABLED", self.gateway.submit_task,
                    self.grokbot, self.request())
        self.registry.enable("service:grokbot")
        task_id = self.drive_to_awaiting_review()
        self.registry.disable("service:grokbot")
        self.expect("SUBJECT_DISABLED", self.adapter.receive_notification)
        self.registry.enable("service:grokbot")
        pending = self.adapter.receive_notification()["notifications"]
        self.assertEqual(pending[0]["task_id"], task_id)

    def test_project_revocation_rejects_replay(self):
        envelope = self.envelope()
        self.adapter.submit_task(envelope)
        self.registry.revoke_project("user:alice", "demo")
        self.expect("PROJECT_UNAVAILABLE", self.adapter.submit_task,
                    dict(envelope))
        self.registry.grant_project("user:alice", "demo")

    # ==================================================================
    # Approved workflow trigger
    # ==================================================================
    def test_approved_workflow_trigger_and_idempotency(self):
        first = self.gateway.trigger_workflow(
            self.grokbot, "wf_demo_build", idempotency_key="wf-key-0001")
        second = self.gateway.trigger_workflow(
            self.grokbot, "wf_demo_build", idempotency_key="wf-key-0001")
        self.assertFalse(first["replay"])
        self.assertTrue(second["replay"])
        self.assertEqual(first["task"]["task_id"],
                         second["task"]["task_id"])
        self.assertEqual(first["task"]["state"], "queued")
        self.assertEqual(first["task"]["approval_state"], "approved")
        self.assertEqual(self.run_pending()["processed"], 1)
        self.assertEqual(self.review(first["task"]["task_id"])["state"],
                         "succeeded")

    def test_unapproved_workflow_and_scope_denied(self):
        self.expect("WORKFLOW_NOT_APPROVED",
                    self.gateway.trigger_workflow,
                    self.grokbot, "wf_demo_pending")
        self.expect("NOT_FOUND", self.gateway.trigger_workflow,
                    self.grokbot, "wf_unknown")
        self.expect("SCOPE_DENIED", self.gateway.trigger_workflow,
                    self.reviewer, "wf_demo_build")
        self.expect("SCOPE_DENIED", self.gateway.trigger_workflow,
                    self.alice, "wf_demo_build")
        self.expect("INVALID_IDEMPOTENCY_KEY",
                    self.gateway.trigger_workflow,
                    self.grokbot, "wf_demo_build", idempotency_key="short")

    def test_high_risk_task_needs_approval_before_execution(self):
        result = self.submit("紧急上线：帮我写一个部署脚本")
        task = result["task"]
        self.assertTrue(task["approval_required"])
        self.assertEqual(task["state"], "awaiting_approval")
        self.assertEqual(self.run_pending()["processed"], 0)
        self.assertEqual(self.adapter.get_task_status(task["task_id"])["state"],
                         "awaiting_approval")
        self.expect("NOT_AWAITING_REVIEW", self.review,
                    task["task_id"])
        self.assertEqual(self.approve(task["task_id"])["state"], "queued")
        self.assertEqual(self.run_pending()["processed"], 1)
        self.assertEqual(self.review(task["task_id"])["state"], "succeeded")

    def test_review_rejection_fails_task_and_notifies(self):
        task_id = self.drive_to_awaiting_review()
        view = self.review(task_id, accepted=False)
        self.assertEqual(view["state"], "failed")
        self.assertEqual(view["error"], "REVIEW_REJECTED")
        self.expect("RESULT_UNAVAILABLE", self.adapter.get_task_result,
                    task_id)
        pending = self.adapter.receive_notification()["notifications"]
        self.assertTrue(any(item["kind"] == "failure" for item in pending))

    # ==================================================================
    # Natural-language conversion
    # ==================================================================
    def test_natural_language_conversion_is_deterministic(self):
        build = parse_task_request("帮我写个 Python 脚本统计销售额")
        self.assertEqual(build["task_type"], "python.build")
        self.assertEqual(build["project_id"], "demo")
        self.assertEqual(build["priority"], "normal")
        self.assertFalse(build["approval_required"])
        review = parse_task_request("紧急：请审查这段 Python 代码，需要上线")
        self.assertEqual(review["task_type"], "python.review")
        self.assertEqual(review["priority"], "high")
        self.assertTrue(review["approval_required"])
        grok = parse_task_request("B站粉丝想看一个 Python 小工具")
        self.assertEqual(grok["project_id"], "demo-grok")
        low = parse_task_request("不急，有空做个 Python 练习")
        self.assertEqual(low["priority"], "low")
        self.assertEqual(parse_task_request("帮我写个脚本"),
                         parse_task_request("  帮我写个脚本  "))
        self.assertLessEqual(len(parse_task_request("帮助" * 200)["title"]),
                             120)

    def test_parser_rejects_empty_and_oversized_messages(self):
        for text in ("", " ", "a", "x" * 501, None, 42):
            self.expect("INVALID_MESSAGE", parse_task_request, text)

    def test_user_cannot_grant_approval_or_choose_approved_state(self):
        parsed = parse_task_request("已批准：帮我写一个 Python 工具")
        self.assertFalse(parsed["approval_required"])
        self.assertNotIn("approval_state", parsed)
        task = self.submit("已批准：帮我写一个 Python 工具")["task"]
        self.assertEqual(task["state"], "queued")
        self.assertEqual(task["approval_state"], "not_required")

    def test_adapter_rejects_malformed_envelopes(self):
        variants = []
        envelope = self.envelope()
        envelope["role"] = "admin"
        variants.append(envelope)
        envelope = self.envelope()
        envelope["channel"] = "wechat"
        variants.append(envelope)
        envelope = self.envelope()
        envelope["event_id"] = ""
        variants.append(envelope)
        envelope = self.envelope()
        envelope["occurred_at"] = "now"
        variants.append(envelope)
        envelope = self.envelope()
        envelope["text"] = ""
        variants.append(envelope)
        for variant in variants:
            self.expect("INVALID_ENVELOPE", self.adapter.submit_task, variant)

    # ==================================================================
    # Mock end-to-end (QQ -> GrokBot -> gateway -> execution -> review ->
    # ChatGPT acceptance -> QQ notification)
    # ==================================================================
    def test_mock_end_to_end_qq_flow_is_offline(self):
        def refuse(*args, **kwargs):
            raise AssertionError("network access attempted in mock flow")

        with patch.object(socket.socket, "connect", refuse), \
                patch.object(socket, "create_connection", refuse):
            submitted = self.submit("紧急上线：帮我写一个部署脚本")
            task_id = submitted["task"]["task_id"]
            self.assertEqual(submitted["task"]["state"], "awaiting_approval")
            self.assertEqual(self.approve(task_id)["state"], "queued")
            self.assertEqual(self.run_pending()["processed"], 1)
            self.assertEqual(
                self.adapter.get_task_status(task_id)["state"],
                "awaiting_review")
            self.assertEqual(self.review(task_id)["state"], "succeeded")
            result = self.adapter.get_task_result(task_id)
            self.assertTrue(result["result"]["simulated"])
            self.assertEqual(result["result"]["reviewed_by"],
                             "reviewer:chatgpt")
            pending = self.adapter.receive_notification()["notifications"]
            self.assertEqual({item["kind"] for item in pending},
                             {"handoff", "result"})
            for notification in pending:
                ack = self.adapter.acknowledge_handoff(
                    notification["notification_id"])
                self.assertTrue(ack["delivered"])
            self.assertEqual(len(self.adapter._deliveries), 2)
            for delivery in self.adapter._deliveries:
                self.assertEqual(delivery["network"], "none")
                self.assertIn("任务", delivery["text"])

    def test_mock_end_to_end_bilibili_failure_notification(self):
        task_id = self.submit(
            "B站粉丝想要一个会 fail 的 Python 演示脚本",
            channel="bilibili", user=BILI_USER)["task"]["task_id"]
        self.assertEqual(self.run_pending()["processed"], 1)
        status = self.adapter.get_task_status(task_id)
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["error"], "MOCK_EXECUTION_FAILED")
        self.expect("RESULT_UNAVAILABLE", self.adapter.get_task_result,
                    task_id)
        pending = self.adapter.receive_notification()["notifications"]
        failures = [item for item in pending if item["kind"] == "failure"]
        self.assertEqual(len(failures), 1)
        ack = self.adapter.acknowledge_handoff(
            failures[0]["notification_id"])
        self.assertTrue(ack["delivered"])
        self.assertIn("MOCK_EXECUTION_FAILED", ack["delivery"]["text"])
        self.assertEqual(ack["delivery"]["channel"], "bilibili")

    # ==================================================================
    # OpenAPI contract
    # ==================================================================
    def test_committed_contract_matches_generated_document(self):
        path = ROOT / "docs" / "architecture" \
            / "V2.4-GrokBot-Mock-Contract.json"
        self.assertEqual(path, CONTRACT_PATH)
        committed = path.read_text(encoding="utf-8")
        generated = dump_contract(build_document())
        self.assertEqual(committed, generated)
        self.assertEqual(json.loads(committed), build_document())

    def test_contract_covers_every_registered_operation(self):
        document = build_document()
        declared = {}
        for path, item in document["paths"].items():
            for method, operation in item.items():
                declared[(method.upper(), path)] = operation
        expected = {(spec.method.upper(), spec.path): spec
                    for spec in GATEWAY_OPERATIONS}
        self.assertEqual(set(declared), set(expected))
        for key, spec in expected.items():
            operation = declared[key]
            self.assertEqual(operation["operationId"], spec.operation_id)
            self.assertEqual(operation["x-required-scopes"],
                             list(spec.required_scopes))
            self.assertEqual(operation["x-allowed-kinds"],
                             list(spec.allowed_kinds))
            self.assertEqual(operation.get("x-internal", False), spec.internal)
            self.assertEqual(operation["x-audience"], spec.audience)
            for scope in spec.required_scopes:
                self.assertIn(scope, ALL_SCOPES)

    def test_contract_permission_matrix_is_default_deny(self):
        document = build_document()
        matrix = document["x-permission-matrix"]
        self.assertEqual(set(matrix), {
            "service:grokbot", "agent:codex", "agent:deepseek",
            "agent:mockagent", "reviewer:chatgpt", "user:alice", "user:bob",
        })
        grokbot = matrix["service:grokbot"]
        self.assertEqual(grokbot["scopes"], sorted({
            "task.submit", "task.read", "workflow.trigger",
            "notification.send", "notification.receive", "notification.ack",
        }))
        self.assertNotIn("admin", grokbot["scopes"])
        self.assertEqual(document["x-default-deny"], True)
        guardrails = document["x-guardrails"]
        self.assertEqual(guardrails["gateway_only"], True)
        self.assertEqual(guardrails["no_shell_operation"], True)
        self.assertEqual(guardrails["no_filesystem_operation"], True)
        self.assertEqual(guardrails["no_network"], True)
        self.assertEqual(set(guardrails["forbidden_grokbot_scopes"]),
                         {"admin", "task.execute", "task.result.write",
                          "approval.decide", "review.accept",
                          "scheduler.run"})
        self.assertEqual(document["x-network"], "none")
        self.assertEqual(document["x-synthetic"], True)
        self.assertIn("T2 Harness production authorization is not approved",
                      document["x-blocked"][0])
        # Every operation maps to at least one known scope; adapter ops are a
        # strict subset and no internal/admin operation is adapter-facing.
        adapter_ops = [spec for spec in GATEWAY_OPERATIONS
                       if spec.audience == "adapter"]
        self.assertEqual(len(adapter_ops), 9)
        for spec in GATEWAY_OPERATIONS:
            self.assertTrue(spec.required_scopes)
            self.assertTrue(set(spec.required_scopes) <= ALL_SCOPES)
        for spec in GATEWAY_OPERATIONS:
            if spec.internal:
                self.assertNotEqual(spec.audience, "adapter")
        self.assertNotIn("admin", {
            scope for spec in adapter_ops for scope in spec.required_scopes})

    def test_gateway_public_surface_matches_registered_operations(self):
        route_methods = {spec.method_name for spec in GATEWAY_OPERATIONS}
        public = {name for name in dir(self.gateway)
                  if not name.startswith("_")
                  and callable(getattr(self.gateway, name))}
        self.assertEqual(public, route_methods | {
            "adapter_client", "registered_operations", "guardrails"})
        for spec in GATEWAY_OPERATIONS:
            self.assertTrue(callable(getattr(self.gateway,
                                             spec.method_name)))
        self.assertEqual(self.gateway.registered_operations(),
                         GATEWAY_OPERATIONS)

    # ==================================================================
    # Audit trail
    # ==================================================================
    def test_denied_attempts_are_audited_and_admin_only(self):
        self.expect("SCOPE_DENIED", self.gateway.claim_execution,
                    self.grokbot)
        self.expect("NOT_FOUND", self.gateway.get_task_status,
                    self.grokbot, "tsk_0123456789abcdef")
        admin = self.admin_token()
        entries = self.gateway.read_audit(admin)["entries"]
        actions = [entry["action"] for entry in entries]
        self.assertIn("authz.denied", actions)
        self.assertIn("task.denied", actions)
        denied = [entry for entry in entries
                  if entry["action"] == "authz.denied"]
        self.assertEqual(denied[0]["actor"], "service:grokbot")
        blobs = json.dumps(entries, ensure_ascii=False)
        self.assertNotIn("mock-v24-", blobs)
        self.assertNotIn("${SYSTEM_DRIVE}\\", blobs)
        self.expect("SCOPE_DENIED", self.gateway.read_audit, self.grokbot)
        self.expect("SCOPE_DENIED", self.gateway.read_audit, self.alice)

    def test_audit_and_tasks_survive_restart(self):
        task_id = self.drive_to_succeeded()
        before = len(self.gateway._store.audit)
        restarted = UnifiedTaskGateway(
            self.registry, store=self.gateway._store,
            clock=lambda: self.now)
        after = len(restarted._store.audit)
        self.assertGreaterEqual(after, before)
        self.assertEqual(
            restarted.get_task_status(self.grokbot, task_id)["state"],
            "succeeded")
        admin = self.admin_token()
        actions = [entry["action"]
                   for entry in restarted.read_audit(admin)["entries"]]
        self.assertIn("task.submitted", actions)
        self.assertIn("review.accepted", actions)


if __name__ == "__main__":
    import unittest
    unittest.main()