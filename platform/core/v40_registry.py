"""V4.0 M2: Agent Registry integration for candidate node ``antigravity-candidate``.

Integrates with existing ``v23_agents``, ``v24_subjects``, ``v24_agent_profiles``,
``v24_models`` and ``v25_project_members`` while enforcing strict least-privilege
authorization (never admin, never reviewer, never task submitter).
"""
from hashlib import sha256
import json
import secrets
from typing import Any, Dict, Optional

from .service import ACTOR, APIError, PROJECT
from .v23_agents import json_text
from .v40_antigravity_cli import CliInspection
from .v40_workspace import assess_windows_isolation


ANTIGRAVITY_AGENT_ID = "antigravity-candidate"
ANTIGRAVITY_SUBJECT_ID = "antigravity-candidate"
ANTIGRAVITY_MODEL_ID = "antigravity-cli-candidate"
ANTIGRAVITY_SCOPES = (
    "execution.write",
    "handoff.read",
    "handoff.write",
    "task.read",
)

CODEX_REVIEWER_AGENT_ID = "agent-codex-reviewer"
CODEX_REVIEWER_SUBJECT_ID = "codex-reviewer"
CODEX_REVIEWER_MODEL_ID = "codex-reviewer"
CODEX_REVIEWER_SCOPES = (
    "approval.decide",
    "execution.write",
    "handoff.read",
    "task.read",
)


def register_codex_reviewer(gw, *, token: Optional[str] = None) -> Dict[str, Any]:
    """Idempotently register ``codex-reviewer`` for independent review & verification."""
    issued_token = None
    now = gw.clock()
    with gw.transaction() as conn:
        subj = conn.execute(
            "SELECT * FROM v24_subjects WHERE subject_id=?",
            (CODEX_REVIEWER_SUBJECT_ID,),
        ).fetchone()
        if subj is None:
            raw_token = token or secrets.token_urlsafe(32)
            issued_token = raw_token
            conn.execute(
                """INSERT INTO v24_subjects(subject_id,kind,name,token_sha256,scopes,
                   project_grants,channels,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    CODEX_REVIEWER_SUBJECT_ID,
                    "reviewer",
                    "Codex Independent Reviewer",
                    sha256(raw_token.encode("ascii")).hexdigest(),
                    json_text(sorted(CODEX_REVIEWER_SCOPES)),
                    json_text([PROJECT]),
                    json_text([]),
                    "active",
                    now,
                    now,
                ),
            )
            gw.credentials[CODEX_REVIEWER_SUBJECT_ID] = raw_token
        elif token is not None:
            conn.execute(
                "UPDATE v24_subjects SET token_sha256=?, updated_at=? WHERE subject_id=?",
                (sha256(token.encode("ascii")).hexdigest(), now, CODEX_REVIEWER_SUBJECT_ID),
            )
            gw.credentials[CODEX_REVIEWER_SUBJECT_ID] = token
            issued_token = token

        if (
            conn.execute(
                "SELECT 1 FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (PROJECT, CODEX_REVIEWER_SUBJECT_ID),
            ).fetchone()
            is None
        ):
            conn.execute(
                "INSERT INTO v25_project_members(project_id,subject_id,role,created_at) VALUES(?,?,?,?)",
                (PROJECT, CODEX_REVIEWER_SUBJECT_ID, "operator", now),
            )

        if conn.execute("SELECT 1 FROM v24_models WHERE model_id=?", (CODEX_REVIEWER_MODEL_ID,)).fetchone() is None:
            conn.execute(
                """INSERT INTO v24_models(model_id,provider,model,kind,capabilities,
                   status,quota_source,remaining_calls,priority,cost_per_1k_micros,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    CODEX_REVIEWER_MODEL_ID,
                    "openai-codex",
                    "codex-reviewer",
                    "real",
                    json_text(["python.review"]),
                    "available",
                    "not_configured",
                    None,
                    65,
                    None,
                    now,
                    now,
                ),
            )

        if conn.execute("SELECT 1 FROM v23_agents WHERE agent_id=?", (CODEX_REVIEWER_AGENT_ID,)).fetchone() is None:
            marker = ACTOR.set("system:v40-registry")
            try:
                gw.api.agents.create(
                    conn,
                    {"name": "Codex Independent Reviewer", "capabilities": ["python.review"]},
                    internal_id=CODEX_REVIEWER_AGENT_ID,
                )
            finally:
                ACTOR.reset(marker)

        if conn.execute("SELECT 1 FROM v24_agent_profiles WHERE agent_id=?", (CODEX_REVIEWER_AGENT_ID,)).fetchone() is None:
            conn.execute(
                """INSERT INTO v24_agent_profiles(agent_id,subject_id,kind,provider,
                   model_id,capabilities,supported_task_types,project_grants,status,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    CODEX_REVIEWER_AGENT_ID,
                    CODEX_REVIEWER_SUBJECT_ID,
                    "reviewer",
                    "openai-codex",
                    CODEX_REVIEWER_MODEL_ID,
                    json_text(["python.review"]),
                    json_text(["python"]),
                    json_text([PROJECT]),
                    "online",
                    now,
                    now,
                ),
            )
    return {
        "subject_id": CODEX_REVIEWER_SUBJECT_ID,
        "agent_id": CODEX_REVIEWER_AGENT_ID,
        "token_issued": issued_token is not None,
    }


def register_candidate_agent(
    gw,
    *,
    token: Optional[str] = None,
    cli_inspection: Optional[CliInspection] = None,
    isolation_assessment: Optional[Dict[str, Any]] = None,
    workspace_base: Optional[str] = None,
    concurrency_limit: int = 1,
    execution_mode: str = "BLOCKED",
) -> Dict[str, Any]:
    """Idempotently register ``antigravity-candidate`` with least privilege."""
    if type(concurrency_limit) is not int or not 1 <= concurrency_limit <= 4:
        raise APIError(400, "INVALID_CONCURRENCY_LIMIT")
    if execution_mode not in ("BLOCKED", "MOCK_SYNTHETIC", "REAL"):
        raise APIError(400, "INVALID_EXECUTION_MODE")

    cli_info = cli_inspection.to_dict() if cli_inspection is not None else {
        "available": False,
        "binary_path": None,
        "binary_sha256": None,
        "version": "unknown",
    }
    iso = isolation_assessment if isolation_assessment is not None else assess_windows_isolation()

    effective_mode = execution_mode
    if execution_mode == "REAL" and not iso.get("os_sandbox_ready_for_real_cli", False):
        effective_mode = "BLOCKED"

    version = str(cli_info.get("version") or "unknown")
    capabilities = [
        "python.write",
        "cli.stream_json.parse",
        "workspace.isolated",
        "real_cli:BLOCKED" if not iso.get("os_sandbox_ready_for_real_cli") else "real_cli:READY",
    ]
    if effective_mode == "MOCK_SYNTHETIC":
        capabilities.append("synthetic_harness:MOCK")

    supported_languages = ["python"]
    workspace_scope = {
        "mode": "isolated_per_task_only",
        "workspace_base": str(workspace_base or "per-task-temp"),
        "symlink_junction_blocked": True,
        "traversal_blocked": True,
        "network_default": "deny",
    }
    execution_permissions = {
        "scopes": list(ANTIGRAVITY_SCOPES),
        "admin": False,
        "reviewer": False,
        "can_approve": False,
        "can_submit_tasks": False,
        "credentials_forwarded": False,
        "os_sandbox_verified": bool(iso.get("os_sandbox_ready_for_real_cli", False)),
        "dangerous_skip_permissions_allowed": False,
    }

    issued_token = None
    now = gw.clock()
    with gw.transaction() as conn:
        subj = conn.execute(
            "SELECT * FROM v24_subjects WHERE subject_id=?",
            (ANTIGRAVITY_SUBJECT_ID,),
        ).fetchone()
        if subj is None:
            raw_token = token or secrets.token_urlsafe(32)
            issued_token = raw_token
            conn.execute(
                """INSERT INTO v24_subjects(subject_id,kind,name,token_sha256,scopes,
                   project_grants,channels,status,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    ANTIGRAVITY_SUBJECT_ID,
                    "executor",
                    "Antigravity Candidate",
                    sha256(raw_token.encode("ascii")).hexdigest(),
                    json_text(sorted(ANTIGRAVITY_SCOPES)),
                    json_text([PROJECT]),
                    json_text([]),
                    "active",
                    now,
                    now,
                ),
            )
            gw.credentials[ANTIGRAVITY_SUBJECT_ID] = raw_token
        elif token is not None:
            conn.execute(
                "UPDATE v24_subjects SET token_sha256=?, updated_at=? WHERE subject_id=?",
                (sha256(token.encode("ascii")).hexdigest(), now, ANTIGRAVITY_SUBJECT_ID),
            )
            gw.credentials[ANTIGRAVITY_SUBJECT_ID] = token
            issued_token = token

        if (
            conn.execute(
                "SELECT 1 FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (PROJECT, ANTIGRAVITY_SUBJECT_ID),
            ).fetchone()
            is None
        ):
            conn.execute(
                "INSERT INTO v25_project_members(project_id,subject_id,role,created_at) VALUES(?,?,?,?)",
                (PROJECT, ANTIGRAVITY_SUBJECT_ID, "member", now),
            )

        if (
            conn.execute(
                "SELECT 1 FROM v24_models WHERE model_id=?",
                (ANTIGRAVITY_MODEL_ID,),
            ).fetchone()
            is None
        ):
            model_status = "unavailable" if effective_mode == "BLOCKED" else "degraded"
            conn.execute(
                """INSERT INTO v24_models(model_id,provider,model,kind,capabilities,
                   status,quota_source,remaining_calls,priority,cost_per_1k_micros,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ANTIGRAVITY_MODEL_ID,
                    "google-antigravity",
                    f"agy-cli-{version}",
                    "real" if effective_mode != "MOCK_SYNTHETIC" else "mock",
                    json_text(["python.write"]),
                    model_status,
                    "not_configured" if effective_mode != "MOCK_SYNTHETIC" else "mock",
                    None,
                    95,
                    None,
                    now,
                    now,
                ),
            )

        agent_row = conn.execute(
            "SELECT * FROM v23_agents WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        if agent_row is None:
            marker = ACTOR.set("system:v40-registry")
            try:
                gw.api.agents.create(
                    conn,
                    {"name": "Antigravity Candidate", "capabilities": ["python.write"]},
                    internal_id=ANTIGRAVITY_AGENT_ID,
                )
            finally:
                ACTOR.reset(marker)

        profile = conn.execute(
            "SELECT 1 FROM v24_agent_profiles WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        if profile is None:
            conn.execute(
                """INSERT INTO v24_agent_profiles(agent_id,subject_id,kind,provider,
                   model_id,capabilities,supported_task_types,project_grants,status,
                   created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ANTIGRAVITY_AGENT_ID,
                    ANTIGRAVITY_SUBJECT_ID,
                    "candidate",
                    "google-antigravity",
                    ANTIGRAVITY_MODEL_ID,
                    json_text(["python.write"]),
                    json_text(["python"]),
                    json_text([PROJECT]),
                    "online",
                    now,
                    now,
                ),
            )

        avail_status = "blocked" if effective_mode == "BLOCKED" else "online"
        existing_meta = conn.execute(
            "SELECT last_heartbeat_at, last_task_id, last_result_status FROM v40_agent_metadata WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        if existing_meta is None:
            conn.execute(
                """INSERT INTO v40_agent_metadata(
                    agent_id,subject_id,agent_type,version,availability_status,
                    capabilities_json,supported_languages_json,workspace_scope_json,
                    execution_permissions_json,concurrency_limit,last_heartbeat_at,
                    last_task_id,last_result_status,cli_binary_path,cli_binary_sha256,
                    os_isolation_verified,os_isolation_detail_json,execution_mode,updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ANTIGRAVITY_AGENT_ID,
                    ANTIGRAVITY_SUBJECT_ID,
                    "candidate-cli-executor",
                    version,
                    avail_status,
                    json_text(capabilities),
                    json_text(supported_languages),
                    json_text(workspace_scope),
                    json_text(execution_permissions),
                    concurrency_limit,
                    now,
                    None,
                    None,
                    cli_info.get("binary_path"),
                    cli_info.get("binary_sha256"),
                    1 if iso.get("os_sandbox_ready_for_real_cli") else 0,
                    json_text(iso),
                    effective_mode,
                    now,
                ),
            )
            gw._event(
                conn,
                "v40.agent_registered",
                subject_id=ANTIGRAVITY_SUBJECT_ID,
                payload={
                    "agent_id": ANTIGRAVITY_AGENT_ID,
                    "version": version,
                    "execution_mode": effective_mode,
                    "os_isolation_verified": bool(iso.get("os_sandbox_ready_for_real_cli")),
                },
            )
        else:
            conn.execute(
                """UPDATE v40_agent_metadata SET version=?, availability_status=?,
                   capabilities_json=?, workspace_scope_json=?, execution_permissions_json=?,
                   concurrency_limit=?, cli_binary_path=?, cli_binary_sha256=?,
                   os_isolation_verified=?, os_isolation_detail_json=?, execution_mode=?,
                   updated_at=? WHERE agent_id=?""",
                (
                    version,
                    avail_status,
                    json_text(capabilities),
                    json_text(workspace_scope),
                    json_text(execution_permissions),
                    concurrency_limit,
                    cli_info.get("binary_path"),
                    cli_info.get("binary_sha256"),
                    1 if iso.get("os_sandbox_ready_for_real_cli") else 0,
                    json_text(iso),
                    effective_mode,
                    now,
                    ANTIGRAVITY_AGENT_ID,
                ),
            )

    return {
        "profile": get_candidate_profile(gw),
        "token": issued_token,
    }


def record_heartbeat(gw, token: str, note: str = "heartbeat") -> Dict[str, Any]:
    """Authenticated heartbeat from ``antigravity-candidate`` (least-privilege)."""
    subject = gw.authenticate(token)
    gw._require(subject, "execution.write", PROJECT)
    if subject["subject_id"] != ANTIGRAVITY_SUBJECT_ID:
        raise APIError(403, "FORBIDDEN")
    now = gw.clock()
    with gw.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM v40_agent_metadata WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        if row is None:
            raise APIError(404, "AGENT_NOT_REGISTERED")
        conn.execute(
            "UPDATE v40_agent_metadata SET last_heartbeat_at=?, updated_at=? WHERE agent_id=?",
            (now, now, ANTIGRAVITY_AGENT_ID),
        )
        gw._event(
            conn,
            "v40.agent_heartbeat",
            subject_id=subject["subject_id"],
            payload={"agent_id": ANTIGRAVITY_AGENT_ID, "note": str(note)[:120]},
        )
    return {"agent_id": ANTIGRAVITY_AGENT_ID, "heartbeat_at": now}


def get_candidate_profile(gw) -> Dict[str, Any]:
    """Assemble full M2 registry record + live execution history for ``antigravity-candidate``."""
    with gw.transaction() as conn:
        meta = conn.execute(
            "SELECT * FROM v40_agent_metadata WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        if meta is None:
            raise APIError(404, "AGENT_NOT_FOUND")
        agent_row = conn.execute(
            "SELECT mode, name FROM v23_agents WHERE agent_id=?",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()
        counts = dict(
            conn.execute(
                "SELECT verifier_status, COUNT(*) FROM v40_execution_attempts WHERE agent_id=? GROUP BY verifier_status",
                (ANTIGRAVITY_AGENT_ID,),
            ).fetchall()
        )
        recent = [
            {
                "attempt_id": r["attempt_id"],
                "task_id": r["task_id"],
                "generation": r["generation"],
                "execution_mode": r["execution_mode"],
                "provider": r["provider"],
                "backend": r["backend"],
                "requested_model": r["requested_model"],
                "actual_model": r["actual_model"],
                "model_display_name": r["model_display_name"],
                "model_confirmation_status": r["model_confirmation_status"],
                "model_evidence_source": r["model_evidence_source"],
                "completeness_status": r["completeness_status"],
                "provider_conversation_id": r["provider_conversation_id"],
                "provider_status": r["provider_status"],
                "cli_exit_code": r["cli_exit_code"],
                "verifier_status": r["verifier_status"],
                "verifier_reason": r["verifier_reason"],
                "reconciliation_state": r["reconciliation_state"],
                "started_at": r["started_at"],
                "finished_at": r["finished_at"],
            }
            for r in conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE agent_id=? ORDER BY started_at DESC LIMIT 20",
                (ANTIGRAVITY_AGENT_ID,),
            ).fetchall()
        ]
        active = conn.execute(
            """SELECT a.attempt_id, a.task_id, a.generation, a.workspace_id, a.started_at
               FROM v40_execution_attempts a
               JOIN v231_leases l ON l.attempt_id = a.attempt_id
               WHERE a.agent_id=? AND l.state='leased' LIMIT 1""",
            (ANTIGRAVITY_AGENT_ID,),
        ).fetchone()

    return {
        "agent_id": meta["agent_id"],
        "subject_id": meta["subject_id"],
        "name": agent_row["name"] if agent_row else "Antigravity Candidate",
        "agent_type": meta["agent_type"],
        "version": meta["version"],
        "availability_status": meta["availability_status"],
        "registry_mode": agent_row["mode"] if agent_row else "offline",
        "execution_mode": meta["execution_mode"],
        "capabilities": json.loads(meta["capabilities_json"]),
        "supported_languages": json.loads(meta["supported_languages_json"]),
        "workspace_scope": json.loads(meta["workspace_scope_json"]),
        "execution_permissions": json.loads(meta["execution_permissions_json"]),
        "concurrency_limit": meta["concurrency_limit"],
        "last_heartbeat_at": meta["last_heartbeat_at"],
        "last_task_id": meta["last_task_id"],
        "last_result_status": meta["last_result_status"],
        "cli_binary_path": meta["cli_binary_path"],
        "cli_binary_sha256": meta["cli_binary_sha256"],
        "os_isolation_verified": bool(meta["os_isolation_verified"]),
        "os_isolation_detail": json.loads(meta["os_isolation_detail_json"]),
        "active_attempt": dict(active) if active is not None else None,
        "history_counts": counts,
        "recent_attempts": recent,
    }
