"""Open two existing Codex installations without handling their login data."""
import os
from pathlib import Path
import re
import subprocess
from threading import Lock, Thread
from time import monotonic, sleep, time
from uuid import uuid4

from .service import APIError


VM_NAME = "VM-vm-alpha"
VM_UUID = "c7c00d9e-d35f-485a-8c01-db02a1a5b9a1"
BRIDGE = "/ExamplePlatform/CodexDualOpen"
GUEST_HELPER = Path(__file__).resolve().parents[1] / "tools" / "jjh-codex-guest.ps1"
ACTIVE = {"opening_local", "starting_vm", "waiting_guest"}
REQUEST_LIFETIME = 120


def open_local_codex():
    if os.name != "nt":
        raise APIError(503, "CODEX_WINDOWS_REQUIRED")
    system = Path(os.environ.get("SystemRoot", r"${WINDIR}"))
    powershell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = r"""
$ErrorActionPreference = 'Stop'
$app = Get-AppxPackage -Name 'OpenAI.Codex' | Select-Object -First 1
if (-not $app) { exit 3 }
$cli = Join-Path $app.InstallLocation 'app\resources\codex.exe'
if (-not (Test-Path -LiteralPath $cli -PathType Leaf)) { exit 3 }
Start-Process -FilePath $cli -ArgumentList 'app' -WindowStyle Hidden
"""
    try:
        result = subprocess.run(
            [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=15, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise APIError(503, "CODEX_LOCAL_OPEN_FAILED") from None
    if result.returncode == 3:
        raise APIError(503, "CODEX_LOCAL_APP_MISSING")
    if result.returncode != 0:
        raise APIError(503, "CODEX_LOCAL_OPEN_FAILED")


def guest_setup():
    try:
        return {"script": GUEST_HELPER.read_text(encoding="utf-8")}
    except (OSError, UnicodeError):
        raise APIError(503, "CODEX_GUEST_HELPER_MISSING") from None


class CodexDualOpen:
    def __init__(self, open_vm, guest_property, *, open_local=open_local_codex, wait_seconds=REQUEST_LIFETIME):
        self._open_vm = open_vm
        self._guest_property = guest_property
        self._open_local = open_local
        self._wait_seconds = wait_seconds
        self._lock = Lock()
        self._attempt = None
        self._started = 0.0
        self._accounts = {"a": {"status": "idle"}, "b": {"status": "idle"}}

    def _busy(self):
        return any(item["status"] in ACTIVE for item in self._accounts.values())

    def status(self):
        with self._lock:
            return {
                "attempt_id": self._attempt, "vm_name": VM_NAME, "busy": self._busy(),
                "a": dict(self._accounts["a"]), "b": dict(self._accounts["b"]),
            }

    def open_both(self):
        with self._lock:
            if self._busy() or (self._attempt and monotonic() - self._started < 3):
                attempt = None
            else:
                attempt = self._attempt = uuid4().hex
                self._started = monotonic()
                # Reserve both sides before either worker can finish.
                self._accounts = {"a": {"status": "opening_local"}, "b": {"status": "starting_vm"}}
        if attempt is not None:
            for account, job in (("a", self._open_host), ("b", self._open_guest)):
                try:
                    Thread(target=self._run, args=(attempt, account, job), daemon=True).start()
                except RuntimeError:
                    self._update(attempt, account, "failed", "CODEX_START_UNAVAILABLE")
        return self.status()

    def _update(self, attempt, account, status, code=None):
        with self._lock:
            if attempt == self._attempt:
                self._accounts[account] = {"status": status, **({"code": code} if code else {})}

    def _run(self, attempt, account, job):
        try:
            job(attempt)
        except APIError as error:
            self._update(attempt, account, "failed", error.code)
        except Exception:
            # Runtime details are never returned since commands can have local paths in their diagnostics.
            self._update(attempt, account, "failed", "CODEX_START_UNAVAILABLE")

    def _open_host(self, attempt):
        self._open_local()
        self._update(attempt, "a", "requested")

    def _open_guest(self, attempt):
        self._open_vm()
        self._update(attempt, "b", "waiting_guest")
        expires = int(time()) + REQUEST_LIFETIME
        self._guest_property(
            "set", VM_UUID, BRIDGE + "/Request", f"v1:{expires}:{attempt}",
            "--flags=TRANSIENT,TRANSRESET,RDONLYGUEST",
        )
        deadline = monotonic() + self._wait_seconds
        while monotonic() < deadline:
            reply = self._guest_property("get", VM_UUID, BRIDGE + "/Result").strip()
            match = re.fullmatch(r"Value: v1:" + attempt + r":(requested|app_missing|open_failed)", reply)
            if match and monotonic() < deadline:
                outcome = match[1]
                if outcome == "requested":
                    self._update(attempt, "b", "requested")
                else:
                    self._update(attempt, "b", "failed", "CODEX_GUEST_" + outcome.upper())
                return
            sleep(min(2, max(0, deadline - monotonic())))
        self._update(attempt, "b", "setup_required")
