"""Operator-only host controls. Identity is pinned to UUIDs, never to a display name."""
import ctypes
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import subprocess
from threading import Lock
from uuid import UUID

from .service import APIError

FIRST = "cbec3d0c-336d-484d-95f5-75e26d370a12"
LEGACY = "6ee06447-36b6-4584-91f5-e3f77cde873f"
NAMES = {"1": "VM-vm-beta", "2": "VM-vm-gamma"}
PROJECT = Path(r"${PROJECTS_ROOT}")
VBOX = Path(r"${PROGRAM_FILES}\Oracle\VirtualBox\VBoxManage.exe")
RECEIPT = Path(r"${VM_TOOLS_ROOT}\ready-pair.json")
CONFIG = Path(r"${SECRETS_ROOT}\vm_proxies.json")
_busy = Lock()


def memory_policy(free_gib, *, old_machine_writes_fenced=False):
    if free_gib is None or free_gib < 4:
        return "blocked"
    # A request to pause writes cannot fence an already-open guest file handle.
    if free_gib < 6 or not old_machine_writes_fenced:
        return "serial"
    # 8 GiB for the second guest, with 4 GiB reserved for Windows.
    return "parallel" if free_gib >= 12 else "serial"


def available_gib():
    class Memory(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [
            (name, ctypes.c_uint64) for name in
            ("total", "available", "page_total", "page_free", "virtual", "virtual_free", "extended")
        ]
    m = Memory()
    m.length = ctypes.sizeof(m)
    if os.name == "nt" and ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return m.available / 2**30
    return None


def host_command(*argv):
    try:
        run = subprocess.run([str(VBOX), *argv], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=120 if "savestate" in argv else 6, check=True,
                             encoding="utf-8", errors="replace", creationflags=subprocess.CREATE_NO_WINDOW)
        return run.stdout
    except (OSError, subprocess.SubprocessError):
        raise APIError(503, "VM_HOST_UNAVAILABLE") from None


def registered_id(slot):
    if slot not in NAMES:
        raise APIError(400, "VM_SLOT_INVALID")
    if slot == "1":
        return FIRST
    try:
        value = str(UUID(json.loads(RECEIPT.read_text(encoding="utf-8-sig"))["second_uuid"]))
        if value in {FIRST, LEGACY}:
            raise ValueError()
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        raise APIError(409, "VM_REPLACEMENT_NOT_REGISTERED") from None


def state(slot, run):
    uid = registered_id(slot)
    fields = dict(re.findall(r'^(\w+)="([^"\r\n]*)"\r?$', run("showvminfo", uid, "--machinereadable"), re.M))
    if fields.get("UUID", "").strip("{}").lower() != uid or fields.get("name") != NAMES[slot]:
        raise APIError(409, "VM_IDENTITY_UNCONFIRMED")
    return uid, fields.get("VMState", "unknown")


def endpoint(slot):
    try:
        rec = json.loads(CONFIG.read_text(encoding="utf-8-sig"))[NAMES[slot]]
        addr = ipaddress.ip_address(rec["host"])
        port = rec["port"]
        if not addr.is_global or addr.is_multicast or type(port) is not int or not 0 < port <= 65535:
            raise ValueError()
        return str(addr), port
    except (OSError, ValueError, KeyError, TypeError):
        raise APIError(409, "VM_ENDPOINT_INCOMPLETE") from None


def execute(action, body, run=host_command):
    if not isinstance(body, dict):
        raise APIError(400, "VM_REQUEST_INVALID")
    single = action in {"rest", "probe"}
    if set(body) != ({"slot"} if single else set()) or (single and str(body["slot"]) not in NAMES):
        raise APIError(400, "VM_REQUEST_INVALID")
    if action == "status":
        rows = []
        for slot, name in NAMES.items():
            try:
                _, status = state(slot, run)
            except APIError:
                status = "unknown"
            rows.append({"slot": slot, "name": name, "state": status})
        return {"items": rows, "memory_policy": memory_policy(available_gib())}
    if action == "probe":
        address = endpoint(str(body["slot"]))
        try:
            with socket.create_connection(address, timeout=2):
                pass
            return {"tcp": True}
        except OSError:
            return {"tcp": False}
    if action == "projects":
        if PROJECT.resolve() != PROJECT or not PROJECT.is_dir() or PROJECT.lstat().st_file_attributes & 0x400:
            raise APIError(409, "VM_PROJECT_DIR_UNAVAILABLE")
        os.startfile(str(PROJECT))
        return {"opened": True}
    if action not in {"rest", "rest-all"}:
        raise APIError(404, "NOT_FOUND")
    if not _busy.acquire(blocking=False):
        raise APIError(409, "VM_OPERATION_IN_PROGRESS")
    try:
        targets = [str(body["slot"])] if single else list(NAMES)
        checked = [state(slot, run) for slot in targets]
        if any(status not in {"saved", "poweroff", "running", "paused"} for _, status in checked):
            raise APIError(409, "VM_STATE_UNCONFIRMED")
        for slot, (uid, old) in zip(targets, checked):
            if old in {"running", "paused"}:
                run("controlvm", uid, "savestate")
                if state(slot, run)[1] != "saved":
                    raise APIError(409, "VM_SAVE_UNCONFIRMED")
        return {"machines_at_rest": True, "browser_shutdown_verified": False}
    finally:
        _busy.release()

