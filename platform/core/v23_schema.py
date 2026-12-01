"""Additive schema 0003 and its pre-change SQLite backup."""
from contextlib import closing
import hashlib
import re
import sqlite3
from uuid import uuid4


STEP = "0003"
DDL = {
    "v23_migration": """CREATE TABLE v23_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL, applied_at REAL NOT NULL)""",
    "v23_agents": """CREATE TABLE v23_agents (
        agent_id TEXT PRIMARY KEY, name TEXT NOT NULL, provider TEXT NOT NULL,
        adapter_type TEXT NOT NULL, mode TEXT NOT NULL CHECK(mode IN ('online','offline','disabled')),
        capabilities TEXT NOT NULL, supported_task_types TEXT NOT NULL,
        project_permissions TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)""",
    "v23_workflows": """CREATE TABLE v23_workflows (
        task_id TEXT PRIMARY KEY REFERENCES demo_tasks(task_id), project TEXT NOT NULL,
        request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, title TEXT NOT NULL,
        task_type TEXT NOT NULL, scenario TEXT NOT NULL, state TEXT NOT NULL,
        cycle INTEGER NOT NULL DEFAULT 1, writer_id TEXT REFERENCES v23_agents(agent_id),
        code TEXT, approval_required INTEGER NOT NULL, created_at REAL NOT NULL,
        updated_at REAL NOT NULL, UNIQUE(project, request_key))""",
    "v23_executions": """CREATE TABLE v23_executions (
        id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        agent_id TEXT NOT NULL REFERENCES v23_agents(agent_id),
        phase TEXT NOT NULL CHECK(phase IN ('write','review')), cycle INTEGER NOT NULL,
        attempt INTEGER NOT NULL, state TEXT NOT NULL, started_at REAL NOT NULL,
        deadline REAL NOT NULL, finished_at REAL, output TEXT, error TEXT,
        UNIQUE(task_id, phase, cycle, attempt))""",
    "v23_audit": """CREATE TABLE v23_audit (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, task_id TEXT REFERENCES v23_workflows(task_id),
        actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL)""",
    "v23_one_task": """CREATE UNIQUE INDEX v23_one_task ON v23_executions(task_id)
        WHERE state='running'""",
    "v23_one_agent": """CREATE UNIQUE INDEX v23_one_agent ON v23_executions(agent_id)
        WHERE state='running'""",
    "v23_queue": """CREATE INDEX v23_queue ON v23_workflows(project,state,created_at)""",
}
CHECKSUM = hashlib.sha256("\n".join(DDL.values()).encode()).hexdigest()


def catalog_matches(objects):
    expected = {("index" if " INDEX " in sql else "table", name): " ".join(sql.split())
                for name, sql in DDL.items()}
    return objects == expected


def extension_objects(conn):
    return {(kind, name): " ".join(sql.split())
            for kind, name, sql in conn.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v23_*'")}


def validate(conn, objects):
    if not catalog_matches(objects):
        raise ValueError("V23_SCHEMA_MISMATCH")
    rows = conn.execute("SELECT step,checksum,backup_name,backup_sha256 FROM v23_migration").fetchall()
    if (len(rows) != 1 or tuple(rows[0])[:2] != (STEP, CHECKSUM)
            or not re.fullmatch(r"v23-before-[0-9a-f]{32}\.sqlite3", rows[0][2])
            or not re.fullmatch(r"[0-9a-f]{64}", rows[0][3])):
        raise ValueError("V23_MIGRATION_EVIDENCE_INVALID")


def migrate_extension(store, now):
    """Apply extension 0003, or re-verify it when the database is reopened.

    Returns a health report ``{"status": ..., "checks": {...}}`` where status is
    ``HEALTHY`` or ``DEGRADED``. ``DEGRADED`` means the schema and audit history
    are intact but the pre-0003 backup is missing/unreadable/mismatched; the
    caller keeps the service read-only and nothing is repaired. Fatal states
    raise: ``v231_integrity.IntegrityFailed`` (schema/evidence invalid) and
    ``v231_integrity.RecoveryRequired`` (historical audit evidence altered).
    """
    from . import v231_integrity

    with store.transaction():
        conn = store._conn
        objects = extension_objects(conn)
        if objects:
            if v231_integrity.integrity_objects(conn):
                # Reopen must validate actual backup bytes and audit history,
                # not only compare DDL strings.
                return v231_integrity.evaluate(conn, store.root, strict=True)
            try:
                validate(conn, objects)
            except ValueError as error:
                raise v231_integrity.IntegrityFailed(
                    "V231_INTEGRITY_FAILED:" + str(error)) from error
            # V2.3.0 database: install the evidence layer once. It records the
            # existing backup/manifest; no existing row is rewritten.
            v231_integrity.install(conn, store.root, now, bootstrap=True)
            return v231_integrity.evaluate(conn, store.root)
        if v231_integrity.integrity_objects(conn):
            raise v231_integrity.IntegrityFailed(
                "V231_INTEGRITY_FAILED:EVIDENCE_WITHOUT_0003")
        # The store's write transaction serializes migration and freezes writers.
        # SQLite's online backup reads through a separate connection, including WAL.
        backup = store.root / ("v23-before-" + uuid4().hex + ".sqlite3")
        with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
            if (destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or destination.execute("PRAGMA foreign_key_check").fetchone()):
                raise ValueError("V23_BACKUP_INTEGRITY_FAILED")
        digest = hashlib.sha256()
        with backup.open("rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        for sql in DDL.values():
            conn.execute(sql)
        conn.execute("INSERT INTO v23_migration VALUES (?,?,?,?,?)",
                     (STEP, CHECKSUM, backup.name, digest.hexdigest(), now))
        validate(conn, extension_objects(conn))
        if (conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                or conn.execute("PRAGMA foreign_key_check").fetchone()):
            raise ValueError("V23_MIGRATION_INTEGRITY_FAILED")
        v231_integrity.install(
            conn, store.root, now, bootstrap=False,
            backup_identity=(backup.name, digest.hexdigest(), backup.stat().st_size))
        return v231_integrity.evaluate(conn, store.root)
