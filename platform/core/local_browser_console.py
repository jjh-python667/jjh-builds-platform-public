"""Own a local browser console for the lifetime of the platform launcher."""
import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock, Thread
from time import monotonic, sleep
from http.client import HTTPConnection, HTTPException


APP = Path(r"${WORKSPACE_ROOT}\jjh-browser-v1-m1\target\release\jjh-app.exe")


class LocalBrowserConsole:
    def __init__(self, runtime_root):
        self.runtime_root = Path(runtime_root)
        self._lock = Lock()
        self._helper = None
        self._url = None

    def open(self):
        with self._lock:
            if self._helper is not None and self._helper.poll() is None and self._url:
                return self._url
            self._close_locked()
            if not APP.is_file() or not APP.with_name("jjh-daemon.exe").is_file():
                raise FileNotFoundError("Browser console installation is missing.")
            with TemporaryDirectory(prefix="jjh-browser-ready-", dir=self.runtime_root) as job:
                ready = Path(job) / "ready.json"
                self._helper = subprocess.Popen(
                    [sys.executable, "-B", str(Path(__file__).resolve()), str(ready),
                     str(self.runtime_root / "jjh-browser-v2")],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NEW_CONSOLE,
                    startupinfo=_hidden_console(),
                )
                try:
                    self._url = _wait_ready(self._helper, ready)
                except Exception:
                    self._close_locked()
                    raise
            return self._url

    def _close_locked(self):
        helper = self._helper
        self._url = None
        if helper is not None:
            if helper.stdin is not None and not helper.stdin.closed:
                helper.stdin.close()
            try:
                helper.wait(timeout=40)
            except subprocess.TimeoutExpired as exc:
                raise TimeoutError("Browser console did not finish shutdown.") from exc
            self._helper = None

    def close(self):
        with self._lock:
            self._close_locked()


def _hidden_console():
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = subprocess.SW_HIDE
    return info


def _wait_ready(helper, ready):
    deadline = monotonic() + 18
    while helper.poll() is None and monotonic() < deadline:
        try:
            payload = json.loads(ready.read_text(encoding="utf-8"))
            port, token = payload["port"], payload["token"]
            if (payload.get("ok") is not True or payload.get("bind_host") != "127.0.0.1"
                    or type(port) is not int or not 1 <= port <= 65535
                    or not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token)):
                raise RuntimeError("Invalid browser console readiness data.")
            base = f"http://127.0.0.1:{port}"
            conn = HTTPConnection("127.0.0.1", port, timeout=2)
            try:
                conn.request("GET", "/api/profiles", headers={"Authorization": "Bearer " + token})
                if conn.getresponse().status == 200:
                    return base + "/#token=" + token
            finally:
                conn.close()
        except (OSError, HTTPException, json.JSONDecodeError, KeyError):
            pass
        sleep(0.15)
    raise RuntimeError("Browser console did not become ready.")


def _run_in_private_console(ready, data_dir):
    # The wrapper and browser share a dedicated console. No host console is signalled.
    child = subprocess.Popen(
        [str(APP), "--data-dir", data_dir, "--port", "0", "--no-open", "--ready-file", ready],
        cwd=APP.parent, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    kernel = ctypes.windll.kernel32
    kernel.SetConsoleCtrlHandler(None, True)
    owner_closed = Event()

    def watch_owner():
        try:
            os.read(sys.stdin.fileno(), 1)
        finally:
            owner_closed.set()

    Thread(target=watch_owner, daemon=True).start()
    _supervise(child, owner_closed, lambda: kernel.GenerateConsoleCtrlEvent(0, 0))


def _supervise(child, owner_closed, signal_console):
    # Also notice an app exit when the platform is still running.
    while child.poll() is None:
        if owner_closed.wait(0.15):
            signal_console()
            # Keep ownership until the child actually exits. The parent has its
            # own bounded wait and retains the handle on timeout.
            child.wait()
            return


if __name__ == "__main__":
    _run_in_private_console(*sys.argv[1:])
