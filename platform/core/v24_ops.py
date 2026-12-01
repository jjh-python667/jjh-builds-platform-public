"""V2.4 W8 ops readiness helpers: health, recovery, backup/restore, preflight.

Safety boundaries
-----------------
* Nothing here touches QQ, Bilibili, GrokBot, the network, or any production
  directory. Channel connectivity is reported as a **MOCK/BLOCKED contract**,
  never as a live connection.
* ``health_report`` / ``monitor_snapshot`` / ``preflight`` are read-only.
* ``recover_after_restart`` only runs the platform's own idempotent recovery.
* ``backup_database`` / ``restore_database`` / ``rotate_logs`` only write to
  explicit temp/backup paths supplied by the caller; they never guess a
  production location and never overwrite an existing backup with different
  bytes.
* ``restore_database`` also re-materialises the recorded pre-migration evidence
  backups (``v23-before-*.sqlite3`` from schema 0003 / the V2.3.1 ledger and
  ``v24-before-*.sqlite3`` from schema 0005) next to the restored database,
  because ``PlatformV24`` refuses to open a database whose migration evidence
  chain is missing or hash-mismatched. When an evidence file cannot be found or
  verified the restore is reported as ``status="DEGRADED"`` /
  ``restore_ready=False`` with explicit recovery steps instead of a silent
  DB-only success.
* SQLite handles are always closed before returning so Windows temp cleanup
  and later file moves are not blocked by open handles.
"""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import sys
from time import time
from uuid import uuid4

from . import v231_integrity, v24_schema, v25_schema, v26_1_schema, v40_schema
from .storage import DEMO_DATABASE


MIGRATION_BACKUP_NAME = re.compile(r"v24-before-[0-9a-f]{32}\.sqlite3")
EVIDENCE_NAME = {
    "v23": re.compile(r"v23-before-[0-9a-f]{32}\.sqlite3"),
    "v24": MIGRATION_BACKUP_NAME,
    "v25": re.compile(r"v25-before-[0-9a-f]{32}\.sqlite3"),
    "v27": re.compile(r"v27-before-[0-9a-f]{32}\.sqlite3"),
    "v40": re.compile(r"v40-(?:0009-|0010-)?before-[0-9a-f]{32}\.sqlite3"),
}
EVIDENCE_KIND_BY_PREFIX = {"v23-": "v23", "v24-": "v24", "v25-": "v25",
                           "v27-": "v27", "v40-": "v40"}
CHANNEL_REASON_QQ = ("MOCK transport only: no QQ credential/authorization in this "
                     "stage, real delivery BLOCKED")
CHANNEL_REASON_BILI = ("MOCK transport only: no Bilibili credential/authorization in "
                       "this stage, real delivery BLOCKED")


class OpsError(ValueError):
    """Stable machine-readable ops failure (mirrors ``APIError`` style)."""

    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


# ------------------------------------------------------------------ helpers
def _readonly_connection(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _size(path):
    try:
        return Path(path).stat().st_size
    except OSError:
        return None


def _maybe_free(path):
    try:
        return shutil.disk_usage(str(path)).free
    except OSError:
        return None


def _database_path(state_dir, db_name=None):
    root = Path(state_dir)
    if db_name is not None:
        candidate = root / db_name
        if not candidate.is_file():
            raise OpsError("DATABASE_NOT_FOUND", str(candidate))
        return candidate
    preferred = root / DEMO_DATABASE
    if preferred.is_file():
        return preferred
    candidates = sorted(path for path in root.glob("*.sqlite3")
                        if path.is_file() and not path.is_symlink())
    if len(candidates) != 1:
        raise OpsError("DATABASE_NOT_FOUND",
                       "expected %s or exactly one *.sqlite3 in %s"
                       % (DEMO_DATABASE, root))
    return candidates[0]


def _migration_row(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v24_migration ORDER BY applied_at "
            "DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _schema_value(conn):
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    except sqlite3.Error:
        return None
    return None if row is None else row[0]


def _v23_migration_row(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v23_migration ORDER BY applied_at "
            "DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _v27_migration_row(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v27_migration ORDER BY applied_at "
            "DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _v40_migration_rows(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v40_migration "
            "ORDER BY applied_at ASC, step ASC"
        ).fetchall()
    except sqlite3.Error:
        return []


def _v40_migration_row(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v40_migration ORDER BY applied_at "
            "DESC, step DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _v25_migration_row(conn):
    try:
        return conn.execute(
            "SELECT step,backup_name,backup_sha256 FROM v25_migration ORDER BY applied_at "
            "DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None


def _v25_migration_row_with_path(path):
    try:
        with closing(_readonly_connection(path)) as conn:
            return _v25_migration_row(conn)
    except sqlite3.Error:
        return None


def _v40_migration_row_with_path(path):
    try:
        with closing(_readonly_connection(path)) as conn:
            return _v40_migration_row(conn)
    except sqlite3.Error:
        return None


def _v27_migration_row_with_path(path):
    try:
        with closing(_readonly_connection(path)) as conn:
            return _v27_migration_row(conn)
    except sqlite3.Error:
        return None


def _required_evidence(conn):
    """Every pre-migration backup file the database needs in order to reopen.

    ``PlatformV24`` opens through both migration layers: schema 0003
    (``v23-before-*``) and schema 0005 (``v24-before-*``). The V2.3.1 evidence
    ledger (``v231e_backup``) may record the 0003 backup too, so all distinct
    names are collected and de-duplicated.
    """
    required = []

    def add(name, sha, origin, size=None):
        if not name:
            return
        name = str(name)
        for item in required:
            if item["name"] == name:
                if item["sha256"] is None and sha:
                    item["sha256"] = str(sha)
                if item["size"] is None and size is not None:
                    item["size"] = int(size)
                if origin not in item["origins"]:
                    item["origins"].append(origin)
                return
        required.append({"name": name,
                         "sha256": None if sha is None else str(sha),
                         "size": None if size is None else int(size),
                         "origins": [origin]})

    v24 = _migration_row(conn)
    if v24 is not None:
        add(v24[1], v24[2], "v24_migration")
    v25 = _v25_migration_row(conn)
    if v25 is not None:
        add(v25[1], v25[2], "v25_migration")
    v27 = _v27_migration_row(conn)
    if v27 is not None:
        add(v27[1], v27[2], "v27_migration")
    for v40 in _v40_migration_rows(conn):
        add(v40[1], v40[2], "v40_migration")
    v23 = _v23_migration_row(conn)
    if v23 is not None:
        add(v23[1], v23[2], "v23_migration")
    try:
        rows = conn.execute("SELECT backup_name,sha256,size FROM v231e_backup").fetchall()
    except sqlite3.Error:
        rows = []
    for row in rows:
        add(row[0], row[1], "v231e_backup", row[2])
    return required


def _restore_evidence(destination, required, source_dirs):
    """Copy and verify each required pre-migration backup into ``destination``."""
    blocks = []
    for item in required:
        name = item["name"]
        kind = next((value for prefix, value in EVIDENCE_KIND_BY_PREFIX.items()
                     if name.startswith(prefix)), None)
        block = {"name": name, "kind": kind, "origins": list(item["origins"]),
                 "sha256": item["sha256"], "recorded_size": item["size"],
                 "source": None, "destination": None, "restored": None,
                 "verified": None, "size_bytes": None, "error": None}
        if not EVIDENCE_NAME[kind].fullmatch(name):
            block.update(restored=False, verified=False, error="EVIDENCE_NAME_INVALID")
            blocks.append(block)
            continue
        found = None
        for directory in source_dirs:
            candidate = Path(directory) / name
            if candidate.is_file() and not candidate.is_symlink():
                found = candidate
                break
        if found is None:
            block.update(restored=False, verified=False, error="SOURCE_EVIDENCE_MISSING")
            blocks.append(block)
            continue
        block["source"] = str(found)
        actual = _sha256_file(found)
        if item["sha256"] is not None and actual != item["sha256"]:
            block.update(restored=False, verified=False,
                         error="SOURCE_EVIDENCE_HASH_MISMATCH", actual_sha256=actual)
            blocks.append(block)
            continue
        target = destination / name
        try:
            shutil.copyfile(found, target)
        except OSError as error:
            block.update(restored=False, verified=False, error="EVIDENCE_COPY_FAILED",
                         detail=str(error))
            blocks.append(block)
            continue
        copied = _sha256_file(target)
        source_size = _size(found)
        copied_size = _size(target)
        mismatch = (not copied_size or copied_size != source_size
                    or (item["sha256"] is not None and copied != item["sha256"])
                    or (item["size"] is not None and copied_size != item["size"]))
        if mismatch:
            target.unlink(missing_ok=True)
            block.update(restored=False, verified=False,
                         error="EVIDENCE_COPY_MISMATCH", actual_sha256=copied)
        else:
            block.update(restored=True, verified=True,
                         destination=str(target), size_bytes=copied_size)
        blocks.append(block)
    return blocks


# ------------------------------------------------------------------ health
def _snapshot_counts(platform_v24):
    with platform_v24.transaction() as conn:
        outbox = dict(conn.execute(
            "SELECT state,COUNT(*) FROM v24_outbox GROUP BY state").fetchall())
        locks = dict(conn.execute(
            "SELECT state,COUNT(*) FROM v24_workspace_locks GROUP BY state").fetchall())
        leases = dict(conn.execute(
            "SELECT state,COUNT(*) FROM v231_leases GROUP BY state").fetchall())
        stale = conn.execute(
            "SELECT COUNT(*) FROM v231_leases WHERE state='leased' AND deadline<=?",
            (platform_v24.clock(),)).fetchone()[0]
        stale_locks = conn.execute(
            "SELECT COUNT(*) FROM v24_workspace_locks WHERE state='held' AND expires_at<=?",
            (platform_v24.clock(),)).fetchone()[0]
        return {
            "locks_held": locks.get("held", 0),
            "locks_expired": locks.get("expired", 0),
            "locks_stale": stale_locks,
            "locks_released": locks.get("released", 0),
            "outbox_pending": outbox.get("pending", 0),
            "outbox_delivered": outbox.get("delivered", 0),
            "outbox_dead": outbox.get("dead", 0),
            "leases_active": leases.get("leased", 0),
            "stale_leases": stale,
        }


def health_report(platform_v24, token=None):
    """Merge gateway health with DB/WAL size, outbox, locks, leases and backup."""
    if token is not None:
        platform_v24._admin(token, "admin.read")
    gateway = platform_v24.health()
    store = platform_v24.store
    with platform_v24.transaction() as conn:
        counts = _snapshot_counts(platform_v24)
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        except sqlite3.Error:
            integrity = "error"
        try:
            page_count = conn.execute("PRAGMA page_count").fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        except sqlite3.Error:
            page_count = page_size = None
        migration = _migration_row(conn)
    db_path = Path(store.db_path)
    backup = {"present": False, "name": None, "sha256": None,
              "size_bytes": None, "hash_matches": None}
    if migration is not None:
        backup_path = Path(store.root) / migration[1]
        backup["name"] = migration[1]
        backup["sha256"] = migration[2]
        backup["present"] = backup_path.is_file()
        if backup["present"]:
            backup["size_bytes"] = _size(backup_path)
            backup["hash_matches"] = _sha256_file(backup_path) == migration[2]
    issues = []
    if integrity != "ok":
        issues.append({"code": "SQLITE_INTEGRITY", "detail": integrity})
    if counts["outbox_dead"]:
        issues.append({"code": "OUTBOX_DEAD", "count": counts["outbox_dead"]})
    if counts["stale_leases"]:
        issues.append({"code": "STALE_LEASES", "count": counts["stale_leases"]})
    if counts["locks_stale"]:
        # Only a lock that is *still held* past its expiry is an incident; rows
        # already expired by recovery are history, not an ongoing degradation.
        issues.append({"code": "LOCKS_EXPIRED", "count": counts["locks_stale"]})
    if migration is not None and not backup["present"]:
        issues.append({"code": "MIGRATION_BACKUP_MISSING", "name": backup["name"]})
    if backup["present"] and backup["hash_matches"] is False:
        issues.append({"code": "MIGRATION_BACKUP_HASH_MISMATCH",
                       "name": backup["name"]})
    status = "HEALTHY" if gateway["status"] == "HEALTHY" and not issues else "DEGRADED"
    return {
        "status": status,
        "issues": issues,
        "gateway": gateway,
        "database": {
            "path": str(db_path),
            "size_bytes": _size(db_path),
            "wal_size_bytes": _size(Path(str(db_path) + "-wal")),
            "shm_size_bytes": _size(Path(str(db_path) + "-shm")),
            "page_count": page_count,
            "page_size": page_size,
            "integrity": integrity,
        },
        "outbox": {"pending": counts["outbox_pending"],
                   "delivered": counts["outbox_delivered"],
                   "dead": counts["outbox_dead"]},
        "locks": {"held": counts["locks_held"],
                  "stale": counts["locks_stale"],
                  "expired": counts["locks_expired"],
                  "released": counts["locks_released"]},
        "leases": {"active": counts["leases_active"],
                   "stale": counts["stale_leases"]},
        "backup": backup,
        "mock_execution": True,
        "real_channels": "BLOCKED",
        "checked_at": platform_v24.clock(),
    }


# --------------------------------------------------------------- recovery
def recover_after_restart(platform_v24, token=None):
    """Run idempotent gateway recovery and report what was restored."""
    if token is not None:
        platform_v24._admin(token, "admin.write")
    before = _snapshot_counts(platform_v24)
    platform_v24.recover()
    after = _snapshot_counts(platform_v24)
    with platform_v24.transaction() as conn:
        row = conn.execute(
            "SELECT payload,created_at FROM v24_events WHERE type='system.recovered' "
            "ORDER BY id DESC LIMIT 1").fetchone()
    event = None
    if row is not None:
        event = {"payload": json.loads(row["payload"]), "created_at": row["created_at"]}
    payload = (event or {}).get("payload") or {}
    return {
        "recovered": True,
        "mock_execution": True,
        "real_channels": "BLOCKED",
        "before": before,
        "after": after,
        "expired_locks": payload.get("expired_locks", 0),
        "orphan_locks_released": payload.get("orphan_locks", 0),
        "stale_leases": after["stale_leases"],
        "outbox_pending": after["outbox_pending"],
        "recovered_event": event,
        "checked_at": platform_v24.clock(),
    }


# ---------------------------------------------------------- backup/restore
def backup_database(state_dir, dest_path, db_name=None):
    """SQLite online backup + integrity/foreign-key check + sha256 manifest.

    If ``dest_path`` already exists with identical bytes the call is a no-op
    (``reused: True``); if it exists with different bytes it refuses instead of
    overwriting.

    The manifest names every pre-migration evidence backup (``v23-before-*`` for
    schema 0003 / the V2.3.1 ledger and ``v24-before-*`` for schema 0005) and says
    whether each was present in the source. A deployable backup bundle must carry
    the database plus those evidence files; ``restore_database`` copies them
    automatically when it can find them.
    """
    source = _database_path(state_dir, db_name)
    destination = Path(dest_path)
    if destination.exists():
        if not destination.is_file():
            raise OpsError("BACKUP_DEST_NOT_FILE", str(destination))
        if destination.resolve() == source.resolve():
            raise OpsError("BACKUP_DEST_IS_SOURCE", str(destination))
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.parent / ("." + destination.name + "." + uuid4().hex + ".tmp")
    try:
        with closing(sqlite3.connect(str(source), timeout=15)) as source_conn, \
                closing(sqlite3.connect(str(temporary))) as target_conn:
            source_conn.backup(target_conn)
            target_conn.execute("PRAGMA foreign_keys = ON")
            integrity = target_conn.execute("PRAGMA integrity_check").fetchone()[0]
            violations = target_conn.execute("PRAGMA foreign_key_check").fetchall()
            migration = _migration_row(target_conn)
            required_evidence = _required_evidence(target_conn)
            schema_version = _schema_value(target_conn)
        if integrity != "ok" or violations:
            raise OpsError("BACKUP_INTEGRITY_FAILED",
                           {"integrity": integrity, "violations": len(violations)})
        digest = _sha256_file(temporary)
        size_bytes = _size(temporary)
        evidence = {"name": None, "sha256": None, "present_in_source": None}
        if migration is not None:
            evidence = {
                "name": migration[1], "sha256": migration[2],
                "present_in_source": (Path(source).parent / migration[1]).is_file(),
            }
        evidence_files = [{
            "name": item["name"], "sha256": item["sha256"], "size": item["size"],
            "origins": item["origins"],
            "present_in_source": (Path(source).parent / item["name"]).is_file(),
        } for item in required_evidence]
        if destination.exists():
            if _sha256_file(destination) != digest:
                raise OpsError("BACKUP_DEST_EXISTS", str(destination))
            temporary.unlink()
            return {
                "backup": str(destination), "source": str(source),
                "sha256": digest, "size_bytes": size_bytes,
                "integrity": "ok", "foreign_key_violations": 0,
                "schema_version": schema_version,
                "v24_schema_step": None if migration is None else migration[0],
                "migration_backup": evidence, "evidence_files": evidence_files,
                "created_at": time(), "reused": True, "mock_execution": True,
            }
        os.replace(temporary, destination)
        return {
            "backup": str(destination), "source": str(source),
            "sha256": digest, "size_bytes": size_bytes,
            "integrity": "ok", "foreign_key_violations": 0,
            "schema_version": schema_version,
            "v24_schema_step": None if migration is None else migration[0],
            "migration_backup": evidence, "evidence_files": evidence_files,
            "created_at": time(), "reused": False, "mock_execution": True,
        }
    finally:
        if temporary.exists():
            try:
                temporary.unlink()
            except OSError:
                pass


def restore_database(backup_path, dest_dir, db_name=DEMO_DATABASE,
                     expected_sha256=None, source_state_dir=None):
    """Restore a verified backup into an *empty* destination directory.

    Besides the database, every pre-migration evidence backup the database needs
    is copied next to the restored database and checked against the recorded
    size/sha256:

    * ``v24-before-*.sqlite3`` recorded in ``v24_migration`` (schema 0005), and
    * ``v23-before-*.sqlite3`` recorded in ``v23_migration`` /
      ``v231e_backup`` (schema 0003 + the V2.3.1 evidence ledger).

    ``PlatformV24`` opens through both layers, so a database-only restore is not
    deployable. ``source_state_dir`` (the original state root) is where the
    evidence files are looked up; it defaults to the backup file's parent
    directory. Missing or mismatched evidence does **not** raise: the database
    is still restored, but the result is ``status="DEGRADED"`` /
    ``restore_ready=False`` / ``migration_backup_restored=False`` and carries
    explicit ``recovery_steps``.
    """
    if Path(db_name).name != db_name:
        raise OpsError("INVALID_DB_NAME", str(db_name))
    backup = Path(backup_path)
    if not backup.is_file():
        raise OpsError("BACKUP_NOT_FOUND", str(backup))
    digest = _sha256_file(backup)
    if expected_sha256 is not None and expected_sha256 != digest:
        raise OpsError("BACKUP_HASH_MISMATCH",
                       {"expected": expected_sha256, "actual": digest})
    try:
        with closing(_readonly_connection(backup)) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            migration = _migration_row(conn)
            required_evidence = _required_evidence(conn)
            schema_version = _schema_value(conn)
            project_row = conn.execute(
                "SELECT project,format FROM demo_project WHERE singleton=1").fetchone()
    except sqlite3.Error as error:
        raise OpsError("BACKUP_INTEGRITY_FAILED", str(error)) from None
    if integrity != "ok" or violations:
        raise OpsError("BACKUP_INTEGRITY_FAILED",
                       {"integrity": integrity, "violations": len(violations)})
    destination = Path(dest_dir)
    if destination.exists():
        if not destination.is_dir():
            raise OpsError("RESTORE_DEST_NOT_DIRECTORY", str(destination))
        if any(destination.iterdir()):
            raise OpsError("RESTORE_DEST_NOT_EMPTY", str(destination))
    else:
        destination.mkdir(parents=True)
    target = destination / db_name
    shutil.copyfile(backup, target)

    def cleanup():
        for child in destination.iterdir():
            if child.is_file():
                try:
                    child.unlink()
                except OSError:
                    pass

    try:
        with closing(_readonly_connection(target)) as conn:
            restored_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            restored_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            restored_migration = _migration_row(conn)
            restored_schema = _schema_value(conn)
            restored_project = conn.execute(
                "SELECT project,format FROM demo_project WHERE singleton=1").fetchone()
            models = conn.execute("SELECT COUNT(*) FROM v24_models").fetchone()[0]
            backups = conn.execute(
                "SELECT backup_name FROM v24_migration ORDER BY applied_at DESC "
                "LIMIT 1").fetchone()
    except sqlite3.Error as error:
        cleanup()
        raise OpsError("RESTORE_VERIFICATION_FAILED", str(error)) from None
    verification = {
        "integrity": restored_integrity,
        "foreign_key_violations": len(restored_violations),
        "project": None if restored_project is None else restored_project[0],
        "format": None if restored_project is None else restored_project[1],
        "schema_version": restored_schema,
        "v24_schema_step": None if restored_migration is None else restored_migration[0],
        "models": models,
        "migration_backup_name": None if backups is None else backups[0],
    }
    if (restored_integrity != "ok" or restored_violations
            or verification["project"] != (None if project_row is None else project_row[0])):
        cleanup()
        raise OpsError("RESTORE_VERIFICATION_FAILED", verification)

    # ---- migration evidence backups (v23-before-* / v24-before-*) ------
    recovery_steps = []
    source_dirs = []
    if source_state_dir is not None:
        source_dirs.append(Path(source_state_dir))
    if backup.parent not in source_dirs:
        source_dirs.append(backup.parent)
    evidence_blocks = _restore_evidence(destination, required_evidence, source_dirs)
    evidence_by_origin = {block["origins"][0]: block for block in evidence_blocks}
    evidence = evidence_by_origin.get("v24_migration")
    if evidence is None:
        evidence = {"name": None, "sha256": None, "restored": None,
                    "verified": None, "source": None, "destination": None,
                    "size_bytes": None, "error": None, "kind": "v24",
                    "origins": [], "recorded_size": None}
    missing = [block["name"] for block in evidence_blocks
               if block.get("restored") is False]
    evidence_ok = None if not evidence_blocks else not missing
    migration_evidence = {
        "required": bool(required_evidence),
        "restored": evidence_ok,
        "verified": evidence_ok,
        "files": evidence_blocks,
        "missing": missing,
        "errors": sorted({block.get("error") for block in evidence_blocks
                          if block.get("error")}),
    }
    verification["migration_backup"] = evidence
    verification["migration_evidence"] = migration_evidence
    verification["migration_backup_present_in_dest"] = (
        migration is not None and (destination / str(migration[1])).is_file())
    if evidence_ok is False:
        for block in evidence_blocks:
            if block.get("restored") is False:
                recovery_steps.append(
                    "Migration evidence %r (%s) could not be restored: %s."
                    % (block["name"], block["kind"], block["error"]))
        recovery_steps.extend([
            "The database file was restored, but PlatformV24 refuses to open it "
            "until every recorded pre-migration evidence backup is present.",
            "1. Locate the listed files in the original state directory (they are "
            "the pre-0003/pre-0005 evidence backups recorded in v23_migration and "
            "v24_migration).",
            "2. Copy them into %r and verify size and sha256 against the recorded "
            "values." % str(destination),
            "3. Or re-run restore_database(..., source_state_dir=<original state "
            "root>) so all evidence files are copied automatically.",
            "4. Then start PlatformV24 again; core/v24_schema and the V2.3.1 "
            "evidence ledger must not report V24_BACKUP_MISSING/V231_DEGRADED.",
            "5. A DB-only restore stays queryable with plain sqlite3 but is not a "
            "deployable V2.4 restore.",
        ])

    # In-function proof of "deployable": every layer's own validator.
    openable, open_error, open_errors = True, None, []
    v24_error = None
    if migration is not None:
        try:
            with closing(_readonly_connection(target)) as conn:
                v24_schema.validate(conn, v24_schema.schema_objects(conn), destination)
        except ValueError as error:
            openable = False
            v24_error = str(error)
            open_errors.append(v24_error)
    v25_migration = _v25_migration_row_with_path(target)
    if v25_migration is not None:
        try:
            with closing(_readonly_connection(target)) as conn:
                v25_schema.validate(conn, v25_schema.schema_objects(conn), destination)
        except ValueError as error:
            openable = False
            open_errors.append(str(error))
    v27_migration = _v27_migration_row_with_path(target)
    if v27_migration is not None:
        try:
            with closing(_readonly_connection(target)) as conn:
                v26_1_schema.validate(conn, v26_1_schema.schema_objects(conn), destination)
        except ValueError as error:
            openable = False
            open_errors.append(str(error))
    v40_migration = _v40_migration_row_with_path(target)
    if v40_migration is not None:
        try:
            with closing(_readonly_connection(target)) as conn:
                if v40_migration[0] in (v40_schema.STEP_0008, v40_schema.STEP_0009):
                    v40_schema.validate_step(
                        conn,
                        v40_schema.schema_objects(conn),
                        destination,
                        step=v40_migration[0],
                    )
                else:
                    v40_schema.validate(conn, v40_schema.schema_objects(conn), destination)
        except ValueError as error:
            openable = False
            open_errors.append(str(error))
    try:
        with closing(_readonly_connection(target)) as conn:
            has_v23 = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name GLOB 'v23_*' LIMIT 1"
            ).fetchone()
            if has_v23:
                report = v231_integrity.evaluate(conn, destination, strict=True)
                if report.get("status") != "HEALTHY":
                    openable = False
                    code = "V231_" + str(report.get("status"))
                    degradations = [str(item) for item in report.get("degradations", [])]
                    if degradations:
                        code += ":" + ",".join(degradations)
                    open_errors.append(code)
    except (v231_integrity.IntegrityFailed, v231_integrity.RecoveryRequired) as error:
        openable = False
        open_errors.append(str(error))
    except sqlite3.Error as error:
        openable = False
        open_errors.append("V231_UNREADABLE:" + str(error))
    if open_errors and not open_error:
        open_error = v24_error or open_errors[0]
    verification["platform_v24_openable"] = openable
    verification["platform_v24_error"] = open_error
    verification["platform_v24_errors"] = open_errors
    restore_ready = openable and evidence_ok is not False
    return {
        "status": "OK" if restore_ready else "DEGRADED",
        "restore_ready": restore_ready,
        "restored_to": str(target), "backup": str(backup), "sha256": digest,
        "size_bytes": _size(target), "schema_version": schema_version,
        "v24_schema_step": None if migration is None else migration[0],
        "v25_schema_step": None if v25_migration is None else v25_migration[0],
        "v27_schema_step": None if v27_migration is None else v27_migration[0],
        "integrity": restored_integrity, "foreign_key_violations": 0,
        "migration_backup_required": bool(required_evidence),
        "migration_backup_restored": evidence_ok,
        "migration_backup": evidence,
        "migration_evidence": migration_evidence,
        "recovery_steps": recovery_steps,
        "verification": verification, "restored_at": time(), "mock_execution": True,
    }


# ------------------------------------------------------------ log rotation
def rotate_logs(directory, max_bytes, keep, pattern="*.log"):
    """Rotate over-size ``*.log`` files in one directory; never touches others."""
    root = Path(directory)
    if not root.is_dir():
        raise OpsError("LOG_DIRECTORY_NOT_FOUND", str(root))
    if type(max_bytes) is not int or max_bytes <= 0:
        raise OpsError("INVALID_ROTATION_LIMIT")
    if type(keep) is not int or keep < 1:
        raise OpsError("INVALID_ROTATION_KEEP")
    rotated, deleted = [], []
    for log in sorted(root.glob(pattern)):
        if not log.is_file() or log.is_symlink():
            continue
        size = _size(log)
        if size is None or size <= max_bytes:
            continue
        archived = log.with_name(log.name + ".1")
        if keep == 1:
            if archived.exists():
                archived.unlink()
                deleted.append(archived.name)
        else:
            oldest = log.with_name(log.name + "." + str(keep))
            if oldest.exists():
                oldest.unlink()
                deleted.append(oldest.name)
            for index in range(keep - 1, 0, -1):
                current = log.with_name(log.name + "." + str(index))
                if current.exists():
                    os.replace(current, log.with_name(log.name + "." + str(index + 1)))
        os.replace(log, archived)
        log.write_bytes(b"")
        rotated.append({"file": log.name, "size": size, "archive": archived.name})
    return {"directory": str(root), "max_bytes": max_bytes, "keep": keep,
            "rotated": rotated, "deleted": deleted,
            "checked": sorted(path.name for path in root.glob(pattern)
                              if path.is_file() and not path.is_symlink())}


def channel_status():
    """Connection contract: QQ/Bilibili are MOCK here and real delivery BLOCKED."""
    return {
        "qq": {"state": "MOCK", "label": "MOCK", "transport": "synthetic",
               "real_delivery": "BLOCKED", "reason": CHANNEL_REASON_QQ},
        "bilibili": {"state": "MOCK", "label": "MOCK", "transport": "synthetic",
                     "real_delivery": "BLOCKED", "reason": CHANNEL_REASON_BILI},
        "real_channels": "BLOCKED",
        "network_used": False,
        "mock_execution": True,
        "checked_at": time(),
    }


# --------------------------------------------------------------- monitors
def monitor_snapshot(platform_v24, token=None):
    """One read-only ops snapshot: health, counts and process/version metadata."""
    if token is not None:
        platform_v24._admin(token, "admin.read")
    health = health_report(platform_v24)
    store = platform_v24.store
    with platform_v24.transaction() as conn:
        tasks = dict(conn.execute(
            """SELECT w.state,COUNT(*) FROM v23_workflows w JOIN v24_task_links l
               ON l.task_id=w.task_id GROUP BY w.state""").fetchall())
        executions = dict(conn.execute(
            "SELECT state,COUNT(*) FROM v23_executions GROUP BY state").fetchall())
        agents = dict(conn.execute(
            "SELECT a.mode,COUNT(*) FROM v23_agents a JOIN v24_agent_profiles p "
            "ON p.agent_id=a.agent_id GROUP BY a.mode").fetchall())
        outbox = dict(conn.execute(
            "SELECT state,COUNT(*) FROM v24_outbox GROUP BY state").fetchall())
        models = conn.execute("SELECT COUNT(*) FROM v24_models").fetchone()[0]
        usage = conn.execute("SELECT COUNT(*) FROM v24_usage").fetchone()[0]
        events = conn.execute("SELECT COUNT(*) FROM v24_events").fetchone()[0]
        handoffs = conn.execute(
            "SELECT COUNT(*) FROM v24_handoffs WHERE state='offered'").fetchone()[0]
    return {
        "health": health["status"],
        "issues": health["issues"],
        "counts": {
            "tasks": tasks,
            "executions": executions,
            "agents": agents,
            "outbox": outbox,
            "models": models,
            "usage_rows": usage,
            "events": events,
            "handoffs_offered": handoffs,
            "database_bytes": health["database"]["size_bytes"],
            "wal_bytes": health["database"]["wal_size_bytes"],
        },
        "backup": health["backup"],
        "process": {
            "pid": os.getpid(),
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "platform": sys.platform,
            "stage": "V2.4",
            "state_root": str(store.root),
        },
        "mock_execution": True,
        "real_channels": "BLOCKED",
        "checked_at": platform_v24.clock(),
    }


# --------------------------------------------------------------- preflight
def preflight(state_dir, token=None, platform_v24=None):
    """Check a state directory before starting V2.4: writable, schema, versions."""
    if token is not None and platform_v24 is not None:
        platform_v24._admin(token, "admin.read")
    root = Path(state_dir)
    checks = []

    def check(name, ok, detail=None):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    exists = root.exists()
    check("state_dir_exists", exists, str(root) if exists else "missing: " + str(root))
    writable = False
    if exists and root.is_dir():
        probe = root / (".preflight-" + uuid4().hex)
        try:
            probe.write_bytes(b"")
            writable = True
        except OSError as error:
            writable = False
            write_detail = str(error)
        else:
            write_detail = "probe write/delete ok"
        finally:
            try:
                probe.unlink()
            except OSError:
                pass
        check("state_dir_writable", writable, write_detail)
    else:
        check("state_dir_writable", False, "state directory is not a directory")

    db_path = root / DEMO_DATABASE
    database_present = db_path.is_file()
    schema_version = None
    v24_step = None
    project = None
    if database_present:
        try:
            with closing(_readonly_connection(db_path)) as conn:
                schema_version = _schema_value(conn)
                row = _migration_row(conn)
                v24_step = None if row is None else row[0]
                project_row = conn.execute(
                    "SELECT project FROM demo_project WHERE singleton=1").fetchone()
                project = None if project_row is None else project_row[0]
        except sqlite3.Error as error:
            check("database_readable", False, str(error))
        expected_schema = _expected_schema_version()
        check("database_present", True, str(db_path))
        check("schema_version",
              schema_version is not None
              and (expected_schema is None or schema_version == expected_schema),
              {"actual": schema_version, "expected": expected_schema})
        check("v24_schema_step", v24_step in (None, "0005"),
              {"step": v24_step, "note": "0005 is the V2.4 additive step"})
        check("project", project in (None, "demo"),
              {"project": project, "note": "single synthetic demo project"})
    else:
        check("database_present", True,
              "no database yet; V2.4 will create it in this writable state dir")
    check("python_version", sys.version_info >= (3, 9),
          {"version": sys.version.split()[0], "minimum": "3.9"})
    check("sqlite_version", tuple(sqlite3.sqlite_version_info) >= (3, 27, 0),
          {"version": sqlite3.sqlite_version, "minimum": "3.27 (backup API)"})
    free = _maybe_free(root if exists else root.parent)
    check("free_space", free is None or free >= 10 * 1024 * 1024,
          {"free_bytes": free, "minimum_bytes": 10 * 1024 * 1024})
    backup_present = None
    if database_present:
        try:
            with closing(_readonly_connection(db_path)) as conn:
                row = _migration_row(conn)
            if row is not None:
                backup_present = (root / row[1]).is_file()
        except sqlite3.Error:
            backup_present = None
    check("migration_backup", backup_present in (None, True),
          {"present": backup_present, "note": "V2.4 pre-0005 evidence backup"})
    status = "OK" if all(item["ok"] for item in checks) else "DEGRADED"
    return {"status": status, "checks": checks, "state_dir": str(root),
            "mock_execution": True, "real_channels": "BLOCKED",
            "checked_at": time()}


def _expected_schema_version():
    try:
        from worker.worker.pai_storage import SQLITE_SCHEMA_VERSION
    except ImportError:
        return None
    return SQLITE_SCHEMA_VERSION