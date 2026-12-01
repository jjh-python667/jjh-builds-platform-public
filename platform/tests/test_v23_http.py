"""V2.3 transport checks against an actual loopback server."""
from http.client import HTTPConnection
import json
from secrets import token_urlsafe
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from core.http_api import LocalServer, _schedule
from core.service import Platform
from core.v23_orchestrator import Orchestrator


class HTTPTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        platform = Platform(temp.name)
        self.addCleanup(platform.close)
        self.operator, self.reviewer = token_urlsafe(32), token_urlsafe(32)
        self.api = Orchestrator(platform)
        self.server = LocalServer(0, platform, self.operator, self.reviewer, self.api)
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, status, data=None, role="operator", key=None, host=None):
        client = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {}
        if role:
            headers["Authorization"] = "Bearer " + getattr(self, role)
        if data is not None:
            headers["Content-Type"] = "application/json"
        if key:
            headers["Idempotency-Key"] = key
        if host:
            headers["Host"] = host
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

    def test_agent_roles_and_endpoints(self):
        path = "/v1/agents"
        self.request("GET", path, 401, role=None)
        self.request("GET", path, 400, host="example.invalid")
        data = {"name": "Example", "capabilities": ["python.write"]}
        self.request("POST", path, 403, data, role="reviewer")
        agent = self.request("POST", path, 201, data)
        base = path + "/" + agent["agent_id"]
        self.assertEqual(self.request("GET", base, 200), agent)
        self.assertEqual(self.request("GET", base + "/capabilities", 200)["capabilities"], ["python.write"])
        self.assertEqual(self.request("POST", base + "/disable", 200)["status"], "disabled")
        self.assertEqual(self.request("PATCH", base, 200, {"status": "online"})["status"], "online")
        self.request("PATCH", base, 400, {"agent_id": "forged"})

    def test_http_end_to_end_and_openapi(self):
        spec = self.request("GET", "/openapi.json", 200, role=None)
        self.assertEqual(spec["info"]["version"], "2.3.0")
        path = "/v1/workflows"
        data = {"title": "Python project", "approval_required": True}
        self.request("POST", path, 400, data)
        task = self.request("POST", path, 201, data, key="http-workflow")
        base = path + "/" + task["task_id"]
        self.assertEqual(self.request("POST", path, 200, data, key="http-workflow"), task)
        self.request("POST", path + "/step", 204)
        decision = {"approved": True, "revision": task["revision"]}
        self.request("POST", base + "/approval", 403, decision)
        self.request("POST", base + "/approval", 200, decision, role="reviewer")
        self.request("POST", base + "/approval", 409, decision, role="reviewer")
        for status in ("awaiting_review", "rework", "awaiting_review", "succeeded"):
            self.assertEqual(self.request("POST", path + "/step", 200)["state"], status)
        detail = self.request("GET", base, 200)
        fields = spec["components"]["schemas"]["V23WorkflowDetail"]["required"]
        self.assertEqual(set(fields), set(detail))
        self.assertIn("a + b", detail["result"])
        self.assertEqual(len(detail["executions"]), 4)
        self.assertEqual(detail["audit"][-1]["event"], "workflow.succeeded")
        self.assertEqual(self.request("GET", "/v1/workflow-summary", 200)["succeeded"], 1)
        audit = self.request("GET", "/v1/workflow-audit", 200)
        self.assertIn(("approval.granted", "local:reviewer"), {(e["event"], e["actor"]) for e in audit})
        self.assertIn(b"Execution Monitor", self.request("GET", "/", 200, role=None))

    def test_background_scheduler(self):
        from threading import Event

        stop = Event()
        thread = Thread(target=_schedule, args=(self.api, stop))
        thread.start()
        try:
            task = self.request("POST", "/v1/workflows", 201, {"title": "Automatic"},
                                key="background-task")
            for _ in range(70):
                view = self.request("GET", "/v1/workflows/" + task["task_id"], 200)
                if view["state"] == "succeeded":
                    break
                stop.wait(0.05)
            self.assertEqual(view["state"], "succeeded")
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
