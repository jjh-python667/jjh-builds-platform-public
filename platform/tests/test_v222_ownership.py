from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_mock_platform as baseline
from core.agents import MockAgent


class OwnershipTest(unittest.TestCase):
    def setUp(self):
        server = baseline.HTTPTest()
        self.addCleanup(server.doCleanups)
        server.setUp()
        self.server = server

    def test_replay_after_ownership_change_does_not_mutate_queue_or_receipt(self):
        s = self.server
        first, path = s.submit(key="first-test")
        other, other_path = s.submit(key="other-test")
        body = {"task_id": first["task_id"]}
        key = "dispatch-old-key"
        success = s.request("POST", "/v1/dispatch", body, key=key)
        self.assertEqual(success[0], 200)
        self.assertEqual(s.request("POST", "/v1/dispatch", body, key=key), success)
        store = s.platform.engine.store

        def receipts():
            with store.transaction():
                return [tuple(row) for row in store._conn.execute("SELECT * FROM demo_dispatches")]

        original_receipts = receipts()
        with store.transaction():
            store._conn.execute("UPDATE demo_tasks SET project=? WHERE task_id=?",
                                ("other", first["task_id"]))
        states = [s.platform.engine.get(task["task_id"]) for task in (first, other)]
        with self.assertLogs(level="WARNING"):
            with ThreadPoolExecutor(4) as pool:
                calls = [pool.submit(s.request, "POST", "/v1/dispatch", body, key=key)
                         for _ in range(4)]
                for call in calls:
                    self.assertEqual(call.result(), (404, {"error": "NOT_FOUND"}))
            self.assertEqual(s.request("POST", "/v1/dispatch", body, key="dispatch-new-key")[0], 404)
        self.assertEqual(receipts(), original_receipts)
        self.assertEqual([s.platform.engine.get(task["task_id"]) for task in (first, other)], states)
        s.stop_server()
        s.start_server()
        self.assertEqual(s.request("POST", "/v1/dispatch", body, key=key)[0], 404)
        self.assertEqual(s.request("GET", other_path)[1]["state"], "QUEUED")
        self.assertEqual(s.request("GET", path.replace("/demo/", "/other/"))[0], 404)

    def test_replay_authenticates_configured_agent_and_current_capability(self):
        s = self.server
        task, _ = s.submit()
        params = {"task_id": task["task_id"]}
        key = "agent-replay-test"
        self.assertEqual(s.request("POST", "/v1/dispatch", params, key=key)[0], 200)
        self.assertEqual(s.request("POST", "/v1/dispatch", {**params, "agent_id": "missing"},
                                   key=key), (404, {"error": "AGENT_NOT_FOUND"}))
        with patch.object(MockAgent, "capabilities", ("review",)):
            self.assertEqual(s.request("POST", "/v1/dispatch", params, key=key),
                             (404, {"error": "NOT_FOUND"}))

    def test_forged_cached_project_is_denied_even_if_task_is_owned(self):
        s = self.server
        task, _ = s.submit()
        params = {"task_id": task["task_id"]}
        key = "cached-project-test"
        response = s.request("POST", "/v1/dispatch", params, key=key)
        self.assertEqual(response[0], 200)
        store = s.platform.engine.store
        with store.transaction():
            store._conn.execute("UPDATE demo_dispatches SET response=?",
                                (json.dumps({**response[1], "project_id": "other"}),))
        self.assertEqual(s.request("POST", "/v1/dispatch", params, key=key),
                         (404, {"error": "NOT_FOUND"}))

    def test_actual_500_and_503_match_openapi_error_contract(self):
        s = self.server
        task, path = s.submit()
        spec = s.request("GET", "/openapi.json", role=None)[1]
        dispatch = spec["paths"]["/v1/dispatch"]["post"]
        task_get = spec["paths"]["/v1/projects/demo/tasks/{taskId}"]["get"]
        self.assertTrue(dispatch["parameters"][0]["required"])
        self.assertIn("409", dispatch["responses"])
        self.assertIn("404", dispatch["responses"])
        checks = [
            (dispatch, "500", lambda: s.request("POST", "/v1/dispatch", key="fault-contract"),
             {"error": "INTERNAL_ERROR"}),
            (task_get, "503", lambda: s.request("GET", path), {"error": "STORAGE_UNAVAILABLE"}),
        ]
        for operation, code, _, _ in checks:
            schema = operation["responses"][code]["content"]["application/json"]["schema"]
            self.assertEqual(schema, {"$ref": "#/components/schemas/Error"})
        with patch.object(s.platform.engine.adapter, "execute", side_effect=sqlite3.DatabaseError):
            self.assertEqual(checks[0][2](), (500, checks[0][3]))
        self.assertEqual(s.request("GET", path)[1]["state"], "QUEUED")
        s.platform.close()
        self.assertEqual(checks[1][2](), (503, checks[1][3]))
