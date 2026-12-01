"""V2.4 additive schema 0005 and its pre-change backup.

All V2.4 objects use the ``v24_`` prefix so the V2.3 schema checks (``v23_*``),
the V2.3.1 evidence layer (``v231e_*``) and the V2.3.1 reliability tables
(``v231_*``) stay byte-identical. The step is re-validated on every open:
catalog, ledger checksum, and the actual pre-0005 backup bytes.
"""
from contextlib import closing
import hashlib
import re
import sqlite3
from uuid import uuid4


STEP = "0005"
TABLES = {
    "v24_migration": """CREATE TABLE v24_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL, applied_at REAL NOT NULL)""",
    "v24_subjects": """CREATE TABLE v24_subjects (
        subject_id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL,
        token_sha256 TEXT NOT NULL UNIQUE, scopes TEXT NOT NULL, project_grants TEXT NOT NULL,
        channels TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('active','disabled')),
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v24_agent_profiles": """CREATE TABLE v24_agent_profiles (
        agent_id TEXT PRIMARY KEY REFERENCES v23_agents(agent_id),
        subject_id TEXT NOT NULL REFERENCES v24_subjects(subject_id),
        kind TEXT NOT NULL, provider TEXT NOT NULL, model_id TEXT,
        capabilities TEXT NOT NULL, supported_task_types TEXT NOT NULL,
        project_grants TEXT NOT NULL, status TEXT NOT NULL,
        created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v24_task_links": """CREATE TABLE v24_task_links (
        task_id TEXT PRIMARY KEY REFERENCES v23_workflows(task_id),
        project TEXT NOT NULL, request_key TEXT NOT NULL, fingerprint TEXT NOT NULL,
        source_subject TEXT NOT NULL, channel TEXT NOT NULL, last_state TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 50,
        created_at REAL NOT NULL, updated_at REAL NOT NULL,
        UNIQUE(project, request_key))""",
    "v24_events": """CREATE TABLE v24_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
        project TEXT NOT NULL, task_id TEXT, subject_id TEXT, type TEXT NOT NULL,
        payload TEXT NOT NULL, created_at REAL NOT NULL)""",
    "v24_outbox": """CREATE TABLE v24_outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
        channel TEXT NOT NULL, target TEXT NOT NULL, payload TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('pending','delivered','dead')),
        attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, next_attempt_at REAL NOT NULL,
        created_at REAL NOT NULL, delivered_at REAL)""",
    "v24_workspace_locks": """CREATE TABLE v24_workspace_locks (
        lock_key TEXT PRIMARY KEY, project TEXT NOT NULL, subject_id TEXT NOT NULL,
        attempt_id TEXT, acquired_at REAL NOT NULL, heartbeat_at REAL NOT NULL,
        expires_at REAL NOT NULL, state TEXT NOT NULL CHECK(state IN ('held','released','expired')))""",
    "v24_handoffs": """CREATE TABLE v24_handoffs (
        handoff_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, project TEXT NOT NULL,
        from_subject TEXT NOT NULL, to_subject TEXT NOT NULL, reason TEXT NOT NULL,
        current_commit TEXT, current_attempt_id TEXT, completed_work TEXT NOT NULL,
        pending_work TEXT NOT NULL, modified_files TEXT NOT NULL, test_results TEXT NOT NULL,
        restrictions TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN
            ('offered','accepted','rejected','superseded','blocked')),
        created_at REAL NOT NULL, accepted_at REAL, detail TEXT NOT NULL DEFAULT '')""",
    "v24_models": """CREATE TABLE v24_models (
        model_id TEXT PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('mock','real')), capabilities TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('available','degraded','unavailable')),
        quota_source TEXT NOT NULL CHECK(quota_source IN ('mock','not_configured','measured')),
        remaining_calls INTEGER, priority INTEGER NOT NULL DEFAULT 100,
        cost_per_1k_micros INTEGER, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v24_usage": """CREATE TABLE v24_usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, subject_id TEXT NOT NULL,
        model_id TEXT NOT NULL, provider_request_id TEXT,
        input_tokens INTEGER NOT NULL DEFAULT 0, output_tokens INTEGER NOT NULL DEFAULT 0,
        cost_micros INTEGER NOT NULL DEFAULT 0, currency TEXT NOT NULL DEFAULT 'CNY',
        source TEXT NOT NULL CHECK(source IN ('mock','measured','estimated')),
        created_at REAL NOT NULL, UNIQUE(run_id, model_id, provider_request_id))""",
}
INDEXES = {
    "v24_task_project": "CREATE INDEX v24_task_project ON v24_task_links(project, created_at)",
    "v24_event_task": "CREATE INDEX v24_event_task ON v24_events(task_id, id)",
    "v24_outbox_ready": "CREATE INDEX v24_outbox_ready ON v24_outbox(state, next_attempt_at)",
    "v24_lock_expiry": "CREATE INDEX v24_lock_expiry ON v24_workspace_locks(state, expires_at)",
    "v24_handoff_task": "CREATE INDEX v24_handoff_task ON v24_handoffs(task_id, created_at)",
    "v24_usage_subject": "CREATE INDEX v24_usage_subject ON v24_usage(subject_id, created_at)",
}
DDL = {**TABLES, **INDEXES}
CHECKSUM = hashlib.sha256("\n".join(DDL.values()).encode()).hexdigest()
TRIGGERS = {
    "v24_events_no_update": """CREATE TRIGGER v24_events_no_update
        BEFORE UPDATE ON v24_events BEGIN SELECT RAISE(ABORT,'V24_EVENTS_APPEND_ONLY'); END""",
    "v24_events_no_delete": """CREATE TRIGGER v24_events_no_delete
        BEFORE DELETE ON v24_events BEGIN SELECT RAISE(ABORT,'V24_EVENTS_APPEND_ONLY'); END""",
    "v24_usage_no_update": """CREATE TRIGGER v24_usage_no_update
        BEFORE UPDATE ON v24_usage BEGIN SELECT RAISE(ABORT,'V24_USAGE_APPEND_ONLY'); END""",
    "v24_usage_no_delete": """CREATE TRIGGER v24_usage_no_delete
        BEFORE DELETE ON v24_usage BEGIN SELECT RAISE(ABORT,'V24_USAGE_APPEND_ONLY'); END""",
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
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v24_*'")}


def catalog_matches(objects):
    return objects == expected_objects()


def validate(conn, objects, root=None):
    if not catalog_matches(objects):
        raise ValueError("V24_SCHEMA_MISMATCH")
    rows = conn.execute("SELECT step,checksum,backup_name,backup_sha256 FROM v24_migration").fetchall()
    if (len(rows) != 1 or tuple(rows[0])[:2] != (STEP, CHECKSUM)
            or not re.fullmatch(r"v24-before-[0-9a-f]{32}\.sqlite3", rows[0][2])
            or not re.fullmatch(r"[0-9a-f]{64}", rows[0][3])):
        raise ValueError("V24_MIGRATION_EVIDENCE_INVALID")
    if root is not None:
        backup = root / rows[0][2]
        try:
            digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        except OSError:
            raise ValueError("V24_BACKUP_MISSING") from None
        if digest != rows[0][3]:
            raise ValueError("V24_BACKUP_HASH_MISMATCH")


def ensure(store, now):
    """Apply 0005 once (backup + tables + triggers), or re-verify it."""
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        if objects:
            validate(conn, objects, store.root)
            return {"status": "present"}
        backup = store.root / ("v24-before-" + uuid4().hex + ".sqlite3")
        with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
            if (destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or destination.execute("PRAGMA foreign_key_check").fetchone()):
                raise ValueError("V24_BACKUP_INTEGRITY_FAILED")
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        for sql in ALL_DDL.values():
            conn.execute(sql)
        conn.execute("INSERT INTO v24_migration VALUES (?,?,?,?,?)",
                     (STEP, CHECKSUM, backup.name, digest, now))
        validate(conn, schema_objects(conn), store.root)
    return {"status": "applied"}