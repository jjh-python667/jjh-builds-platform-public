import hashlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, patch

from core import dispatch_bailian as bailian, dispatch_phase2 as phase
from core.quota_router import QuotaRouter
from core.service import APIError


class DispatchTest(TestCase):
    def setUp(self):
        parent = os.getenv("LOCALAPPDATA") or None
        temp = TemporaryDirectory(dir=parent)
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        self.secret = self.root / "secrets"
        self.secret.mkdir()
        self.guard, self.runner, self.planner = Mock(), Mock(), Mock()
        self.dispatch = phase.Dispatch(self.root, projects=self.projects, secrets=self.secret,
                                       usage=self.root / "harness" / "usage.log",
                                       guard=self.guard, runner=self.runner, planner=self.planner, isolation=Mock())

    def wait(self, result):
        limit = monotonic() + 12
        while monotonic() < limit:
            row = self.dispatch._job(result["id"])
            if row["state"] not in phase.BUSY:
                with self.dispatch.lock:
                    return row
            sleep(.02)
        self.fail("worker did not finish")

    def test_mock_writes_handoff_and_ledger_without_tools(self):
        receipt = self.wait(self.dispatch.execute("start", {"project":"", "mode":"mock", "requirement":"hello"}))
        self.assertEqual(receipt["state"], "candidate_ready")
        work = self.dispatch.home / receipt["id"] / "work"
        self.assertTrue((work / "history" / "handoff.md").is_file())
        self.assertIn("Mock", (work / "logs" / "run_ledger.log").read_text())
        self.guard.assert_not_called()
        self.runner.assert_not_called()
        self.planner.assert_not_called()
        self.assertEqual(self.dispatch.execute("withdraw", {"job_id":receipt["id"]})["state"], "withdrawn")
        self.assertTrue(work.is_dir())

    def test_replay_after_service_restart_retains_receipt(self):
        receipt = self.wait(self.dispatch.execute("start", {"project":"", "mode":"mock", "requirement":"hello"}))
        other = phase.Dispatch(self.root, projects=self.projects, secrets=self.secret)
        self.assertEqual(other.inventory()["jobs"][0]["id"], receipt["id"])

    def test_project_git_init_timeout_and_repair_cap(self):
        with self.assertRaises(APIError):
            self.dispatch.execute("project/create", {"project":"../escape"})
        self.dispatch.execute("project/create", {"project":"my-app"})
        self.assertTrue(self.dispatch.project_status("my-app")["clean"])
        with self.assertRaises(APIError):
            self.dispatch.execute("project/create", {"project":"my-app"})
        (self.secret / "bailian.env").write_text("ALLOW_CODEX=1\n", encoding="ascii")
        self.planner.return_value = {"plan":"doc", "acceptance":"tests"}
        self.runner.return_value = {"passed":False, "checks":0, "code":"CLI_EXIT"}
        with patch.object(phase, "codex_binary", return_value="mock-codex"):
            receipt = self.wait(self.dispatch.execute("start", {"project":"my-app", "mode":"host", "requirement":"docs"}))
        self.assertEqual(receipt["repairs"], 3)
        self.assertEqual(self.runner.call_count, 4)
        self.assertEqual(receipt["code"], "DISPATCH_TEST_RECEIPT_MISSING")
        self.assertTrue(self.dispatch.project_status("my-app")["clean"])

    def test_host_success_preserves_source(self):
        self.dispatch.execute("project/create", {"project":"my-app"})
        (self.secret / "bailian.env").write_text("ALLOW_CODEX=1\n", encoding="ascii")
        self.planner.return_value = {"plan":"docs", "acceptance":"tests"}
        def exec_mock(work, prompt, _):
            (work / "module.py").write_text("answer = 42\n")
            return {"passed":True, "checks":1, "code":"CLI_RECEIPT"}
        self.runner.side_effect = exec_mock
        with patch.object(phase, "codex_binary", return_value="mock-codex"):
            receipt = self.wait(self.dispatch.execute("start", {"project":"my-app", "mode":"host", "requirement":"module"}))
        self.assertEqual(receipt["state"], "candidate_ready")
        self.assertNotEqual(receipt["checkpoint"], receipt["commit_id"])
        self.assertFalse((self.projects / "my-app" / "module.py").exists())

    def test_quick_dispatch_passes_selected_home_to_both_checks_and_worker(self):
        self.dispatch.execute("project/create", {"project": "my-app"})
        (self.secret / "bailian.env").write_text("ALLOW_CODEX=1\n", encoding="ascii")
        self.planner.return_value = {"plan": "docs", "acceptance": "tests"}
        router = QuotaRouter(self.root / "quota", codex_session_dirs={}, antigravity_home=self.root)
        router.report("codex_1", stage="COOLDOWN", cooldown_seconds=3600, manual=True)
        self.dispatch.quota_router = router
        body = {"project": "my-app", "mode": "host", "requirement": "add docs", "slot": "auto", "request_id": "1" * 32}

        def exec_mock(work, prompt, _, *, codex_home):
            (work / "module.py").write_text("answer = 42\n")
            return {"passed": True, "checks": 1, "code": "CLI_RECEIPT"}

        self.runner.side_effect = exec_mock
        with patch.object(phase, "codex_binary", return_value="mock-codex"), \
             patch.object(phase, "codex_profiles", return_value=["codex_1", "codex_2"]):
            receipt = self.wait(self.dispatch.execute("start", body))
            repeated = self.dispatch.execute("start", body)
            self.assertEqual(repeated, receipt)
            with self.assertRaises(APIError) as conflict:
                self.dispatch.execute("start", {**body, "requirement": "new prompt"})
            self.assertEqual(conflict.exception.code, "DISPATCH_REQUEST_CONFLICT")
            blocked = self.wait(self.dispatch.execute("start", {**body, "slot": "codex_1", "request_id": "2" * 32}))
        self.assertEqual(blocked["code"], "DISPATCH_SLOT_UNAVAILABLE")
        self.assertEqual(receipt["state"], "candidate_ready")
        self.assertEqual(receipt["slot"], "codex_2")
        self.assertNotIn("request_hash", receipt)
        self.assertEqual(receipt, self.dispatch.execute("jobs/" + receipt["id"], {}))
        self.assertEqual(self.dispatch.isolation.call_args.kwargs, {"codex_home": phase.CODEX_HOMES["codex_2"]})
        self.assertEqual(self.runner.call_args.kwargs, self.dispatch.isolation.call_args.kwargs)
        self.runner.assert_called_once()

    def test_active_vm_blocks_before_runner(self):
        self.guard.side_effect = APIError(409, "DISPATCH_VM_ACTIVE")
        receipt = self.wait(self.dispatch.execute("start", {"project":"my-app", "mode":"host", "requirement":"doc"}))
        self.assertEqual(receipt["code"], "DISPATCH_VM_ACTIVE")
        self.planner.assert_not_called()
        self.runner.assert_not_called()

    def test_disabled_slots_never_enter_rotation(self):
        settings = [{"vm":"VM-vm-gamma","enabled":True}, {"vm":"VM-vm-beta","enabled":False},
                    {"vm":"host","enabled":True}, {"vm":"VM-acc502","enabled":True}]
        proxies = {"VM-vm-gamma":{"host":"1.1.1.1","port":123}, "VM-vm-beta":{"host":"8.8.8.8","port":123}}
        self.assertEqual(phase.active_slots(settings, proxies), ["VM-vm-gamma"])
        self.assertFalse(phase.active_slots(settings, {}))

    def test_watcher_requires_current_review_and_quiescence_once(self):
        stale = "old\n[READY_FOR_HOST]\n"
        watch = phase.HandoffWatch(hashlib.sha256(stale.encode()).hexdigest())
        self.assertFalse(watch.poll(stale, "a", True, 0))
        new = "new\n[READY_FOR_HOST]\n"
        self.assertFalse(watch.poll(new, "a", False, 0))
        self.assertFalse(watch.poll(new, "a", True, 1))
        self.assertFalse(watch.poll(new, "a", True, 3))
        self.assertFalse(watch.poll(new, "b", True, 4))
        self.assertTrue(watch.poll(new, "b", True, 7))
        self.assertFalse(watch.poll(new, "b", True, 10))

    def test_secret_scan_and_busy_lock(self):
        (self.projects / ".env").write_text("synthetic config")
        with self.assertRaises(APIError):
            phase.scan(self.projects)
        with self.dispatch.lock, self.assertRaises(APIError):
            self.dispatch.execute("start", {"project":"", "mode":"mock", "requirement":"hello"})

    def test_budget_and_mock_provider(self):
        key = "synthetic-key"
        rate = {"BAILIAN_API_KEY":key, "MODEL_CHEAP":"fake-model",
                "INPUT_CNY_PER_MILLION":"1", "OUTPUT_CNY_PER_MILLION":"2"}
        def send(request, timeout):
            self.assertTrue(request.full_url.startswith(bailian.BASE))
            self.assertEqual(json.loads(request.data)["max_tokens"], bailian.MAX_OUTPUT)
            content = json.dumps({"plan":"write docs", "acceptance":"check docs"})
            return io.BytesIO(json.dumps({"choices":[{"message":{"content":content}}]}).encode())
        value = bailian.complete(rate, "hello", self.dispatch._reserve, send)
        self.assertEqual(value["model"], "fake-model")
        self.assertNotIn(key, self.dispatch.usage.read_text())
        self.assertGreater(self.dispatch.inventory()["spent_cny"], 0)
        with self.assertRaises(APIError):
            self.dispatch._reserve(10001)

    def test_vm_only_blocks_host_process_probe(self):
        from core import v40_antigravity_cli as agy
        with patch.dict(os.environ, {"JJH_ANTIGRAVITY_VM_ONLY":"1"}), \
             patch.object(agy, "find_agy_binary", side_effect=AssertionError("must not probe host")):
            self.assertEqual(agy.inspect_installed_cli().error, "ANTIGRAVITY_VM_ONLY")

