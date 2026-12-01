"""JJH Builds V4.0 additive schemas 0008 (G5 baseline) -> 0009 (M1/M2/M3).

Preserves the exact G5 ``0008`` DDL and checksum so existing ``0008`` databases
are validated before upgrading to ``0009`` via ``ALTER TABLE`` and additive
tables/indexes. Both fresh initialization and ``0008 -> 0009`` upgrades record
their respective pre-migration SQLite backups and checksums in ``v40_migration``.
"""

from contextlib import closing
import hashlib
import re
import sqlite3
from uuid import uuid4


STEP_0008 = "0008"
STEP_0009 = "0009"
STEP_0010 = "0010"
STEP = STEP_0010

BACKUP_NAME_0008 = re.compile(r"v40-before-[0-9a-f]{32}\.sqlite3")
BACKUP_NAME_0009 = re.compile(r"v40-0009-before-[0-9a-f]{32}\.sqlite3")
BACKUP_NAME_0010 = re.compile(r"v40-0010-before-[0-9a-f]{32}\.sqlite3")

TABLES_0008 = {
    "v40_migration": """CREATE TABLE v40_migration (
        step TEXT PRIMARY KEY,
        checksum TEXT NOT NULL,
        backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL,
        applied_at REAL NOT NULL
    )""",
    "v40_agent_metadata": """CREATE TABLE v40_agent_metadata (
        agent_id TEXT PRIMARY KEY REFERENCES v23_agents(agent_id),
        subject_id TEXT NOT NULL UNIQUE REFERENCES v24_subjects(subject_id),
        agent_type TEXT NOT NULL,
        version TEXT NOT NULL,
        availability_status TEXT NOT NULL CHECK(availability_status IN ('online','offline','disabled','blocked')),
        capabilities_json TEXT NOT NULL,
        supported_languages_json TEXT NOT NULL,
        workspace_scope_json TEXT NOT NULL,
        execution_permissions_json TEXT NOT NULL,
        concurrency_limit INTEGER NOT NULL DEFAULT 1,
        last_heartbeat_at REAL,
        last_task_id TEXT,
        last_result_status TEXT,
        cli_binary_path TEXT,
        cli_binary_sha256 TEXT,
        os_isolation_verified INTEGER NOT NULL DEFAULT 0,
        os_isolation_detail_json TEXT NOT NULL,
        execution_mode TEXT NOT NULL CHECK(execution_mode IN ('BLOCKED','MOCK_SYNTHETIC','REAL')),
        updated_at REAL NOT NULL
    )""",
    "v40_task_envelopes": """CREATE TABLE v40_task_envelopes (
        task_id TEXT PRIMARY KEY REFERENCES v23_workflows(task_id),
        project_id TEXT NOT NULL,
        agent_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL UNIQUE,
        workspace_root TEXT NOT NULL,
        task_description TEXT NOT NULL,
        allowed_paths_json TEXT NOT NULL,
        allowed_commands_json TEXT NOT NULL,
        timeout_seconds INTEGER NOT NULL,
        approval_id TEXT,
        idempotency_key TEXT NOT NULL,
        retry_policy_json TEXT NOT NULL,
        evidence_requirements_json TEXT NOT NULL,
        created_at REAL NOT NULL
    )""",
    "v40_execution_attempts": """CREATE TABLE v40_execution_attempts (
        attempt_id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        generation INTEGER NOT NULL,
        agent_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        execution_mode TEXT NOT NULL,
        provider_conversation_id TEXT,
        provider_status TEXT,
        cli_exit_code INTEGER,
        verifier_status TEXT NOT NULL CHECK(verifier_status IN ('PENDING','SUCCESS','FAILED','BLOCKED','UNKNOWN')),
        verifier_reason TEXT,
        reconciliation_state TEXT NOT NULL CHECK(reconciliation_state IN ('none','required','resolved_failed','resolved_retry','resolved_success')),
        reconciled_by TEXT,
        reconciled_note TEXT,
        evidence_bundle_json TEXT,
        started_at REAL NOT NULL,
        finished_at REAL,
        UNIQUE(task_id, generation)
    )""",
    "v40_evidence_records": """CREATE TABLE v40_evidence_records (
        evidence_id TEXT PRIMARY KEY,
        attempt_id TEXT NOT NULL UNIQUE REFERENCES v40_execution_attempts(attempt_id),
        task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        generation INTEGER NOT NULL,
        bundle_sha256 TEXT NOT NULL,
        file_hashes_json TEXT NOT NULL,
        test_receipt_json TEXT NOT NULL,
        process_record_json TEXT NOT NULL,
        verifier_checks_json TEXT NOT NULL,
        verified_by TEXT NOT NULL,
        verified_at REAL NOT NULL
    )""",
}

INDEXES_0008 = {
    "v40_attempts_task": "CREATE INDEX v40_attempts_task ON v40_execution_attempts(task_id, started_at)",
    "v40_attempts_status": "CREATE INDEX v40_attempts_status ON v40_execution_attempts(verifier_status, reconciliation_state)",
    "v40_evidence_task": "CREATE INDEX v40_evidence_task ON v40_evidence_records(task_id, verified_at)",
}

DDL_0008 = {**TABLES_0008, **INDEXES_0008}
CHECKSUM_0008 = hashlib.sha256("\n".join(DDL_0008.values()).encode()).hexdigest()

ALTER_STATEMENTS_0009 = (
    "ALTER TABLE v40_task_envelopes ADD COLUMN requested_model TEXT NOT NULL DEFAULT 'default'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN provider TEXT NOT NULL DEFAULT 'google-antigravity'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN backend TEXT NOT NULL DEFAULT 'mock_synthetic'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN requested_model TEXT NOT NULL DEFAULT 'default'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN actual_model TEXT",
    "ALTER TABLE v40_execution_attempts ADD COLUMN model_display_name TEXT",
    "ALTER TABLE v40_execution_attempts ADD COLUMN model_confirmation_status TEXT NOT NULL DEFAULT 'unconfirmed' CHECK(model_confirmation_status IN ('confirmed','display_name_only','unconfirmed'))",
    "ALTER TABLE v40_execution_attempts ADD COLUMN model_evidence_source TEXT NOT NULL DEFAULT 'none'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN completeness_status TEXT NOT NULL DEFAULT 'complete' CHECK(completeness_status IN ('complete','incomplete'))",
    "ALTER TABLE v40_execution_attempts ADD COLUMN turns_json TEXT NOT NULL DEFAULT '[]'",
)

NEW_TABLES_0009 = {
    "v40_timeline_events": """CREATE TABLE v40_timeline_events (
        event_uid TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        attempt_id TEXT NOT NULL,
        generation INTEGER NOT NULL,
        seq INTEGER NOT NULL,
        turn_index INTEGER NOT NULL DEFAULT 1,
        sender_role TEXT NOT NULL CHECK(sender_role IN ('user','agent','tool','policy_guard','reviewer','operator','system')),
        sender_name TEXT NOT NULL,
        event_type TEXT NOT NULL CHECK(event_type IN ('instruction','followup','agent_reply','tool_call','tool_result','permission_denied','approval','review_note','model_switch','status_note')),
        title TEXT NOT NULL,
        content_text TEXT NOT NULL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        completeness TEXT NOT NULL DEFAULT 'complete' CHECK(completeness IN ('complete','incomplete')),
        redacted_count INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    )""",
    "v40_browser_profiles": """CREATE TABLE v40_browser_profiles (
        profile_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES v25_projects(project_id),
        name TEXT NOT NULL,
        purpose TEXT NOT NULL DEFAULT '',
        group_name TEXT NOT NULL DEFAULT 'default',
        tags_json TEXT NOT NULL DEFAULT '[]',
        browser_type TEXT NOT NULL CHECK(browser_type IN ('edge','chrome')),
        backend_mode TEXT NOT NULL DEFAULT 'local_chromium' CHECK(backend_mode IN ('local_chromium','claude_cage')),
        homepage_url TEXT NOT NULL DEFAULT 'about:blank',
        bookmarks_json TEXT NOT NULL DEFAULT '[]',
        notes TEXT NOT NULL DEFAULT '',
        data_dir TEXT NOT NULL UNIQUE,
        archived INTEGER NOT NULL DEFAULT 0,
        runtime_status TEXT NOT NULL DEFAULT 'closed' CHECK(runtime_status IN ('starting','running','closed','failed','blocked')),
        last_pid INTEGER,
        last_error TEXT,
        policy_override_detected INTEGER NOT NULL DEFAULT 0,
        last_opened_at REAL,
        last_closed_at REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )""",
    "v40_browser_templates": """CREATE TABLE v40_browser_templates (
        template_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES v25_projects(project_id),
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        browser_type TEXT NOT NULL CHECK(browser_type IN ('edge','chrome')),
        group_name TEXT NOT NULL DEFAULT 'default',
        tags_json TEXT NOT NULL DEFAULT '[]',
        homepage_url TEXT NOT NULL DEFAULT 'about:blank',
        bookmarks_json TEXT NOT NULL DEFAULT '[]',
        qa_viewports_json TEXT NOT NULL DEFAULT '[]',
        created_at REAL NOT NULL
    )""",
    "v40_cage_workspaces": """CREATE TABLE v40_cage_workspaces (
        cage_workspace_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL REFERENCES v25_projects(project_id),
        name TEXT NOT NULL,
        workspace_root TEXT NOT NULL,
        backend_mode TEXT NOT NULL CHECK(backend_mode IN ('mock_cage','real_cage')),
        status TEXT NOT NULL CHECK(status IN ('created','running','stopped','blocked','cleaned')),
        policy_digest TEXT NOT NULL,
        policy_json TEXT NOT NULL,
        last_result_json TEXT,
        blocker_reason TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )""",
}

NEW_INDEXES_0009 = {
    "v40_timeline_task_attempt": "CREATE INDEX v40_timeline_task_attempt ON v40_timeline_events(task_id, attempt_id, seq)",
    "v40_browser_project": "CREATE INDEX v40_browser_project ON v40_browser_profiles(project_id, archived, name)",
    "v40_cage_project": "CREATE INDEX v40_cage_project ON v40_cage_workspaces(project_id, status)",
}

STATEMENTS_0009 = (
    ALTER_STATEMENTS_0009
    + tuple(NEW_TABLES_0009.values())
    + tuple(NEW_INDEXES_0009.values())
)
CHECKSUM_0009 = hashlib.sha256("\n".join(STATEMENTS_0009).encode()).hexdigest()

ALTER_STATEMENTS_0010 = (
    "ALTER TABLE v40_task_envelopes ADD COLUMN execution_backend TEXT NOT NULL DEFAULT 'mock_synthetic'",
    "ALTER TABLE v40_task_envelopes ADD COLUMN acceptance_criteria_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE v40_task_envelopes ADD COLUMN input_refs_json TEXT NOT NULL DEFAULT '[]'",
    "ALTER TABLE v40_task_envelopes ADD COLUMN bridge_request_id TEXT",
    "ALTER TABLE v40_task_envelopes ADD COLUMN assigned_executor TEXT NOT NULL DEFAULT 'antigravity-candidate'",
    "ALTER TABLE v40_task_envelopes ADD COLUMN assigned_reviewer TEXT NOT NULL DEFAULT 'codex'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN claimed_by TEXT",
    "ALTER TABLE v40_execution_attempts ADD COLUMN claimed_at REAL",
    "ALTER TABLE v40_execution_attempts ADD COLUMN handoff_mode TEXT NOT NULL DEFAULT 'mock' CHECK(handoff_mode IN ('real_auto','real_manual_handoff','mock','blocked'))",
    "ALTER TABLE v40_execution_attempts ADD COLUMN runner_session_id TEXT",
    "ALTER TABLE v40_execution_attempts ADD COLUMN token_usage_json TEXT NOT NULL DEFAULT '{}'",
    "ALTER TABLE v40_execution_attempts ADD COLUMN failure_category TEXT",
    "ALTER TABLE v40_execution_attempts ADD COLUMN next_action TEXT",
    "ALTER TABLE v40_browser_profiles ADD COLUMN cache_dir TEXT",
    "ALTER TABLE v40_browser_profiles ADD COLUMN effective_data_dir TEXT",
    "ALTER TABLE v40_browser_profiles ADD COLUMN effective_dir_verified INTEGER NOT NULL DEFAULT 0",
)

NEW_TABLES_0010 = {
    "v40_review_packets": """CREATE TABLE v40_review_packets (
        packet_id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        task_id TEXT NOT NULL REFERENCES v23_workflows(task_id),
        attempt_id TEXT NOT NULL REFERENCES v40_execution_attempts(attempt_id),
        generation INTEGER NOT NULL,
        requirements_json TEXT NOT NULL,
        artifacts_json TEXT NOT NULL,
        repro_commands_json TEXT NOT NULL,
        expected_results_json TEXT NOT NULL,
        handoff_label TEXT NOT NULL CHECK(handoff_label IN ('real_auto','real_manual_handoff','mock','blocked')),
        executor_subject TEXT,
        submitter_subject TEXT,
        reviewer_subject TEXT,
        review_decision TEXT NOT NULL CHECK(review_decision IN ('pending_independent_acceptance','approved','rejected','blocked')),
        review_summary TEXT,
        next_action TEXT,
        repro_run_log_json TEXT,
        created_at REAL NOT NULL,
        decided_at REAL,
        UNIQUE(task_id, attempt_id, generation)
    )""",
    "v40_backend_status": """CREATE TABLE v40_backend_status (
        backend_id TEXT PRIMARY KEY,
        display_name TEXT NOT NULL,
        channel_kind TEXT NOT NULL CHECK(channel_kind IN ('real_auto','real_manual_handoff','mock','blocked')),
        can_submit INTEGER NOT NULL DEFAULT 0,
        requires_manual_claim INTEGER NOT NULL DEFAULT 0,
        quota_status TEXT NOT NULL DEFAULT 'unknown',
        blocker_reason TEXT,
        retest_command TEXT,
        last_verified_at REAL,
        detail_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL
    )""",
}

NEW_INDEXES_0010 = {
    "v40_review_task": "CREATE INDEX v40_review_task ON v40_review_packets(task_id, generation, created_at)",
    "v40_envelope_bridge": "CREATE INDEX v40_envelope_bridge ON v40_task_envelopes(bridge_request_id)",
}

STATEMENTS_0010 = (
    ALTER_STATEMENTS_0010
    + tuple(NEW_TABLES_0010.values())
    + tuple(NEW_INDEXES_0010.values())
)
CHECKSUM_0010 = hashlib.sha256("\n".join(STATEMENTS_0010).encode()).hexdigest()
CHECKSUM = CHECKSUM_0010

INDEXES = {**INDEXES_0008, **NEW_INDEXES_0009, **NEW_INDEXES_0010}


def _normalized(sql):
    return " ".join(sql.split())


def _kind(sql):
    words = _normalized(sql).split()
    if len(words) > 2 and words[0] == "CREATE" and words[1] == "UNIQUE":
        return words[2].lower()
    return words[1].lower() if len(words) > 1 else "unknown"


def _derive_objects_at_step(target_step):
    # Execute DDL + ALTER sequence in memory with FK checks off so the canonical catalog
    # reflects SQLite's exact ALTER TABLE ADD COLUMN rewrite alongside additive tables.
    with closing(sqlite3.connect(":memory:")) as mem:
        mem.execute("PRAGMA foreign_keys = OFF")
        for sql in DDL_0008.values():
            mem.execute(sql)
        if target_step in (STEP_0009, STEP_0010):
            for sql in STATEMENTS_0009:
                mem.execute(sql)
        if target_step == STEP_0010:
            for sql in STATEMENTS_0010:
                mem.execute(sql)
        return {
            (kind, name): _normalized(sql)
            for kind, name, sql in mem.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v40_*'"
            )
        }


_EXPECTED_0008 = {(_kind(sql), name): _normalized(sql) for name, sql in DDL_0008.items()}
_EXPECTED_0009 = _derive_objects_at_step(STEP_0009)
_EXPECTED_0010 = _derive_objects_at_step(STEP_0010)


def expected_objects(step=STEP_0010):
    if step == STEP_0008:
        return dict(_EXPECTED_0008)
    if step == STEP_0009:
        return dict(_EXPECTED_0009)
    if step == STEP_0010:
        return dict(_EXPECTED_0010)
    raise ValueError("V40_UNKNOWN_SCHEMA_STEP")


def schema_objects(conn):
    return {
        (kind, name): _normalized(sql)
        for kind, name, sql in conn.execute(
            "SELECT type,name,sql FROM sqlite_master WHERE name GLOB 'v40_*'"
        )
    }


def _verify_backup_file(root, backup_name, expected_sha256):
    if root is None:
        return
    backup = root / backup_name
    try:
        digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    except OSError:
        raise ValueError("V40_BACKUP_MISSING") from None
    if digest != expected_sha256:
        raise ValueError("V40_BACKUP_HASH_MISMATCH")


def _check_db_integrity(
    conn,
    integrity_code="V40_INTEGRITY_FAILED",
    fk_code="V40_FOREIGN_KEY_FAILED",
):
    integrity = conn.execute("PRAGMA integrity_check").fetchone()
    if not integrity or integrity[0] != "ok":
        raise ValueError(integrity_code)
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError(fk_code)


def _fetch_migration_rows(conn):
    return conn.execute(
        "SELECT step,checksum,backup_name,backup_sha256 FROM v40_migration "
        "ORDER BY applied_at ASC, step ASC"
    ).fetchall()


def _valid_hex64(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


_STEP_RULES = (
    (STEP_0008, CHECKSUM_0008, BACKUP_NAME_0008),
    (STEP_0009, CHECKSUM_0009, BACKUP_NAME_0009),
    (STEP_0010, CHECKSUM_0010, BACKUP_NAME_0010),
)


def _validate_migration_chain(conn, root, expected_count):
    rows = _fetch_migration_rows(conn)
    if len(rows) != expected_count:
        raise ValueError("V40_MIGRATION_EVIDENCE_INVALID")
    for idx in range(expected_count):
        step_id, expected_sum, backup_pat = _STEP_RULES[idx]
        row = tuple(rows[idx])
        if (
            row[:2] != (step_id, expected_sum)
            or not backup_pat.fullmatch(str(row[2]))
            or not _valid_hex64(row[3])
        ):
            raise ValueError("V40_MIGRATION_EVIDENCE_INVALID")
        _verify_backup_file(root, row[2], row[3])


def validate_step(conn, objects, root=None, *, step=STEP_0008):
    """Validate an exact schema step (``0008``, ``0009``, or ``0010``)."""
    if objects != expected_objects(step):
        raise ValueError("V40_SCHEMA_MISMATCH")
    if step == STEP_0008:
        _validate_migration_chain(conn, root, 1)
        return
    if step == STEP_0009:
        _validate_migration_chain(conn, root, 2)
        return
    if step == STEP_0010:
        _validate_migration_chain(conn, root, 3)
        return
    raise ValueError("V40_UNKNOWN_SCHEMA_STEP")


def validate(conn, objects, root=None):
    """Validate active V4.0 ``0010`` catalog, ``0008->0009->0010`` ledger rows, and backups."""
    validate_step(conn, objects, root, step=STEP_0010)


def inspect_status(conn, root=None):
    """Inspect current V4.0 migration step and validation status without mutating DB."""
    objects = schema_objects(conn)
    if not objects:
        return {
            "objects_present": 0,
            "current_step": "none",
            "target_step": STEP_0010,
            "needs_upgrade": False,
            "validation_ok": True,
            "migration_rows": [],
            "error": None,
        }
    table_names = {name for kind, name in objects if kind == "table"}
    rows = []
    if "v40_migration" in table_names:
        rows = [
            {
                "step": r[0],
                "checksum": r[1],
                "backup_name": r[2],
                "backup_sha256": r[3],
                "applied_at": r[4],
            }
            for r in conn.execute(
                "SELECT step,checksum,backup_name,backup_sha256,applied_at "
                "FROM v40_migration ORDER BY applied_at ASC, step ASC"
            ).fetchall()
        ]
    steps = [r["step"] for r in rows]
    error = None
    validation_ok = False
    current_step = "invalid"
    needs_upgrade = False
    try:
        _check_db_integrity(conn)
        if steps == [STEP_0008]:
            validate_step(conn, objects, root, step=STEP_0008)
            current_step = STEP_0008
            needs_upgrade = True
            validation_ok = True
        elif steps == [STEP_0008, STEP_0009]:
            validate_step(conn, objects, root, step=STEP_0009)
            current_step = STEP_0009
            needs_upgrade = True
            validation_ok = True
        else:
            validate(conn, objects, root)
            current_step = STEP_0010
            validation_ok = True
    except (ValueError, sqlite3.Error) as exc:
        error = str(exc)
    return {
        "objects_present": len(objects),
        "current_step": current_step,
        "target_step": STEP_0010,
        "needs_upgrade": needs_upgrade,
        "validation_ok": validation_ok,
        "migration_rows": rows,
        "error": error,
    }


def _create_verified_backup(store, prefix):
    backup = store.root / (prefix + uuid4().hex + ".sqlite3")
    with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(backup)) as destination:
        source.backup(destination)
        if (
            destination.execute("PRAGMA integrity_check").fetchone()[0] != "ok"
            or destination.execute("PRAGMA foreign_key_check").fetchone() is not None
        ):
            raise ValueError("V40_BACKUP_INTEGRITY_FAILED")
    digest = hashlib.sha256(backup.read_bytes()).hexdigest()
    return backup, digest


def _apply_0008(store, conn, now):
    backup, digest = _create_verified_backup(store, "v40-before-")
    for sql in DDL_0008.values():
        conn.execute(sql)
    conn.execute(
        "INSERT INTO v40_migration VALUES (?,?,?,?,?)",
        (STEP_0008, CHECKSUM_0008, backup.name, digest, now),
    )
    validate_step(conn, schema_objects(conn), store.root, step=STEP_0008)
    return {"step": STEP_0008, "backup_name": backup.name, "backup_sha256": digest}


def _apply_0009_upgrade(store, conn, now):
    backup, digest = _create_verified_backup(store, "v40-0009-before-")
    for sql in STATEMENTS_0009:
        conn.execute(sql)
    conn.execute(
        """UPDATE v40_execution_attempts
           SET backend = CASE
                   WHEN execution_mode IN ('BLOCKED', 'REAL') THEN 'antigravity_cli'
                   ELSE 'mock_synthetic'
               END,
               model_confirmation_status = 'unconfirmed',
               model_evidence_source = 'legacy_0008_unrecorded'"""
    )
    conn.execute(
        "INSERT INTO v40_migration VALUES (?,?,?,?,?)",
        (STEP_0009, CHECKSUM_0009, backup.name, digest, now),
    )
    validate_step(conn, schema_objects(conn), store.root, step=STEP_0009)
    return {"step": STEP_0009, "backup_name": backup.name, "backup_sha256": digest}


def _apply_0010_upgrade(store, conn, now):
    backup, digest = _create_verified_backup(store, "v40-0010-before-")
    for sql in STATEMENTS_0010:
        conn.execute(sql)
    conn.execute(
        """UPDATE v40_task_envelopes
           SET execution_backend = CASE
                   WHEN EXISTS (
                       SELECT 1 FROM v40_execution_attempts a
                       WHERE a.task_id = v40_task_envelopes.task_id
                         AND a.execution_mode IN ('BLOCKED', 'REAL')
                   ) THEN 'antigravity_cli'
                   ELSE 'mock_synthetic'
               END"""
    )
    conn.execute(
        """UPDATE v40_execution_attempts
           SET handoff_mode = CASE
                   WHEN execution_mode = 'BLOCKED' THEN 'blocked'
                   WHEN execution_mode = 'REAL' THEN 'real_auto'
                   ELSE 'mock'
               END,
               token_usage_json = CASE
                   WHEN token_usage_json = '{}' THEN '{"status":"unknown"}'
                   ELSE token_usage_json
               END"""
    )
    conn.execute(
        "INSERT INTO v40_migration VALUES (?,?,?,?,?)",
        (STEP_0010, CHECKSUM_0010, backup.name, digest, now),
    )
    validate_step(conn, schema_objects(conn), store.root, step=STEP_0010)
    return {"step": STEP_0010, "backup_name": backup.name, "backup_sha256": digest}


def ensure(store, now):
    """Apply V4.0 schemas 0008->0009->0010 cleanly, upgrade validated 0008/0009, or re-verify."""
    initial_objects = schema_objects(store._conn)
    fresh = not initial_objects
    start_step = "none" if fresh else None

    if fresh:
        with store.transaction():
            conn = store._conn
            if not schema_objects(conn):
                _apply_0008(store, conn, now)

    applied_steps = []
    # Check & apply 0009 if at 0008 (separate committed txn so backup sees committed 0008)
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        table_names = {name for kind, name in objects if kind == "table"}
        if "v40_migration" not in table_names:
            raise ValueError("V40_SCHEMA_MISMATCH")
        steps = [r[0] for r in _fetch_migration_rows(conn)]
        if start_step is None:
            start_step = steps[-1] if steps else "invalid"
        if steps == [STEP_0008]:
            _check_db_integrity(
                conn,
                "V40_PRE_UPGRADE_INTEGRITY_FAILED",
                "V40_PRE_UPGRADE_FK_FAILED",
            )
            validate_step(conn, objects, store.root, step=STEP_0008)
            applied_steps.append(_apply_0009_upgrade(store, conn, now))

    # Check & apply 0010 if at [0008, 0009] (separate committed txn so backup sees committed 0009)
    with store.transaction():
        conn = store._conn
        objects = schema_objects(conn)
        steps = [r[0] for r in _fetch_migration_rows(conn)]
        if steps == [STEP_0008, STEP_0009]:
            _check_db_integrity(
                conn,
                "V40_PRE_UPGRADE_INTEGRITY_FAILED",
                "V40_PRE_UPGRADE_FK_FAILED",
            )
            validate_step(conn, objects, store.root, step=STEP_0009)
            info10 = _apply_0010_upgrade(store, conn, now)
            applied_steps.append(info10)

    with store.transaction():
        conn = store._conn
        validate(conn, schema_objects(conn), store.root)

    if fresh:
        latest = applied_steps[-1] if applied_steps else {}
        return {
            "status": "applied",
            "step": STEP_0010,
            "backup_name": latest.get("backup_name"),
            "backup_sha256": latest.get("backup_sha256"),
        }
    if applied_steps:
        latest = applied_steps[-1]
        return {
            "status": "upgraded",
            "from_step": start_step,
            "to_step": STEP_0010,
            "applied_steps": applied_steps,
            "backup_name": latest["backup_name"],
            "backup_sha256": latest["backup_sha256"],
        }
    return {"status": "present", "step": STEP_0010}
