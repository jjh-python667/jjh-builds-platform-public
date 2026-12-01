"""Synthetic acceptance cases for the CSV and its adjacent trust boundaries."""
import base64
import csv
import io
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import test_v24_dashboard as dashboard
from core.service import APIError, Platform
from core.v24_platform import hashlib_fingerprint


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.fixture = dashboard.DashboardHTTPTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.gateway = self.fixture.gateway
        self.tokens = self.fixture.tokens

    def get(self, suffix, status=200, subject="operator"):
        return self.fixture.request("GET", "/v2/" + suffix, status,
                                    token=self.tokens[subject] if subject else None)

    def export(self, query="", status=200, subject="operator"):
        result = self.get("admin/audit/export" + query, status, subject)
        if status != 200:
            return result
        self.assertTrue(result["type"].startswith("text/csv"))
        return list(csv.DictReader(io.StringIO(result["body"].decode())))

    def seed(self, count, *, kind="csv.probe", project="demo", **fields):
        with self.gateway.transaction() as conn:
            return [self.gateway._event(conn, kind, project=project,
                                        payload={"index": index, "name": "snow day"}, **fields)
                    for index in range(count)]

    def test_csv_boundary_counts_and_order(self):
        for size in (0, 1, 199, 200, 201, 205, 1000, 1001):
            with self.subTest(size=size):
                kind = "probe.size.%04d" % size
                expected = self.seed(size, kind=kind)
                query = "?type=" + kind
                if size > 1000:
                    self.assertEqual(self.export(query, 409), {"error": "AUDIT_EXPORT_LIMIT_EXCEEDED"})
                else:
                    actual = [row["event_id"] for row in self.export(query)]
                    self.assertEqual(actual, expected[::-1])

    def test_csv_requested_limit_and_openapi(self):
        self.seed(3)
        self.assertEqual(len(self.export("?type=csv.probe&limit=3")), 3)
        self.assertEqual(self.export("?type=csv.probe&limit=2", 409)["error"], "AUDIT_EXPORT_LIMIT_EXCEEDED")
        for limit in ("0", "1001", "not-a-number", "-1"):
            self.assertEqual(self.export("?limit=" + limit, 400)["error"], "INVALID_AUDIT_LIMIT")
        doc = self.get("openapi.json", subject=None)
        responses = doc["paths"]["/v2/admin/audit/export"]["get"]["responses"]
        self.assertEqual(set(responses["200"]["content"]), {"text/csv"})
        self.assertEqual(responses["409"]["content"]["application/json"]["example"],
                         {"error": "AUDIT_EXPORT_LIMIT_EXCEEDED"})

    def test_csv_permissions_projects_and_legacy_events(self):
        demo = self.seed(1, kind="scope.probe")[0]
        other = self.seed(1, kind="scope.probe", project="other")[0]
        with self.gateway.transaction() as conn:
            legacy = self.gateway._event(conn, "project.created", payload={"project_id": "other"})
        self.assertEqual(self.export("", 401, None)["error"], "AUTH_REQUIRED")
        self.assertEqual(self.export("", 403, "grokbot")["error"], "FORBIDDEN")
        self.assertEqual(self.export("?project=other", 404, "chatgpt-review")["error"], "NOT_FOUND")
        self.assertEqual([row["event_id"] for row in self.export("?type=scope.probe", subject="chatgpt-review")],
                         [demo])
        for query in ("", "?page=1", "?cursor="):
            response = self.get("admin/audit" + query)
            items = response if isinstance(response, list) else response["items"]
            self.assertFalse({legacy, other} & {row["event_id"] for row in items})
        self.gateway.create_project(self.tokens["operator"], {"project_id": "other", "name": "Other"})
        # The creation is also an audited event in the selected project.
        export = self.export("?project=other")
        self.assertEqual(export[0]["type"], "project.created")
        self.assertEqual([row["event_id"] for row in export[1:]], [legacy, other])

    def test_csv_filters_match_cursor_and_newer_events_do_not_repeat(self):
        task_id = "tsk_" + "a" * 16
        expected = self.seed(205, task_id=task_id, subject_id="operator")[::-1]
        self.seed(2, task_id=task_id, subject_id="grokbot")
        self.seed(2, subject_id="operator")
        filters = "&type=csv.probe&subject_id=operator&q=snow%20day&task_id=" + task_id
        page = self.get("admin/audit?cursor=&limit=200" + filters)
        self.seed(3, task_id=task_id, subject_id="operator")
        next_page = self.get("admin/audit?cursor=" + page["next_cursor"] + filters)
        self.assertFalse(next_page["has_more"])
        self.assertEqual([row["event_id"] for row in page["items"] + next_page["items"]], expected)
        self.assertEqual([row["event_id"] for row in self.export("?" + filters[1:])][3:], expected)
        bad = base64.urlsafe_b64encode(b'{"last_id":"bogus"}').decode()
        self.assertEqual(self.get("admin/audit?cursor="+bad, 400)["error"], "INVALID_CURSOR")

    def test_csv_concurrent_insert_cannot_split_transaction_snapshot(self):
        expected = self.seed(205)[::-1]
        first_page, writer_started, release, written = (Event() for _ in range(4))
        with self.gateway.transaction():
            root = self.gateway.store.root
        second = Platform(root)
        self.addCleanup(second.close)
        actual_query = self.gateway._audit_rows

        def pause_after_first_page(*args, **kwargs):
            page = actual_query(*args, **kwargs)
            if not first_page.is_set():
                first_page.set()
                self.assertTrue(release.wait(6))
            return page

        def append():
            self.assertTrue(first_page.wait(6))
            writer_started.set()
            with second.engine.store.transaction():
                event = self.gateway._event(second.engine.store._conn, "csv.probe")
            written.set()
            return event

        with patch.object(self.gateway, "_audit_rows", side_effect=pause_after_first_page):
            with ThreadPoolExecutor(max_workers=2) as pool:
                pending_export = pool.submit(self.export, "?type=csv.probe")
                pending_insert = pool.submit(append)
                try:
                    self.assertTrue(writer_started.wait(6))
                    self.assertFalse(written.wait(0.1))
                finally:
                    release.set()
                self.assertEqual([row["event_id"] for row in pending_export.result(timeout=6)], expected)
                new = pending_insert.result(timeout=6)
        self.assertEqual([row["event_id"] for row in self.export("?type=csv.probe")], [new, *expected])

    def test_task_read_facets_respect_project_grant(self):
        task, _ = self.gateway.submit_task(self.tokens["grokbot"], {"title":"Scoped"}, "scoped-0001")
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v24_subjects SET project_grants='[]' WHERE subject_id='grokbot'")
        for suffix in ("tasks", "tasks?cursor=", "tasks?page=1", "tasks/" + task["task_id"], "handoffs"):
            self.get(suffix, 404, "grokbot")

    def test_ack_requires_channel_and_is_idempotent(self):
        with self.gateway.transaction() as conn:
            notification = self.gateway._outbox(conn, "qq", "qq", {})
        path = "/v2/notifications/" + notification + "/ack"
        self.fixture.request("POST", path, 404, token=self.tokens["codex"])
        for _ in range(2):
            self.fixture.request("POST", path, 200, token=self.tokens["grokbot"])
        with self.gateway.transaction() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM v24_events "
                                          "WHERE type='notification.acked'").fetchone()[0], 1)

    def test_claim_and_targeted_trigger_exclude_unrelated_workflows(self):
        legacy, _ = self.gateway.api.create("compatibility", {"title": "Legacy workflow"})
        older, _ = self.gateway.submit_task(self.tokens["grokbot"], {"title":"Earlier"}, "target-old")
        intended, _ = self.gateway.submit_task(self.tokens["grokbot"], {"title":"Named"}, "target-new")
        advanced = self.gateway.trigger_workflow(self.tokens["grokbot"], intended["task_id"])
        self.assertEqual(advanced["task_id"], intended["task_id"])
        self.assertEqual(self.gateway.api.detail(legacy["task_id"])["state"], "queued")
        self.assertEqual(self.gateway.api.detail(older["task_id"])["state"], "queued")
        claimed = self.gateway.claim_step(self.tokens["mock-agent"], "isolated-workspace")
        self.assertEqual(claimed["task_id"], older["task_id"])

    def test_failed_claim_does_not_commit_workspace_lock(self):
        with patch.object(self.gateway.api, "_claim", side_effect=RuntimeError("injected")):
            with self.assertRaises(RuntimeError):
                self.gateway.claim_step(self.tokens["mock-agent"], "fault-workspace")
        with self.gateway.transaction() as conn:
            self.assertIsNone(conn.execute("SELECT * FROM v24_workspace_locks "
                                           "WHERE lock_key LIKE '%fault-workspace'").fetchone())

    def test_workspace_lock_covers_renewed_lease_and_revoked_grant(self):
        self.gateway.submit_task(self.tokens["grokbot"], {"title":"Lease"}, "lease-test")
        work = self.gateway.claim_step(self.tokens["mock-agent"], "renewed-workspace")
        renewed = self.gateway.renew_step(self.tokens["mock-agent"], work["attempt_id"],
                                          work["generation"], extend=3600)
        with self.gateway.transaction() as conn:
            deadline = conn.execute("SELECT expires_at FROM v24_workspace_locks WHERE attempt_id=?",
                                    (work["attempt_id"],)).fetchone()[0]
            conn.execute("UPDATE v24_subjects SET project_grants='[]' WHERE subject_id='mock-agent'")
        self.assertGreaterEqual(deadline, renewed["deadline"])
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.gateway.finish_step(self.tokens["mock-agent"], work["attempt_id"], work["generation"])

    def test_duplicate_finish_does_not_fabricate_completion_audit(self):
        self.gateway.submit_task(self.tokens["grokbot"], {"title": "Finish"}, "finish-key")
        work = self.gateway.claim_step(self.tokens["mock-agent"], "finish-workspace")
        for output in ("committed", "ignored"):
            self.gateway.finish_step(self.tokens["mock-agent"], work["attempt_id"],
                                     work["generation"], output=output, accepted=True)
        events = [event for event in self.get("admin/audit") if event["type"] == "execution.finished"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["payload"]["state"], "succeeded")
        self.assertEqual(self.gateway.api.detail(work["task_id"])["executions"][0]["output"], "committed")

    def test_idempotency_compares_all_inputs_and_reads_legacy_receipt(self):
        token = self.tokens["grokbot"]
        fields = {"title":"Original", "priority":70, "channel":"qq", "goal":"go"}
        task, _ = self.gateway.submit_task(token, fields, "request-key")
        for field, replacement in (("priority",71), ("channel","api"), ("goal","stop"), ("sender","other")):
            with self.subTest(field=field), self.assertRaisesRegex(APIError, "IDEMPOTENCY_CONFLICT"):
                self.gateway.submit_task(token, {**fields, field:replacement}, "request-key")
        with self.gateway.transaction() as conn:
            conn.execute("UPDATE v24_task_links SET fingerprint=? WHERE task_id=?",
                         (hashlib_fingerprint("Original",False,"standard","python"),task["task_id"]))
        replayed, replay = self.gateway.submit_task(token, fields, "request-key")
        self.assertTrue(replay)
        self.assertEqual(replayed["task_id"], task["task_id"])
        with self.assertRaisesRegex(APIError, "IDEMPOTENCY_CONFLICT"):
            self.gateway.submit_task(token, {**fields, "goal":"different"}, "request-key")
