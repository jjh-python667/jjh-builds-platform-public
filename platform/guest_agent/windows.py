"""Windows integration for an interactive guest account and its local guard."""

import ctypes
from ctypes import wintypes
from datetime import datetime
from io import BytesIO
import ipaddress
from pathlib import Path
import re
import shutil
import subprocess
from time import monotonic, sleep

import httpx

from orchestrator.fleet.files import checked, read_json
from orchestrator.fleet.models import utcnow

HANDOFF_REF = "refs/fleet/handoff"


def run(command, *, timeout=30, cwd=None):
    try:
        result = subprocess.run([str(arg) for arg in command], cwd=cwd, timeout=timeout,
                                stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
                                errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
    except (OSError, subprocess.SubprocessError):
        raise OSError("Local guest operation unavailable") from None
    if result.returncode:
        raise OSError("Local guest operation could not complete")
    return result.stdout


def powershell(script, *args, timeout=30):
    command = "& { " + script + " }"
    for arg in args:
        command += " '" + str(arg).replace("'", "''") + "'"
    return run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command], timeout=timeout)


class ResumeSignal:
    def __init__(self):
        self.epoch = 0
        self.handle = wintypes.HANDLE()

        @ctypes.WINFUNCTYPE(wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p)
        def notify(_context, event, _setting):
            if event in {0x6, 0x7, 0x12}:
                self.epoch += 1
            return 0

        class Parameters(ctypes.Structure):
            _fields_ = [("callback", type(notify)), ("context", ctypes.c_void_p)]

        self.parameters = Parameters(notify, None)
        self.library = ctypes.WinDLL("PowrProf.dll")
        self.library.PowerRegisterSuspendResumeNotification.argtypes = (
            wintypes.DWORD, ctypes.c_void_p, ctypes.POINTER(wintypes.HANDLE))
        status = self.library.PowerRegisterSuspendResumeNotification(
            2, ctypes.byref(self.parameters), ctypes.byref(self.handle))
        if status:
            raise OSError("Power resume subscription failed")

    def close(self):
        self.library.PowerUnregisterSuspendResumeNotification.argtypes = (wintypes.HANDLE,)
        self.library.PowerUnregisterSuspendResumeNotification(self.handle)


class WindowsGuest:
    def __init__(self, config, paths):
        import psutil
        from pywinauto import Desktop

        self.config, self.paths = config, paths
        self.desktop = Desktop(backend="uia")
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.user.GetForegroundWindow.restype = wintypes.HWND
        self.user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        self.user.GetKeyboardLayout.argtypes = (wintypes.DWORD,)
        self.user.GetKeyboardLayout.restype = wintypes.HANDLE
        self.user.LoadKeyboardLayoutW.argtypes = (wintypes.LPCWSTR, wintypes.UINT)
        self.user.LoadKeyboardLayoutW.restype = wintypes.HANDLE
        self.user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        self.client = checked(config["client_exe"])
        self.guard = checked(config["guard_script"])
        self.guard_settings = checked(config["guard_settings"])
        if not self.guard.is_file() or not self.guard_settings.is_file():
            raise ValueError("Guest guard configuration is required")
        guard = read_json(self.guard_settings)
        if (self.client not in {checked(program) for program in guard["account_programs"]}
                or Path(psutil.Process().exe()) not in {checked(program) for program in guard["probe_programs"]}):
            raise ValueError("Guard must cover the client and probe programs")
        self.fence()
        self.port = int(config["clash_controller_port"])
        if not 1024 <= self.port <= 65535:
            raise ValueError("Invalid Clash controller port")
        self.resume = ResumeSignal()

    def power_epoch(self):
        return self.resume.epoch

    def close(self):
        try:
            self.fence()
        finally:
            self.resume.close()

    def _guard(self, action, *args):
        return run(["powershell.exe", "-NoProfile", "-NonInteractive", "-File",
                    self.guard, action, self.guard_settings, *args], timeout=50)

    def fence(self):
        self._probe_ok = False
        self._paused_by_guard = True
        self._guard("fence")

    def clock_skew(self):
        self.host_time = datetime.fromisoformat(read_json(self.paths.lease_directory / "host_clock.json")["utc"])
        return (utcnow() - self.host_time).total_seconds()

    def calibrate_clock(self):
        value = self.host_time.isoformat()
        powershell("param($utc) Set-Date -Date ([DateTimeOffset]::Parse($utc).LocalDateTime) -ErrorAction Stop | Out-Null",
                   value)

    def mounted(self, path):
        try:
            expected = self.config["drive_mounts"].get(path.drive.upper())
            result = run(["net.exe", "use", path.drive], timeout=8).casefold()
            return bool(expected and expected.casefold() in result.split() and checked(path).is_dir())
        except (OSError, ValueError):
            return False

    def reconnect(self, path):
        drive = path.drive.upper()
        share = self.config["drive_mounts"].get(drive)
        if not share or not re.fullmatch(r"\\\\VBoxSvr\\[A-Za-z0-9_-]+", share, re.I):
            return
        try:
            run(["net.exe", "use", drive, share, "/persistent:no"], timeout=8)
        except OSError:
            return

    @staticmethod
    def version(binary):
        values = powershell(
            "param($file) $v=(Get-Item -LiteralPath $file -ErrorAction Stop).VersionInfo; "
            "'{0}.{1}.{2}.{3}' -f $v.FileMajorPart,$v.FileMinorPart,$v.FileBuildPart,$v.FilePrivatePart",
            binary).strip()
        return tuple(map(int, values.split(".")))

    @staticmethod
    def install(installer, args):
        command = ["msiexec.exe", "/i", installer, *args] if installer.suffix.lower() == ".msi" else [installer, *args]
        run(command, timeout=300)

    def _clash(self, path, body):
        key = checked(self.config["clash_secret_file"]).read_text(encoding="utf-8").strip()
        if not key:
            raise ValueError("Local Clash secret is unavailable")
        try:
            with httpx.Client(trust_env=False, timeout=5) as client:
                reply = client.put(f"http://127.0.0.1:{self.port}{path}",
                                   headers={"Authorization": "Bearer " + key}, json=body)
                reply.raise_for_status()
        except httpx.HTTPError:
            raise OSError("Local Clash controller request failed") from None

    def reload_profile(self, profile):
        self._probe_ok = False
        profile = checked(profile)
        self._guard("prepare-tun", profile)
        self._clash("/configs?force=true", {"payload": profile.read_text(encoding="utf-8")})
        self._clash("/proxies/GLOBAL", {"name": "fleet"})

    def restart_tun(self):
        self._probe_ok = False
        self._guard("restart-tun")

    def set_timezone(self, timezone):
        self._probe_ok = False
        windows_zone = self.config["windows_timezones"][timezone]
        run(["tzutil.exe", "/s", windows_zone])

    def probe(self, desired):
        self._probe_ok = False
        node = self.config["nodes"].get(desired.node_label)
        if not node:
            return None
        try:
            network = ipaddress.ip_network(node["expected_network"])
            windows_zone = self.config["windows_timezones"][desired.timezone]
            url = httpx.URL(node["probe_url"])
        except (KeyError, TypeError, ValueError, httpx.InvalidURL):
            raise ValueError("Invalid egress probe configuration") from None
        if url.scheme != "https" or not url.host or url.username or url.password:
            raise ValueError("Invalid HTTPS egress probe")
        try:
            started = monotonic()
            with httpx.Client(trust_env=False, timeout=5, follow_redirects=False) as client:
                reply = client.get(url)
                reply.raise_for_status()
            actual = ipaddress.ip_address(reply.text.strip())
        except (httpx.HTTPError, ValueError):
            raise OSError("Egress probe failed") from None
        result = {"ip": str(actual), "latency_ms": (monotonic() - started) * 1000,
                  "node_matches": actual in network,
                  "timezone_matches": run(["tzutil.exe", "/g"]).strip() == windows_zone}
        self._probe_ok = result["node_matches"] and result["timezone_matches"]
        return result

    def _window(self, handle):
        return self.desktop.window(handle=handle)

    def _client_windows(self, **filters):
        import psutil

        owners = {}
        for window in self.desktop.windows(**filters):
            process_id = window.process_id()
            if process_id not in owners:
                try:
                    owners[process_id] = checked(psutil.Process(process_id).exe()) == self.client
                except (OSError, ValueError, psutil.Error):
                    owners[process_id] = False
            if owners[process_id]:
                yield window

    def target_window(self):
        windows = list(self._client_windows(title_re=self.config["ui"]["window_title"]))
        return windows[0].handle if len(windows) == 1 else None

    def client_state(self):
        import psutil

        markers = tuple(marker.casefold() for marker in self.config["ui"]["challenge_text"])
        for window in self._client_windows():
            visible = [window, *window.descendants(control_type="Text")]
            if any(marker in control.window_text().casefold() for control in visible for marker in markers):
                return "CAPTCHA"
        update_names = {name.casefold().removesuffix(".exe") for name in self.config["update_processes"]}
        if any((item.info["name"] or "").casefold().removesuffix(".exe") in update_names
               for item in psutil.process_iter(["name"])):
            return "UPDATING"
        return "READY" if self.target_window() else "CLOSED"

    def focus_english(self, handle):
        if handle != self.target_window():
            return False
        self._window(handle).set_focus()
        layout = self.user.LoadKeyboardLayoutW("00000409", 0)
        if not layout or not self.user.PostMessageW(handle, 0x0050, 0, layout):
            return False
        deadline = monotonic() + 2
        while monotonic() < deadline:
            if self.focused_english(handle):
                return True
            sleep(0.05)
        return False

    def focused_english(self, handle):
        thread = self.user.GetWindowThreadProcessId(handle, None)
        return (self.user.GetForegroundWindow() == handle
                and (self.user.GetKeyboardLayout(thread) or 0) & 0xffff == 0x0409)

    def launch_client(self):
        if not self._probe_ok:
            raise ValueError("Client launch requires a verified TUN route")
        if self._paused_by_guard:
            try:
                self._guard("allow-client")
            except OSError:
                self._probe_ok = False
                raise
            self._paused_by_guard = False
        if self.target_window() is None:
            subprocess.Popen([str(self.client)], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=subprocess.CREATE_NO_WINDOW)
            deadline = monotonic() + 15
            while not self.target_window() and monotonic() < deadline:
                sleep(0.25)

    def _control(self, handle, name):
        return self._window(handle).child_window(auto_id=self.config["ui"][name])

    def logged_in(self, handle):
        return self.client_state() == "READY" and self._control(handle, "authenticated_id").exists(timeout=1)

    def _send(self, handle, instruction, allowed):
        if (not self._probe_ok or self._paused_by_guard or not allowed()
                or not self.focused_english(handle) or not self.logged_in(handle)):
            return ""
        response = self._control(handle, "response_id")
        before = response.window_text() if response.exists(timeout=0.2) else ""
        self._control(handle, "prompt_id").set_edit_text(instruction)
        if not allowed() or self.client_state() != "READY" or not self.focused_english(handle):
            return ""
        self._control(handle, "send_id").invoke()
        deadline = monotonic() + 20
        while monotonic() < deadline and allowed() and self.client_state() == "READY":
            if response.exists(timeout=0.2) and (after := response.window_text().strip()) and before != after:
                return after
            sleep(0.25)
        return ""

    def submit(self, handle, instruction, *, allowed):
        return bool(self._send(handle, instruction, allowed))

    def acceptance_ping(self, handle):
        reply = self._send(handle, "Reply with the single word OK.", lambda: True)
        return reply.rstrip(".").strip().upper() == "OK"

    def close_clients(self):
        self._guard("close-clients")

    @staticmethod
    def file_busy(path):
        api = ctypes.WinDLL("kernel32", use_last_error=True)
        api.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        api.CreateFileW.restype = wintypes.HANDLE
        api.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = api.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            return True
        api.CloseHandle(handle)
        return False

    @staticmethod
    def archive_handoff(workspace):
        checked(workspace / "HANDOFF.md")
        if run(["git", "ls-files", "--others", "--exclude-standard"], cwd=workspace).strip():
            return False
        sha = run(["git", "stash", "create", "fleet handoff"], cwd=workspace).strip()
        if not sha:
            sha = run(["git", "rev-parse", "HEAD"], cwd=workspace).strip()
        run(["git", "update-ref", HANDOFF_REF, sha], cwd=workspace)
        return True

    @staticmethod
    def read_handoff(workspace):
        try:
            return run(["git", "show", HANDOFF_REF + ":HANDOFF.md"], cwd=workspace)[:8192]
        except OSError:
            return ""

    @staticmethod
    def free_space(path):
        return shutil.disk_usage(path).free

    @staticmethod
    def screenshot():
        from PIL import ImageGrab

        stream = BytesIO()
        ImageGrab.grab(all_screens=True).save(stream, format="PNG")
        return stream.getvalue()

    wait = staticmethod(sleep)
