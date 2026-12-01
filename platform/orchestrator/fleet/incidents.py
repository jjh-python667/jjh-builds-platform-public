"""Consume validated guest incident envelopes without trusting guest prose."""

import ctypes
import logging
import os
import stat
from collections import deque
from contextlib import ExitStack
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from uuid import uuid4

from orchestrator.core.event_bus import PlatformEvent
from orchestrator.state.event_store import _retry_locked

from .files import atomic_bytes, atomic_json, checked, read_json
from .models import FleetIncident, VM_IDS

logger = logging.getLogger(__name__)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_SCREENSHOT_BYTES = 16 * 1024 * 1024
ARCHIVE_HISTORY = 200
ARCHIVE_ID_CACHE = 4096

DETAILS = {
    "HEARTBEAT_STALE": ("VM_SYS", "CRITICAL", "Guest heartbeat expired", "FENCE_AND_FAILOVER"),
    "MEMORY_CIRCUIT_OPEN": ("VM_SYS", "CRITICAL", "Available memory below 4 GiB", "BLOCK_WAKE"),
    "FLEET_UNAVAILABLE": ("VM_SYS", "CRITICAL", "No eligible standby", "STOP_SWITCHING"),
    "FAILOVER_FAILED": ("VM_SYS", "CRITICAL", "Handoff could not complete", "KEEP_FENCED"),
    "VM_STOPPED": ("VM_SYS", "CRITICAL", "Lease owner stopped unexpectedly", "FENCE_AND_FAILOVER"),
    "POWER_STATE_UNKNOWN": ("VM_SYS", "CRITICAL", "VirtualBox power state could not be confirmed", "BLOCK_WAKE"),
    "SNAPSHOT_PERMISSION": ("VM_SYS", "WARN", "Cold snapshot needs operator action", "SCRIPT_CREATED"),
    "SNAPSHOT_FAILED": ("VM_SYS", "CRITICAL", "Cold snapshot could not complete", "KEEP_FENCED"),
    "CLOCK_ADJUSTED": ("VM_SYS", "WARN", "Guest clock exceeded 30 seconds skew", "CALIBRATED"),
    "MOUNT_UNAVAILABLE": ("VM_SYS", "CRITICAL", "Guest share unavailable after three retries", "FENCE"),
    "TUN_RECOVERED": ("NETWORK", "WARN", "TUN restarted after failed probe", "RESTART_TUN"),
    "RECONCILE_FAILED": ("NETWORK", "CRITICAL", "Guest readiness gate failed", "FENCE"),
    "WARMING_FAILED": ("AUTOMATION", "WARN", "Warming task did not complete", "STOP"),
    "PROVISION_FAILED": ("VM_SYS", "WARN", "Application setup did not complete", "RETRY"),
    "VERIFY_FAILED": ("AUTH", "CRITICAL", "Guest acceptance failed", "QUARANTINE"),
    "AUTH_CHALLENGE": ("AUTH", "CRITICAL", "Account challenge detected", "QUARANTINE"),
    "CLIENT_UPDATE": ("AUTOMATION", "WARN", "Client updating", "SUSPEND"),
    "MANUAL_MODE": ("AUTOMATION", "WARN", "Client requires operator review", "MANUAL"),
    "DISK_CLEANUP": ("VM_SYS", "WARN", "Guest disk below 5 GiB", "PRUNE"),
    "DISPATCH_FAILED": ("AUTOMATION", "CRITICAL", "Dispatch confirmation failed", "FENCE"),
    "REPORT_INVALID": ("VM_SYS", "WARN", "Invalid guest output", "IGNORE"),
}


def incident(vm_id, code, *, screenshot=None, incident_id=None):
    category, severity, message, action = DETAILS[code]
    return FleetIncident(incident_id=incident_id or uuid4().hex, vm_id=vm_id, category=category,
                         severity=severity, code=code, message=message, auto_action_taken=action,
                         screenshot_path=screenshot)


def write_incident(out, event):
    name = f"{event.timestamp:%Y%m%dT%H%M%S%f}_{event.incident_id}.json"
    atomic_json(out / "incidents" / name, event.model_dump(mode="json"))


def _png_file(info):
    return (stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and len(PNG_MAGIC) <= info.st_size <= MAX_SCREENSHOT_BYTES)


def _windows_opened_path(descriptor):
    from ctypes import wintypes
    from msvcrt import get_osfhandle

    final_path = ctypes.windll.kernel32.GetFinalPathNameByHandleW
    final_path.argtypes = (wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD)
    final_path.restype = wintypes.DWORD
    handle = get_osfhandle(descriptor)
    size = final_path(handle, None, 0, 0)
    if not size:
        raise OSError("Cannot identify the opened screenshot")
    result = ctypes.create_unicode_buffer(size)
    length = final_path(handle, result, size, 0)
    if not 0 < length < size:
        raise OSError("Cannot identify the opened screenshot")
    return Path(result.value)


def read_png(path):
    path = checked(path)
    try:
        before = path.lstat()
    except FileNotFoundError:
        return None
    if not _png_file(before):
        return None
    with ExitStack() as stack:
        try:
            if os.name == "nt":
                descriptor = os.open(path, os.O_RDONLY | os.O_BINARY)
            else:
                parent = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY)
                stack.callback(os.close, parent)
                for part in path.parts[1:-1]:
                    parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                    stack.callback(os.close, parent)
                descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:
            return None
        stack.callback(os.close, descriptor)
        opened = os.fstat(descriptor)
        if not _png_file(opened) or not os.path.samestat(before, opened):
            return None
        if os.name == "nt":
            # Resolve the actual open handle before reading, including any parent redirects.
            expected = str(path)
            if expected.startswith("\\\\?\\"):
                pass
            elif expected.startswith("\\\\"):
                expected = "\\\\?\\UNC\\" + expected[2:]
            else:
                expected = "\\\\?\\" + expected
            if _windows_opened_path(descriptor) != Path(expected):
                return None
        with os.fdopen(descriptor, "rb", closefd=False) as image:
            if image.read(len(PNG_MAGIC)) != PNG_MAGIC:
                return None
            rest = image.read(MAX_SCREENSHOT_BYTES + 1 - len(PNG_MAGIC))
            if len(rest) + len(PNG_MAGIC) > MAX_SCREENSHOT_BYTES:
                return None
            return PNG_MAGIC + rest


def _canonical(row):
    category, severity, message, action = DETAILS[row.code]
    return row.model_copy(update={"category": category, "severity": severity,
                                  "message": message, "auto_action_taken": action})


class IncidentArchive:
    def __init__(self, root, shares, bus, notify):
        self.path = checked(root / "logs" / "fleet_incidents.jsonl")
        self.shares = shares
        self.bus = bus
        self.notify = notify
        self._lock = Lock()
        self._latest = {}
        self._history = deque(maxlen=ARCHIVE_HISTORY)
        self._known = {}
        if self.path.exists():
            with self.path.open(encoding="utf-8") as source:
                for line in source:
                    self._remember(FleetIncident.model_validate_json(line))

    def _remember(self, row):
        self._known[row.incident_id] = None
        if len(self._known) > ARCHIVE_ID_CACHE:
            del self._known[next(iter(self._known))]
        if row.code in DETAILS:
            row = _canonical(row).model_copy(update={
                "screenshot_path": row.screenshot_path if row.screenshot_path == row.incident_id + ".png" else None,
            })
            self._history.append(row)
            if row.vm_id not in self._latest or row.timestamp >= self._latest[row.vm_id].timestamp:
                self._latest[row.vm_id] = row

    @property
    def history(self):
        with self._lock:
            return list(self._history)

    def recent(self, limit=40):
        return self.snapshot(limit)[1]

    def snapshot(self, limit=40):
        with self._lock:
            return dict(self._latest), list(self._history)[-limit:] if limit > 0 else []

    def _attachment(self, row):
        attachment = None
        if row.screenshot_path:
            try:
                source = self.shares.area(row.vm_id, "out") / "screenshots" / row.screenshot_path
                data = read_png(source)
                if data is not None:
                    target = self.path.parent / "fleet_screenshots" / (row.incident_id + ".png")
                    atomic_bytes(target, data)
                    attachment = target
            except (ValueError, OSError):
                pass
        return attachment

    def _persist(self, row):
        # Preserve the JSONL format and atomic replacement, streaming prior rows into the new file.
        # The journal is also authoritative for deduplication after an ID leaves the in-memory cache.
        path = checked(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            try:
                if path.exists():
                    with path.open("rb") as source:
                        for line in source:
                            if FleetIncident.model_validate_json(line).incident_id == row.incident_id:
                                return None
                            stream.write(line)
                            if not line.endswith(b"\n"):
                                stream.write(b"\n")
                attachment = self._attachment(row)
                stored = _canonical(row).model_copy(update={"screenshot_path": attachment.name if attachment else None})
                stream.write(stored.model_dump_json().encode("utf-8") + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
                stream.close()
                _retry_locked(temporary.replace, path)
                return stored, attachment
            finally:
                stream.close()
                _retry_locked(temporary.unlink, True)

    def record(self, row):
        if row.code not in DETAILS:
            return False
        with self._lock:
            if row.incident_id in self._known:
                return False
            result = self._persist(row)
            if result is None:
                return False
            row, attachment = result
            self._remember(row)
        self.bus.emit(PlatformEvent("fleet_incident", row.incident_id, node_id=row.vm_id,
                                    worker="fleet", action=row.code, status=row.severity,
                                    payload={"metadata": row.model_dump(mode="json"),
                                             "screenshot_refs": [attachment.name] if attachment else []}))
        if row.severity == "CRITICAL":
            try:
                self.notify(row, attachment)
            except Exception as error:
                logger.warning("Fleet notification unavailable (%s)", type(error).__name__)
        return True

    def consume(self):
        for vm_id in VM_IDS:
            try:
                directory = checked(self.shares.area(vm_id, "out") / "incidents")
            except (OSError, ValueError):
                continue
            for path in sorted(directory.glob("*.json")):
                with self._lock:
                    if path.stem.rsplit("_", 1)[-1] in self._known:
                        continue
                try:
                    raw = FleetIncident.model_validate(read_json(path))
                    if raw.vm_id != vm_id or raw.code not in DETAILS:
                        continue
                    row = incident(vm_id, raw.code, screenshot=raw.screenshot_path,
                                   incident_id=raw.incident_id)
                except (OSError, ValueError):
                    continue
                if self.record(row):
                    yield row
