"""V2.3.1 reopen integrity evidence for schema 0003 (evidence step ``0003-e1``).

The 0003 catalog (``v23_*``) is immutable: ``v23_schema.extension_objects()``
uses ``name GLOB 'v23_*'`` and ``catalog_matches()`` compares the catalog
exactly, so every object added here lives in its own ``v231e_*`` namespace and
in its own ledger. Adding evidence therefore cannot make 0003 look invalid.

What this module records
------------------------
* ``v231e_migration`` -- one row per applied evidence step (step, checksum,
  applied_at, detail). A checksum over the exact evidence DDL means a modified
  or missing evidence object is detectable on the next open.
* ``v231e_backup`` -- identity of the pre-0003 SQLite backup: unique id,
  relative path, SHA-256, byte size, step, created_at. It must correspond to
  the authoritative ``v23_migration`` row (``backup_name``/``backup_sha256``)
  and to the actual file on disk.
* ``v231e_audit_manifest`` -- append-only snapshot of every ``v23_audit`` row
  captured when it is inserted (trigger) or backfilled once from a legacy
  V2.3.0 database (origin ``historical``). The manifest stores the full row, so
  a missing/modified audit row is detected byte-exactly and the original
  content stays available as recovery evidence.

What an open verifies (never repairs)
-------------------------------------
* 0003 schema + ``v23_migration`` evidence (delegated to
  :func:`v23_schema.validate`), plus this module's own catalog and ledger.
* Every evidence-table backup: file exists, is a regular readable file,
  SHA-256 and size match the record, the record matches ``v23_migration``, and
  the file is a recoverable SQLite database that predates 0003.
* Every manifest row still exists in ``v23_audit`` with identical content, and
  every ``v23_audit`` row is anchored in the manifest.

Statuses (exact contract)
-------------------------
``HEALTHY``            every check passed.
``DEGRADED``           the database is intact but the backup is missing,
                       unreadable, or does not match its record. The report is
                       returned (no exception); callers keep the service
                       read-only. Nothing is rewritten.
``INTEGRITY_FAILED``   the 0003 catalog/evidence or this evidence layer itself
                       is invalid. Raised.
``RECOVERY_REQUIRED``  a historical audit row disappeared or was modified.
                       Raised; the database is left untouched for evidence
                       preservation and operator recovery.

The module is import-safe for read-only inspection: ``py -3 -m
core.v231_integrity inspect <root>`` prints the JSON report without writing.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from . import v23_schema

try:  # The demo database filename is owned by core.storage; import lazily-safe.
    from .storage import DEMO_DATABASE
except Exception:  # pragma: no cover - storage imports the Worker package.
    DEMO_DATABASE = "v22-mock.sqlite3"

STEP = "0003-e1"
STATUS_HEALTHY = "HEALTHY"
STATUS_DEGRADED = "DEGRADED"
STATUS_INTEGRITY_FAILED = "INTEGRITY_FAILED"
STATUS_RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
STATUSES = (STATUS_HEALTHY, STATUS_DEGRADED, STATUS_INTEGRITY_FAILED,
            STATUS_RECOVERY_REQUIRED)

BACKUP_PATTERN = re.compile(r"v23-before-[0-9a-f]{32}\.sqlite3")
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
MAX_LISTED = 10  # bounded evidence samples in a report


# --------------------------------------------------------------------- errors
class IntegrityFailed(ValueError):
    """0003 catalog/evidence or the V2.3.1 evidence layer is invalid."""

    status = STATUS_INTEGRITY_FAILED

    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


class RecoveryRequired(ValueError):
    """A historical audit row disappeared or changed; stop for recovery."""

    status = STATUS_RECOVERY_REQUIRED

    def __init__(self, message, report=None):
        super().__init__(message)
        self.report = report


# ------------------------------------------------------------------- evidence
TABLES = {
    "v231e_migration": """CREATE TABLE v231e_migration (
        step TEXT PRIMARY KEY, checksum TEXT NOT NULL, applied_at REAL NOT NULL,
        detail TEXT NOT NULL)""",
    "v231e_backup": """CREATE TABLE v231e_backup (
        backup_id TEXT PRIMARY KEY, step TEXT NOT NULL, backup_name TEXT NOT NULL,
        sha256 TEXT NOT NULL, size INTEGER NOT NULL, created_at REAL NOT NULL)""",
    "v231e_audit_manifest": """CREATE TABLE v231e_audit_manifest (
        audit_id INTEGER PRIMARY KEY, project TEXT NOT NULL, task_id TEXT,
        actor TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL, at REAL NOT NULL,
        origin TEXT NOT NULL CHECK(origin IN ('historical','appended')),
        recorded_at REAL NOT NULL)""",
}
TRIGGERS = {
    # Snapshot every appended audit row at insert time. OR IGNORE keeps an id
    # that already has a manifest row (a damaged database or a manual restore)
    # from aborting the audit write; a reused id with different content is still
    # detected as "modified" on the next open.
    "v231e_manifest_append": """CREATE TRIGGER v231e_manifest_append
        AFTER INSERT ON v23_audit BEGIN
            INSERT OR IGNORE INTO v231e_audit_manifest
                (audit_id,project,task_id,actor,event,detail,at,origin,recorded_at)
            VALUES (NEW.id,NEW.project,NEW.task_id,NEW.actor,NEW.event,NEW.detail,NEW.at,
                    'appended',CAST(strftime('%s','now') AS REAL));
        END""",
    # The manifest is append-only: evidence that can be edited is not evidence.
    "v231e_manifest_no_update": """CREATE TRIGGER v231e_manifest_no_update
        BEFORE UPDATE ON v231e_audit_manifest BEGIN
            SELECT RAISE(ABORT,'V231_AUDIT_MANIFEST_IMMUTABLE');
        END""",
    "v231e_manifest_no_delete": """CREATE TRIGGER v231e_manifest_no_delete
        BEFORE DELETE ON v231e_audit_manifest BEGIN
            SELECT RAISE(ABORT,'V231_AUDIT_MANIFEST_IMMUTABLE');
        END""",
}
DDL = {**TABLES, **TRIGGERS}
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


def integrity_objects(conn):
    """All ``v231e_*`` objects currently in the database."""
    return {(kind, name): _normalized(sql) for kind, name, sql in conn.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v231e_*'")}


def catalog_matches(objects):
    return objects == expected_objects()


# ------------------------------------------------------------------ utilities
def _file_sha256(path):
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as reader:
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            digest.update(block)
            size += len(block)
    return digest.hexdigest(), size


def _probe_backup(path):
    """Check one backup file without writing. Returns (ok, code, info)."""
    info = {"path": path.name}
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False, "BACKUP_MISSING", info
    except OSError:
        return False, "BACKUP_UNREADABLE", info
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if (stat.S_ISLNK(metadata.st_mode)
            or (reparse and getattr(metadata, "st_file_attributes", 0) & reparse)
            or not stat.S_ISREG(metadata.st_mode)):
        return False, "BACKUP_NOT_REGULAR", info
    try:
        info["sha256"], info["size"] = _file_sha256(path)
    except OSError:
        return False, "BACKUP_UNREADABLE", info
    return True, None, info


def _probe_backup_content(path):
    """Re-read the backup as a SQLite database: recoverable and pre-0003."""
    connection = None
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            return False, "BACKUP_CONTENT_INVALID"
        if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name GLOB 'v23_*' LIMIT 1").fetchone():
            return False, "BACKUP_CONTAINS_EXTENSION"
    except sqlite3.Error:
        return False, "BACKUP_CONTENT_INVALID"
    finally:
        if connection is not None:
            try:
                connection.close()
            except sqlite3.Error:
                pass
    return True, None


def _open_read_only(db_path):
    """Open a database read-only; returns (connection, access mode)."""
    uri = db_path.resolve().as_uri()
    last_error = None
    for suffix, mode in (("?mode=ro", "read-only"),
                         ("?mode=ro&immutable=1", "read-only-immutable")):
        connection = None
        try:
            connection = sqlite3.connect(uri + suffix, uri=True)
            connection.execute("PRAGMA schema_version").fetchone()
            return connection, mode
        except sqlite3.Error as error:
            last_error = error
            if connection is not None:
                try:
                    connection.close()
                except sqlite3.Error:
                    pass
    raise last_error


# -------------------------------------------------------------------- reports
def _report(status, checks, fatal, recovery, degradations):
    return {"status": status, "step": STEP, "checks": checks,
            "fatal": list(fatal), "recovery": list(recovery),
            "degradations": list(degradations)}


def _decide(fatal, recovery, degradations):
    if fatal:
        return STATUS_INTEGRITY_FAILED
    if recovery:
        return STATUS_RECOVERY_REQUIRED
    if degradations:
        return STATUS_DEGRADED
    return STATUS_HEALTHY


# --------------------------------------------------------------------- checks
def _check_backup(conn, root, migration_row):
    """Verify the pre-0003 backup record and file. Never writes."""
    name, recorded_sha = migration_row[2], migration_row[3]
    checks = {"ok": True, "codes": [], "path": name, "recorded_sha256": recorded_sha,
              "ledger": False}
    problems = checks["codes"]
    if not BACKUP_PATTERN.fullmatch(name or "") or Path(name).name != name:
        problems.append("BACKUP_RECORD_INVALID")
        checks["ok"] = False
        return checks
    rows = conn.execute(
        "SELECT backup_id,backup_name,sha256,size FROM v231e_backup").fetchall()
    ledger_size = None
    if len(rows) > 1:
        problems.append("BACKUP_LEDGER_AMBIGUOUS")
    elif len(rows) == 1:
        backup_id, ledger_name, ledger_sha, ledger_size = rows[0]
        checks["ledger"] = True
        checks["backup_id"] = backup_id
        if ledger_name != name or ledger_sha != recorded_sha:
            problems.append("BACKUP_LEDGER_MISMATCH")
            ledger_size = None
    ok, code, info = _probe_backup(root / name)
    if not ok:
        problems.append(code)
    else:
        checks["sha256"] = info["sha256"]
        checks["size"] = info["size"]
        if ledger_size is not None and info["size"] != ledger_size:
            problems.append("BACKUP_SIZE_MISMATCH")
        if info["sha256"] != recorded_sha:
            problems.append("BACKUP_SHA256_MISMATCH")
        if not problems:
            content_ok, content_code = _probe_backup_content(root / name)
            if not content_ok:
                problems.append(content_code)
    checks["ok"] = not problems
    return checks


def _check_audit(conn):
    """Verify the append-only audit manifest. Never writes."""
    audit_rows = conn.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0]
    manifest_rows = conn.execute("SELECT COUNT(*) FROM v231e_audit_manifest").fetchone()[0]
    missing_total = conn.execute(
        """SELECT COUNT(*) FROM v231e_audit_manifest m
           LEFT JOIN v23_audit a ON a.id=m.audit_id WHERE a.id IS NULL""").fetchone()[0]
    modified_total = conn.execute(
        """SELECT COUNT(*) FROM v231e_audit_manifest m JOIN v23_audit a ON a.id=m.audit_id
           WHERE m.project IS NOT a.project OR m.task_id IS NOT a.task_id
              OR m.actor IS NOT a.actor OR m.event IS NOT a.event
              OR m.detail IS NOT a.detail OR m.at IS NOT a.at""").fetchone()[0]
    unanchored_total = conn.execute(
        """SELECT COUNT(*) FROM v23_audit a
           LEFT JOIN v231e_audit_manifest m ON m.audit_id=a.id
           WHERE m.audit_id IS NULL""").fetchone()[0]
    checks = {"ok": not (missing_total or modified_total or unanchored_total),
              "codes": [], "audit_rows": audit_rows, "manifest_rows": manifest_rows,
              "missing_total": missing_total, "modified_total": modified_total,
              "unanchored_total": unanchored_total, "missing": [], "modified": []}
    if unanchored_total:
        checks["codes"].append("AUDIT_ROW_UNANCHORED")
        checks["unanchored"] = [row[0] for row in conn.execute(
            """SELECT a.id FROM v23_audit a LEFT JOIN v231e_audit_manifest m ON m.audit_id=a.id
               WHERE m.audit_id IS NULL ORDER BY a.id LIMIT ?""", (MAX_LISTED,))]
    if missing_total:
        checks["codes"].append("HISTORICAL_AUDIT_ROW_MISSING")
        sample_ids = [row[0] for row in conn.execute(
            """SELECT m.audit_id FROM v231e_audit_manifest m
               LEFT JOIN v23_audit a ON a.id=m.audit_id WHERE a.id IS NULL
               ORDER BY m.audit_id LIMIT ?""", (MAX_LISTED,))]
        checks["missing"] = _manifest_rows(conn, sample_ids)
    if modified_total:
        checks["codes"].append("HISTORICAL_AUDIT_ROW_MODIFIED")
        sample_ids = [row[0] for row in conn.execute(
            """SELECT m.audit_id FROM v231e_audit_manifest m JOIN v23_audit a ON a.id=m.audit_id
               WHERE m.project IS NOT a.project OR m.task_id IS NOT a.task_id
                  OR m.actor IS NOT a.actor OR m.event IS NOT a.event
                  OR m.detail IS NOT a.detail OR m.at IS NOT a.at
               ORDER BY m.audit_id LIMIT ?""", (MAX_LISTED,))]
        checks["modified"] = _manifest_rows(conn, sample_ids)
    return checks


def _manifest_rows(conn, audit_ids):
    """Full anchored rows for operator recovery; read-only evidence only."""
    if not audit_ids:
        return []
    placeholders = ",".join("?" for _ in audit_ids)
    return [
        {"audit_id": row[0], "project": row[1], "task_id": row[2], "actor": row[3],
         "event": row[4], "detail": row[5], "at": row[6], "origin": row[7],
         "recorded_at": row[8]}
        for row in conn.execute(
            f"""SELECT audit_id,project,task_id,actor,event,detail,at,origin,recorded_at
                FROM v231e_audit_manifest WHERE audit_id IN ({placeholders})
                ORDER BY audit_id""", audit_ids)]


# ------------------------------------------------------------------- evaluate
def evaluate(conn, root, strict=False):
    """Build the reopen health report. With ``strict`` raise on fatal states."""
    checks = {}
    fatal, recovery, degradations = [], [], []
    migration_row = None
    objects = v23_schema.extension_objects(conn)
    installed = integrity_objects(conn)

    # 1. Schema 0003 itself (catalog + migration evidence).
    try:
        if not objects:
            raise ValueError("V23_SCHEMA_NOT_INSTALLED")
        v23_schema.validate(conn, objects)
        migration_row = conn.execute(
            """SELECT step,checksum,backup_name,backup_sha256,applied_at
               FROM v23_migration""").fetchone()
        if migration_row is None:
            raise ValueError("V23_MIGRATION_EVIDENCE_INVALID")
        checks["migration_0003"] = {"ok": True, "objects": len(objects),
                                    "step": migration_row[0],
                                    "checksum": migration_row[1]}
    except (ValueError, sqlite3.Error) as error:
        checks["migration_0003"] = {"ok": False, "code": str(error)}
        fatal.append("MIGRATION_0003_EVIDENCE_INVALID")

    # 2. This evidence layer's own catalog, ledger, then backup and audit.
    if not installed:
        if not strict and objects:
            # A V2.3.0 database is not corrupted; it simply predates the
            # evidence layer. Opening it bootstraps once instead of failing.
            checks["evidence_catalog"] = {"ok": False, "code": "EVIDENCE_NOT_INSTALLED"}
            degradations.append("EVIDENCE_NOT_INSTALLED")
        else:
            checks["evidence_catalog"] = {"ok": False, "code": "EVIDENCE_NOT_INSTALLED"}
            fatal.append("EVIDENCE_NOT_INSTALLED")
    elif not catalog_matches(installed):
        checks["evidence_catalog"] = {"ok": False, "code": "EVIDENCE_CATALOG_MISMATCH",
                                      "objects": sorted(name for _, name in installed)}
        fatal.append("EVIDENCE_CATALOG_MISMATCH")
    else:
        checks["evidence_catalog"] = {"ok": True, "objects": len(installed)}
        try:
            rows = conn.execute(
                "SELECT step,checksum,applied_at FROM v231e_migration").fetchall()
            if len(rows) == 1 and rows[0][0] == STEP and rows[0][1] == CHECKSUM:
                checks["evidence_ledger"] = {"ok": True, "applied_at": rows[0][2]}
            else:
                checks["evidence_ledger"] = {"ok": False, "code": "EVIDENCE_LEDGER_INVALID"}
                fatal.append("EVIDENCE_LEDGER_INVALID")
        except sqlite3.Error as error:
            checks["evidence_ledger"] = {"ok": False, "code": str(error)}
            fatal.append("EVIDENCE_UNREADABLE")
        if migration_row is not None:
            try:
                backup = _check_backup(conn, root, migration_row)
                checks["backup"] = backup
                degradations.extend(backup["codes"])
            except sqlite3.Error as error:
                checks["backup"] = {"ok": False, "code": str(error)}
                fatal.append("EVIDENCE_UNREADABLE")
        try:
            audit = _check_audit(conn)
            checks["audit_manifest"] = audit
            if audit["unanchored_total"]:
                fatal.append("AUDIT_ROW_UNANCHORED")
            if audit["missing_total"] or audit["modified_total"]:
                recovery.append("HISTORICAL_AUDIT_ROW_ALTERED")
        except sqlite3.Error as error:
            checks["audit_manifest"] = {"ok": False, "code": str(error)}
            fatal.append("EVIDENCE_UNREADABLE")

    status = _decide(fatal, recovery, degradations)
    report = _report(status, checks, fatal, recovery, degradations)
    if strict:
        if fatal:
            raise IntegrityFailed("V231_INTEGRITY_FAILED:" + ",".join(fatal), report)
        if recovery:
            raise RecoveryRequired("V231_RECOVERY_REQUIRED:" + ",".join(recovery), report)
    return report


# -------------------------------------------------------------------- install
def _insert_backup(conn, name, sha256, size, now):
    if not BACKUP_PATTERN.fullmatch(name or "") or not SHA256_PATTERN.fullmatch(sha256 or ""):
        raise IntegrityFailed("V231_INTEGRITY_FAILED:BACKUP_RECORD_INVALID")
    if not isinstance(size, int) or size < 0:
        raise IntegrityFailed("V231_INTEGRITY_FAILED:BACKUP_RECORD_INVALID")
    backup_id = "bkp_" + uuid4().hex
    conn.execute(
        """INSERT INTO v231e_backup(backup_id,step,backup_name,sha256,size,created_at)
           VALUES(?,?,?,?,?,?)""",
        (backup_id, STEP, name, sha256, size, now))
    return backup_id


def _record_existing_backup(conn, root, now):
    """Record a legacy backup only when it is readable and matches 0003."""
    row = conn.execute(
        "SELECT backup_name,backup_sha256 FROM v23_migration").fetchone()
    if row is None:
        return None
    name, recorded_sha = row[0], row[1]
    ok, _, info = _probe_backup(root / name)
    if not ok or info.get("sha256") != recorded_sha:
        return None
    return _insert_backup(conn, name, info["sha256"], info["size"], now)


def install(conn, root, now, *, bootstrap=False, backup_identity=None):
    """Install the evidence layer once inside the caller's write transaction.

    ``backup_identity`` is ``(name, sha256, size)`` when the caller just created
    and hashed the backup; otherwise (legacy V2.3.0 upgrade) the existing backup
    file is probed and recorded only if it is readable and matches 0003. The
    database and its audit rows are never rewritten: existing audit rows are
    backfilled into the manifest as ``historical`` evidence once.
    """
    if integrity_objects(conn):
        raise IntegrityFailed("V231_INTEGRITY_FAILED:EVIDENCE_ALREADY_INSTALLED")
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='v23_audit'"
                    ).fetchone() is None:
        raise IntegrityFailed("V231_INTEGRITY_FAILED:EVIDENCE_WITHOUT_0003")
    for sql in TABLES.values():
        conn.execute(sql)
    before = conn.total_changes
    conn.execute(
        """INSERT INTO v231e_audit_manifest
               (audit_id,project,task_id,actor,event,detail,at,origin,recorded_at)
           SELECT id,project,task_id,actor,event,detail,at,'historical',?
           FROM v23_audit ORDER BY id""", (now,))
    backfilled = conn.total_changes - before
    for sql in TRIGGERS.values():
        conn.execute(sql)
    if backup_identity is not None:
        name, sha256, size = backup_identity
        backup_id = _insert_backup(conn, name, sha256, size, now)
    else:
        backup_id = _record_existing_backup(conn, root, now)
    detail = {"bootstrap": bool(bootstrap), "audit_backfilled": backfilled,
              "backup_recorded": backup_id is not None}
    if backup_id is not None:
        detail["backup_id"] = backup_id
    conn.execute("INSERT INTO v231e_migration VALUES (?,?,?,?)",
                 (STEP, CHECKSUM, now,
                  json.dumps(detail, sort_keys=True, separators=(",", ":"))))
    if not catalog_matches(integrity_objects(conn)):
        raise IntegrityFailed("V231_INTEGRITY_FAILED:EVIDENCE_INSTALL_FAILED")
    return detail


# --------------------------------------------------------------- read-only CLI
def inspect_root(root):
    """Read-only JSON report for ``root`` (the directory holding the database)."""
    root = Path(root)
    db = root / DEMO_DATABASE
    if not db.is_file():
        report = _report(STATUS_DEGRADED,
                         {"database": {"ok": False, "code": "DATABASE_MISSING"}},
                         [], [], ["DATABASE_MISSING"])
        report["root"] = str(root)
        return report
    try:
        connection, access = _open_read_only(db)
    except sqlite3.Error:
        report = _report(STATUS_DEGRADED,
                         {"database": {"ok": False, "code": "DATABASE_UNREADABLE"}},
                         [], [], ["DATABASE_UNREADABLE"])
        report["root"] = str(root)
        return report
    try:
        with closing(connection):
            report = evaluate(connection, root, strict=False)
    except sqlite3.Error:
        report = _report(STATUS_DEGRADED,
                         {"database": {"ok": False, "code": "DATABASE_UNREADABLE"}},
                         [], [], ["DATABASE_UNREADABLE"])
    report["root"] = str(root)
    report["database"] = {"path": str(db), "access": access}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="py -3 -m core.v231_integrity",
        description="Read-only V2.3.1 migration integrity inspection (never writes).")
    commands = parser.add_subparsers(dest="command", required=True)
    inspect = commands.add_parser("inspect", help="print the JSON health report for one database root")
    inspect.add_argument("root", type=Path, help="directory containing " + DEMO_DATABASE)
    args = parser.parse_args(argv)
    report = inspect_root(args.root)
    print(json.dumps(report, indent=2))
    return 0 if report["status"] in (STATUS_HEALTHY, STATUS_DEGRADED) else 2


if __name__ == "__main__":
    raise SystemExit(main())