"""V2.6.1 schema 0007: external-send attempt ledger for uncertain delivery.

Additive only (``v27_*`` namespace). Reopen verifies catalog + ledger + backup.
"""
from contextlib import closing
import hashlib
import re
import sqlite3
from uuid import uuid4


STEP = "0007"
TABLES = {
    "v27_migration": """CREATE TABLE v27_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL, applied_at REAL NOT NULL)""",
    "v27_send_attempts": """CREATE TABLE v27_send_attempts (
        attempt_id TEXT PRIMARY KEY, send_id INTEGER NOT NULL,
        attempt_no INTEGER NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
        outcome TEXT NOT NULL CHECK(outcome IN ('sent','failed','unknown')),
        error TEXT, at REAL NOT NULL, UNIQUE(send_id, attempt_no))""",
}
INDEXES = {
    "v27_attempt_send": "CREATE INDEX v27_attempt_send ON v27_send_attempts(send_id, attempt_no)",
}
DDL = {**TABLES, **INDEXES}
CHECKSUM = hashlib.sha256("\n".join(DDL.values()).encode()).hexdigest()


def _normalized(sql):
    return " ".join(sql.split())


def _kind(sql):
    words = _normalized(sql).split()
    if len(words) > 2 and words[0] == "CREATE" and words[1] == "UNIQUE":
        return words[2].lower()
    return words[1].lower() if len(words) > 1 else "unknown"


def expected_objects():
    return {(_kind(sql), name): _normalized(sql) for name, sql in DDL.items()}


def schema_objects(conn):
    return {(kind, name): _normalized(sql)
            for kind, name, sql in conn.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v27_*'")}


def validate(conn, objects, root=None):
    if objects != expected_objects():
        raise ValueError("V27_SCHEMA_MISMATCH")
    rows = conn.execute(
        "SELECT step,checksum,backup_name,backup_sha256 FROM v27_migration").fetchall()
    if (len(rows) != 1 or tuple(rows[0])[:2] != (STEP, CHECKSUM)
            or not re.fullmatch(r"v27-before-[0-9a-f]{32}\.sqlite3", rows[0][2])
            or not re.fullmatch(r"[0-9a-f]{64}", rows[0][3])):
        raise ValueError("V27_MIGRATION_EVIDENCE_INVALID")
    if root is not None:
        backup = root / rows[0][2]
        try:
            digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        except OSError:
            raise ValueError("V27_BACKUP_MISSING") from None
        if digest != rows[0][3]:
            raise ValueError("V27_BACKUP_HASH_MISMATCH")


def ensure(store, now):
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        if objects:
            validate(conn, objects, store.root)
            return {"status": "present"}
        backup = store.root / ("v27-before-" + uuid4().hex + ".sqlite3")
        with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(backup)) as destination:
            source.backup(destination)
            if (destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
                    or destination.execute("PRAGMA foreign_key_check").fetchone()):
                raise ValueError("V27_BACKUP_INTEGRITY_FAILED")
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()
        for sql in DDL.values():
            conn.execute(sql)
        conn.execute("INSERT INTO v27_migration VALUES (?,?,?,?,?)",
                     (STEP, CHECKSUM, backup.name, digest, now))
        validate(conn, schema_objects(conn), store.root)
    return {"status": "applied"}