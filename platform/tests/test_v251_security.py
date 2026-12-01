"""RC1 boundary regressions over real loopback HTTP and synthetic SQLite."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from core.service import Platform
from core.v24_models import ModelManager
from core.v24_platform import PlatformV24
from core.v26_messages import ingress_signature
import test_v25_v26_platform as legacy


class SecurityTests(TestCase):
    def setUp(self):
        self.fixture = legacy.V25V26HTTPTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.gw = self.fixture.gw
        self.tokens = legacy.TOKENS

    def hit(self, method, path, status, actor, payload=None, headers=None):
        return self.fixture.request(method, "/v2/" + path, status, self.tokens.get(actor),
                                    payload, extra_headers=headers)

    def task(self, key="v251-security", **payload):
        return self.gw.submit_task(self.tokens["grokbot"], {"title": key, **payload}, key)[0]

    def signed(self, channel="qq", sender="synthetic", message_id="same-id",
               actor="grokbot", stamp=None, signature=None, text="fixture"):
        stamp = int(self.fixture.clock[0]) if stamp is None else stamp
        body = {"platform_message_id": message_id, "sender": sender, "text": text}
        return body, {"X-JJH-Timestamp": str(stamp),
                      "X-JJH-Signature": signature or ingress_signature(
                          self.tokens[actor], stamp, channel, body)}

    def test_member_delete_grant_revoke_and_restore(self):
        task = self.task()
        member = "projects/demo/members/chatgpt-review"
        self.hit("DELETE", member, 200, "operator")
        paths = ("tasks/" + task["task_id"], "tasks", "tasks?cursor=", "tasks?page=1",
                 "admin/tasks", "admin/tasks?page=1", "admin/tasks?cursor=", "admin/overview",
                 "admin/executions", "admin/executions?page=1", "admin/approvals",
                 "admin/projects/demo/stats", "admin/audit", "admin/audit?page=1",
                 "admin/audit?cursor=", "admin/audit/export")
        for path in paths:
            self.hit("GET", path, 404, "chatgpt-review")
        self.hit("POST", "projects/demo/members", 200, "operator",
                 {"subject_id": "chatgpt-review", "role": "operator"})
        for path in paths:
            self.hit("GET", path, 200, "chatgpt-review")
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v24_subjects SET project_grants='[]' WHERE subject_id='chatgpt-review'")
        for path in paths:
            self.hit("GET", path, 404, "chatgpt-review")

    def test_revocation_and_query_are_serialized(self):
        self.task()
        entered, release, withdrawing = Event(), Event(), Event()
        authenticate = self.gw.authenticate

        def pause(token):
            subject = authenticate(token)
            if token == self.tokens["chatgpt-review"]:
                entered.set()
                if not release.wait(4):
                    raise AssertionError("query barrier timed out")
            return subject

        def revoke():
            withdrawing.set()
            self.gw.remove_project_member(self.tokens["operator"], "demo", "chatgpt-review")

        with patch.object(self.gw, "authenticate", side_effect=pause), ThreadPoolExecutor(2) as pool:
            reader = pool.submit(self.gw.page_admin_tasks, self.tokens["chatgpt-review"])
            try:
                self.assertTrue(entered.wait(4))
                removal = pool.submit(revoke)
                self.assertTrue(withdrawing.wait(4))
                self.assertFalse(removal.done())
            finally:
                release.set()
            self.assertEqual(reader.result(timeout=4)["total"], 1)
            removal.result(timeout=4)
        self.hit("GET", "admin/tasks?page=1", 404, "chatgpt-review")

    def test_other_project_directory_and_legacy_stale_grant(self):
        self.hit("POST", "projects", 201, "operator",
                 {"project_id":"private-lab","name":"Private fixture","description":"hidden"})
        self.hit("GET", "projects/private-lab", 404, "chatgpt-review")
        self.assertNotIn("private-lab", [p["project_id"] for p in self.hit(
            "GET", "projects", 200, "chatgpt-review")])
        self.hit("GET", "admin/projects/private-lab/stats", 404, "chatgpt-review")
        self.hit("GET", "admin/audit/export?project=private-lab", 404, "chatgpt-review")
        with self.gw.transaction() as conn:
            conn.execute("DELETE FROM v25_project_members WHERE project_id='demo' AND subject_id='grokbot'")
        self.hit("GET", "tasks", 404, "grokbot")

    def test_ingress_denial_does_not_reserve_id_and_is_audited(self):
        body, headers = self.signed(actor="operator")
        self.hit("POST", "ingress/qq", 403, "operator", body, headers)
        self.hit("POST", "ingress/qq", 401, None, body, headers)
        body, headers = self.signed(signature="a"*64)
        self.hit("POST", "ingress/qq", 401, "grokbot", body, headers)
        body, headers = self.signed(stamp=699)
        self.assertEqual(self.hit("POST", "ingress/qq", 401, "grokbot", body, headers)["error"],
                         "INGRESS_SIGNATURE_EXPIRED")
        with self.gw.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM v26_messages").fetchone()[0], 0)
            rows = conn.execute("SELECT payload FROM v24_events WHERE type='message.ingress_denied'").fetchall()
        self.assertEqual({json.loads(r[0])["reason"] for r in rows},
                         {"CHANNEL_FORBIDDEN", "AUTH_REQUIRED", "INVALID_INGRESS_SIGNATURE",
                          "INGRESS_SIGNATURE_EXPIRED"})
        body, headers = self.signed()
        good = self.hit("POST", "ingress/qq", 201, "grokbot", body, headers)
        replay = self.hit("POST", "ingress/qq", 200, "grokbot", body, headers)
        self.assertEqual(good, replay)

    def test_signed_source_channel_concurrent_replay_and_restart(self):
        variants = [("qq", "identity-a"), ("qq", "identity-b"), ("bilibili", "identity-a")]
        ids = []
        for channel, sender in variants:
            body, headers = self.signed(channel, sender)
            scope = self.hit("POST", "ingress/" + channel, 201, "grokbot", body, headers)
            ids.append(scope["message_id"])
        self.assertEqual(len(set(ids)), 3)
        body, headers = self.signed(message_id="parallel")

        def send(_):
            return self.gw.pipeline.ingest_verified(self.tokens["grokbot"], "qq", body,
                                                   [headers["X-JJH-Timestamp"]],
                                                   [headers["X-JJH-Signature"]])
        with ThreadPoolExecutor(6) as pool:
            rows = list(pool.map(send, range(10)))
        self.assertEqual(sum(not replay for _, replay in rows), 1)
        self.assertEqual(len({item["message_id"] for item, _ in rows}), 1)
        other = Platform(self.fixture.root)
        try:
            restored = PlatformV24(other, clock=lambda: self.fixture.clock[0], bootstrap=False)
            same = restored.pipeline.ingest_verified(self.tokens["grokbot"], "qq", body,
                        [headers["X-JJH-Timestamp"]], [headers["X-JJH-Signature"]])
            self.assertEqual(same, (rows[0][0], True))
        finally:
            other.close()

    def test_revoked_feeder_and_pre_v251_unverified_queue(self):
        body, headers = self.signed()
        good = self.hit("POST", "ingress/qq", 201, "grokbot", body, headers)
        self.gw.remove_project_member(self.tokens["operator"], "demo", "grokbot")
        self.hit("POST", "ingress/qq", 404, "grokbot", body, headers)
        refused = self.gw.pipeline.process_next()
        self.assertEqual(refused["message_id"], good["message_id"])
        self.assertEqual(refused["error"], "NOT_FOUND")
        self.assertIsNone(refused["task_id"])
        with self.gw.transaction() as conn:
            conn.execute("""INSERT INTO v26_messages(message_id,dedupe_key,channel,platform_message_id,
                sender,text,state,attempts,next_attempt_at,created_at,updated_at)
                VALUES('legacy','old-key','qq','legacy-id','unverified','fixture','queued',0,0,0,0)""")
        rejected = self.gw.pipeline.process_next()
        self.assertEqual(rejected["error"], "INGRESS_SOURCE_UNVERIFIED")
        self.assertIsNone(rejected["task_id"])

    def test_generation_types_and_wrong_value_for_all_mutation_routes(self):
        task = self.task()
        claim = self.hit("POST", "execution/claim", 200, "mock-agent")
        prefix = "execution/" + claim["attempt_id"] + "/"
        for action, fields in (("renew", {}), ("finish", {"output":"forbidden"}),
                               ("effect", {"effect_key":"some-effect", "kind":"synthetic"})):
            for invalid in (None, True, False, "1", 1.0, -1, 0, 2**63):
                response = self.hit("POST", prefix+action, 400, "mock-agent", {**fields,"generation":invalid})
                self.assertEqual(response["error"], "INVALID_GENERATION")
            response = self.hit("POST", prefix+action, 409, "mock-agent",
                                {**fields,"generation":claim["generation"]+1})
            self.assertEqual(response["error"], "LEASE_FENCED")
        self.assertEqual(self.gw.get_task(self.tokens["grokbot"], task["task_id"])["state"], "running")
        self.hit("POST", prefix+"finish", 200, "mock-agent",
                 {"generation":claim["generation"],"output":"legitimate"})

    def test_expiry_old_attempt_and_parallel_finish(self):
        task = self.task()
        old = self.hit("POST", "execution/claim", 200, "mock-agent", {"workspace":"first"})
        self.fixture.clock[0] = old["deadline"] + 1
        self.assertEqual(self.hit("POST", "execution/"+old["attempt_id"]+"/finish", 409,
                "mock-agent", {"generation":old["generation"],"output":"expired"})["error"], "LEASE_EXPIRED")
        new = self.hit("POST", "execution/claim", 200, "mock-agent", {"workspace":"second"})
        self.assertGreater(new["generation"], old["generation"])
        self.assertEqual(self.hit("POST", "execution/"+old["attempt_id"]+"/finish", 409,
                "mock-agent", {"generation":old["generation"],"output":"old"})["error"], "LEASE_FENCED")

        def finish(value):
            return self.gw.finish_step(self.tokens["mock-agent"], new["attempt_id"], new["generation"],
                                       output=value)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(finish, ["first result", "second result"]))
        self.assertEqual(results[0]["executions"][-1]["output"], results[1]["executions"][-1]["output"])
        latest = self.gw.get_task(self.tokens["grokbot"], task["task_id"])
        self.assertEqual(latest["state"], "awaiting_review")
        events = [row for row in self.gw.admin_audit(self.tokens["operator"])
                  if row["type"]=="execution.finished" and row["task_id"]==task["task_id"]]
        self.assertEqual(len(events), 1)

    def test_admin_cursor_permissions_and_openapi_runtime_match(self):
        self.task()
        for suffix in ("", "?cursor=", "?page=1"):
            self.hit("GET", "admin/tasks"+suffix, 403, "grokbot")
        spec = self.hit("GET", "openapi.json", 200, None)
        path = "/v2/admin/tasks"
        shapes = spec["paths"][path]["get"]["responses"]["200"]["content"]["application/json"]["schema"]["oneOf"]
        self.assertEqual(shapes[0]["type"], "array")
        self.assertIsInstance(self.hit("GET", "admin/tasks", 200, "operator"), list)
        for idx, query in ((1, "?page=1"), (2, "?cursor=")):
            schema = shapes[idx]["$ref"].split("/")[-1]
            actual = self.hit("GET", "admin/tasks"+query, 200, "operator")
            self.assertEqual(set(actual), set(spec["components"]["schemas"][schema]["required"]))

    def test_currency_aggregates_and_budget_do_not_mix(self):
        manager = ModelManager(self.gw)
        for currency, units in (("USD", 100), ("CNY", 200)):
            manager.record_usage(self.tokens["operator"], "v251-" + currency, "mock-agent",
                                 "mock-deterministic", cost_micros=units, currency=currency)
        report = self.hit("GET", "admin/costs?group=subject", 200, "operator")
        self.assertEqual(report["currency"], "MULTI")
        default = self.hit("GET", "admin/costs", 200, "operator")
        self.assertEqual(default["currency"], "MULTI")
        summary = manager.usage_summary(self.tokens["operator"])
        self.assertIsNone(summary["totals"]["cost_micros"])
        self.assertEqual(summary["cost_by_currency"], {"USD":100,"CNY":200})
        self.assertEqual({r["currency"]: r["cost_micros"] for r in report["items"]},
                         {"USD":100,"CNY":200})
        self.assertEqual(self.gw.project_stats(self.tokens["operator"], "demo")["budget"]["spent_micros"], 200)
