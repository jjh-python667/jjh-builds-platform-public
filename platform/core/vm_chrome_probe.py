"""Relay fixed Chrome egress probes between Studio and the three VMware clones."""
from contextlib import closing
from datetime import datetime, timezone
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import sqlite3
from threading import Thread
from time import time
from uuid import uuid4

from .service import APIError

PILOT = "VM-vm-alpha"
GUESTS = {
    "VM-vm-alpha": ("PC-vm-alpha", "<REDACTED_IP>", "<REDACTED_IP>"),
    "VM-vm-beta": ("PC-vm-beta", "<REDACTED_IP>", "<REDACTED_IP>"),
    "VM-vm-gamma": ("PC-vm-gamma", "<REDACTED_IP>", "<REDACTED_IP>"),
}
TOKEN = re.compile(r"[0-9a-f]{64}")
IDENT = re.compile(r"[0-9a-f]{32}")
EVENTS = ("claimed", "firewall", "chrome", "ipinfo", "google", "passed", "failed")


class ChromeProbe:
    def __init__(self, config, state, manager):
        config = json.loads(Path(config).read_text(encoding="utf-8"))
        self.address = config["address"]
        self.port = config["port"]
        if self.address != "<REDACTED_IP>" or self.port != 18999:
            raise ValueError("Unexpected VMnet8 relay binding")
        credentials = {PILOT: {"guest": config["guest"], "token": config["token"]}, **config.get("guests", {})}
        self.tokens = {}
        self.by_address = {}
        for name, credential in credentials.items():
            if (name not in GUESTS or credential["guest"] != GUESTS[name][1]
                    or not TOKEN.fullmatch(credential["token"]) or credential["token"] in self.tokens.values()):
                raise ValueError("Invalid VMnet8 guest binding")
            self.tokens[name] = credential["token"]
            self.by_address[credential["guest"]] = name
        self.db_path = Path(state) / "vm-chrome-probe.sqlite3"
        self.manager = manager
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY, state TEXT NOT NULL, created_at TEXT NOT NULL,
                    owner TEXT, deadline REAL NOT NULL, result TEXT
                );
                CREATE TABLE IF NOT EXISTS events (
                    run_id TEXT NOT NULL REFERENCES runs(id), sequence INTEGER NOT NULL,
                    kind TEXT NOT NULL, message TEXT NOT NULL, received_at TEXT NOT NULL,
                    PRIMARY KEY(run_id, sequence)
                );
            """)
            columns = {row[1] for row in db.execute("PRAGMA table_info(runs)")}
            if "vm" not in columns:
                db.execute("ALTER TABLE runs ADD COLUMN vm TEXT NOT NULL DEFAULT 'VM-vm-alpha'")
        self._http = None
        self.last_seen = {}

    @staticmethod
    def timestamp():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    def connect(self):
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return closing(conn)

    def expire(self, db):
        for row in db.execute("SELECT id,vm FROM runs WHERE state IN ('queued','running') AND deadline < ?", (time(),)):
            rowid = row["id"]
            sequence = db.execute("SELECT COALESCE(MAX(sequence),0)+1 FROM events WHERE run_id=?", (rowid,)).fetchone()[0]
            db.execute("INSERT INTO events VALUES (?,?,?,?,?)",
                       (rowid, sequence, "expired", row["vm"] + " receipt timed out", self.timestamp()))
            db.execute("UPDATE runs SET state='expired' WHERE id=?", (rowid,))

    def operator(self, method, body, name=PILOT):
        if method == "POST":
            name = body.get("name")
            if set(body) != {"name"}:
                raise APIError(400, "VM_CHROME_PROBE_TARGET")
        if not isinstance(name, str) or name not in self.tokens:
            raise APIError(400, "VM_CHROME_PROBE_TARGET")
        if method == "POST":
            power = self.manager.status()
            if power["total_running"] != 1 or not any(row["name"] == name and row["state"] == "running"
                                                       for row in power["vms"]):
                raise APIError(409, "VM_CHROME_PROBE_POWER")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db)
            if method == "POST":
                if db.execute("SELECT 1 FROM runs WHERE state IN ('queued','running')").fetchone():
                    raise APIError(409, "VM_CHROME_PROBE_BUSY")
                db.execute("INSERT INTO runs (id,state,created_at,deadline,vm) VALUES (?,'queued',?,?,?)",
                           (uuid4().hex, self.timestamp(), time() + 240, name))
            row = db.execute("SELECT * FROM runs WHERE vm=? ORDER BY rowid DESC LIMIT 1", (name,)).fetchone()
            connected = time() - self.last_seen.get(name, 0) < 15
            if row is None:
                return {"name": name, "worker_connected": connected, "run": None}
            events = db.execute("SELECT sequence,kind,message,received_at FROM events WHERE run_id=? ORDER BY sequence",
                                (row["id"],))
            return {"name": name, "worker_connected": connected,
                    "run": {"id": row["id"], "state": row["state"],
                    "created_at": row["created_at"], "result": json.loads(row["result"]) if row["result"] else None,
                    "events": [dict(event) for event in events]}}

    def claim(self, name, body):
        agent = body.get("agent")
        if (set(body) != {"agent", "computer"} or body["computer"] != GUESTS[name][0]
                or not isinstance(agent, str) or not IDENT.fullmatch(agent)):
            raise APIError(400, "INVALID_GUEST")
        self.last_seen[name] = time()
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db)
            row = db.execute("SELECT id,state,owner FROM runs WHERE vm=? AND state IN ('queued','running')",
                             (name,)).fetchone()
            if row is None or row["state"] == "running" and row["owner"] != agent:
                return {"job": None}
            if row["state"] == "queued":
                db.execute("UPDATE runs SET state='running',owner=?,deadline=? WHERE id=?",
                           (agent, time() + 240, row["id"]))
            return {"job": row["id"]}

    def event(self, name, body):
        run_id, agent, sequence, kind, message = (body.get(key) for key in ("job", "agent", "sequence", "kind", "message"))
        result = body.get("result")
        if (set(body) != {"job", "agent", "sequence", "kind", "message", "result"}
                or not isinstance(run_id, str) or not IDENT.fullmatch(run_id)
                or not isinstance(agent, str) or not IDENT.fullmatch(agent)
                or type(sequence) is not int or not 1 <= sequence <= 20 or kind not in EVENTS
                or not isinstance(message, str) or not 1 <= len(message) <= 300
                or any(not char.isprintable() for char in message)):
            raise APIError(400, "INVALID_EVENT")
        if kind == "passed":
            if (not isinstance(result, dict) or set(result) != {"ip", "city", "region", "country", "ipinfo_http", "google_http"}
                    or result["ip"] != GUESTS[name][2] or result["ipinfo_http"] != 200 or result["google_http"] != 204
                    or not all(isinstance(result[key], str) and 0 < len(result[key]) <= 100
                               for key in ("city", "region", "country"))):
                raise APIError(400, "INVALID_RESULT")
        elif result is not None:
            raise APIError(400, "INVALID_RESULT")
        with self.connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            self.expire(db)
            row = db.execute("SELECT owner,state,result FROM runs WHERE id=? AND vm=?", (run_id, name)).fetchone()
            if row is None or row["owner"] != agent:
                raise APIError(404, "RUN_NOT_FOUND")
            self.last_seen[name] = time()
            old = db.execute("SELECT kind,message FROM events WHERE run_id=? AND sequence=?", (run_id, sequence)).fetchone()
            if old:
                same_result = kind != "passed" or json.loads(row["result"] or "null") == result
                if (old["kind"], old["message"]) == (kind, message) and same_result:
                    return {"accepted": True}
                raise APIError(409, "EVENT_CONFLICT")
            top = db.execute("SELECT COALESCE(MAX(sequence),0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0]
            if row["state"] != "running" or sequence != top + 1:
                raise APIError(409, "EVENT_CONFLICT")
            db.execute("INSERT INTO events VALUES (?,?,?,?,?)", (run_id, sequence, kind, message, self.timestamp()))
            if kind in ("passed", "failed"):
                db.execute("UPDATE runs SET state=?,result=? WHERE id=?",
                           (kind, json.dumps(result, ensure_ascii=False) if result is not None else None, run_id))
            return {"accepted": True}

    def __enter__(self):
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self):
                super().setup()
                self.request.settimeout(7)

            def log_message(self, *args):
                return

            def do_POST(self):
                try:
                    header = self.headers.get_all("X-Probe-Token", [])
                    name = bridge.by_address.get(self.client_address[0])
                    if (name is None or len(header) != 1 or not TOKEN.fullmatch(header[0])
                            or not compare_digest(bridge.tokens[name], header[0])):
                        raise APIError(403, "FORBIDDEN")
                    if self.path not in ("/claim", "/event"):
                        raise APIError(404, "NOT_FOUND")
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 4096:
                        raise ValueError()
                    body = json.loads(self.rfile.read(length).decode("utf-8"))
                    if not isinstance(body, dict):
                        raise ValueError()
                    data = bridge.claim(name, body) if self.path == "/claim" else bridge.event(name, body)
                    status = 200
                except APIError as error:
                    status, data = error.status, {"error": error.code}
                except (ValueError, OSError, UnicodeError):
                    status, data = 400, {"error": "INVALID_REQUEST"}
                except sqlite3.Error:
                    status, data = 503, {"error": "STORAGE_UNAVAILABLE"}
                payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self._http = ThreadingHTTPServer((self.address, self.port), Handler)
        Thread(target=self._http.serve_forever, daemon=True, name="vm-chrome-probe").start()
        return self

    def __exit__(self, *exc):
        if self._http is not None:
            self._http.shutdown()
            self._http.server_close()
