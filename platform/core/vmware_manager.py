"""Use the local PowerShell manager for the explicitly bound VMware clones."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

from .ai_project_memory import contains_secret
from .service import APIError

NAMES = ("VM-vm-alpha", "VM-vm-beta", "VM-vm-gamma")
ZONES = {
    "VM-vm-alpha": "America/New_York",
    "VM-vm-beta": "America/Los_Angeles",
    "VM-vm-gamma": "America/Sao_Paulo",
}
DISPATCH_ID = re.compile(r"[0-9a-f]{32}")
DISPATCH_ROUTE = re.compile(r"dispatch/([0-9a-f]{32})(/logs)?")


class VmwareManager:
    def __init__(self, script, state, *, safety=None):
        self.script = Path(script).resolve(strict=True)
        self.safety = safety
        self.ledger = Path(state) / "vmware-dispatch.sqlite3"
        self.shell = Path(os.environ.get("SystemRoot", r"${WINDIR}")) / "System32/WindowsPowerShell/v1.0/powershell.exe"

    @staticmethod
    def name(body):
        name = body.get("name")
        if name not in NAMES:
            raise APIError(404, "VM_NOT_FOUND")
        return name

    def invoke(self, command, name=None):
        if self.safety is not None and command != "status":
            decision = self.safety.check("vm_snapshot" if command == "revert-proxy" else "vm_power")
            if not decision.allowed:
                raise APIError(403, decision.reason)
        argv = [str(self.shell), "-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                "-File", str(self.script), command]
        if name is not None:
            argv.append(self.name({"name": name}))
        try:
            result = subprocess.run(argv, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
                                    encoding="utf-8", timeout=130, check=False,
                                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            payload = json.loads(result.stdout)
        except subprocess.TimeoutExpired:
            raise APIError(504, "VM_COMMAND_TIMEOUT") from None
        except (OSError, ValueError):
            raise APIError(503, "VM_MANAGER_UNAVAILABLE") from None
        if result.returncode or not isinstance(payload, dict) or payload.get("ok") is not True:
            detail = payload.get("error", "") if isinstance(payload, dict) else ""
            if detail in {"Another VM is running", "All VMs must be off to restore Role-Proxy",
                          "Exactly one Role-Proxy snapshot is required"}:
                raise APIError(409, "VM_MANAGER_ACTION_REJECTED")
            raise APIError(502, "VM_COMMAND_FAILED")
        return payload

    def status(self):
        result = self.invoke("status")
        rows = result.get("vms")
        if (not isinstance(rows, list) or len(rows) != len(NAMES)
                or any(not isinstance(row, dict) or row.get("state") not in {"off", "running"}
                       for row in rows)
                or [row.get("name") for row in rows] != list(NAMES)):
            raise APIError(502, "VM_STATUS_UNREADABLE")
        return result

    def snapshots(self, action, body):
        name = self.name(body)
        if action == "restore":
            if (set(body) != {"name", "snapshot_id", "confirm_vm", "confirmed"}
                    or body["snapshot_id"] != "Role-Proxy" or body["confirm_vm"] != name
                    or body["confirmed"] is not True):
                raise APIError(400, "VM_SNAPSHOT_CONFIRM_REQUIRED")
            self.invoke("revert-proxy", name)
        elif action != "list":
            raise APIError(400, "VM_SNAPSHOT_REQUEST_INVALID")
        row = next(item for item in self.status()["vms"] if item["name"] == name)
        return {"name": name, "powered_off": row["state"] == "off", "restore_only": True,
                "snapshots": [{"id": "Role-Proxy", "name": "Role-Proxy"}] if row.get("proxy_ready") else []}

    def dispatch(self, method, route, body):
        if method == "GET" and route == "dispatch":
            return {"ready": True, "names": list(NAMES), "mode": "staged",
                    "log_path": "/v2/admin/local-vms/dispatch/{request_id}/logs"}
        match = DISPATCH_ROUTE.fullmatch(route)
        if not ((method == "POST" and route == "dispatch") or match):
            raise APIError(404, "NOT_FOUND")
        try:
            with closing(sqlite3.connect(self.ledger)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                db.execute("""CREATE TABLE IF NOT EXISTS requests (
                    id TEXT PRIMARY KEY, vm TEXT NOT NULL, instruction TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS logs (
                    request_id TEXT NOT NULL REFERENCES requests(id), sequence INTEGER NOT NULL,
                    message TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (request_id, sequence)
                )""")
                if route == "dispatch":
                    name = self.name(body)
                    ident = body.get("request_id")
                    instruction = body.get("instruction")
                    if (set(body) != {"name", "request_id", "instruction"} or not isinstance(ident, str)
                            or not DISPATCH_ID.fullmatch(ident) or not isinstance(instruction, str)
                            or not 1 <= len(instruction.strip()) <= 2000 or contains_secret(instruction)):
                        raise APIError(400, "VM_DISPATCH_REQUEST_INVALID")
                    db.execute("INSERT OR IGNORE INTO requests(id,vm,instruction) VALUES (?,?,?)",
                               (ident, name, instruction.strip()))
                    row = db.execute("SELECT * FROM requests WHERE id=?", (ident,)).fetchone()
                    if (row["vm"], row["instruction"]) != (name, instruction.strip()):
                        raise APIError(409, "VM_DISPATCH_ID_CONFLICT")
                    return {"request_id": ident, "name": name, "state": "staged", "created_at": row["created_at"]}
                ident, logs = match.groups()
                row = db.execute("SELECT * FROM requests WHERE id=?", (ident,)).fetchone()
                if row is None:
                    raise APIError(404, "VM_DISPATCH_NOT_FOUND")
                if not logs and method == "GET":
                    return {"request_id": ident, "name": row["vm"], "state": "staged", "created_at": row["created_at"]}
                if logs and method == "GET":
                    rows = db.execute("SELECT sequence,message,created_at FROM logs WHERE request_id=? ORDER BY sequence",
                                      (ident,))
                    return {"request_id": ident, "items": [dict(value) for value in rows]}
                if logs and method == "POST":
                    sequence, message = body.get("sequence"), body.get("message")
                    if (set(body) != {"sequence", "message"} or type(sequence) is not int
                            or not 1 <= sequence <= 1000 or not isinstance(message, str)
                            or not 1 <= len(message.strip()) <= 2000 or contains_secret(message)):
                        raise APIError(400, "VM_DISPATCH_LOG_INVALID")
                    db.execute("INSERT OR IGNORE INTO logs(request_id,sequence,message) VALUES (?,?,?)",
                               (ident, sequence, message.strip()))
                    old = db.execute("SELECT message FROM logs WHERE request_id=? AND sequence=?",
                                     (ident, sequence)).fetchone()
                    if old["message"] != message.strip():
                        raise APIError(409, "VM_DISPATCH_LOG_CONFLICT")
                    return {"request_id": ident, "sequence": sequence, "accepted": True}
        except sqlite3.Error:
            raise APIError(503, "VM_STORAGE_UNAVAILABLE") from None
        raise APIError(404, "NOT_FOUND")
