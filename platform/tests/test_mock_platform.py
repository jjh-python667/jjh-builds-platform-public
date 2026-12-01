from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import secrets
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from core.agents import MockAgent, Work
from core.http_api import LocalServer
from core.service import Platform


TASKS = "/v1/projects/demo/tasks"


class ServiceTest(unittest.TestCase):
    def test_mock_contract(self):
        self.assertFalse(MockAgent().execute(Work("task", "demo", 1, "noop")).error_code)
        self.assertEqual(MockAgent().execute(Work("task", "demo", 1, "fail")).error_code, "MOCK_FAILURE")

    def test_dispatch_rollback_preserves_approval_and_queue(self):
        with TemporaryDirectory() as directory:
            service = Platform(directory)
            try:
                task, _ = service.submit("rollback-01", "review")
                task_id = task["task_id"]
                queue = service.approval(task_id, True, task["revision"])
                before = service.audit(task_id)
                with patch.object(service.engine.adapter, "execute", side_effect=RuntimeError):
                    with self.assertRaises(RuntimeError):
                        service.dispatch_next("rollback-dispatch")
                self.assertEqual(service.task(task_id), queue)
                self.assertEqual(service.audit(task_id), before)
                self.assertEqual(service.dispatch_next("rollback-dispatch")["state"], "SUCCEEDED")
            finally:
                service.close()

    def test_two_connections_claim_same_queue_once(self):
        with TemporaryDirectory() as directory:
            first, second = Platform(directory), Platform(directory)
            try:
                task, _ = first.submit("concurrent-01", "noop")
                with ThreadPoolExecutor(2) as pool:
                    a = pool.submit(first.dispatch_next, "dispatch-first")
                    b = pool.submit(second.dispatch_next, "dispatch-second")
                    states = [result["state"] for result in (a.result(), b.result()) if result]
                self.assertEqual(states, ["SUCCEEDED"])
                events = first.audit(task["task_id"])
                self.assertEqual(sum(event["to"] == "RUNNING" for event in events), 1)
                self.assertEqual(sum(event["to"] == "SUCCEEDED" for event in events), 1)
            finally:
                first.close()
                second.close()


class HTTPTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.keys = {role: secrets.token_urlsafe(32) for role in ("operator", "reviewer")}
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        self.platform = Platform(self.temp.name)
        self.server = LocalServer(0, self.platform, self.keys["operator"], self.keys["reviewer"])
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": .02})
        self.thread.start()

    def stop_server(self):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()
        self.platform.close()

    def request(self, method, path, body=None, role="operator", key=None):
        if path == "/v1/dispatch" and key is None:
            key = secrets.token_hex(16)
        headers = {}
        if role:
            headers["Authorization"] = "Bearer " + self.keys.get(role, "X" * 32)
        if key is not None:
            headers["Idempotency-Key"] = key
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else None
        finally:
            connection.close()

    def submit(self, scenario="noop", key="sample-001"):
        status, task = self.request("POST", TASKS, {"scenario": scenario}, key=key)
        self.assertEqual(status, 201)
        return task, f"{TASKS}/{task['task_id']}"

    def test_vertical_slice_survives_restart(self):
        initial, path = self.submit()
        self.assertEqual(initial["state"], "QUEUED")
        self.assertEqual(self.request("GET", path + "/result")[0], 409)
        self.assertEqual(self.request("GET", "/v1/agents")[1][0]["agent_id"], "mock-local")
        self.stop_server()
        self.start_server()
        self.assertEqual(self.request("GET", path)[1], initial)
        status, executed = self.request("POST", "/v1/dispatch")
        self.assertEqual((status, executed["state"]), (200, "SUCCEEDED"))
        self.assertEqual(self.request("POST", "/v1/dispatch"), (204, None))
        self.stop_server()
        self.start_server()
        result = self.request("GET", path + "/result")[1]
        self.assertEqual(result["agent_id"], "mock-local")
        self.assertTrue(result["simulated"])
        self.assertEqual(result["usage"], {"input_tokens": 0, "output_tokens": 0, "cost_micros": 0})
        events = self.request("GET", path + "/audit")[1]
        self.assertEqual([e["to"] for e in events], ["CREATED", "QUEUED", "RUNNING", "SUCCEEDED"])
        self.assertEqual([e["actor"] for e in events], ["local:operator"] * 2 + ["agent:mock-local"] * 2)

    def test_roles_and_approval_revision(self):
        task, path = self.submit("review")
        body = {"approved": True, "revision": task["revision"]}
        self.assertEqual(task["state"], "AWAITING_APPROVAL")
        self.assertEqual(self.request("POST", "/v1/dispatch"), (204, None))
        self.assertEqual(self.request("POST", path + "/approval", body)[0], 403)
        self.assertEqual(self.request("GET", path, role=None)[0], 401)
        self.assertEqual(self.request("GET", path, role="wrong")[0], 401)
        self.assertEqual(self.request("POST", path + "/approval",
                                      {"approved": True, "revision": 1}, "reviewer")[0], 409)
        status, approved = self.request("POST", path + "/approval", body, "reviewer")
        self.assertEqual((status, approved["state"]), (200, "QUEUED"))
        self.assertEqual(self.request("POST", path + "/approval", body, "reviewer")[0], 409)
        self.assertEqual(self.request("POST", "/v1/dispatch", role="reviewer")[0], 403)
        self.assertEqual(self.request("POST", "/v1/dispatch")[1]["state"], "SUCCEEDED")
        approvals = [e for e in self.request("GET", path + "/audit")[1] if e["type"] == "approval.granted"]
        self.assertEqual([e["actor"] for e in approvals], ["local:reviewer"])
        self.assertNotIn("nonce", json.dumps(approved))

    def test_idempotency_and_input_errors(self):
        initial, path = self.submit()
        self.assertEqual(self.request("POST", TASKS, {"scenario": "noop"}, key="sample-001"), (200, initial))
        self.assertEqual(self.request("POST", TASKS, {"scenario": "fail"},
                                      key="sample-001"), (409, {"error": "IDEMPOTENCY_CONFLICT"}))
        self.assertEqual(self.request("GET", path.replace("demo", "another"))[0], 404)
        self.assertEqual(self.request("GET", TASKS + "/tsk_0000000000000000")[0], 404)
        self.assertEqual(self.request("POST", TASKS, {"scenario": "exec"}, key="sample-010")[0], 400)
        self.assertEqual(self.request("POST", TASKS, {"scenario": "x" * 5000}, key="sample-011")[0], 413)

    def test_failure_cancel_rejection_and_openapi(self):
        _, failed = self.submit("fail")
        result = self.request("POST", "/v1/dispatch")[1]
        self.assertEqual((result["state"], result["error_code"]), ("FAILED", "MOCK_FAILURE"))
        self.assertEqual(self.request("GET", failed + "/result")[0], 409)
        _, cancelled = self.submit(key="sample-002")
        self.assertEqual(self.request("POST", cancelled + "/cancel")[1]["state"], "CANCELLED")
        task, review = self.submit("review", "sample-003")
        status, rejected = self.request("POST", review + "/approval",
                                        {"approved": False, "revision": task["revision"]}, "reviewer")
        self.assertEqual((status, rejected["error_code"]), (200, "APPROVAL_REJECTED"))
        self.assertEqual(self.request("POST", "/v1/dispatch"), (204, None))
        self.assertEqual(self.request("GET", "/healthz", role=None), (200, {"status": "ok"}))
        spec = self.request("GET", "/openapi.json", role=None)[1]
        self.assertIn("/v1/projects/demo/tasks/{taskId}/audit", spec["paths"])


if __name__ == "__main__":
    unittest.main()
