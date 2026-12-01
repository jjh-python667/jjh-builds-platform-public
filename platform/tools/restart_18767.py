"""Run the authenticated drain and restart through the existing scheduled task."""

import argparse
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep, time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener, HTTPRedirectHandler
import sys

_CODE_ROOT = Path(__file__).resolve().parents[1]
if str(_CODE_ROOT) not in sys.path:
    sys.path.insert(0, str(_CODE_ROOT))

try:
    from .launch_d_platform import protect_operator_value
except ImportError:
    from launch_d_platform import protect_operator_value

from core.cold_start_precheck import (
    OPTIONAL_PROBE_ADDRESS, decide_rollback, fingerprint_match, health_streak,
    interpret_shutdown_probe, optional_listen_status, probe_bind, summarize_precheck,
)
from core.quota_router import checked_quota_path
from core.service import APIError
from core.studio_release import Releases
from core.studio_storage import STUDIO_ROOT


ROOT = Path(r"${RUNTIME_ROOT}")
BASE = "http://127.0.0.1:18767"
TASK = "ExamplePlatform-18767"
RESTART_SIGNAL = ROOT / "logs" / "18767.restart"
HEARTBEAT = ROOT / "logs" / "18767.heartbeat.json"
FUSE_SIGNAL = ROOT / "logs" / "18767.supervisor.fuse"
PROCESS_TERMINATE = 0x0001
SYNCHRONIZE = 0x00100000


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def listener():
    shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command",
        "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
        "Get-NetTCPConnection -LocalPort 18767 -State Listen -ErrorAction SilentlyContinue | "
        "Where-Object LocalAddress -eq '127.0.0.1' | Select-Object -ExpandProperty OwningProcess"],
        capture_output=True, encoding="utf-8", errors="replace", timeout=8, check=False)
    value = result.stdout.strip()
    if value and not value.isdecimal():
        raise RuntimeError("Cannot identify a single 18767 listener")
    return int(value) if value else None


def process_exited(pid):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 87
    try:
        return kernel.WaitForSingleObject(handle, 0) == 0
    finally:
        kernel.CloseHandle(handle)


def _http_json(client, url, method="GET", data=None, headers=None, timeout=8):
    request = Request(url, data=data, method=method, headers=headers or {})
    try:
        with client.open(request, timeout=timeout) as response:
            raw = response.read()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
            return response.status, payload
    except HTTPError as exc:
        try:
            payload = json.loads(exc.read().decode("utf-8"))
        except (OSError, ValueError):
            payload = {}
        return exc.code, payload
    except (URLError, TimeoutError, json.JSONDecodeError, OSError):
        return None, {}


def precheck(client, base=None, *, bind_opener=None, fingerprint=None):
    url_base = BASE if base is None else base
    status, body = _http_json(client, url_base + "/healthz")
    health = status == 200 and body == {"status": "ok"}
    shutdown_status, shutdown_body = _http_json(client, url_base + "/api/operations/shutdown")
    shutdown = interpret_shutdown_probe(shutdown_status, shutdown_body)
    optional_bind = probe_bind(OPTIONAL_PROBE_ADDRESS, 0, opener=bind_opener)
    optional = optional_listen_status(assigned=optional_bind["assigned"], error=optional_bind["error"])
    return summarize_precheck(health=health, shutdown=shutdown, optional=optional, fingerprint=fingerprint)


def supervisor_for(child_pid, *, heartbeat_path=HEARTBEAT):
    try:
        pulse = json.loads(checked_quota_path(heartbeat_path).read_text(encoding="utf-8-sig"))
        supervisor = pulse["supervisor_pid"]
        age = time() - pulse["unix_ms"] / 1000
        if (pulse["child_pid"] == child_pid and pulse["healthy"] is True and 0 <= age <= 12
                and type(supervisor) is int and supervisor > 0 and supervisor != child_pid
                and not process_exited(supervisor)):
            return supervisor
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return None


def request_drain(client, token, method, *, signal_path=None, base=None, signal_owner=None):
    url_base = BASE if base is None else base
    marker_path = RESTART_SIGNAL if signal_path is None else signal_path
    if method == "authenticated_post":
        status, body = _http_json(
            client, url_base + "/api/operations/shutdown", method="POST", data=b"{}",
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        if status == 202 and body == {"status": "draining"}:
            return {"status": "draining", "method": method}
        if status != 401:
            raise RuntimeError("Running release rejected the shutdown endpoint (%s)" % status)
        method = "supervisor_signal"
    if method == "supervisor_signal":
        supervisor = signal_owner() if signal_owner else None
        if supervisor is None:
            raise RuntimeError("Cannot verify the local 18767 supervisor")
        with checked_quota_path(marker_path).open("x", encoding="utf-8") as marker:
            marker.write("restart")
        return {"status": "signaled", "method": method, "supervisor_pid": supervisor}
    raise RuntimeError("Shutdown precheck forbade draining the running process")


def wait_for_old_process(old):
    deadline = monotonic() + 60
    while monotonic() < deadline:
        current = listener()
        if current != old and process_exited(old):
            return current
        sleep(0.4)
    raise RuntimeError("Old 18767 process did not exit")


def trip_supervisor_fuse(reason, pid=None, *, fuse_path=None):
    """Ask the running supervisor session to open its circuit after the child is stopped."""
    path = Path(fuse_path if fuse_path is not None else FUSE_SIGNAL)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "reason": reason,
        "pid": pid,
        "unix_ms": int(time() * 1000),
        "action": "rollback",
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)
    return payload


def stop_unhealthy_process(pid, *, wait_seconds=8):
    """Hard-stop a supervised child that never became healthy. Does not start a replacement."""
    if not pid or process_exited(pid):
        return {"pid": pid, "stopped": True, "already_exited": True}
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel.TerminateProcess.restype = wintypes.BOOL
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(PROCESS_TERMINATE | SYNCHRONIZE, False, int(pid))
    if not handle:
        if process_exited(pid):
            return {"pid": pid, "stopped": True, "already_exited": True}
        return {"pid": pid, "stopped": False, "already_exited": False, "error": ctypes.get_last_error()}
    try:
        if not kernel.TerminateProcess(handle, 1):
            err = ctypes.get_last_error()
            if process_exited(pid):
                return {"pid": pid, "stopped": True, "already_exited": True}
            return {"pid": pid, "stopped": False, "already_exited": False, "error": err}
        timeout_ms = max(0, int(wait_seconds * 1000))
        kernel.WaitForSingleObject(handle, timeout_ms)
        stopped = process_exited(pid)
        result = {"pid": pid, "stopped": bool(stopped), "already_exited": False}
        if not stopped:
            result["error"] = "WAIT_TIMEOUT"
        return result
    finally:
        kernel.CloseHandle(handle)


def wait_for_new_process(client, old, *, supervisor=None):
    deadline = monotonic() + 90
    samples = []
    observed = None
    while monotonic() < deadline:
        pid = listener()
        status, body = (None, {})
        if pid and pid != old:
            observed = pid
            status, body = _http_json(client, BASE + "/healthz", timeout=2)
        samples.append({
            "ok": status == 200 and body == {"status": "ok"},
            "status": status, "pid": pid, "old_pid": old,
        })
        result = health_streak(samples)
        if result["ready"] and not process_exited(pid):
            owner = supervisor_for(pid)
            if owner is not None and (supervisor is None or supervisor == owner):
                return result
        sleep(0.4)
    decision = decide_rollback(False, True)
    stop = {"stopped": True, "pid": None, "already_exited": True}
    if observed:
        trip_supervisor_fuse("NEW_PROCESS_NOT_READY", observed)
        stop = stop_unhealthy_process(observed)
    message = ("New supervised 18767 process was not ready; "
               f"decision={decision['action']} ({', '.join(decision['reasons'])})")
    if observed and not stop.get("stopped"):
        message += f"; stop_failed pid={observed} err={stop.get('error')}"
    raise RuntimeError(message)


def check_studio_release(studio, requested=None):
    status = studio.status()
    previous = status["release"]
    selected = requested or previous
    fingerprint = fingerprint_match({**status, "release": selected}, studio.backend_api, studio.backend_commit)
    if fingerprint["ok"]:
        studio.verify(selected, require_compatible=True)
    return fingerprint, selected, previous


def operator_vault_path():
    return Path(ROOT) / "secrets" / "operator-passphrase.dpapi"


def load_operator_token(*, vault_path=None):
    """Decrypt the existing operator vault. Never invent or mint a token."""
    path = Path(vault_path) if vault_path is not None else operator_vault_path()
    try:
        token = protect_operator_value(path.read_text(encoding="ascii"), decrypt=True)
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            "decision=hold (STUDIO_RELEASES_AUTH_REQUIRED)"
        ) from exc
    if not isinstance(token, str) or not token:
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            "decision=hold (STUDIO_RELEASES_AUTH_REQUIRED)"
        )
    return token


def live_release_fingerprint(status_doc, selected):
    """Compare the candidate against the live process's self-reported identity."""
    if not isinstance(status_doc, dict):
        return fingerprint_match(status_doc, None, None)
    return fingerprint_match(
        {**status_doc, "release": selected},
        status_doc.get("backend_api"),
        status_doc.get("backend_commit"),
    )


def recheck_live_fingerprint(client, selected, token, *, base=None):
    """Re-check the candidate against authenticated GET /api/studio/releases.

    This must use the new process's status document, not the restart script's
    in-process Releases() identity. A missing, empty, or invented token is
    refused; no unauthenticated releases endpoint is used.
    """
    if not isinstance(token, str) or not token:
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            "decision=hold (STUDIO_RELEASES_AUTH_REQUIRED)"
        )
    url_base = BASE if base is None else base
    status, body = _http_json(
        client,
        url_base + "/api/studio/releases",
        headers={"Authorization": "Bearer " + token},
    )
    if status in (401, 403):
        code = "STUDIO_RELEASES_AUTH_REQUIRED" if status == 401 else "STUDIO_RELEASES_FORBIDDEN"
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            f"decision=hold ({code})"
        )
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            "decision=hold (STUDIO_RELEASES_UNAVAILABLE)"
        )
    fingerprint = live_release_fingerprint(body, selected)
    if not fingerprint["ok"]:
        decision = decide_rollback(True, False)
        raise RuntimeError(
            "Live fingerprint recheck refused to activate: "
            f"decision={decision['action']} ({', '.join(decision['reasons'])})"
        )
    return fingerprint


def restart(studio_release=None):
    if os.name != "nt":
        raise RuntimeError("18767 scheduled-task restart requires Windows")
    client = build_opener(ProxyHandler({}), NoRedirect())
    old = listener()
    if old is None:
        raise RuntimeError("There is no running 18767 process to drain")
    studio = Releases(STUDIO_ROOT)
    fingerprint, selected, previous = check_studio_release(studio, studio_release)
    inspection = precheck(client, fingerprint=fingerprint)
    if not inspection["ok"]:
        raise RuntimeError("Precheck refused to drain: " + ", ".join(inspection["problems"]))
    method = inspection["shutdown"]["drain_method"]
    token = None
    if method == "authenticated_post":
        vault = ROOT / "secrets/operator-passphrase.dpapi"
        token = protect_operator_value(vault.read_text(encoding="ascii"), decrypt=True)
    if listener() != old:
        raise RuntimeError("18767 listener changed during precheck")
    drain = request_drain(client, token, method, signal_owner=lambda: supervisor_for(old) if listener() == old else None)
    replacement = wait_for_old_process(old)
    supervisor = drain.get("supervisor_pid")
    if replacement is None and supervisor is None:
        exe = Path(os.environ["SystemRoot"]) / "System32/schtasks.exe"
        subprocess.run([str(exe), "/Run", "/TN", TASK], timeout=12, check=True, capture_output=True)
    result = wait_for_new_process(client, old, supervisor=supervisor)
    if token is None:
        token = load_operator_token()
    recheck_live_fingerprint(client, selected, token)
    studio.activate(selected, expected=previous, fenced=True)
    return {
        "old_pid": old, "new_pid": result["pid"], "health_checks": result["streak"],
        "drain_method": drain["method"], "optional_services": inspection["optional_services"],
        "studio_release": selected, "previous_studio_release": previous,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--studio-release", help="Verified staged release to activate after the backend is ready")
    args = parser.parse_args()
    try:
        print(json.dumps(restart(args.studio_release)))
    except (APIError, OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        raise SystemExit(str(error)) from None
