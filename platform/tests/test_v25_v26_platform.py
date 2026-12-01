"""V2.5/V2.6 tests: projects/budgets, pagination, P2-03, message pipeline,
supervisor lifecycle/recovery, admin actions and HTTP routes.

Synthetic temp databases only; no network, no real channels.
"""
from contextlib import closing
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_openapi_v2 import build_document
from core.v24_platform import PlatformV24
from core.v26_supervisor import Supervisor, build_default_supervisor


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "k" * 40)[:40] for subject in SUBJECTS}


def close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


class V25V26Base(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v25-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=self.now,
                              timeout=15, lock_ttl=60)

    def submit(self, key="v25-task-0001", **fields):
        task, replay = self.gw.submit_task(TOKENS["grokbot"],
                                           {"title": "V2.5 task", **fields}, key)
        return task, replay

    # ------------------------------------------------------- V2.5 pagination
    def test_pagination_envelopes(self):
        for index in range(3):
            self.clock[0] += 1
            self.submit("page-task-%04d" % index, title="Task %d" % index)
        page = self.gw.page_tasks(TOKENS["grokbot"], page=1, page_size=2)
        self.assertEqual((page["page"], page["page_size"], page["total"]), (1, 2, 3))
        self.assertEqual(len(page["items"]), 2)
        second = self.gw.page_tasks(TOKENS["grokbot"], page=2, page_size=2)
        self.assertEqual(len(second["items"]), 1)
        admin = self.gw.page_admin_tasks(TOKENS["operator"], page=1, page_size=2)
        self.assertEqual(admin["total"], 3)
        audit = self.gw.page_admin_audit(TOKENS["operator"], page=1, page_size=5)
        self.assertIn("items", audit)
        self.assertGreaterEqual(audit["total"], 3)
        executions = self.gw.page_admin_executions(TOKENS["operator"])
        self.assertEqual(executions["page"], 1)
        outbox = self.gw.page_admin_outbox(TOKENS["operator"])
        self.assertIn("items", outbox)
        capped = self.gw.page_tasks(TOKENS["grokbot"], page=1, page_size=5000)
        self.assertEqual(capped["page_size"], 100)
        with self.assertRaisesRegex(APIError, "INVALID_STATE"):
            self.gw.page_tasks(TOKENS["grokbot"], state="bogus")
        # legacy array path is preserved when page is not requested
        self.assertEqual(len(self.gw.list_tasks(TOKENS["grokbot"])), 3)

    # --------------------------------------------------- V2.5 projects/budgets
    def test_projects_members_and_budgets(self):
        projects = self.gw.list_projects(TOKENS["operator"])
        self.assertEqual([item["project_id"] for item in projects], ["demo"])
        self.assertGreaterEqual(len(projects[0]["members"]), 5)
        project = self.gw.create_project(TOKENS["operator"],
                                         {"project_id": "lab", "name": "Lab",
                                          "description": "synthetic"})
        self.assertEqual(project["project_id"], "lab")
        self.assertEqual(project["members"][0]["role"], "owner")
        with self.assertRaisesRegex(APIError, "PROJECT_EXISTS"):
            self.gw.create_project(TOKENS["operator"],
                                   {"project_id": "lab", "name": "Dup"})
        with self.assertRaisesRegex(APIError, "INVALID_PROJECT"):
            self.gw.create_project(TOKENS["operator"],
                                   {"project_id": "Bad ID", "name": "x"})
        updated = self.gw.add_project_member(TOKENS["operator"], "lab",
                                             {"subject_id": "codex", "role": "member"})
        self.assertIn({"subject_id": "codex", "role": "member"}, updated["members"])
        updated = self.gw.remove_project_member(TOKENS["operator"], "lab", "codex")
        self.assertNotIn("codex", {m["subject_id"] for m in updated["members"]})
        with self.assertRaisesRegex(APIError, "LAST_OWNER"):
            self.gw.remove_project_member(TOKENS["operator"], "lab", "operator")
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.gw.add_project_member(TOKENS["operator"], "lab",
                                       {"subject_id": "nobody", "role": "member"})
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.create_project(TOKENS["grokbot"], {"project_id": "x", "name": "x"})
        budgets = self.gw.set_budget(TOKENS["operator"],
                                     {"project_id": "lab", "monthly_micros": 500000,
                                      "per_task_micros": 10000})
        lab = [item for item in budgets if item["project_id"] == "lab"][0]
        self.assertEqual((lab["monthly_micros"], lab["per_task_micros"]), (500000, 10000))
        self.assertEqual(lab["spent_micros"], 0)
        self.assertIn("single-project", lab["attribution"])
        with self.assertRaisesRegex(APIError, "INVALID_BUDGET"):
            self.gw.set_budget(TOKENS["operator"], {"project_id": "lab",
                                                    "monthly_micros": -1})

    def test_p2_03_surrogate_is_structured_400(self):
        with self.assertRaisesRegex(APIError, "INVALID_TASK") as caught:
            self.gw.submit_task(TOKENS["grokbot"], {"title": "bad\ud800title"},
                                "surrogate-01")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaisesRegex(APIError, "INVALID_WORKFLOW") as caught:
            self.gw.api.create("surrogate-direct", {"title": "bad\ud800title"})
        self.assertEqual(caught.exception.status, 400)

    # ------------------------------------------------------ V2.5 admin actions
    def test_admin_actions_agents_and_models(self):
        self.gw.admin_agent_status(TOKENS["operator"], "agent-mock", "offline")
        with self.assertRaisesRegex(APIError, "AGENT_OFFLINE"):
            self.gw.claim_step(TOKENS["mock-agent"])
        self.gw.admin_agent_status(TOKENS["operator"], "agent-mock", "online")
        status = self.gw.admin_model_status(TOKENS["operator"], "mock-deterministic",
                                            "degraded")
        self.assertEqual(status["status"], "degraded")
        priority = self.gw.admin_model_priority(TOKENS["operator"], "mock-deterministic", 42)
        self.assertEqual(priority["priority"], 42)
        models = self.gw.admin_models(TOKENS["operator"])
        mock_model = [item for item in models if item["model_id"] == "mock-deterministic"][0]
        self.assertEqual((mock_model["status"], mock_model["priority"]), ("degraded", 42))
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.gw.admin_agent_status(TOKENS["grokbot"], "agent-mock", "online")

    # ------------------------------------------------------ V2.6 message flow
    def test_message_ingress_dedupe_and_reply(self):
        message, replay = self.gw.pipeline.ingest("qq", "qq-message-1", "owner",
                                                 "请实现 add 模块")
        self.assertFalse(replay)
        self.assertEqual(message["state"], "queued")
        duplicate, replay = self.gw.pipeline.ingest("qq", "qq-message-1", "owner",
                                                   "请实现 add 模块")
        self.assertTrue(replay)
        self.assertEqual(duplicate["message_id"], message["message_id"])
        other, replay = self.gw.pipeline.ingest("bilibili", "qq-message-1", "owner", "另一条")
        self.assertFalse(replay)
        self.assertNotEqual(other["message_id"], message["message_id"])
        processed = self.gw.pipeline.process_all(2)
        self.assertEqual(len(processed), 2)
        self.assertTrue(all(item["state"] == "replied" for item in processed))
        self.assertIsNotNone(processed[0]["task_id"])
        detail = self.gw.pipeline.get_message(TOKENS["operator"], message["message_id"])
        self.assertEqual(detail["state"], "replied")
        self.assertEqual(detail["sends"][0]["state"], "sent")
        self.assertEqual(detail["sends"][0]["channel"], "qq")
        self.assertIn("已受理", detail["reply_text"])
        bili = self.gw.pipeline.get_message(TOKENS["operator"], other["message_id"])
        self.assertEqual(bili["sends"][0]["channel"], "bilibili")
        stats = self.gw.pipeline.stats(TOKENS["operator"])
        self.assertEqual(stats["transport"], "MOCK")
        self.assertEqual(stats["real_channels"], "BLOCKED")
        self.assertEqual(stats["messages"].get("replied"), 2)
        page = self.gw.pipeline.list_messages(TOKENS["operator"], page=1, page_size=1)
        self.assertEqual(page["total"], 2)
        with self.assertRaisesRegex(APIError, "INVALID_MESSAGE"):
            self.gw.pipeline.ingest("qq", "bad\ud800id", "owner", "x")
        with self.assertRaisesRegex(APIError, "INVALID_CHANNEL"):
            self.gw.pipeline.ingest("telegram", "id-1", "owner", "x")

    def test_message_retry_backoff_and_dead_letter(self):
        self.gw.pipeline.fail_submissions = True
        message, _ = self.gw.pipeline.ingest("qq", "qq-fail-1", "owner", "会失败的任务")
        first = self.gw.pipeline.process_next()
        self.assertEqual((first["state"], first["attempts"]), ("queued", 1))
        self.clock[0] += 31
        second = self.gw.pipeline.process_next()
        self.assertEqual((second["state"], second["attempts"]), ("queued", 2))
        self.clock[0] += 61
        third = self.gw.pipeline.process_next()
        self.assertEqual((third["state"], third["attempts"]), ("dead", 3))
        alerts = self.gw.supervisor.alerts(TOKENS["operator"], state="open")
        self.assertTrue(any(alert["source"] == "message_pipeline" for alert in alerts))
        alert_id = alerts[0]["alert_id"]
        self.assertEqual(self.gw.supervisor.ack_alert(TOKENS["operator"], alert_id)["state"],
                         "acked")
        self.gw.pipeline.fail_submissions = False

    def test_message_processing_recovery(self):
        message, _ = self.gw.pipeline.ingest("qq", "qq-crash-1", "owner", "崩溃恢复")
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v26_messages SET state='processing', updated_at=? "
                         "WHERE message_id=?", (self.clock[0] - 600, message["message_id"]))
        recovered = self.gw.pipeline.recover()
        self.assertEqual(recovered["requeued"], 1)
        processed = self.gw.pipeline.process_next()
        self.assertEqual(processed["state"], "replied")

    # ------------------------------------------------- V2.6 supervisor flow
    def test_supervisor_start_order_lifecycle_and_events(self):
        supervisor = build_default_supervisor(self.gw)
        report = supervisor.start_all()
        self.assertEqual(report["failed"], [])
        started = [item["service_id"] for item in report["started"]]
        self.assertLess(started.index("database"), started.index("gateway"))
        self.assertLess(started.index("gateway"), started.index("message_pipeline"))
        self.assertEqual(len(started), 5)
        heartbeat = supervisor.heartbeat()
        self.assertEqual(heartbeat["running"], 5)
        self.assertEqual(supervisor.check_health()["degraded"], [])
        services = supervisor.list_services(TOKENS["operator"])
        self.assertTrue(all(item["status"] == "running" for item in services))
        stopped = supervisor.stop_all()
        self.assertEqual(stopped["stopped"][0], "qq_ingress")
        self.assertTrue(all(item["status"] == "stopped"
                            for item in supervisor.list_services()))
        events = supervisor.events()
        self.assertIn("supervisor.stop_all", [event["event"] for event in events])
        with self.assertRaises(sqlite3.DatabaseError):
            with self.gw.transaction() as conn:
                conn.execute("UPDATE v26_service_events SET event='tampered' WHERE id=1")

    def test_supervisor_dependency_failure_and_restart(self):
        supervisor = Supervisor(self.gw)
        supervisor.register("base", "Base", "storage", ())
        supervisor.register("worker", "Worker", "worker", ("base",))
        failing = {"worker": {"health": lambda: False}}
        report = supervisor.start_all(hooks=failing)
        self.assertEqual([item["service_id"] for item in report["failed"]], ["worker"])
        self.assertTrue(any(alert["source"] == "worker"
                            for alert in supervisor.alerts(state="open")))
        recovered = supervisor.restart_failed(hooks={"worker": {"health": lambda: True}})
        self.assertEqual(recovered[0]["status"], "running")
        self.assertGreaterEqual(recovered[0]["restart_count"], 1)
        supervisor.stop_all()

    def test_supervisor_dependency_not_running(self):
        supervisor = Supervisor(self.gw)
        supervisor.register("base", "Base", "storage", ())
        supervisor.register("child", "Child", "worker", ("base",))
        failing = {"base": {"starter": lambda: (_ for _ in ()).throw(RuntimeError("boom"))}}
        report = supervisor.start_all(hooks=failing)
        failed = {item["service_id"] for item in report["failed"]}
        self.assertEqual(failed, {"base", "child"})
        child = [item for item in report["failed"] if item["service_id"] == "child"][0]
        self.assertEqual(child["last_error"], "DEPENDENCY_NOT_RUNNING")

    def test_supervisor_recovery_degrades_stale_service(self):
        supervisor = build_default_supervisor(self.gw)
        supervisor.start_all()
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v26_services SET heartbeat_at=?",
                         (self.clock[0] - 600,))
        recovered = supervisor.recover()
        self.assertEqual(len(recovered["degraded"]), 5)
        self.assertTrue(all(item["status"] == "degraded"
                            for item in supervisor.list_services()))

    # ------------------------------------------------------------ contract
    def test_openapi_contract_includes_v25_v26(self):
        document = build_document()
        for path in ("/v2/projects", "/v2/projects/{id}/members",
                     "/v2/admin/budgets", "/v2/admin/messages", "/v2/admin/services",
                     "/v2/admin/alerts", "/v2/admin/agents/{id}/status",
                     "/v2/admin/models/{id}/priority", "/v2/ingress/{channel}"):
            self.assertIn(path, document["paths"])
        for name in ("Project", "Budget", "Message", "Service", "Alert"):
            self.assertIn(name, document["components"]["schemas"])
        self.assertGreaterEqual(len(document["paths"]), 40)


    def test_cursor_pagination_search_and_export(self):
        for index in range(3):
            self.clock[0] += 1
            self.submit("cursor-task-%04d" % index, title="Cursor %d" % index)
        first = self.gw.cursor_tasks(TOKENS["operator"], limit=2)
        self.assertEqual(len(first["items"]), 2)
        self.assertTrue(first["has_more"])
        second = self.gw.cursor_tasks(TOKENS["operator"], cursor=first["next_cursor"],
                                      limit=2)
        self.assertFalse(second["has_more"])
        self.assertEqual(len(second["items"]), 1)
        overlap = {item["task_id"] for item in first["items"]} & {
            item["task_id"] for item in second["items"]}
        self.assertEqual(overlap, set())
        with self.assertRaisesRegex(APIError, "INVALID_CURSOR"):
            self.gw.cursor_tasks(TOKENS["operator"], cursor="not-a-cursor")
        audit = self.gw.cursor_audit(TOKENS["operator"], limit=2)
        self.assertEqual(len(audit["items"]), 2)
        self.assertTrue(audit["has_more"])
        filtered = self.gw.cursor_audit(TOKENS["operator"], q="task.submitted")
        self.assertTrue(all("task.submitted" in item["type"] for item in filtered["items"]))
        csv_bytes, mime = self.gw.audit_export_csv(TOKENS["operator"], limit=10)
        self.assertIn("text/csv", mime)
        text = csv_bytes.decode("utf-8")
        self.assertTrue(text.startswith("event_id,type,task_id,subject_id,created_at,payload"))
        self.assertIn("task.submitted", text)

    def test_agent_project_and_cost_reports(self):
        agent = self.gw.admin_agent_detail(TOKENS["operator"], "agent-mock")
        self.assertEqual(agent["subject_id"], "mock-agent")
        for key in ("executions_total", "executions_by_state", "failures",
                    "success_rate", "tasks_written", "last_activity_at"):
            self.assertIn(key, agent)
        stats = self.gw.project_stats(TOKENS["operator"], "demo")
        self.assertEqual(stats["project_id"], "demo")
        self.assertIn("tasks_by_state", stats)
        self.assertIn("executions_total", stats)
        self.assertIn("budget", stats)
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.gw.project_stats(TOKENS["operator"], "missing")
        self.gw._manager().record_usage(TOKENS["operator"], "run-1", "mock-agent",
                                        "mock-deterministic", 10, 20, 5,
                                        source="mock")
        for group in ("subject", "model", "source", "day", "month"):
            report = self.gw.cost_report(TOKENS["operator"], group)
            self.assertEqual(report["group"], group)
            self.assertIn("never a bill", report["cost_source"])
        with self.assertRaisesRegex(APIError, "INVALID_COST_GROUP"):
            self.gw.cost_report(TOKENS["operator"], "bogus")

    def test_health_metrics(self):
        health = self.gw.health(TOKENS["operator"])
        self.assertIn("metrics", health)
        metrics = health["metrics"]
        for key in ("uptime_seconds", "failed_tasks", "queue_backlog", "outbox",
                    "services", "open_alerts", "messages", "disk"):
            self.assertIn(key, metrics)
        self.assertGreaterEqual(metrics["uptime_seconds"], 0)


class V25V26HTTPTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v25-http-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [1000.0]
        self.platform = Platform(self.root)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(self.platform, tokens=TOKENS, clock=lambda: self.clock[0])
        self.operator, self.reviewer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        self.server = LocalServer(0, self.platform, self.operator, self.reviewer,
                                  platform_v24=self.gw)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, status, token=None, data=None, key=None, extra_headers=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = dict(extra_headers or {})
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
            return json.loads(raw) if raw and "json" in (
                response.getheader("Content-Type") or "") else raw
        finally:
            client.close()

    def test_http_v25_v26_routes(self):
        for index in range(3):
            self.clock[0] += 1
            self.request("POST", "/v2/tasks", 201, TOKENS["grokbot"],
                         {"title": "HTTP task %d" % index}, key="http-v25-%04d" % index)
        page = self.request("GET", "/v2/admin/tasks?page=1&page_size=2", 200,
                            TOKENS["operator"])
        self.assertEqual((page["page"], page["page_size"], page["total"]), (1, 2, 3))
        public_page = self.request("GET", "/v2/tasks?page=2&page_size=2", 200,
                                   TOKENS["grokbot"])
        self.assertEqual(public_page["total"], 3)
        project = self.request("POST", "/v2/projects", 201, TOKENS["operator"],
                               {"project_id": "httplab", "name": "HTTP Lab"})
        self.assertEqual(project["project_id"], "httplab")
        self.request("POST", "/v2/projects/httplab/members", 200, TOKENS["operator"],
                     {"subject_id": "codex", "role": "member"})
        self.request("DELETE", "/v2/projects/httplab/members/codex", 200, TOKENS["operator"])
        budgets = self.request("GET", "/v2/admin/budgets", 200, TOKENS["operator"])
        self.assertTrue(any(item["project_id"] == "httplab" for item in budgets))
        self.request("POST", "/v2/admin/budgets", 200, TOKENS["operator"],
                     {"project_id": "httplab", "monthly_micros": 1000,
                      "per_task_micros": 100})
        self.request("POST", "/v2/admin/agents/agent-mock/status", 200, TOKENS["operator"],
                     {"status": "offline"})
        self.request("POST", "/v2/admin/models/mock-deterministic/status", 200,
                     TOKENS["operator"], {"status": "degraded"})
        self.request("POST", "/v2/admin/models/mock-deterministic/priority", 200,
                     TOKENS["operator"], {"priority": 55})
        self.request("POST", "/v2/admin/agents/agent-mock/status", 403, TOKENS["grokbot"],
                     {"status": "online"})
        from core.v26_messages import ingress_signature

        payload = {"platform_message_id": "http-msg-1", "sender": "owner", "text": "请实现 add"}
        stamp = int(self.clock[0])
        headers = {"X-JJH-Timestamp": str(stamp),
                   "X-JJH-Signature": ingress_signature(TOKENS["grokbot"], stamp, "qq", payload)}
        message = self.request("POST", "/v2/ingress/qq", 201, TOKENS["grokbot"],
                               payload, extra_headers=headers)
        self.assertEqual(message["state"], "queued")
        replay = self.request("POST", "/v2/ingress/qq", 200, TOKENS["grokbot"],
                              payload, extra_headers=headers)
        self.assertEqual(replay["message_id"], message["message_id"])
        self.gw.pipeline.process_next()
        messages = self.request("GET", "/v2/admin/messages?page=1&page_size=5", 200,
                                TOKENS["operator"])
        self.assertEqual(messages["items"][0]["state"], "replied")
        self.request("GET", "/v2/admin/services", 200, TOKENS["operator"])
        self.request("GET", "/v2/admin/alerts", 200, TOKENS["operator"])
        self.request("GET", "/v2/admin/tasks?page=1&page_size=2", 403, TOKENS["grokbot"])
        self.request("POST", "/v2/tasks", 400, TOKENS["grokbot"],
                     {"title": "bad\ud800title"}, key="surrogate-http-01")
        document = self.request("GET", "/v2/openapi.json", 200)
        self.assertIn("/v2/ingress/{channel}", document["paths"])


if __name__ == "__main__":
    unittest.main()
