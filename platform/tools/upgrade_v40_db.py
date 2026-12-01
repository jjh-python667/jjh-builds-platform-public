"""Inspect, pre-validate, upgrade (0008 -> 0009), and roll back V4.0 databases.

Usage examples (run with platform server stopped):
  Check status only (read-only):
    py -3 -X utf8 -B tools/upgrade_v40_db.py --state-dir <dir> --check-only
  Upgrade G5 0008 -> 0009 (optionally write an external backup archive first):
    py -3 -X utf8 -B tools/upgrade_v40_db.py --state-dir <dir> --upgrade [--external-backup-path <file>]
  Roll back to pre-0009 G5 0008 backup:
    py -3 -X utf8 -B tools/upgrade_v40_db.py --state-dir <dir> --rollback [--backup-name v40-0009-before-....sqlite3]
"""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import v24_ops, v40_schema
from core.storage import DEMO_DATABASE, DemoStore


RECORD_TABLES = (
    "v25_projects",
    "v23_workflows",
    "v40_agent_metadata",
    "v40_task_envelopes",
    "v40_execution_attempts",
    "v40_evidence_records",
    "v40_timeline_events",
    "v40_browser_profiles",
    "v40_cage_workspaces",
    "v40_review_packets",
    "v40_backend_status",
)


def _ro_conn(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)


def _count_records(conn: sqlite3.Connection) -> dict:
    existing = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    counts = {}
    for table in RECORD_TABLES:
        if table in existing:
            counts[table] = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return counts


def _detect_project(db_path: Path) -> str:
    with closing(_ro_conn(db_path)) as conn:
        row = conn.execute("SELECT project FROM demo_project WHERE singleton=1").fetchone()
        if row and row[0]:
            return str(row[0])
    return "jjh-builds"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_only(state_dir: Path) -> dict:
    db_path = state_dir / DEMO_DATABASE
    if not db_path.is_file():
        return {
            "ok": False,
            "state_dir": str(state_dir),
            "error": "DATABASE_NOT_FOUND",
        }
    with closing(_ro_conn(db_path)) as conn:
        status = v40_schema.inspect_status(conn, state_dir)
        counts = _count_records(conn)
    return {
        "ok": bool(status["validation_ok"]),
        "state_dir": str(state_dir),
        "db_path": str(db_path),
        "schema_status": status,
        "record_counts": counts,
    }


def upgrade_db(state_dir: Path, external_backup_path: Path = None) -> dict:
    pre = check_only(state_dir)
    if not pre["ok"]:
        return {
            "ok": False,
            "action": "upgrade",
            "error": pre.get("error") or pre["schema_status"].get("error") or "PRE_CHECK_FAILED",
            "pre_check": pre,
        }

    external_backup_info = None
    if external_backup_path is not None:
        external_backup_path.parent.mkdir(parents=True, exist_ok=True)
        external_backup_info = v24_ops.backup_database(state_dir, external_backup_path)

    db_path = state_dir / DEMO_DATABASE
    project = _detect_project(db_path)
    store = DemoStore(state_dir, project)
    try:
        ensure_result = v40_schema.ensure(store, time.time())
        idempotent_result = v40_schema.ensure(store, time.time())
    finally:
        store._discard_connection()

    post = check_only(state_dir)
    return {
        "ok": bool(post["ok"]) and post["schema_status"]["current_step"] == v40_schema.STEP_0010,
        "action": "upgrade",
        "project": project,
        "pre_step": pre["schema_status"]["current_step"],
        "ensure_result": ensure_result,
        "repeat_open_result": idempotent_result,
        "external_backup": external_backup_info,
        "pre_counts": pre["record_counts"],
        "post_counts": post["record_counts"],
        "schema_status": post["schema_status"],
    }


def rollback_db(state_dir: Path, backup_name: str = None, to_step: str = None) -> dict:
    db_path = state_dir / DEMO_DATABASE
    if not db_path.is_file():
        return {"ok": False, "action": "rollback", "error": "DATABASE_NOT_FOUND"}

    expected_sha256 = None
    target_step = to_step
    with closing(_ro_conn(db_path)) as conn:
        status = v40_schema.inspect_status(conn, state_dir)
        rows = status.get("migration_rows") or []
        cur_step = status.get("current_step")
        if target_step is None:
            if cur_step == v40_schema.STEP_0010:
                target_step = v40_schema.STEP_0009
            else:
                target_step = v40_schema.STEP_0008
        from_step = v40_schema.STEP_0010 if target_step == v40_schema.STEP_0009 else v40_schema.STEP_0009
        target_row = next((r for r in rows if r["step"] == from_step), None)
        if backup_name is None:
            if target_row is None:
                return {
                    "ok": False,
                    "action": "rollback",
                    "error": f"V40_{from_step}_BACKUP_NOT_RECORDED",
                }
            backup_name = target_row["backup_name"]
            expected_sha256 = target_row["backup_sha256"]
        elif target_row is not None and target_row["backup_name"] == backup_name:
            expected_sha256 = target_row["backup_sha256"]

    if not (
        v40_schema.BACKUP_NAME_0009.fullmatch(str(backup_name))
        or v40_schema.BACKUP_NAME_0010.fullmatch(str(backup_name))
    ):
        return {"ok": False, "action": "rollback", "error": "V40_ROLLBACK_BACKUP_NAME_INVALID"}

    backup_path = state_dir / backup_name
    if not backup_path.is_file():
        return {"ok": False, "action": "rollback", "error": "V40_BACKUP_MISSING"}

    actual_sha256 = _sha256(backup_path)
    if expected_sha256 is not None and actual_sha256 != expected_sha256:
        return {"ok": False, "action": "rollback", "error": "V40_BACKUP_HASH_MISMATCH"}

    # Validate backup contents BEFORE overwriting active DB.
    with closing(_ro_conn(backup_path)) as bconn:
        b_status = v40_schema.inspect_status(bconn, state_dir)
        if not b_status["validation_ok"] or b_status["current_step"] != target_step:
            return {
                "ok": False,
                "action": "rollback",
                "error": b_status.get("error") or f"V40_ROLLBACK_TARGET_NOT_{target_step}",
            }

    # Save a forensic snapshot of the current DB before restoring target_step.
    snapshot_path = state_dir / f"v40-{v40_schema.STEP}-rollback-snapshot-{uuid4().hex}.sqlite3"
    with closing(_ro_conn(db_path)) as src, closing(sqlite3.connect(snapshot_path)) as dst:
        src.backup(dst)
    snapshot_sha256 = _sha256(snapshot_path)

    staged = state_dir / f".rollback-stage-{uuid4().hex}.sqlite3"
    try:
        with closing(_ro_conn(backup_path)) as bsrc, closing(sqlite3.connect(staged)) as sdst:
            bsrc.backup(sdst)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(db_path) + suffix)
            if sidecar.exists():
                sidecar.unlink()
        os.replace(staged, db_path)
    finally:
        if staged.exists():
            staged.unlink()

    post = check_only(state_dir)
    return {
        "ok": bool(post["ok"]) and post["schema_status"]["current_step"] == target_step,
        "action": "rollback",
        "target_step": target_step,
        "restored_from": backup_name,
        "restored_sha256": actual_sha256,
        "pre_rollback_snapshot": snapshot_path.name,
        "pre_rollback_snapshot_sha256": snapshot_sha256,
        "post_counts": post["record_counts"],
        "schema_status": post["schema_status"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Inspect, upgrade (0008->0009->0010), or rollback V4.0 SQLite state.")
    parser.add_argument("--state-dir", required=True, help="Directory holding v22-mock.sqlite3 and v40-* backups.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check-only", action="store_true", help="Inspect and validate current schema without mutating DB.")
    group.add_argument("--upgrade", action="store_true", help="Validate DB and upgrade to 0010 (default).")
    group.add_argument("--rollback", action="store_true", help="Roll back DB to previous or specified --to-step backup.")
    parser.add_argument("--external-backup-path", help="Optional full backup sqlite3 destination before --upgrade.")
    parser.add_argument("--backup-name", help="Specific v40-0009-before-* / v40-0010-before-* filename for --rollback.")
    parser.add_argument("--to-step", choices=("0008", "0009"), help="Target schema step for --rollback (default: previous step).")
    args = parser.parse_args(argv)

    state_dir = Path(args.state_dir).resolve()
    if args.check_only:
        report = check_only(state_dir)
    elif args.rollback:
        report = rollback_db(state_dir, backup_name=args.backup_name, to_step=args.to_step)
    else:
        ext = Path(args.external_backup_path).resolve() if args.external_backup_path else None
        report = upgrade_db(state_dir, external_backup_path=ext)

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
