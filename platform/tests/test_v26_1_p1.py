"""V2.6.1 P1 remediation regression tests.

Eight P1 groups audited against the V2.6 Codex review:
 1. membership revocation is revalidated on every task/admin path;
 2. ingress verifies subject, project membership, channel and signature before a
    platform message id is consumed;
 3. replay idempotency across agent retry, process restart and concurrent ingest;
 4. generation/attempt fencing accepts only strict positive integers;
 5. relay accept (reassignment + continuation) is one transaction;
 6. audit CSV exports the full filtered trail or fails with an explicit limit;
 7. crash/restart, lost receipt and concurrent retry of external sends are
    reconciled through the v27 send-attempt ledger (never exactly-once claimed);
 8. runtime stop stops new claims/processing and leaves in-flight work recoverable.

Synthetic temp SQLite databases, in-memory MOCK transport, local loopback HTTP.
No real QQ/Bilibili, no network, no production database.
"""
import hashlib
import hmac
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
import unittest
from unittest.mock import patch

from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v24_relay import RelayService
from core.v26_messages import ingress_signature
from core.v26_runtime import Runtime24x7
from core.v26_transport import MockChannelTransport


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "p1" * 20)[:40]
          for subject in SUBJECTS}
AGENT_IDS = ("agent-codex", "agent-deepseek", "agent-claude-cage", "agent-mock")


def close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


class GatewayFixture(unittest.TestCase):
    """Temp SQLite database + real gateway + real MOCK transport."""

    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v261-p1-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.transport = MockChannelTransport()
        self.gw.pipeline.transport = self.transport

    # ------------------------------------------------------------- helpers
    def reopen(self):
        close_platform(self.platform)
        self.platform = Platform(self.root)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.gw.pipeline.transport = self.transport
        return self.gw

    def submit(self, key, title="P1 task", token=None):
        task, _replay = self.gw.submit_task(token or TOKENS["grokbot"],
                                           {"title": title}, key)
        return task["task_id"]

    def state(self, task_id):
        return self.gw.get_task(TOKENS["grokbot"], task_id)["state"]

    def count(self, table):
        with self.gw.transaction() as conn:
            return conn.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]

    def message_events(self, message_id, event_type):
        with self.gw.transaction() as conn:
            rows = conn.execute(
                "SELECT payload FROM v24_events WHERE type=?", (event_type,)).fetchall()
        return [row for row in rows
                if json.loads(row["payload"]).get("message_id") == message_id]

    def expect(self, status, code, call, *args, **kwargs):
        with self.assertRaises(APIError) as raised:
            call(*args, **kwargs)
        self.assertEqual((raised.exception.status, raised.exception.code),
                         (status, code))
        return raised.exception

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


# ---------------------------------------------------------------------------
# P1-1: membership revocation must be revalidated, not cached
# ---------------------------------------------------------------------------
class MembershipRevocationTests(GatewayFixture):
    def setUp(self):
        super().setUp()
        self.task_id = self.submit("p1-member-0001")

    def test_revoked_executor_loses_claim_and_read_paths(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "codex")
        # RC2 authoritative semantics: unified current-authorization view filters
        # the project grant, so an unauthorized project resource is 404 (no
        # enumeration), not 403.
        self.expect(404, "NOT_FOUND", self.gw.claim_step, TOKENS["codex"])
        self.expect(404, "NOT_FOUND", self.gw.list_tasks, TOKENS["codex"])
        self.expect(404, "NOT_FOUND", self.gw.get_task, TOKENS["codex"], self.task_id)
        # revocation is rechecked per call: restoring membership restores access
        self.gw.add_project_member(TOKENS["operator"], "demo",
                                   {"subject_id": "codex", "role": "member"})
        self.assertEqual([row["task_id"] for row in
                          self.gw.list_tasks(TOKENS["codex"])], [self.task_id])

    def test_revoked_gateway_cannot_submit_or_trigger(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "grokbot")
        self.expect(404, "NOT_FOUND", self.gw.submit_task, TOKENS["grokbot"],
                    {"title": "revoked submit"}, "p1-member-0002")
        self.expect(404, "NOT_FOUND", self.gw.trigger_workflow, TOKENS["grokbot"])
        self.expect(404, "NOT_FOUND", self.gw.cancel_task, TOKENS["grokbot"],
                    self.task_id)

    def test_revoked_reviewer_loses_admin_views(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "chatgpt-review")
        self.expect(404, "NOT_FOUND", self.gw.admin_agent_detail,
                    TOKENS["chatgpt-review"], "agent-mock")
        self.expect(404, "NOT_FOUND", self.gw.pipeline.list_messages,
                    TOKENS["chatgpt-review"])
        # management lists / audit / export use the same current-authorization view
        self.expect(404, "NOT_FOUND", self.gw.page_admin_tasks, TOKENS["chatgpt-review"])
        self.expect(404, "NOT_FOUND", self.gw.cursor_audit, TOKENS["chatgpt-review"])
        self.expect(404, "NOT_FOUND", self.gw.audit_export_csv, TOKENS["chatgpt-review"])

    def test_last_owner_cannot_be_removed(self):
        self.expect(409, "LAST_OWNER", self.gw.remove_project_member,
                    TOKENS["operator"], "demo", "operator")
        # the sole owner keeps its own access
        self.assertEqual(self.gw.list_budgets(TOKENS["operator"])[0]["project_id"],
                         "demo")

    def test_membership_checked_before_runtime_stop_gate(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "mock-agent")
        self.gw.set_accepting(False)
        # revocation wins over the stopping gate so a revoked agent learns 404,
        # not a misleading 503 retry hint
        self.expect(404, "NOT_FOUND", self.gw.claim_step, TOKENS["mock-agent"])

    def test_revocation_blocks_new_message_processing(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "grokbot")
        message, replay = self.gw.pipeline.ingest("qq", "revoked-msg-1", "owner", "hi")
        self.assertFalse(replay)
        result = self.gw.pipeline.process_next()
        self.assertEqual(result["state"], "queued")
        self.assertIn("NOT_FOUND", result["error"])
        self.assertEqual(self.count("v24_task_links"), 1)   # only the setUp task


# ---------------------------------------------------------------------------
# P1-2: ingress verifies subject/membership/channel/signature before ingest
# ---------------------------------------------------------------------------
class HTTPIngressFixture(unittest.TestCase):
    """Loopback LocalServer + real gateway using the restored RC2 signed ingress."""

    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v261-ingress-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.operator_key = secrets.token_urlsafe(32)
        self.reviewer_key = secrets.token_urlsafe(32)
        self.server = LocalServer(0, self.platform, self.operator_key,
                                  self.reviewer_key, platform_v24=self.gw)
        self.thread = Thread(target=self.server.serve_forever,
                             kwargs={"poll_interval": 0.01})
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, status, token=None, data=None, key=None,
                headers=None):
        from http.client import HTTPConnection
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        outgoing = dict(headers or {})
        if token:
            outgoing["Authorization"] = "Bearer " + token
        if data is not None:
            outgoing["Content-Type"] = "application/json"
        if key:
            outgoing["Idempotency-Key"] = key
        try:
            client.request(method, path,
                           json.dumps(data) if data is not None else None,
                           outgoing)
            response = client.getresponse()
            raw = response.read()
            self.assertEqual(response.status, status, raw)
            if raw and "json" in (response.getheader("Content-Type") or ""):
                return json.loads(raw)
            return raw
        finally:
            client.close()

    def body(self, message_id, text="请实现 add"):
        return {"platform_message_id": message_id, "sender": "owner", "text": text}

    def signed(self, channel="qq", message_id="signed-1", sender="owner",
               text="请实现 add", actor="grokbot", stamp=None, signature=None):
        """RC2 feeder signature: HMAC over (token, timestamp, channel, fields)."""
        stamp = int(self.clock[0]) if stamp is None else stamp
        payload = {"platform_message_id": message_id, "sender": sender, "text": text}
        headers = {"X-JJH-Timestamp": str(stamp),
                   "X-JJH-Signature": signature or ingress_signature(
                       TOKENS[actor], stamp, channel, payload)}
        return payload, headers

    def messages(self):
        return self.gw.pipeline.list_messages(TOKENS["operator"])["total"]


class IngressVerificationTests(HTTPIngressFixture):
    def test_unsigned_ingress_is_rejected_before_ingest(self):
        payload = self.body("sigless-1")
        response = self.request("POST", "/v2/ingress/qq", 401,
                                TOKENS["grokbot"], payload)
        self.assertEqual(response["error"], "INVALID_INGRESS_SIGNATURE")
        self.assertEqual(self.messages(), 0)
        # the same platform message id was not consumed: a signed retry is 201
        payload, headers = self.signed(message_id="sigless-1")
        signed = self.request("POST", "/v2/ingress/qq", 201, TOKENS["grokbot"],
                              payload, headers=headers)
        self.assertEqual(signed["state"], "queued")
        self.assertEqual(self.messages(), 1)

    def test_wrong_signature_is_rejected_and_id_not_consumed(self):
        payload, headers = self.signed(message_id="sigwrong-1",
                                       signature="a" * 64)
        response = self.request("POST", "/v2/ingress/qq", 401, TOKENS["grokbot"],
                                payload, headers=headers)
        self.assertEqual(response["error"], "INVALID_INGRESS_SIGNATURE")
        self.assertEqual(self.messages(), 0)
        payload, headers = self.signed(message_id="sigwrong-1")
        replay = self.request("POST", "/v2/ingress/qq", 201, TOKENS["grokbot"],
                              payload, headers=headers)
        self.assertEqual(self.messages(), 1)
        again = self.request("POST", "/v2/ingress/qq", 200, TOKENS["grokbot"],
                             payload, headers=headers)
        self.assertEqual(again["message_id"], replay["message_id"])
        self.assertEqual(self.messages(), 1)

    def test_signature_covers_all_message_fields(self):
        payload, headers = self.signed(message_id="sigcanon-1")
        tampered = dict(payload, text="请删除数据")
        response = self.request("POST", "/v2/ingress/qq", 401, TOKENS["grokbot"],
                                tampered, headers=headers)
        self.assertEqual(response["error"], "INVALID_INGRESS_SIGNATURE")
        self.assertEqual(self.messages(), 0)

    def test_subject_without_channel_permission_is_rejected_before_ingest(self):
        # operator has task.submit but no QQ/Bilibili channel grant
        payload, headers = self.signed(message_id="chan-1", actor="operator")
        response = self.request("POST", "/v2/ingress/qq", 403, TOKENS["operator"],
                                payload, headers=headers)
        self.assertEqual(response["error"], "CHANNEL_FORBIDDEN")
        self.assertEqual(self.messages(), 0)
        # codex holds no task.submit scope at all
        payload, headers = self.signed(message_id="chan-2", actor="codex")
        response = self.request("POST", "/v2/ingress/qq", 403, TOKENS["codex"],
                                payload, headers=headers)
        self.assertEqual(response["error"], "FORBIDDEN")
        self.assertEqual(self.messages(), 0)

    def test_revoked_subject_is_rejected_before_ingest(self):
        self.gw.remove_project_member(TOKENS["operator"], "demo", "grokbot")
        payload, headers = self.signed(message_id="revoked-ingress-1")
        response = self.request("POST", "/v2/ingress/qq", 404, TOKENS["grokbot"],
                                payload, headers=headers)
        self.assertEqual(response["error"], "NOT_FOUND")
        self.assertEqual(self.messages(), 0)
        with self.gw.transaction() as conn:
            denied = conn.execute(
                "SELECT COUNT(*) FROM v24_events WHERE type='message.ingress_denied'"
            ).fetchone()[0]
        self.assertGreaterEqual(denied, 1)
        self.gw.add_project_member(TOKENS["operator"], "demo",
                                   {"subject_id": "grokbot", "role": "member"})
        accepted = self.request("POST", "/v2/ingress/qq", 201, TOKENS["grokbot"],
                                payload, headers=headers)
        self.assertEqual(accepted["channel"], "qq")

    def test_unauthenticated_malformed_and_expired_ingress(self):
        payload, headers = self.signed(message_id="anon-1")
        self.request("POST", "/v2/ingress/qq", 401, headers=headers, data=payload)
        malformed = {"platform_message_id": "malformed-1", "sender": "owner"}
        response = self.request(
            "POST", "/v2/ingress/qq", 400, TOKENS["grokbot"], malformed,
            headers={"X-JJH-Timestamp": str(int(self.clock[0])),
                     "X-JJH-Signature": "a" * 64})
        self.assertEqual(response["error"], "INVALID_MESSAGE")
        payload, headers = self.signed(message_id="stale-1", stamp=699)
        response = self.request("POST", "/v2/ingress/qq", 401, TOKENS["grokbot"],
                                payload, headers=headers)
        self.assertEqual(response["error"], "INGRESS_SIGNATURE_EXPIRED")
        bad_channel = self.body("badchan-1")
        self.request("POST", "/v2/ingress/telegram", 404, TOKENS["grokbot"],
                     bad_channel, headers=headers)
        self.assertEqual(self.messages(), 0)


# ---------------------------------------------------------------------------
# P1-3: replay idempotency (retry / restart / concurrent duplicate ingest)
# ---------------------------------------------------------------------------
class ReplayIdempotencyTests(GatewayFixture):
    def test_retry_and_restart_do_not_duplicate_message_task_or_event(self):
        message, replay = self.gw.pipeline.ingest("qq", "replay-1", "owner", "请实现 add")
        self.assertFalse(replay)
        first = self.gw.pipeline.process_next()
        self.assertEqual(first["state"], "replied")
        self.assertEqual(self.count("v24_task_links"), 1)
        again, replay = self.gw.pipeline.ingest("qq", "replay-1", "owner", "请实现 add")
        self.assertEqual((again["message_id"], replay), (message["message_id"], True))
        self.assertEqual(self.count("v26_messages"), 1)
        self.assertEqual(self.gw.pipeline.process_all(5), [])
        self.gw = self.reopen()
        after_restart, replay = self.gw.pipeline.ingest("qq", "replay-1", "owner",
                                                        "请实现 add")
        self.assertEqual((after_restart["message_id"], replay),
                         (message["message_id"], True))
        self.assertEqual(self.count("v26_messages"), 1)
        self.assertEqual(self.count("v24_task_links"), 1)
        self.assertEqual(self.count("v26_send_records"), 1)
        self.assertEqual(len(self.message_events(message["message_id"],
                                                 "message.received")), 1)
        self.assertEqual(len(self.message_events(message["message_id"],
                                                 "message.processing")), 1)
        self.assertEqual(len(self.message_events(message["message_id"],
                                                 "message.replied")), 1)

    def test_dedupe_key_is_scoped_to_channel(self):
        first, _ = self.gw.pipeline.ingest("qq", "same-id", "owner", "hi")
        api, replay = self.gw.pipeline.ingest("api", "same-id", "owner", "hi")
        bili, replay_bili = self.gw.pipeline.ingest("bilibili", "same-id", "owner", "hi")
        self.assertFalse(replay)
        self.assertFalse(replay_bili)
        self.assertEqual(len({first["message_id"], api["message_id"],
                              bili["message_id"]}), 3)
        self.assertEqual(self.count("v26_messages"), 3)

    def test_concurrent_duplicate_ingest_yields_single_message(self):
        second_platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(second_platform))
        second = PlatformV24(second_platform, tokens=TOKENS, clock=self.now)
        barrier = Barrier(2)
        results, errors = [], []

        def worker(gateway):
            barrier.wait()
            try:
                results.append(gateway.pipeline.ingest("qq", "concurrent-1",
                                                       "owner", "请实现 add"))
            except BaseException as error:      # noqa: BLE001 - reported below
                errors.append(error)

        threads = [Thread(target=worker, args=(gateway,))
                   for gateway in (self.gw, second)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        ids = {view["message_id"] for view, _replay in results}
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.count("v26_messages"), 1)
        self.assertEqual(len(self.message_events(ids.pop(), "message.received")), 1)
        # exactly one logical message was queued, so one pipeline run replies once
        self.gw.pipeline.process_next()
        self.assertEqual(self.count("v24_task_links"), 1)
        self.assertEqual(self.count("v26_send_records"), 1)


# ---------------------------------------------------------------------------
# P1-4: strict generation validation (bool/float/str/null are rejected)
# ---------------------------------------------------------------------------
class StrictGenerationTests(GatewayFixture):
    ATTEMPT = "a" * 32
    INVALID = (True, False, 0, -1, 1.0, "1", None, 2 ** 63 + 1, [1])

    def test_renew_step_rejects_non_integer_generation(self):
        for value in self.INVALID:
            with self.subTest(value=value):
                self.expect(400, "INVALID_GENERATION", self.gw.renew_step,
                            TOKENS["codex"], self.ATTEMPT, value)

    def test_finish_step_rejects_non_integer_generation(self):
        for value in self.INVALID:
            with self.subTest(value=value):
                self.expect(400, "INVALID_GENERATION", self.gw.finish_step,
                            TOKENS["codex"], self.ATTEMPT, value, output="x")

    def test_record_effect_rejects_non_integer_generation(self):
        for value in self.INVALID:
            with self.subTest(value=value):
                self.expect(400, "INVALID_GENERATION", self.gw.record_effect,
                            TOKENS["codex"], self.ATTEMPT, value, "effect-1",
                            "external.deploy")

    def test_valid_integer_passes_type_check_and_fails_lease_lookup(self):
        self.expect(404, "LEASE_NOT_FOUND", self.gw.renew_step, TOKENS["codex"],
                    self.ATTEMPT, 1)
        self.expect(404, "LEASE_NOT_FOUND", self.gw.renew_step, TOKENS["codex"],
                    self.ATTEMPT, 2 ** 63 - 1)

    def test_claim_returns_an_integer_generation(self):
        task_id = self.submit("p1-generation-0001")
        work = self.gw.claim_step(TOKENS["mock-agent"])
        self.assertEqual(work["task_id"], task_id)
        self.assertIs(type(work["generation"]), int)
        self.assertGreaterEqual(work["generation"], 1)
        renewed = self.gw.renew_step(TOKENS["mock-agent"], work["attempt_id"],
                                     work["generation"])
        self.assertEqual(renewed["generation"], work["generation"])
        # strings/bools must not fence an otherwise valid lease
        self.expect(400, "INVALID_GENERATION", self.gw.finish_step,
                    TOKENS["mock-agent"], work["attempt_id"], "1")


# ---------------------------------------------------------------------------
# P1-5: relay accept is a single transaction (reassignment + continuation)
# ---------------------------------------------------------------------------
class RelayTransactionTests(GatewayFixture):
    def setUp(self):
        super().setUp()
        self.relay = RelayService(self.gw, tokens=TOKENS, clock=self.now)

    def make_failed(self, key="p1-relay-failed-0001"):
        task_id = self.submit(key, "Relay failed task")
        self.finish("mock-agent", error="MOCK_FAILURE")
        self.finish("mock-agent", error="MOCK_FAILURE")
        self.assertEqual(self.state(task_id), "failed")
        return task_id

    def make_awaiting_reassignment(self, key="p1-relay-reassign-0001"):
        task_id = self.submit(key, "Relay reassignment task")
        self.finish("mock-agent", output="code v1")
        self.finish("chatgpt-review", accepted=False)
        self.set_agents("offline")
        self.gw.trigger_workflow(TOKENS["grokbot"])
        self.assertEqual(self.state(task_id), "awaiting_reassignment")
        return task_id

    def handoff_state(self, task_id):
        return self.gw.list_handoffs(TOKENS["grokbot"], task_id)[0]["state"]

    def relay_events(self, task_id, event_type):
        return [item for item in self.relay.history(task_id)["events"]
                if item["type"] == event_type]

    def test_reassignment_rolls_back_task_when_handoff_update_fails(self):
        task_id = self.make_awaiting_reassignment()
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        handoff = self.relay.offer(task_id, "deepseek")
        self.assertEqual(handoff["state"], "offered")
        original = self.gw._event

        def crash_on_accepted(conn, type_, **kwargs):
            if type_ == "handoff.accepted":
                raise RuntimeError("SIMULATED_CRASH")
            return original(conn, type_, **kwargs)

        with patch.object(self.gw, "_event", new=crash_on_accepted):
            with self.assertRaises(RuntimeError):
                self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        # one transaction: both the task reassignment and the handoff decision
        # are rolled back together, nothing is half-applied
        self.assertEqual(self.state(task_id), "awaiting_reassignment")
        self.assertEqual(self.handoff_state(task_id), "offered")
        self.assertEqual(self.relay_events(task_id, "relay.accepted"), [])

    def test_continuation_rolls_back_created_task_when_handoff_update_fails(self):
        task_id = self.make_failed()
        before = self.count("v24_task_links")
        handoff = self.relay.offer(task_id, "deepseek")
        original = self.gw._event

        def crash_on_accepted(conn, type_, **kwargs):
            if type_ == "handoff.accepted":
                raise RuntimeError("SIMULATED_CRASH")
            return original(conn, type_, **kwargs)

        with patch.object(self.gw, "_event", new=crash_on_accepted):
            with self.assertRaises(RuntimeError):
                self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(self.count("v24_task_links"), before)
        self.assertEqual(self.handoff_state(task_id), "offered")
        self.assertEqual(self.relay_events(task_id, "relay.continued"), [])

    def test_continuation_accept_is_idempotent_per_handoff(self):
        task_id = self.make_failed()
        handoff = self.relay.offer(task_id, "deepseek")
        result = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertTrue(result["continuation_created"])
        continuation_id = result["continuation_task_id"]
        self.assertEqual(self.handoff_state(task_id), "accepted")
        # replaying the derived idempotency key returns the same task
        detail = self.gw.get_task(TOKENS["grokbot"], task_id)
        envelope = {
            "project": "demo",
            "title": ("Relay continuation: " + str(detail["title"]))[:120].strip(),
            "task_type": "python", "approval_required": False,
            "scenario": "standard", "priority": int(detail.get("priority", 50)),
            "channel": "api", "goal": "replay check",
        }
        replayed, replay = self.gw.submit_relay_task(
            TOKENS["grokbot"], envelope, "relay-" + handoff["handoff_id"])
        self.assertTrue(replay)
        self.assertEqual(replayed["task_id"], continuation_id)
        self.assertEqual(self.count("v24_task_links"), 2)
        # RC2 authoritative semantics: the same accept request is idempotent and
        # replays the first receipt instead of duplicating the continuation.
        replay_accept = self.relay.accept(handoff["handoff_id"], TOKENS["deepseek"])
        self.assertTrue(replay_accept["replayed"])
        self.assertFalse(replay_accept["continuation_created"])
        self.assertEqual(replay_accept["continuation_task_id"], continuation_id)
        self.assertEqual(self.count("v24_task_links"), 2)

    def test_accept_failure_of_atomic_step_leaves_offer(self):
        task_id = self.make_awaiting_reassignment()
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "online")
        handoff = self.relay.offer(task_id, "deepseek")
        self.gw.set_agent_status(TOKENS["operator"], "agent-deepseek", "offline")
        self.expect(409, "TARGET_AGENT_INELIGIBLE", self.relay.accept,
                    handoff["handoff_id"], TOKENS["deepseek"])
        self.assertEqual(self.state(task_id), "awaiting_reassignment")
        self.assertEqual(self.handoff_state(task_id), "offered")
        self.assertEqual(self.relay_events(task_id, "relay.accepted"), [])


# ---------------------------------------------------------------------------
# P1-6: audit CSV = complete snapshot export, or an explicit 409 limit error
# ---------------------------------------------------------------------------
class AuditExportTests(GatewayFixture):
    def csv_rows(self, token, **kwargs):
        payload, mime = self.gw.audit_export_csv(token, **kwargs)
        self.assertIn("text/csv", mime)
        text = payload.decode("utf-8")
        lines = [line for line in text.splitlines() if line]
        self.assertEqual(lines[0],
                         "event_id,type,task_id,subject_id,created_at,payload")
        return lines

    def test_export_is_complete_not_silently_capped(self):
        for index in range(205):
            self.submit("p1-audit-%04d" % index, "audit task %d" % index)
        total = self.count("v24_events")
        self.assertGreater(total, 200)
        lines = self.csv_rows(TOKENS["operator"])
        self.assertEqual(len(lines) - 1, total)

    def test_export_over_the_limit_fails_explicitly(self):
        for index in range(5):
            self.submit("p1-audit-small-%02d" % index, "audit small %d" % index)
        total = self.count("v24_events")
        self.assertGreater(total, 2)
        self.expect(409, "AUDIT_EXPORT_LIMIT_EXCEEDED", self.gw.audit_export_csv,
                    TOKENS["operator"], limit=total - 1)
        for bad in (0, 1001, "not-a-number", -1):
            with self.subTest(limit=bad):
                self.expect(400, "INVALID_AUDIT_LIMIT", self.gw.audit_export_csv,
                            TOKENS["operator"], limit=bad)

    def test_export_filters_stay_complete(self):
        task_ids = [self.submit("p1-audit-filter-%02d" % index,
                                "audit filter %d" % index) for index in range(6)]
        with self.gw.transaction() as conn:
            expected = conn.execute(
                "SELECT COUNT(*) FROM v24_events WHERE type LIKE ?",
                ("%task.submitted%",)).fetchone()[0]
        lines = self.csv_rows(TOKENS["operator"], event_type="task.submitted")
        self.assertEqual(len(lines) - 1, expected)
        self.assertGreaterEqual(expected, 6)
        one = self.csv_rows(TOKENS["operator"], task_id=task_ids[0], limit=100)
        self.assertEqual(len(one) - 1, 1)
        self.assertIn(task_ids[0], one[1])


# ---------------------------------------------------------------------------
# P1-7: crash/restart, lost receipt, concurrent retry, uncertain reconciliation
# ---------------------------------------------------------------------------
class SendReconciliationTests(GatewayFixture):
    def send_records(self):
        return self.gw.pipeline.send_records(TOKENS["operator"])

    def insert_send(self, state="pending", created_at=None, message_id="msg-" + "0" * 32):
        now = self.now()
        with self.gw.transaction() as conn:
            cursor = conn.execute(
                """INSERT INTO v26_send_records(message_id,channel,target,text,state,
                   attempts,created_at) VALUES(?,?,?,?,?,?,?)""",
                (message_id, "qq", "mock-target", "reply", state, 0,
                 now if created_at is None else created_at))
            return cursor.lastrowid

    def test_uncertain_send_is_not_auto_retried_and_needs_confirmation(self):
        self.gw.pipeline.ingest("qq", "uncertain-1", "owner", "请实现 add")
        self.transport.fail_next("qq", uncertain=True)
        result = self.gw.pipeline.process_next()
        self.assertEqual(result["state"], "replied")
        send = result["sends"][0]
        self.assertEqual(send["state"], "failed")
        self.assertEqual(send["last_error"], "UNKNOWN")
        self.assertEqual(self.transport.sent, [])
        retried = self.gw.pipeline.retry_failed_sends()
        self.assertEqual(retried, {"retried": 0, "sent": 0, "failed": 0,
                                   "unknown": 0})
        self.assertEqual(self.transport.sent, [])
        reopened = self.reopen()
        self.assertEqual(reopened.pipeline.recover()["sends_unknown"], 0)
        self.assertEqual(reopened.pipeline.send_records(TOKENS["operator"])[0]
                         ["last_error"], "UNKNOWN")
        with self.gw.transaction() as conn:
            attempts = conn.execute(
                "SELECT outcome,idempotency_key FROM v27_send_attempts").fetchall()
        self.assertEqual([(row["outcome"], row["idempotency_key"]) for row in attempts],
                         [("unknown", "send-%d-1" % send["id"])])
        confirmed = self.gw.pipeline.confirm_send(TOKENS["operator"],
                                                  send["id"], "sent")
        self.assertEqual((confirmed["state"], confirmed["last_error"]), ("sent", None))
        self.expect(409, "NOT_UNCERTAIN", self.gw.pipeline.confirm_send,
                    TOKENS["operator"], send["id"], "not_sent")

    def test_confirmed_absent_send_retries_exactly_once(self):
        self.gw.pipeline.ingest("qq", "uncertain-2", "owner", "请实现 add")
        self.transport.fail_next("qq", uncertain=True)
        result = self.gw.pipeline.process_next()
        send_id = result["sends"][0]["id"]
        self.gw.pipeline.confirm_send(TOKENS["operator"], send_id, "not_sent")
        retried = self.gw.pipeline.retry_failed_sends()
        self.assertEqual(retried["sent"], 1)
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.send_records()[0]["state"], "sent")
        # retrying again cannot double deliver
        self.assertEqual(self.gw.pipeline.retry_failed_sends()["retried"], 0)
        self.assertEqual(len(self.transport.sent), 1)
        with self.gw.transaction() as conn:
            keys = [row["idempotency_key"] for row in conn.execute(
                "SELECT idempotency_key FROM v27_send_attempts WHERE send_id=? "
                "ORDER BY attempt_no", (send_id,))]
        self.assertEqual(keys, ["send-%d-1" % send_id, "send-%d-2" % send_id])

    def test_crash_between_send_record_and_delivery_is_recovered_as_unknown(self):
        message_id = "msg-" + "1" * 32
        with self.gw.transaction() as conn:
            conn.execute(
                """INSERT INTO v26_messages(message_id,dedupe_key,channel,
                   platform_message_id,sender,text,state,attempts,next_attempt_at,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (message_id, "dedupe-crash-" + "1" * 32, "qq", "crash-1", "owner",
                 "hi", "replied", 1, self.now(), self.now() - 1000,
                 self.now() - 1000))
        send_id = self.insert_send(created_at=self.now() - 1000, message_id=message_id)
        recovered = self.gw.pipeline.recover()
        self.assertEqual(recovered["sends_unknown"], 1)
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v26_send_records WHERE id=?",
                               (send_id,)).fetchone()
            attempt = conn.execute(
                "SELECT outcome,error FROM v27_send_attempts WHERE send_id=?",
                (send_id,)).fetchone()
        self.assertEqual((row["state"], row["last_error"]), ("failed", "UNKNOWN"))
        self.assertEqual((attempt["outcome"], attempt["error"]),
                         ("unknown", "RECOVERED_PENDING"))
        self.assertEqual(self.gw.pipeline.retry_failed_sends()["retried"], 0)
        self.gw.pipeline.confirm_send(TOKENS["operator"], send_id, "not_sent")
        self.assertEqual(self.gw.pipeline.retry_failed_sends()["sent"], 1)
        self.assertEqual(len(self.transport.sent), 1)

    def test_send_retries_are_bounded_and_dead_lettered(self):
        self.gw.pipeline.ingest("qq", "bounded-1", "owner", "请实现 add")
        self.transport.disconnect("qq")
        result = self.gw.pipeline.process_next()
        send_id = result["sends"][0]["id"]
        for _ in range(4):
            if self.gw.pipeline.retry_failed_sends()["retried"] == 0:
                break
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT state,attempts,last_error FROM v26_send_records "
                               "WHERE id=?", (send_id,)).fetchone()
            alerts = conn.execute(
                "SELECT COUNT(*) FROM v26_alerts WHERE message LIKE ?",
                ("send %d dead-lettered%%" % send_id,)).fetchone()[0]
            events = conn.execute(
                "SELECT COUNT(*) FROM v24_events WHERE type='message.send_dead'"
            ).fetchone()[0]
        self.assertEqual(row["state"], "failed")
        self.assertGreaterEqual(row["attempts"], 3)
        self.assertEqual(alerts, 1)
        self.assertEqual(events, 1)
        self.assertEqual(len(self.transport.sent), 0)
        self.assertEqual(self.gw.pipeline.retry_failed_sends()["retried"], 0)

    def test_concurrent_delivery_claim_prevents_double_send(self):
        """Two workers racing on the same send record deliver at most once."""
        send_id = self.insert_send(created_at=self.now())
        second_platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(second_platform))
        second = PlatformV24(second_platform, tokens=TOKENS, clock=self.now)
        second.pipeline.transport = self.transport
        barrier = Barrier(2)
        results = []

        def worker(pipeline):
            barrier.wait()
            results.append(pipeline._deliver_send(send_id))

        threads = [Thread(target=worker, args=(pipeline,))
                   for pipeline in (self.gw.pipeline, second.pipeline)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        self.assertEqual(len(results), 2)
        self.assertEqual(len(self.transport.sent), 1)
        self.assertIn("sent", {item["state"] for item in results})
        self.assertEqual(self.gw.pipeline.send_records(TOKENS["operator"])[0]["state"],
                         "sent")
        # the second attempt is recorded under a different attempt number, and
        # the transport delivered exactly once for the whole send record
        with self.gw.transaction() as conn:
            attempts = conn.execute(
                "SELECT attempt_no FROM v27_send_attempts WHERE send_id=? "
                "ORDER BY attempt_no", (send_id,)).fetchall()
        self.assertEqual(len({row["attempt_no"] for row in attempts}), len(attempts))

    def test_idempotency_key_replay_never_delivers_twice(self):
        first = self.transport.send("qq", "owner", "hello", idempotency_key="k-1")
        second = self.transport.send("qq", "owner", "hello", idempotency_key="k-1")
        self.assertEqual(first["transport_message_id"],
                         second["transport_message_id"])
        self.assertTrue(second["replayed"])
        self.assertEqual(len(self.transport.sent), 1)

    def test_restart_fails_closed_when_0007_evidence_is_missing(self):
        with self.gw.transaction() as conn:
            backup_name = conn.execute(
                "SELECT backup_name FROM v27_migration").fetchone()[0]
        backup = self.root / backup_name
        moved = self.root.parent / ("p1-moved-" + backup_name)
        backup.rename(moved)
        self.addCleanup(lambda: moved.rename(backup) if moved.exists() and
                        not backup.exists() else None)
        close_platform(self.platform)
        try:
            with self.assertRaisesRegex(ValueError, "V27_BACKUP_MISSING"):
                broken = Platform(self.root)
                try:
                    PlatformV24(broken, tokens=TOKENS, clock=self.now)
                finally:
                    close_platform(broken)
        finally:
            if moved.exists():
                moved.rename(backup)
        self.platform = Platform(self.root)
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now)
        self.assertEqual(self.gw.pipeline.recover()["sends_unknown"], 0)


# ---------------------------------------------------------------------------
# P1-8: runtime stop stops new claims/processing, in-flight stays recoverable
# ---------------------------------------------------------------------------
class RuntimeStopTests(GatewayFixture):
    def setUp(self):
        super().setUp()
        self.runtime = Runtime24x7(self.gw, transport=self.transport)
        self.runtime.start()

    def test_stop_stops_claims_and_processing(self):
        message, _replay = self.gw.pipeline.ingest("qq", "stop-1", "owner", "请实现 add")
        stopped = self.runtime.stop()
        self.assertFalse(self.gw.accepting)
        self.assertIn("stopped", stopped)
        self.assertIn("message_pipeline", stopped["stopped"])
        self.assertIsNone(self.gw.pipeline.process_next())
        tick = self.runtime.tick()
        self.assertEqual(tick["processed"], 0)
        self.assertTrue(tick["stopping"])
        self.expect(503, "RUNTIME_STOPPING", self.gw.claim_step, TOKENS["mock-agent"])
        with self.gw.transaction() as conn:
            state = conn.execute("SELECT state FROM v26_messages WHERE message_id=?",
                                 (message["message_id"],)).fetchone()[0]
        self.assertEqual(state, "queued")
        self.assertEqual(self.transport.sent, [])

    def test_restart_after_stop_processes_queued_message_once(self):
        message, _replay = self.gw.pipeline.ingest("qq", "stop-2", "owner", "请实现 add")
        self.runtime.stop()
        self.assertIsNone(self.gw.pipeline.process_next())
        self.runtime.start()
        tick = self.runtime.tick()
        self.assertEqual(tick["processed"], 1)
        with self.gw.transaction() as conn:
            state = conn.execute("SELECT state FROM v26_messages WHERE message_id=?",
                                 (message["message_id"],)).fetchone()[0]
        self.assertEqual(state, "replied")
        self.assertEqual(self.count("v24_task_links"), 1)
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(self.runtime.tick()["processed"], 0)

    def test_in_flight_message_is_requeued_after_restart_recovery(self):
        message, _replay = self.gw.pipeline.ingest("qq", "stop-3", "owner", "请实现 add")
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v26_messages SET state='processing', updated_at=? "
                         "WHERE message_id=?",
                         (self.now() - 1000, message["message_id"]))
        self.runtime.stop()
        self.assertEqual(self.gw.pipeline.recover()["requeued"], 1)
        self.gw.pipeline.recover()
        self.runtime.start()
        tick = self.runtime.tick()
        self.assertEqual(tick["processed"], 1)
        self.assertEqual(self.count("v24_task_links"), 1)
        self.assertEqual(len(self.transport.sent), 1)
        self.assertEqual(len(self.message_events(message["message_id"],
                                                 "message.recovered")), 1)


# ---------------------------------------------------------------------------
# P1 HTTP contract: new send endpoints, signature-required ingress, generation
# ---------------------------------------------------------------------------
class P1HTTPContractTests(HTTPIngressFixture):
    def test_admin_send_endpoints_expose_reconciliation(self):
        message, _replay = self.gw.pipeline.ingest("qq", "http-send-1", "owner", "hi")
        self.gw.pipeline.process_next()
        records = self.request("GET", "/v2/admin/sends", 200, TOKENS["operator"])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["state"], "sent")
        self.assertNotIn("secret", json.dumps(records))
        bad = self.request("POST", "/v2/admin/sends/999999/confirm", 404,
                           TOKENS["operator"], {"resolution": "sent"})
        self.assertEqual(bad["error"], "NOT_FOUND")
        wrong = self.request("POST", "/v2/admin/sends/%d/confirm" % records[0]["id"],
                             400, TOKENS["operator"], {"resolution": "maybe"})
        self.assertEqual(wrong["error"], "INVALID_CONFIRMATION")
        conflict = self.request("POST", "/v2/admin/sends/%d/confirm" % records[0]["id"],
                                409, TOKENS["operator"], {"resolution": "sent"})
        self.assertEqual(conflict["error"], "NOT_UNCERTAIN")

    def test_generation_field_is_type_strict_over_http(self):
        for value in (True, 1.0, "1", None):
            with self.subTest(value=value):
                body = {"generation": value, "output": "x"}
                response = self.request(
                    "POST", "/v2/execution/%s/finish" % ("a" * 32), 400,
                    TOKENS["codex"], body)
                self.assertEqual(response["error"], "INVALID_GENERATION")

    def test_stopping_runtime_returns_503_over_http(self):
        self.runtime = Runtime24x7(self.gw,
                                   transport=self.gw.pipeline.transport)
        self.runtime.start()
        self.runtime.stop()
        body = self.request("POST", "/v2/execution/claim", 503, TOKENS["mock-agent"])
        self.assertEqual(body["error"], "RUNTIME_STOPPING")
        openapi = self.request("GET", "/v2/openapi.json", 200)
        self.assertIn("/v2/ingress/{channel}", openapi["paths"])


if __name__ == "__main__":
    unittest.main()
