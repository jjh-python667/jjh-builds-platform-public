"""Offline, side-by-side migration of one explicitly selected Mock SQLite database."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import uuid4

from worker.worker import pai_worker as worker

from .migration_integrity import MigrationError, validate_submission_bindings, verify_history
from .service import SCENARIOS
from .storage import DEMO_DATABASE, DEMO_FORMAT, MIGRATION_LOG_SQL, create_project_tables

MIGRATION_ID = "0002"
# Freeze the step identifier and contract. Any replacement step gets a new ID.
STEP_CHECKSUM = worker.sha256_hex(b"0002:format-2:preserve-worker:register-legacy:preserve-receipts:history-manifest:v2")
WORKER_TABLES = ("meta", "tasks", "events", "logs", "artifacts", "artifact_lines",
                 "idem", "approvals", "nonces")
DEMO_TABLES = ("demo_project", "demo_tasks", "demo_dispatches")
LEDGER = "demo_schema_migrations"
MANIFEST = "integrity-manifest.json"
REPORT = "migration.json"
# Additive namespaces are invisible to the frozen 0002 format contract.
EXTENSION_PREFIXES = ("v23_", "v231_", "v231e_", "v24_", "v25_", "v26_", "v27_", "v40_")


def _schema(conn):
    return {(kind, name): " ".join(sql.split())
            for kind, name, sql in conn.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'")}


def _expected_schema(project, version):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(worker.pai_storage.SQLITE_INIT_SQL)
        if version:
            create_project_tables(conn, project, version)
        if version == DEMO_FORMAT:
            conn.execute(MIGRATION_LOG_SQL)
        return _schema(conn)


def _check_integrity(conn):
    if (conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or conn.execute("PRAGMA foreign_key_check").fetchone() is not None):
        raise MigrationError("SQLITE_INTEGRITY_FAILED")


def _check_format(conn, project, version):
    actual = _schema(conn)
    if version == DEMO_FORMAT:
        # Additive extension namespaces are excluded from the frozen 0002 format:
        # v23_* is schema 0003 (catalog-validated), v231_* is schema 0004
        # (reliability) and v231e_* is the 0003 integrity evidence.
        extension = {key: sql for key, sql in actual.items()
                     if key[1].startswith(EXTENSION_PREFIXES)}
        catalog = {key: sql for key, sql in extension.items() if key[1].startswith("v23_")}
        if catalog:
            from .v23_schema import validate

            try:
                validate(conn, catalog)
            except ValueError as error:
                raise MigrationError(str(error)) from error
        reliability = {key: sql for key, sql in extension.items()
                       if key[1].startswith("v231_")}
        if reliability:
            from .v231_reliability import validate as validate_reliability

            try:
                validate_reliability(conn, reliability)
            except ValueError as error:
                raise MigrationError(str(error)) from error
        actual = {key: sql for key, sql in actual.items() if key not in extension}
    if actual != _expected_schema(project, version):
        raise MigrationError("SCHEMA_MISMATCH")
    if conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone() != (
            worker.pai_storage.SQLITE_SCHEMA_VERSION,):
        raise MigrationError("WORKER_VERSION_MISMATCH")
    if version and conn.execute(
            "SELECT project, format FROM demo_project WHERE singleton=1").fetchall() != [
                (project, version)]:
        raise MigrationError("PROJECT_OR_FORMAT_MISMATCH")


def _source_format(conn, project, approve_legacy):
    if ("table", "demo_project") in _schema(conn):
        version = 1
    elif approve_legacy and project == "demo":
        version = 0
    else:
        raise MigrationError("LEGACY_SOURCE_NOT_APPROVED")
    _check_format(conn, project, version)
    return version


def _validate_rows(conn, project, version):
    for table in ("events", "logs", "artifacts", "artifact_lines", "idem", "approvals"):
        # Names are fixed and validated by _check_format.
        if conn.execute(f"""SELECT 1 FROM {table} AS child LEFT JOIN tasks AS task
                            ON child.task_id=task.task_id WHERE task.task_id IS NULL LIMIT 1"""
                        ).fetchone():
            raise MigrationError("ORPHAN_" + table.upper())

    tasks = {}
    terminal = {"SUCCEEDED", "FAILED", "CANCELLED"}
    for task_id, raw in conn.execute("SELECT task_id, body FROM tasks"):
        task = json.loads(raw)
        action = task["action"]
        if (task["task_id"] != task_id or not re.fullmatch(r"tsk_[0-9a-f]{16}", task_id)
                or action["kind"] != "demo.noop"
                or action["target_scope"] != ["repo:" + project]
                or action["params"].get("note") not in SCENARIOS
                or task.get("credential_ref") is not None
                or not re.fullmatch(r"[0-9a-f]{64}", task["request_key"])
                or task["state"] not in {"QUEUED", "AWAITING_APPROVAL", *terminal}):
            raise MigrationError("TASK_SOURCE_OR_STATE_UNVERIFIED")
        if task["state"] == "SUCCEEDED":
            artifact = conn.execute("SELECT body FROM artifacts WHERE task_id=? AND name='result.json'",
                                    (task_id,)).fetchone()
            if artifact is None:
                raise MigrationError("RESULT_MISSING")
            result = json.loads(artifact[0])
            if (result.get("task_id") != task_id or result.get("state") != task["state"]
                    or result.get("attempt") != task["attempt"]):
                raise MigrationError("RESULT_IDENTITY_MISMATCH")
        tasks[task_id] = task

    approvals = set()
    for approval_id, task_id, raw in conn.execute("SELECT approval_id,task_id,body FROM approvals"):
        approval = json.loads(raw)
        if (approval.get("approval_id") != approval_id or approval.get("task_id") != task_id
                or tasks[task_id]["approval_ref"] != approval_id
                or approval.get("action_digest") != worker.action_digest(tasks[task_id]["action"])):
            raise MigrationError("APPROVAL_MISMATCH")
        approvals.add(approval_id)
    if approvals != {task["approval_ref"] for task in tasks.values() if task["approval_ref"]}:
        raise MigrationError("APPROVAL_MISMATCH")
    validate_submission_bindings(conn, tasks)

    if version:
        ownership = dict(conn.execute("SELECT task_id, project FROM demo_tasks"))
        if ownership != dict.fromkeys(tasks, project):
            raise MigrationError("TASK_OWNERSHIP_MISMATCH")
        for owner, raw in conn.execute("SELECT project, response FROM demo_dispatches"):
            response = json.loads(raw)
            if owner != project or (response is not None and (
                    not isinstance(response, dict) or response.get("project_id") != project
                    or response.get("task_id") not in tasks
                    or response.get("state") not in terminal
                    or response.get("state") != tasks[response["task_id"]]["state"]
                    or response.get("attempt") != tasks[response["task_id"]]["attempt"]
                    or response.get("scenario") != tasks[response["task_id"]]["action"]["params"]["note"])):
                raise MigrationError("DISPATCH_OWNERSHIP_MISMATCH")


def _inventory(conn, tables):
    """Hash stable, ordered values per table without loading the full database."""
    result = {}
    for table in tables:
        columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
        order = ", ".join(str(index + 1) for index in range(len(columns)))
        checksum = hashlib.sha256()
        count = 0
        for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}"):
            checksum.update(worker.canonical_bytes(row) + b"\n")
            count += 1
        result[table] = {"rows": count, "sha256": checksum.hexdigest()}
    return result


def _read_only(path):
    return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        for block in iter(lambda: reader.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _inspect_source(conn, project, approve_legacy):
    version = _source_format(conn, project, approve_legacy)
    _check_integrity(conn)
    _validate_rows(conn, project, version)
    tables = WORKER_TABLES + (DEMO_TABLES if version else ())
    counts = _inventory(conn, tables)
    return version, counts, worker.digest(counts)


def _write_json(path, value):
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8") as output:
            json.dump(value, output, indent=2)
            output.flush()
            os.fsync(output.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _read_evidence(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise MigrationError("MIGRATION_EVIDENCE_INVALID") from error
    if not isinstance(value, dict):
        raise MigrationError("MIGRATION_EVIDENCE_INVALID")
    return value


def _manifest(project, version, before, source_digest, backup_hash, applied_at):
    return {"manifest_version": 1, "migration_id": MIGRATION_ID, "project": project,
            "source_format": version, "target_format": DEMO_FORMAT,
            "source_digest": source_digest, "backup_sha256": backup_hash,
            "step_checksum": STEP_CHECKSUM, "applied_at": applied_at, "before": before}


def _recover_completed(source, output, project, approve_legacy):
    destination = output / DEMO_DATABASE
    backup = output / "source-backup.sqlite3"
    if not destination.is_file() or not backup.is_file():
        raise MigrationError("DESTINATION_INCOMPLETE_USE_NEW_DIRECTORY")
    manifest = _read_evidence(output / MANIFEST)
    report = _read_evidence(output / REPORT)
    with closing(_read_only(source)) as original, closing(_read_only(destination)) as target, \
            closing(_read_only(backup)) as snapshot:
        original.execute("BEGIN")
        version, before, source_digest = _inspect_source(original, project, approve_legacy)
        target.execute("BEGIN")
        _check_format(target, project, DEMO_FORMAT)
        _check_integrity(target)
        marker = target.execute(
            """SELECT source_format,target_format,source_digest,backup_sha256,checksum,result,applied_at
               FROM demo_schema_migrations WHERE migration_id=?""", (MIGRATION_ID,)).fetchone()
        backup_hash = _file_hash(backup)
        expected = (version, DEMO_FORMAT, source_digest, backup_hash, STEP_CHECKSUM, "applied")
        if marker is None or marker[:-1] != expected:
            raise MigrationError("DESTINATION_PROVENANCE_MISMATCH")
        required = _manifest(project, version, before, source_digest, backup_hash, marker[-1])
        if manifest != required or any(report.get(key) != value for key, value in required.items()):
            raise MigrationError("MIGRATION_EVIDENCE_INVALID")
        if report.get("status") not in {"prepared", "applied"}:
            raise MigrationError("MIGRATION_REPORT_NOT_VERIFIABLE")
        if _inspect_source(snapshot, project, approve_legacy) != (version, before, source_digest):
            raise MigrationError("MIGRATION_BACKUP_CONTENT_MISMATCH")
        verify_history(snapshot, target, version)
        _validate_rows(target, project, DEMO_FORMAT)
    if report["status"] == "prepared":
        _write_json(output / REPORT, {**report, "status": "applied",
                                     "published_at": worker.iso(worker.utcnow())})
    return {"status": "already_applied", "migration_id": MIGRATION_ID, "source_format": version,
            "target_format": DEMO_FORMAT, "source_digest": source_digest}


def _upgrade(conn, project, version):
    if version == 0:
        create_project_tables(conn, project, 1)
        conn.execute("INSERT INTO demo_tasks SELECT task_id, ? FROM tasks", (project,))
        version = 1
    if version != 1:
        raise MigrationError("UNSUPPORTED_MIGRATION_STEP")
    applied_at = worker.iso(worker.utcnow())
    conn.execute(MIGRATION_LOG_SQL)
    conn.execute("UPDATE demo_project SET format=? WHERE singleton=1", (DEMO_FORMAT,))
    return applied_at


def migrate(source, output, project="demo", approve_legacy=False):
    """Create a separate candidate. Failure leaves the source untouched."""
    source = Path(source).resolve(strict=True)
    output = Path(output).resolve()
    if (not source.is_file() or not re.fullmatch(r"[a-z0-9_-]{1,32}", project)
            or source == output or output in source.parents
            or source.parent in output.parents):
        raise MigrationError("INVALID_SOURCE_OR_DESTINATION")
    with closing(_read_only(source)) as original:
        _source_format(original, project, approve_legacy)
    try:
        output.mkdir()
    except FileExistsError:
        return _recover_completed(source, output, project, approve_legacy)

    backup = output / "source-backup.sqlite3"
    staging = output / "staging.sqlite3"
    report = output / REPORT
    destination = output / DEMO_DATABASE
    _write_json(report, {"status": "started", "migration_id": MIGRATION_ID,
                         "started_at": worker.iso(worker.utcnow())})
    try:
        with closing(_read_only(source)) as original, closing(sqlite3.connect(backup)) as snapshot:
            original.backup(snapshot)
        backup_hash = _file_hash(backup)
        with closing(_read_only(backup)) as snapshot:
            version, before, source_digest = _inspect_source(snapshot, project, approve_legacy)
        shutil.copyfile(backup, staging)
        with closing(sqlite3.connect(staging, isolation_level=None)) as target:
            target.execute("PRAGMA journal_mode = DELETE")
            target.execute("PRAGMA foreign_keys = ON")
            target.execute("BEGIN IMMEDIATE")
            try:
                applied_at = _upgrade(target, project, version)
                target.execute("INSERT INTO demo_schema_migrations VALUES (?,?,?,?,?,?,?,?)",
                               (MIGRATION_ID, version, DEMO_FORMAT, source_digest, backup_hash,
                                applied_at, STEP_CHECKSUM, "applied"))
                _check_format(target, project, DEMO_FORMAT)
                _check_integrity(target)
                _validate_rows(target, project, DEMO_FORMAT)
                preserved = _inventory(target, tuple(name for name in before if name != "demo_project"))
                if any(before[name] != value for name, value in preserved.items()):
                    raise MigrationError("PRESERVATION_CHECK_FAILED")
                after = _inventory(target, WORKER_TABLES + DEMO_TABLES + (LEDGER,))
                target.execute("COMMIT")
            except BaseException:
                try:
                    if target.in_transaction:
                        target.execute("ROLLBACK")
                except sqlite3.Error:
                    pass  # Closing staging also aborts it; keep the original error.
                raise
        manifest = _manifest(project, version, before, source_digest, backup_hash, applied_at)
        prepared = {**manifest, "status": "prepared", "after": after}
        _write_json(output / MANIFEST, manifest)
        _write_json(report, prepared)
        staging.rename(destination)
        result = {**prepared, "status": "applied", "published_at": worker.iso(worker.utcnow())}
        _write_json(report, result)
        return result
    except BaseException as error:
        # A promoted candidate with a prepared report can be verified and finalized on retry.
        if not destination.exists():
            try:
                _write_json(report, {"status": "failed", "migration_id": MIGRATION_ID,
                                     "failed_at": worker.iso(worker.utcnow()),
                                     "error_type": type(error).__name__})
            except OSError:
                pass
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--project", default="demo")
    parser.add_argument("--approve-legacy", action="store_true",
                        help="Attest that the unmarked V2.2 source is a reviewed Demo-only database")
    args = parser.parse_args()
    try:
        print(json.dumps(migrate(args.source, args.output, args.project, args.approve_legacy), indent=2))
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.exit(1, f"Migration refused or failed: {error}\n")


if __name__ == "__main__":
    main()
