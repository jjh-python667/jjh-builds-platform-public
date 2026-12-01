"""Opt-in VirtualBox host integration."""

import ipaddress
import logging
import os
import re
import sqlite3
import subprocess
from pathlib import Path
from threading import Event, Thread
from uuid import UUID

import httpx

from orchestrator.config import load_config
from orchestrator.core.event_bus import platform_bus
from orchestrator.integrations.devpulse_client import available_memory_mb, tls_context

from .controller import FleetController
from .files import atomic_bytes, checked, read_json
from .models import VM_IDS, utcnow

logger = logging.getLogger(__name__)
VBOX = Path(r"${PROGRAM_FILES}\Oracle\VirtualBox\VBoxManage.exe")
SECRETS = Path(r"${SECRETS_ROOT}\vm_fleet.json")


class VBoxFleet:
    def __init__(self, ids, executable=VBOX, *, shares=None, lease_directory=None,
                 protected_paths=()):
        if set(ids) != set(VM_IDS):
            raise ValueError("Exactly three VirtualBox UUIDs are required")
        self.ids = {slot: str(UUID(uid)) for slot, uid in ids.items()}
        if len(set(self.ids.values())) != 3 or any(UUID(uid).int == 0 for uid in self.ids.values()):
            raise ValueError("Each fleet slot requires a different nonzero VirtualBox UUID")
        self.executable = checked(executable)
        self.shares, self.lease_directory = shares, lease_directory
        self.protected_paths = tuple(checked(path) for path in protected_paths)

    def _run(self, vm_id, *args):
        command = [str(self.executable), *(self.ids[vm_id] if arg == "{vm}" else arg for arg in args)]
        try:
            result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding="utf-8", errors="replace", timeout=180,
                                    env={**os.environ, "LC_ALL": "C"},
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            raise OSError("VirtualBox operation unavailable") from None
        if result.returncode:
            if (args[:1] == ("snapshot",) and "list" in args
                    and result.stdout.strip() == "This machine does not have any snapshots"):
                return ""
            if re.search(r"E_ACCESSDENIED|VERR_ACCESS_DENIED|permission denied", result.stderr, re.I):
                raise PermissionError("VirtualBox permission denied")
            raise OSError("VirtualBox operation failed")
        return result.stdout

    def _info(self, vm_id):
        result = self._run(vm_id, "showvminfo", "{vm}", "--machinereadable")
        fields = re.findall(r'^([^=\r\n]+)="((?:\\.|[^"\\\r\n])*)"\r?$', result, re.M)
        return {key: re.sub(r'\\(["\\])', r'\1', value) for key, value in fields}

    def state(self, vm_id):
        info = self._info(vm_id)
        if info.get("UUID", "").strip("{}").lower() != self.ids[vm_id]:
            raise ValueError("VirtualBox identity unconfirmed")
        state = info.get("VMState")
        if state not in {"running", "saved", "poweroff", "paused", "saving", "starting",
                         "restoring", "stopping", "aborted", "aborted-saved", "gurumeditation"}:
            raise ValueError("VirtualBox power state unconfirmed")
        return "poweroff" if state in {"aborted", "aborted-saved"} else state

    def check_shares(self, vm_id):
        if self.shares is None:
            return
        info = self._info(vm_id)
        shares = {}
        fields = re.compile(r"SharedFolderName(Global|Machine|Transient)Mapping(\d+)")
        for key, value in info.items():
            if match := fields.fullmatch(key):
                suffix = "Mapping".join(match.groups())
                path = info.get("SharedFolderPath" + suffix)
                if not path or value in shares:
                    raise ValueError("Unknown VirtualBox share configuration")
                shares[value] = (checked(path), match[1])
        # VBoxManage's machine-readable output has paths, while --details includes access mode.
        details = self._run(vm_id, "showvminfo", "{vm}", "--details")
        access = {}
        for name, path, kind, mode, options in re.findall(
                r"^Name: '([^'\r\n]+)', Host path: '([^\r\n]+)' "
                r"\((global|machine|transient) mapping\), (readonly|writable)([^\r\n]*)",
                details, re.M):
            if name in access:
                raise ValueError("Duplicate VirtualBox share")
            access[name] = (checked(path), kind.title(), mode, options)
        expected = {
            "fleet_in": (self.shares.area(vm_id, "in"), "readonly"),
            "fleet_out": (self.shares.area(vm_id, "out"), "writable"),
            "fleet_lease": (self.lease_directory, "readonly"),
        }
        for name, (path, mode) in expected.items():
            if (shares.get(name) != (path, "Machine") or name not in access
                    or access[name][:3] != (path, "Machine", mode)
                    or "symlink-policy: forbidden" not in access[name][3]):
                raise ValueError("Required isolated VirtualBox share is missing")
        default_secrets = SECRETS.absolute()
        protected_paths = (self.shares.root, self.lease_directory, default_secrets,
                           default_secrets.with_suffix(".lock.db"), *self.protected_paths)
        for name, (path, _) in shares.items():
            if name in expected:
                continue
            for protected in protected_paths:
                if path.is_relative_to(protected) or protected.is_relative_to(path):
                    raise ValueError("Additional VirtualBox share overlaps fleet authority")

    def save(self, vm_id):
        self._run(vm_id, "controlvm", "{vm}", "savestate")

    def start(self, vm_id):
        self.check_shares(vm_id)
        self._run(vm_id, "startvm", "{vm}", "--type", "headless")

    def snapshot(self, vm_id, name):
        self._run(vm_id, "snapshot", "{vm}", "take", name)

    def has_snapshot(self, vm_id, name):
        output = self._run(vm_id, "snapshot", "{vm}", "list", "--machinereadable")
        return name in re.findall(r'^SnapshotName(?:-\d+)*="([^"]+)"\r?$', output, re.M)

    def restore(self, vm_id, name):
        self._run(vm_id, "snapshot", "{vm}", "restore", name)

    def snapshot_script(self, vm_id, name, directory):
        if any(char in str(self.executable) for char in '\"%\r\n') or not re.fullmatch(r"Golden-Verified-[0-9TZ]+", name):
            raise ValueError("Invalid snapshot fallback path")
        executable = str(self.executable)
        uid = self.ids[vm_id]
        content = (f'@echo off\r\nsetlocal DisableDelayedExpansion\r\nchcp 65001 >nul\r\n'
                   f'"{executable}" showvminfo {uid} --machinereadable '
                   f'| findstr /r /c:"^VMState=.saved.$" /c:"^VMState=.poweroff.$" >nul\r\n'
                   f'if errorlevel 1 exit /b 1\r\n'
                   f'"{executable}" snapshot {uid} take {name}\r\nexit /b %errorlevel%\r\n')
        atomic_bytes(directory / f"{vm_id}-{name}.cmd", content.encode("utf-8"))


def proxy_alive(proxy):
    try:
        with httpx.Client(proxy=proxy, trust_env=False, verify=tls_context(), timeout=5,
                          follow_redirects=False) as client:
            response = client.get("https://api.ipify.org")
        response.raise_for_status()
        ipaddress.ip_address(response.text.strip())
        return True
    except (httpx.HTTPError, ValueError, ImportError):
        return False


class FleetRuntime:
    def __init__(self, config_path, *, read_only=False):
        from .files import FleetBus

        path = checked(config_path)
        config = read_json(path)
        if not isinstance(config, dict):
            raise ValueError("Fleet host configuration must be a JSON object")
        heartbeat_timeout = config.get("heartbeat_timeout_s", 30)
        if type(heartbeat_timeout) is not int or heartbeat_timeout <= 0:
            raise ValueError("Fleet heartbeat timeout must be a positive number of seconds")
        root = checked(config["root"])
        lease_directory = checked(config["lease_directory"])
        if root.is_relative_to(lease_directory) or lease_directory.is_relative_to(root):
            raise ValueError("Lease share must be outside the fleet runtime")
        override = os.getenv("JJH_FLEET_SECRETS_PATH") or config.get("secrets_path", str(SECRETS.absolute()))
        if not isinstance(override, str) or not override.strip():
            raise ValueError("Fleet secrets path must be a nonempty string")
        secrets = checked(path.parent / override)
        writer_lock_path = checked(secrets.with_suffix(".lock.db"))
        if path in (secrets, writer_lock_path):
            raise ValueError("Fleet host configuration cannot store runtime credentials or locks")
        if any(candidate.is_relative_to(directory) or directory.is_relative_to(candidate)
               for candidate in (secrets, writer_lock_path) for directory in (root, lease_directory)):
            raise ValueError("Fleet secrets must be outside guest-accessible storage")
        self.poll_interval = 2
        self.stop = Event()
        self.clock_path = lease_directory / "host_clock.json"
        self.writer_lock_path = writer_lock_path
        self.writer_lock = None
        self.read_only = read_only
        shares = FleetBus(root / "vm_bus")
        host = VBoxFleet(config["vm_uuids"], config.get("vboxmanage", VBOX),
                         shares=shares, lease_directory=lease_directory,
                         protected_paths=(secrets, writer_lock_path))
        self.pulse = None
        bus = None
        webhook = ""
        if not read_only:
            settings = load_config(root)
            self.pulse = settings.pulse()
            webhook = os.getenv("JJH_FLEET_WEBHOOK_URL") or str(settings.visual_review_webhook or "")
            bus = platform_bus(root, self.pulse)
        self.controller = FleetController(
            root, secrets, lease_directory, host, bus,
            proxy_probe=proxy_alive, memory=lambda: available_memory_mb() / 1024,
            heartbeat_timeout_s=heartbeat_timeout,
            notify=lambda row, image: self.pulse.notify_with_evidence(
                webhook, {"event": row.code, "target": row.vm_id, "severity": row.severity,
                          "incident_id": row.incident_id, "message": row.message}, image),
        )
        self.controller.read_only = read_only
        self.thread = Thread(target=self._run, name="fleet-control", daemon=True)
        self.clock_thread = Thread(target=self._clock, name="fleet-clock", daemon=True)

    def _clock(self):
        from .files import atomic_json

        while not self.stop.is_set():
            try:
                atomic_json(self.clock_path, {"utc": utcnow().isoformat()})
            except (OSError, ValueError):
                logger.warning("Fleet clock beacon is unavailable")
            self.stop.wait(2)

    def _run(self):
        while not self.stop.is_set():
            try:
                self.controller.poll()
            except (OSError, ValueError, KeyError, TypeError) as error:
                logger.warning("Fleet supervisor could not poll (%s)", type(error).__name__)
            self.stop.wait(self.poll_interval)

    def __enter__(self):
        if self.read_only:
            return self.controller
        if self.writer_lock is not None or self.stop.is_set():
            raise RuntimeError("Fleet runtime can only be entered once")
        try:
            self.writer_lock_path.parent.mkdir(parents=True, exist_ok=True)
            self.writer_lock = sqlite3.connect(checked(self.writer_lock_path), timeout=0)
            self.writer_lock.execute("BEGIN IMMEDIATE")
            for vm_id in VM_IDS:
                self.controller.shares.prepare(vm_id)
                self.controller.host.check_shares(vm_id)
            self.clock_thread.start()
            self.thread.start()
        except BaseException:
            self._close()
            raise
        return self.controller

    def _close(self):
        self.stop.set()
        try:
            for thread in (self.thread, self.clock_thread):
                if thread.is_alive():
                    thread.join()
        finally:
            try:
                if self.pulse is not None:
                    self.pulse.close(timeout=2)
            finally:
                if self.writer_lock is not None:
                    self.writer_lock.close()
                    self.writer_lock = None

    def __exit__(self, *_):
        self._close()
