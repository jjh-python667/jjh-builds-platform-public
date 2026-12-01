"""Scoped VMware Tools health probe. The guest secret travels through stdin, never argv."""
from contextlib import suppress
import ctypes as C
from hashlib import sha256
import ipaddress
import json
import os
from pathlib import Path, PureWindowsPath
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from uuid import uuid4

from .quota_probes import safe_timestamp
from .service import APIError

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "windows_guest_health.ps1"
POWERSHELL = r"${WINDIR}\System32\WindowsPowerShell\v1.0\powershell.exe"
HOST = re.compile(r"[a-zA-Z0-9.:\[\]-]{1,253}")
VIX_INTERACTIVE_LOGIN = 0x08
VIX_DESKTOP_NOT_PRESENT = 3034
GUEST_CLOCK_TOLERANCE_MS = 120_000


def probe_hash():
    return sha256(SCRIPT.read_bytes()).hexdigest()


def parse_receipt(raw, nonce, version):
    if len(raw) > 8192:
        raise ValueError("Invalid receipt size")
    doc = json.loads(raw)
    observed = safe_timestamp(doc.get("observed_at")) if isinstance(doc, dict) else None
    if not observed or doc.get("nonce") != nonce or doc.get("version") != version:
        raise ValueError("Receipt identity mismatch")
    out = {"observed_at": observed.isoformat(), "version": version,
           "browser_profiles": {}, "dns_consistency": "unknown", "clock_offset_ms": None}
    for key in ("bound", "wininet"):
        sample = doc.get(key)
        if not isinstance(sample, dict):
            raise ValueError("Missing egress sample")
        status = sample.get("status")
        if status not in ("REAL", "UNCONFIGURED", "CURL_UNAVAILABLE", "HTTP_429", "PROXY_REQUEST_FAILED",
                          "GUEST_NOT_READY"):
            raise ValueError("Invalid egress status")
        row = {"status": status}
        if status == "REAL":
            row["exit_ip"] = str(ipaddress.ip_address(sample["exit_ip"]))
            if not 0 <= (latency := sample["rtt_ms"]) <= 8000 or type(latency) is not int:
                raise ValueError("Invalid egress latency")
            row["rtt_ms"] = latency
            offset = sample.get("http_clock_offset_ms")
            if type(offset) is int and abs(offset) < 7 * 86400 * 1000:
                row["http_clock_offset_ms"] = offset
        out[key] = row
    for key in ("chrome", "edge"):
        profile = doc.get(key)
        if not isinstance(profile, dict) or profile.get("status") not in (
                "REAL", "UNCONFIGURED", "PROFILE_UNREADABLE"):
            raise ValueError("Invalid profile evidence")
        count = profile.get("profiles")
        if count is not None and (type(count) is not int or not 0 <= count <= 10000):
            raise ValueError("Invalid profile count")
        row = {"status": profile["status"], "profiles": count, "account_status": "unknown"}
        for field in ("readable", "cached_account_profiles"):
            value = profile.get(field)
            if type(value) is int and count is not None and 0 <= value <= count:
                row[field] = value
        if profile.get("local_state") in {"READABLE", "UNREADABLE"}:
            row["local_state"] = profile["local_state"]
        out["browser_profiles"][key] = row
    close_status = doc.get("browser_close")
    if close_status in ("WINDOWS_CLOSED", "NO_WINDOWS_OBSERVED", "INTERACTIVE_SESSION_UNAVAILABLE", "CLOSE_NOT_CONFIRMED"):
        out["browser_close"] = close_status
    out["winhttp"] = "QUERY_OK" if doc.get("winhttp") == "QUERY_OK" else "QUERY_FAILED"
    out["guest_egress_verified"] = out["bound"]["status"] == "REAL"
    if doc.get("guest_readiness") in {"READY", "GUEST_NOT_READY"}:
        out["guest_readiness"] = doc["guest_readiness"]
    if doc.get("antigravity") in ("CLI_PRESENT", "CLI_NOT_DISCOVERED", "UNVERIFIED"):
        out["antigravity"] = doc["antigravity"]
    out["clock_offset_ms"] = out["bound"].get("http_clock_offset_ms")
    offset = doc["bound"].get("http_clock_offset_ms") if out["guest_egress_verified"] else None
    out["clock_drift"] = abs(offset) > GUEST_CLOCK_TOLERANCE_MS if type(offset) is int else None
    out["proxy_match"] = (out["bound"]["exit_ip"] == out["wininet"]["exit_ip"]
                          if "exit_ip" in out["bound"] and "exit_ip" in out["wininet"] else None)
    out["risk"] = "HTTP_429" if any(out[k]["status"] == "HTTP_429" for k in ("bound", "wininet")) else None
    return out


class GuestAPI:
    """Bounded jobs using the public VMware VIX ABI."""
    def __init__(self, dll):
        self.host = self.vm = 0
        with os.add_dll_directory(str(Path(dll).parent)):
            self.lib = C.CDLL(dll)
        self.lib.VixJob_Wait.restype = C.c_uint64
        self.lib.VixJob_CheckCompletion.restype = C.c_uint64

    def job(self, function, args, deadline, prop=0, result=None):
        handle = getattr(self.lib, function)(*args)
        if not handle:
            raise GuestError(function, 0)
        try:
            complete = C.c_byte(0)
            while monotonic() < deadline:
                error = self.lib.VixJob_CheckCompletion(handle, C.byref(complete))
                if error:
                    raise GuestError(function, error)
                if complete.value:
                    values = (prop, C.byref(result), 0) if prop else (0,)
                    error = self.lib.VixJob_Wait(handle, *values)
                    if error:
                        raise GuestError(function, error)
                    return result.value if result is not None else None
                sleep(.05)
            raise GuestError(function, -1)
        finally:
            self.lib.Vix_ReleaseHandle(handle)

    def connect(self, vmx, pair, deadline):
        null = C.c_void_p()
        self.host = self.job("VixHost_Connect", (-1, 3, null, 0, null, null, 0, 0, null, null),
                             deadline, 3010, C.c_int())
        self.vm = self.job("VixHost_OpenVM", (self.host, vmx.encode(), 0, 0, null, null),
                           deadline, 3010, C.c_int())
        delay = 0.25
        while True:
            try:
                self.call("LoginInGuest", deadline, pair["username"].encode("utf-8"), pair["password"].encode("utf-8"),
                          VIX_INTERACTIVE_LOGIN)
                return
            except GuestError as error:
                remaining = deadline - monotonic()
                if error.code != VIX_DESKTOP_NOT_PRESENT or remaining <= 0:
                    raise
                sleep(min(delay, remaining))
                delay = min(delay * 2, 3)

    def call(self, action, deadline, *args, prop=0, result=None):
        return self.job("VixVM_" + action, (self.vm, *args, C.c_void_p(), C.c_void_p()),
                        deadline, prop, result)

    def paths(self, nonce, deadline):
        value = C.c_void_p()
        ptr = self.call("ReadVariable", deadline, 3, b"TEMP", 0, prop=3056, result=value)
        if not ptr:
            raise ValueError("Missing guest temp directory")
        try:
            path = C.string_at(ptr).decode()
        finally:
            self.lib.Vix_FreeBuffer(C.c_void_p(ptr))
        directory = PureWindowsPath(path)
        if (not directory.is_absolute() or not re.fullmatch(r"[A-Za-z]:\\[A-Za-z0-9 _\\.()-]+", path)
                or ".." in directory.parts):
            raise ValueError("Invalid guest temp directory")
        return [str(directory / ("jjh-health-" + nonce + ext)) for ext in (".ps1", ".json")]

    def close(self):
        if self.vm:
            self.lib.Vix_ReleaseHandle(self.vm)
        if self.host:
            self.lib.VixHost_Disconnect(self.host)


class GuestError(Exception):
    def __init__(self, action, code):
        self.code = code if code < 0 else code & 0xFFFF
        self.category = ("GUEST_NOT_READY" if self.code == VIX_DESKTOP_NOT_PRESENT else
                         "VM_GUEST_LOGIN_FAILED" if action == "VixVM_LoginInGuest"
                         else "VM_GUEST_TIMEOUT" if code == -1 else "VM_GUEST_OPERATION_FAILED")
        self.timed_out = code == -1


def run_probe(api, vmx, pair, endpoint, timeout, phase=lambda _name: None):
    host, port = endpoint
    if not HOST.fullmatch(host) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid proxy endpoint")
    nonce, version = uuid4().hex, probe_hash()
    deadline = monotonic() + timeout
    paths = ()
    cleanup = None
    receipt = None
    code = "VM_GUEST_RECEIPT_INVALID"
    may_still_write = False
    with TemporaryDirectory(prefix="jjh-health-") as temp:
        result = Path(temp) / "receipt.json"
        try:
            api.connect(vmx, pair, deadline)
            paths = api.paths(nonce, deadline)
            script, guest_result = (path.encode() for path in paths)
            api.call("CopyFileFromHostToGuest", deadline, os.fsencode(SCRIPT), script, 0, 0)
            args = subprocess.list2cmdline(["-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                            "-File", paths[0], "-Nonce", nonce, "-Version", version,
                                            "-ProxyHost", "127.0.0.1", "-ProxyPort", str(port), "-ResultPath", paths[1],
                                            "-RequireDesktop", "-RequestBrowserClose"])
            may_still_write = True
            rc = api.call("RunProgramInGuest", deadline, POWERSHELL.encode(), args.encode(), 0, 0,
                          prop=3018, result=C.c_int())
            may_still_write = False
            if rc != 0:
                raise GuestError("Exit", rc)
            phase("COLLECTING")
            api.call("CopyFileFromGuestToHost", deadline, guest_result, os.fsencode(result), 0, 0)
            with result.open("rb") as reader:
                receipt = parse_receipt(reader.read(8193), nonce, version)
            if receipt["risk"]:
                code = "RISK_PAUSED"
            elif receipt.get("guest_readiness") == "GUEST_NOT_READY":
                code = "GUEST_NOT_READY"
            elif receipt.get("browser_close") in {"INTERACTIVE_SESSION_UNAVAILABLE", "CLOSE_NOT_CONFIRMED"}:
                code = "VM_BROWSER_CLOSE_UNCONFIRMED"
            elif receipt["clock_drift"]:
                code = "VM_GUEST_CLOCK_DRIFT"
            else:
                code = "PROBE_PASSED" if receipt["guest_egress_verified"] else "VM_GUEST_EGRESS_FAILED"
        except GuestError as exc:
            code = exc.category
        except (OSError, ValueError, TypeError, KeyError):
            code = "VM_GUEST_RECEIPT_INVALID"
        finally:
            if paths:
                cleanup = not may_still_write
                until = monotonic() + 8
                for path in paths:
                    encoded = path.encode()
                    with suppress(GuestError):
                        api.call("DeleteFileInGuest", until, encoded)
                    try:
                        absent = not api.call("FileExistsInGuest", until, encoded, prop=3011, result=C.c_byte())
                        cleanup = bool(cleanup and absent)
                    except GuestError:
                        cleanup = False
            api.close()
    if cleanup is False and code == "PROBE_PASSED":
        code = "VM_GUEST_CLEANUP_UNVERIFIED"
    return {"code": code, "cleanup_verified": cleanup, "evidence": receipt}


def invoke(dll, vmx, pair, endpoint, timeout):
    timeout = max(1, int(timeout))
    request = json.dumps({"vmx": str(vmx), "pair": pair, "endpoint": endpoint, "timeout": timeout})
    try:
        result = subprocess.run([sys.executable, "-B", "-m", "core.vm_guest_health", str(dll)], input=request,
                                encoding="utf-8", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                shell=False, timeout=timeout + 10,
                                cwd=SCRIPT.parent.parent, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise APIError(502, "VM_GUEST_WORKER_FAILED")
        receipt = json.loads(result.stdout)
        if not isinstance(receipt, dict):
            raise ValueError
        return receipt
    except subprocess.TimeoutExpired:
        return {"code": "VM_GUEST_TIMEOUT", "cleanup_verified": False, "evidence": None}
    except (ValueError, OSError):
        raise APIError(502, "VM_GUEST_WORKER_FAILED") from None


if __name__ == "__main__":
    try:
        print(json.dumps(run_probe(GuestAPI(sys.argv[1]), **json.load(sys.stdin)), ensure_ascii=True))
    except Exception:
        sys.exit(1)
