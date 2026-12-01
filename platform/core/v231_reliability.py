"""V2.3.1 execution fencing, lease and external-side-effect reliability (schema 0004).

Additive only. Every table is prefixed ``v231_`` so the V2.3 schema 0003 catalog
(``v23_*``) and its checksum stay byte-identical. A fencing token is a per-task
monotonic generation allocated at claim time; a result is accepted only when the
attempt still owns the current generation and the lease is still active.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from uuid import uuid4


STEP = "0004"
LEASE_STATES = {"leased", "committed", "failed", "timed_out", "interrupted",
                "cancelled", "superseded", "rejected"}
EFFECT_STATES = {"intended", "applied", "abandoned", "unknown",
                 "confirmed_applied", "confirmed_absent"}
HANDOFF_STATES = {"recorded", "accepted", "rejected", "superseded"}

DDL = {
    "v231_migration": """CREATE TABLE v231_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at REAL NOT NULL)""",
    "v231_task_fence": """CREATE TABLE v231_task_fence (
        task_id TEXT PRIMARY KEY REFERENCES v23_workflows(task_id),
        generation INTEGER NOT NULL DEFAULT 0, current_attempt TEXT, state TEXT NOT NULL,
        blocker TEXT, blocked_from TEXT, updated_at REAL NOT NULL)""",
    "v231_leases": """CREATE TABLE v231_leases (
        attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        agent_id TEXT NOT NULL, phase TEXT NOT NULL CHECK(phase IN ('write','review')),
        cycle INTEGER NOT NULL, attempt INTEGER NOT NULL, generation INTEGER NOT NULL,
        owner_instance TEXT NOT NULL, owner_pid INTEGER NOT NULL,
        deadline REAL NOT NULL, heartbeat_at REAL NOT NULL, renewals INTEGER NOT NULL DEFAULT 0,
        state TEXT NOT NULL CHECK(state IN ('leased','committed','failed','timed_out',
            'interrupted','cancelled','superseded','rejected')),
        error TEXT, created_at REAL NOT NULL, resolved_at REAL,
        UNIQUE(task_id, generation))""",
    "v231_one_lease": """CREATE UNIQUE INDEX v231_one_lease ON v231_leases(task_id)
        WHERE state='leased'""",
    "v231_lease_deadline": """CREATE INDEX v231_lease_deadline ON v231_leases(state, deadline)""",
    "v231_side_effects": """CREATE TABLE v231_side_effects (
        effect_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, task_id TEXT NOT NULL,
        generation INTEGER NOT NULL, effect_key TEXT NOT NULL, kind TEXT NOT NULL,
        idempotent INTEGER NOT NULL, state TEXT NOT NULL CHECK(state IN ('intended','applied',
            'abandoned','unknown','confirmed_applied','confirmed_absent')),
        detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, resolved_at REAL,
        UNIQUE(attempt_id, effect_key))""",
    "v231_effect_key": """CREATE INDEX v231_effect_key
        ON v231_side_effects(task_id, effect_key, state)""",
    "v231_handoffs": """CREATE TABLE v231_handoffs (
        handoff_id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        project TEXT NOT NULL, source_agent TEXT NOT NULL, target_agent TEXT NOT NULL,
        reason TEXT NOT NULL, phase TEXT NOT NULL, cycle INTEGER NOT NULL,
        from_attempt INTEGER, to_attempt INTEGER, state TEXT NOT NULL CHECK(state IN
            ('recorded','accepted','rejected','superseded')),
        detail TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, accepted_at REAL)""",
    "v231_handoff_task": """CREATE INDEX v231_handoff_task ON v231_handoffs(task_id, created_at)""",
}
CHECKSUM = hashlib.sha256("\n".join(DDL.values()).encode()).hexdigest()

# Fencing states for the per-task counter row.
FENCE_IDLE = "idle"
FENCE_LEASED = "leased"
FENCE_TERMINAL = "terminal"
FENCE_RECONCILIATION = "needs_reconciliation"
FENCE_CANCELLED = "cancelled"


def _normalized(sql):
    return " ".join(sql.split())


def _kind(sql):
    return "index" if " INDEX " in " " + _normalized(sql) + " " else "table"


def expected_objects():
    return {(_kind(sql), name): _normalized(sql) for name, sql in DDL.items()}


def schema_objects(conn):
    return {(kind, name): _normalized(sql)
            for kind, name, sql in conn.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v231_*'")}


def validate(conn, objects):
    if objects != expected_objects():
        raise ValueError("V231_SCHEMA_MISMATCH")
    rows = conn.execute("SELECT step,checksum FROM v231_migration").fetchall()
    if len(rows) != 1 or tuple(rows[0]) != (STEP, CHECKSUM):
        raise ValueError("V231_MIGRATION_EVIDENCE_INVALID")


def ensure(store, now):
    """Apply schema 0004 inside the caller's serialized write path."""
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        if objects:
            validate(conn, objects)
            return {"status": "present", "generation": fence_generation(conn, None)}
        for sql in DDL.values():
            conn.execute(sql)
        conn.execute("INSERT INTO v231_migration VALUES (?,?,?)", (STEP, CHECKSUM, now))
        validate(conn, schema_objects(conn))
    return {"status": "applied"}


def tables_present(conn):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v231_leases'").fetchone() is not None


# ---------------------------------------------------------------- fence helper
def fence(conn, task_id):
    return conn.execute("SELECT * FROM v231_task_fence WHERE task_id=?", (task_id,)).fetchone()


def fence_generation(conn, task_id):
    if task_id is None:
        return 0
    row = fence(conn, task_id)
    return 0 if row is None else row["generation"]


def next_generation(conn, task_id, now):
    """Allocate the next fencing token. Caller holds the write transaction."""
    row = fence(conn, task_id)
    if row is None:
        conn.execute(
            """INSERT INTO v231_task_fence(task_id,generation,current_attempt,state,blocker,
               blocked_from,updated_at) VALUES(?,?,?,?,?,?,?)""",
            (task_id, 1, None, FENCE_IDLE, None, None, now))
        return 1
    generation = row["generation"] + 1
    conn.execute("""UPDATE v231_task_fence SET generation=?, current_attempt=NULL,
                 state=?, blocker=NULL, blocked_from=NULL, updated_at=? WHERE task_id=?""",
                 (generation, FENCE_IDLE, now, task_id))
    return generation


def attach_attempt(conn, task_id, attempt_id, now):
    conn.execute("""UPDATE v231_task_fence SET current_attempt=?, state=?, updated_at=?
                 WHERE task_id=?""", (attempt_id, FENCE_LEASED, now, task_id))


def mark_fence(conn, task_id, state, now, blocker=None, blocked_from=None):
    conn.execute("""UPDATE v231_task_fence SET current_attempt=NULL, state=?, blocker=?,
                 blocked_from=?, updated_at=? WHERE task_id=?""",
                 (state, blocker, blocked_from, now, task_id))


# ---------------------------------------------------------------- lease helpers
def lease(conn, attempt_id):
    return conn.execute("SELECT * FROM v231_leases WHERE attempt_id=?", (attempt_id,)).fetchone()


def active_lease(conn, task_id):
    return conn.execute("SELECT * FROM v231_leases WHERE task_id=? AND state='leased'",
                        (task_id,)).fetchone()


def leases(conn, task_id=None):
    if task_id is None:
        return conn.execute("SELECT * FROM v231_leases ORDER BY created_at, rowid").fetchall()
    return conn.execute("SELECT * FROM v231_leases WHERE task_id=? ORDER BY created_at, rowid",
                        (task_id,)).fetchall()


def insert_lease(conn, attempt_id, task_id, agent_id, phase, cycle, attempt, generation,
                 owner_instance, owner_pid, deadline, now):
    conn.execute(
        """INSERT INTO v231_leases(attempt_id,task_id,agent_id,phase,cycle,attempt,generation,
           owner_instance,owner_pid,deadline,heartbeat_at,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (attempt_id, task_id, agent_id, phase, cycle, attempt, generation, owner_instance,
         owner_pid, deadline, now, "leased", now))


def close_lease(conn, attempt_id, state, now, error=None):
    conn.execute("UPDATE v231_leases SET state=?, error=?, resolved_at=? WHERE attempt_id=?",
                 (state, error, now, attempt_id))


def adopt_legacy_lease(conn, row, generation, now):
    """Create lease evidence for a running attempt claimed before schema 0004."""
    conn.execute(
        """INSERT INTO v231_leases(attempt_id,task_id,agent_id,phase,cycle,attempt,generation,
           owner_instance,owner_pid,deadline,heartbeat_at,state,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (row["id"], row["task_id"], row["agent_id"], row["phase"], row["cycle"], row["attempt"],
         generation, "legacy", 0, row["deadline"], row["started_at"], "leased", row["started_at"]))
    return lease(conn, row["id"])


def lease_view(row):
    return {
        "attempt_id": row["attempt_id"], "task_id": row["task_id"], "agent_id": row["agent_id"],
        "phase": row["phase"], "cycle": row["cycle"], "attempt": row["attempt"],
        "generation": row["generation"], "state": row["state"], "deadline": row["deadline"],
        "heartbeat_at": row["heartbeat_at"], "renewals": row["renewals"],
        "owner_pid": row["owner_pid"], "owner_instance": row["owner_instance"],
        "error": row["error"], "started_at": row["created_at"], "finished_at": row["resolved_at"],
    }


# ----------------------------------------------------------- side-effect ledger
def effect(conn, attempt_id, effect_key):
    return conn.execute(
        "SELECT * FROM v231_side_effects WHERE attempt_id=? AND effect_key=?",
        (attempt_id, effect_key)).fetchone()


def task_effects(conn, task_id):
    return conn.execute(
        "SELECT * FROM v231_side_effects WHERE task_id=? ORDER BY created_at, rowid",
        (task_id,)).fetchall()


def effect_view(row):
    return {"effect_id": row["effect_id"], "attempt_id": row["attempt_id"],
            "task_id": row["task_id"], "effect_key": row["effect_key"], "kind": row["kind"],
            "idempotent": bool(row["idempotent"]), "state": row["state"],
            "detail": row["detail"], "created_at": row["created_at"],
            "resolved_at": row["resolved_at"]}


def insert_effect(conn, attempt_id, task_id, generation, effect_key, kind, idempotent,
                  detail, now):
    effect_id = "eff_" + uuid4().hex
    conn.execute(
        """INSERT INTO v231_side_effects(effect_id,attempt_id,task_id,generation,effect_key,
           kind,idempotent,state,detail,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (effect_id, attempt_id, task_id, generation, effect_key, kind,
         1 if idempotent else 0, "intended", detail, now))
    return effect_id


def resolve_effect(conn, effect_id, state, now):
    conn.execute("UPDATE v231_side_effects SET state=?, resolved_at=? WHERE effect_id=?",
                 (state, now, effect_id))


def unresolved_non_idempotent(conn, attempt_id):
    return conn.execute(
        """SELECT * FROM v231_side_effects WHERE attempt_id=? AND idempotent=0
           AND state IN ('intended','unknown') ORDER BY created_at""", (attempt_id,)).fetchall()


# ------------------------------------------------------------------- handoffs
def handoff_view(row):
    return {"handoff_id": row["handoff_id"], "task_id": row["task_id"],
            "project": row["project"], "source_agent": row["source_agent"],
            "target_agent": row["target_agent"], "reason": row["reason"],
            "phase": row["phase"], "cycle": row["cycle"], "from_attempt": row["from_attempt"],
            "to_attempt": row["to_attempt"], "state": row["state"],
            "detail": json.loads(row["detail"]) if row["detail"] else None,
            "created_at": row["created_at"], "accepted_at": row["accepted_at"]}


def task_handoffs(conn, task_id):
    return [handoff_view(row) for row in conn.execute(
        "SELECT * FROM v231_handoffs WHERE task_id=? ORDER BY created_at, rowid", (task_id,))]


def insert_handoff(conn, task_id, project, source_agent, target_agent, reason, phase,
                   cycle, from_attempt, now, detail=None):
    handoff_id = "hnd_" + uuid4().hex
    conn.execute(
        """INSERT INTO v231_handoffs(handoff_id,task_id,project,source_agent,target_agent,
           reason,phase,cycle,from_attempt,to_attempt,state,detail,created_at)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (handoff_id, task_id, project, source_agent, target_agent, reason, phase, cycle,
         from_attempt, None, "recorded",
         json.dumps(detail, sort_keys=True, separators=(",", ":")) if detail else "", now))
    return handoff_id


def accept_handoff(conn, task_id, target_agent, now):
    row = conn.execute(
        """SELECT handoff_id FROM v231_handoffs WHERE task_id=? AND target_agent=?
           AND state='recorded' ORDER BY created_at DESC, rowid DESC LIMIT 1""",
        (task_id, target_agent)).fetchone()
    if row is not None:
        conn.execute("UPDATE v231_handoffs SET state='accepted', accepted_at=? WHERE handoff_id=?",
                     (now, row["handoff_id"]))
        return row["handoff_id"]
    return None


# ------------------------------------------------------------------- liveness
def process_alive(pid):
    """Best-effort liveness for a lease owner. Unknown access is treated as alive."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not handle:
                return ctypes.get_last_error() == 5  # access denied => probably alive
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == 259  # STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except OSError:
            return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class LeaseHandle:
    """Fenced channel handed to one adapter execution.

    The adapter may extend its own lease and declare external effects, but it can
    never submit a result or change task state; only the scheduler resolves the
    attempt, and only while the generation still matches.
    """

    __slots__ = ("orchestrator", "attempt_id", "generation", "agent_id", "task_id", "phase", "cycle")

    def __init__(self, orchestrator, attempt_id, generation, agent_id, task_id, phase, cycle):
        self.orchestrator = orchestrator
        self.attempt_id = attempt_id
        self.generation = generation
        self.agent_id = agent_id
        self.task_id = task_id
        self.phase = phase
        self.cycle = cycle

    def renew(self, extend=None):
        return self.orchestrator.renew_lease(self.attempt_id, self.generation, self.agent_id,
                                             extend=extend)

    def record_effect(self, effect_key, kind, *, idempotent=True, detail=""):
        return self.orchestrator.record_effect(self.attempt_id, self.generation, effect_key,
                                               kind, idempotent=idempotent, detail=detail)

    def confirm_effect(self, effect_key):
        return self.orchestrator.confirm_effect(self.attempt_id, self.generation, effect_key)