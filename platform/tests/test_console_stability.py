"""Synthetic regression checks for desktop readiness and VM/browser supervision."""
import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
import socket
from threading import Barrier, Event, Thread
import unittest
from unittest.mock import Mock, patch

from core.local_browser_console import _supervise, _wait_ready
from core.local_vm import LocalVMs, _run, CLONE
import subprocess
from core.service import APIError
from core.v40_bridges import BridgeContractError, write_no_overwrite
from tools import start_console as launcher


@contextmanager
def endpoint(page=b"", status=200):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/unexpected")
            self.end_headers()
            self.wfile.write(page)
            calls.append(self.path)

        def log_message(self, *_):
            pass

    calls = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
        thread = Thread(target=srv.serve_forever)
        thread.start()
        try:
            yield srv.server_port, calls
        finally:
            srv.shutdown()
            thread.join(2)


class ConsoleStability(unittest.TestCase):
    def test_bridge_writers_preserve_first_result(self):
        from concurrent.futures import ThreadPoolExecutor
        with TemporaryDirectory() as root:
            folder = Path(root)
            while len(str(folder)) < 188:
                folder /= "nested-project"
            folder.mkdir(parents=True)
            target = folder / ("r" * 36 + ".json")
            barrier = Barrier(2, timeout=4)
            def publish(value):
                barrier.wait()
                try:
                    write_no_overwrite(target, json.dumps(value))
                    return value
                except BridgeContractError:
                    return None
            with ThreadPoolExecutor(max_workers=2) as pool:
                winners = [v for v in pool.map(publish, [1, 2]) if v is not None]
            self.assertEqual(winners, [json.loads(target.read_text())])
            self.assertEqual(list(folder.iterdir()), [target])

    def test_bound_but_not_listening_is_not_free(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
            self.assertEqual(launcher.probe(port), "busy")
        self.assertEqual(launcher.probe(port), "free")

    def test_second_launch_waits_for_same_lock(self):
        from uuid import uuid4
        lock = "Local\\ExamplePlatform-test-" + uuid4().hex
        denied = Event()
        def second():
            try:
                with launcher.startup_lock(lock, 0):
                    return
            except RuntimeError:
                denied.set()
        with launcher.startup_lock(lock, 0):
            thread = Thread(target=second)
            thread.start()
            thread.join(2)
            self.assertTrue(denied.is_set())
        with launcher.startup_lock(lock, 0):
            pass

    def test_vm_host_errors_have_actionable_codes(self):
        for text, code in [("VERR_DISK_FULL", "VM_HOST_DISK_FULL"),
                           ("VBOX_E_OBJECT_IN_USE", "VM_HOST_LOCKED"),
                           ("unexpected", "VM_COMMAND_FAILED")]:
            err = subprocess.CalledProcessError(1, ["synthetic"], stderr=text)
            with patch("core.local_vm.subprocess.run", side_effect=err), self.assertRaises(APIError) as caught:
                _run(["synthetic"], 1)
            self.assertEqual(caught.exception.code, code)

    def test_missing_clone_script_does_not_start_powershell(self):
        with patch("core.local_vm.Path.is_file", return_value=False), patch("core.local_vm.subprocess.run") as run:
            with self.assertRaises(APIError) as caught:
                _run(["powershell", "-File", CLONE], 1)
            self.assertEqual(caught.exception.code, "VM_CLONE_SCRIPT_MISSING")
            run.assert_not_called()

    def test_ready_reuses_service(self):
        start = Mock()
        with endpoint(b"<title>JJH Builds control center") as (port, _):
            launcher.ensure_ready(port, start, 1)
        start.assert_not_called()

    def test_foreign_service_left_alone(self):
        start = Mock()
        with endpoint(b"another application") as (port, _):
            with self.assertRaisesRegex(RuntimeError, "其他页面"):
                launcher.ensure_ready(port, start, 1)
        start.assert_not_called()

    def test_delayed_start_launches_once(self):
        child = Mock()
        child.poll.return_value = None
        start = Mock(return_value=child)
        with patch.object(launcher, "probe", side_effect=["free","free","busy","ready"]), patch.object(launcher.time, "sleep"):
            launcher.ensure_ready(start=start)
        start.assert_called_once_with()

    def test_busy_timeout_never_takes_over(self):
        start = Mock()
        with patch.object(launcher, "probe", return_value="busy"), self.assertRaisesRegex(RuntimeError, "占用"):
            launcher.ensure_ready(start=start, seconds=0)
        start.assert_not_called()

    def test_early_exit_reported(self):
        start = Mock()
        start.return_value.poll.return_value = 1
        with patch.object(launcher, "probe", return_value="free"), patch.object(launcher.time, "sleep"), self.assertRaisesRegex(RuntimeError, "退出"):
            launcher.ensure_ready(start=start)

    def test_dead_child_releases_wrapper(self):
        child = Mock()
        child.poll.side_effect = [None, 0]
        signal = Mock()
        _supervise(child, Event(), signal)
        signal.assert_not_called()

    def test_owner_exit_signals_only_its_console(self):
        child = Mock()
        child.poll.return_value = None
        closed = Event()
        closed.set()
        signal = Mock()
        _supervise(child, closed, signal)
        signal.assert_called_once()
        child.wait.assert_called_once()

    def test_authenticated_ready_without_redirect(self):
        for status in (200, 302):
            with self.subTest(status=status), endpoint(status=status) as (port, calls), TemporaryDirectory() as tmp:
                ready = Path(tmp) / "ready.json"
                ready.write_text(json.dumps(dict(port=port, token="x"*32, ok=True, bind_host="127.0.0.1")))
                child = Mock()
                child.poll.side_effect = [None, 0]
                if status == 200:
                    self.assertIn("/#token=", _wait_ready(child, ready))
                else:
                    with self.assertRaises(RuntimeError):
                        _wait_ready(child, ready)
                self.assertNotIn("/unexpected", calls)

    def test_parallel_read_keeps_failures_unknown(self):
        ids = {"VM-acc1", "VM-acc2"}
        start = Barrier(2, timeout=3)
        def details(name):
            start.wait()
            if name.endswith("2"):
                raise APIError(504, "VM_COMMAND_TIMEOUT")
            return {"VMState": "poweroff", "memory": "6144"}
        with TemporaryDirectory() as tmp:
            vms = LocalVMs(tmp)
            with patch("core.local_vm._run", return_value=""), patch.object(vms, "_machine_details", side_effect=details):
                vms._sample(ids, ids, parallel=True)
            self.assertEqual(vms._runtime["VM-acc2"]["status"], "unknown")
            self.assertEqual(vms._runtime["VM-acc1"]["status"], "stopped")


if __name__ == "__main__":
    unittest.main()
