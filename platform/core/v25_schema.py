"""V2.5/V2.6 additive schema 0006 (projects, budgets, messages, supervisor).

Namespaces ``v25_*`` (management) and ``v26_*`` (24/7 messaging/supervision) are
separate from ``v23_/v231_/v231e_/v24_`` so every earlier migration check keeps
its exact catalog/checksum. Reopen verifies catalog, ledger checksum and the
actual pre-0006 backup bytes; nothing is auto-repaired.
"""
from contextlib import closing
import hashlib
import re
import sqlite3
from uuid import uuid4


STEP = "0006"
TABLES = {
    "v25_migration": """CREATE TABLE v25_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL, applied_at REAL NOT NULL)""",
    "v25_projects": """CREATE TABLE v25_projects (
        project_id TEXT PRIMARY KEY, name TEXT NOT NULL, mode TEXT NOT NULL
        CHECK(mode IN ('active','archived')), description TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v25_project_members": """CREATE TABLE v25_project_members (
        project_id TEXT NOT NULL REFERENCES v25_projects(project_id),
        subject_id TEXT NOT NULL, role TEXT NOT NULL
        CHECK(role IN ('owner','operator','member','viewer')),
        created_at REAL NOT NULL, PRIMARY KEY(project_id, subject_id))""",
    "v25_budgets": """CREATE TABLE v25_budgets (
        project_id TEXT PRIMARY KEY REFERENCES v25_projects(project_id),
        monthly_micros INTEGER NOT NULL DEFAULT 0,
        per_task_micros INTEGER NOT NULL DEFAULT 0,
        spent_micros INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL)""",
    "v26_messages": """CREATE TABLE v26_messages (
        message_id TEXT PRIMARY KEY, dedupe_key TEXT NOT NULL UNIQUE,
        channel TEXT NOT NULL CHECK(channel IN ('qq','bilibili','api')),
        platform_message_id TEXT NOT NULL, sender TEXT NOT NULL, text TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN
            ('received','queued','processing','replied','failed','dead')),
        attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at REAL NOT NULL,
        task_id TEXT, reply_text TEXT, error TEXT,
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v26_send_records": """CREATE TABLE v26_send_records (
        id INTEGER PRIMARY KEY AUTOINCREMENT, message_id TEXT NOT NULL,
        channel TEXT NOT NULL, target TEXT NOT NULL, text TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','sent','failed')),
        attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT,
        created_at REAL NOT NULL, sent_at REAL)""",
    "v26_services": """CREATE TABLE v26_services (
        service_id TEXT PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL,
        dependencies TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN
            ('stopped','starting','running','degraded','failed')),
        pid INTEGER, started_at REAL, heartbeat_at REAL,
        restart_count INTEGER NOT NULL DEFAULT 0, last_error TEXT)""",
    "v26_service_events": """CREATE TABLE v26_service_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, service_id TEXT NOT NULL,
        event TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', at REAL NOT NULL)""",
    "v26_alerts": """CREATE TABLE v26_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT, severity TEXT NOT NULL
        CHECK(severity IN ('info','warning','critical')),
        source TEXT NOT NULL, message TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('open','acked','closed')),
        created_at REAL NOT NULL, acked_at REAL)""",
}
INDEXES = {
    "v25_member_subject": "CREATE INDEX v25_member_subject ON v25_project_members(subject_id)",
    "v26_message_state": "CREATE INDEX v26_message_state ON v26_messages(state, next_attempt_at)",
    "v26_send_message": "CREATE INDEX v26_send_message ON v26_send_records(message_id)",
    "v26_service_events_ix": "CREATE INDEX v26_service_events_ix ON v26_service_events(service_id, id)",
    "v26_alerts_state": "CREATE INDEX v26_alerts_state ON v26_alerts(state, created_at)",
}
DDL = {**TABLES, **INDEXES}
CHECKSUM = hashlib.sha256("\n".join(DDL.values()).encode()).hexdigest()
TRIGGERS = {
    "v26_service_events_append": """CREATE TRIGGER v26_service_events_append
        BEFORE UPDATE ON v26_service_events BEGIN
            SELECT RAISE(ABORT,'V26_SERVICE_EVENTS_APPEND_ONLY'); END""",
}
ALL_DDL = {**DDL, **TRIGGERS}


def _normalized(sql):
    return " ".join(sql.split())


def _kind(sql):
    words = _normalized(sql).split()
    if len(words) > 2 and words[0] == "CREATE" and words[1] == "UNIQUE":
        return words[2].lower()
    return words[1].lower() if len(words) > 1 else "unknown"


def expected_objects():
    return {(_kind(sql), name): _normalized(sql) for name, sql in ALL_DDL.items()}


def schema_objects(conn):
    return {(kind, name): _normalized(sql)
            for kind, name, sql in conn.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v25_*' "
                "OR name GLOB 'v26_*'")}


def validate(conn, objects, root=None):
    if objects != expected_objects():
        raise ValueError("V25_SCHEMA_MISMATCH")
    rows = conn.execute(
        "SELECT step,checksum,backup_name,backup_sha256 FROM v25_migration").fetchall()
    if (len(rows) != 1 or tuple(rows[0])[:2] != (STEP, CHECKSUM)
            or not re.fullmatch(r"v25-before-[0-9a-f]{32}\.sqlite3", rows[0][2])
            or not re.fullmatch(r"[0-9a-f]{64}", rows[0][3])):
        raise ValueError("V25_MIGRATION_EVIDENCE_INVALID")
    if root is not None:
        backup = root / rows[0][2]
        try:
            digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        except OSError:
            raise ValueError("V25_BACKUP_MISSING") from None
        if digest != rows[0][3]:
            raise ValueError("V25_BACKUP_HASH_MISMATCH")


def ensure(store, now):
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        if objects:
            validate(conn, objects, store.root)
            return {"status": "present"}
        backup = store.root / ("v25-before-" + uuid4().hex + ".sqlite3")
        with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
            if (destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or destination.execute("PRAGMA foreign_key_check").fetchone()):
                raise ValueError("V25_BACKUP_INTEGRITY_FAILED")
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        for sql in ALL_DDL.values():
            conn.execute(sql)
        conn.execute("INSERT INTO v25_migration VALUES (?,?,?,?,?)",
                     (STEP, CHECKSUM, backup.name, digest, now))
        validate(conn, schema_objects(conn), store.root)
    return {"status": "applied"}