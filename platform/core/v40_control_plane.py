"""V4.0 M1/M2/M3/M5/M6/M7 unified control-plane coordinator on top of ``PlatformV24``.

Reuses PlatformV24's SQLite store, subjects/RBAC, project memberships, approvals,
leases/generations, workspace locks, reconciliation state, ``v24_events`` and
``v23_audit``, while integrating:
* M1: Closed-loop task lifecycle + Execution & Conversation timeline + Model
      Provenance verifier + NDJSON transcript importer + Markdown/JSON exporter.
* M2: JJH Browser profile/template/session manager & localhost QA inspector.
* M3: ClaudeCage provenance verifier & workspace adapter boundary.
"""
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple
from uuid import uuid4

from . import v40_schema
from .d_runtime import DEFAULT_D_RUNTIME_ROOT, KNOWN_C_DRIVE_DISCLOSURES, audit_d_runtime_paths, validate_d_managed_path
from .service import APIError, PROJECT
from .v23_agents import json_text
from .v231_reliability import process_alive
from .v40_antigravity_cli import CliInspection, inspect_installed_cli, parse_stream_json
from .v40_bridges import (
    evaluate_grok_quota_snapshot,
    inspect_host_bridge,
    make_outbound_bridge_task,
    run_isolated_d_bridge_roundtrip,
    validate_bridge_task_envelope,
)
from .v40_browser import JJHBrowserManager
from .v40_conversation import (
    COMPLETENESS_LABELS,
    MODEL_CONFIRMATION_LABELS,
    TurnTranscript,
    build_timeline_from_turns,
    evaluate_model_provenance,
    export_timeline_markdown,
    load_previous_cli_session_logs,
    make_event_uid,
    persist_timeline_events,
    sanitize_payload,
    sanitize_text,
    split_and_parse_stream_turns,
)
from .v40_deepseek_harness import (
    inspect_deepseek_harness,
    parse_deepseek_session_events,
)
from .v40_evidence import EvidenceBundle, HostTestReceipt, compute_source_sha256, collect_evidence, parse_unittest_summary
from .v40_registry import (
    ANTIGRAVITY_AGENT_ID,
    ANTIGRAVITY_SUBJECT_ID,
    CODEX_REVIEWER_AGENT_ID,
    CODEX_REVIEWER_SUBJECT_ID,
    get_candidate_profile,
    record_heartbeat,
    register_candidate_agent,
    register_codex_reviewer,
)
from .v40_synthetic_cli import run_synthetic_agy
from .v40_verifier import VerificationDecision, VerificationPlan, VerificationStatus, verify_execution
from .v40_workspace import WorkspaceIsolation, WorkspacePolicy, assess_windows_isolation, _is_reparse_or_symlink, _same_or_under


_ID_RE = re.compile(r"[A-Za-z0-9_.-]{3,64}")
TASK_LEVEL_ATTEMPT_ID = "__task__"
HANDOFF_LABELS = {
    "real_auto": "真实自动",
    "real_manual_handoff": "真实人工交接",
    "mock": "模拟",
    "blocked": "阻断",
}
REVIEW_DECISION_LABELS = {
    "pending_independent_acceptance": "待独立验收",
    "approved": "独立复核通过",
    "rejected": "独立复核驳回",
    "blocked": "独立复核阻断",
    "not_ready": "尚未进入独立复核",
}
ALLOWED_EXECUTION_BACKENDS = (
    "antigravity_manual_handoff",
    "antigravity_cli",
    "mock_synthetic",
    "deepseek_harness",
    "claude_cage",
)


def _derive_failure_next_action(reason: str) -> str:
    code = str(reason or "").upper()
    if "QUOTA" in code:
        return "检查 Grok/执行通道额度快照（需剩余 > 10% 且未超过 900s 过期阈值），或转人工交接队列执行。"
    if "APPROVAL" in code:
        return "请操作员在控制台批准该任务后，再进行领取与执行。"
    if "RECONCILIATION" in code:
        return "请管理员核对中断尝试的工作区残留并完成对账处理后重试。"
    if "ACTION_DENIED" in code or "POLICY_VIOLATION" in code or "PATH_ESCAPE" in code:
        return "核查权限拒绝或越权路径动作；确认仅在 D 盘受管目录内操作后重新提交。"
    if "OS_ISOLATION" in code or "CLI" in code or "HEADLESS" in code:
        return "当前宿主自动 CLI 处于阻断态，请切换为『真实人工交接』领取执行并提交实测证据，或修复隔离环境后重测。"
    if "CAGE" in code or "HYPER" in code or "ACCOUNT_LOCKED" in code:
        return "ClaudeCage 在 Windows 家庭版缺少 Hyper-V 且账号未解锁，继续保持 BLOCKED，使用受管浏览器或人工交接。"
    if "REJECTED" in code:
        return "查看独立复核意见与失败项，修复后重新提交交付物和复现日志，再触发独立复核。"
    if "TEST" in code or "ARTIFACT" in code:
        return "补充或修复 D 盘实际交付文件及宿主核验测试回执，重新提交交付。"
    if "INTERRUPTED" in code or "INCOMPLETE" in code:
        return "检查会话是否空回复或中断，补充完整会话与测试证据后重新提交。"
    return "查看时间线和审计事件排查原因，必要时人工接管或退回返工。"


@dataclass(frozen=True)
class TaskPackage:
    task_id: str
    project_id: str
    agent_id: str
    workspace_id: str
    task_description: str
    allowed_paths: Tuple[str, ...]
    allowed_commands: Tuple[str, ...]
    timeout: int
    approval_id: Optional[str]
    attempt_id: Optional[str]
    evidence_requirements: Dict[str, Any]
    requested_model: str = "default"
    execution_backend: str = "antigravity_manual_handoff"
    acceptance_criteria: Tuple[str, ...] = ()
    input_refs: Tuple[str, ...] = ()
    bridge_request_id: Optional[str] = None
    assigned_executor: str = ANTIGRAVITY_SUBJECT_ID
    assigned_reviewer: str = CODEX_REVIEWER_SUBJECT_ID

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "project_id": self.project_id,
            "agent_id": self.agent_id,
            "workspace_id": self.workspace_id,
            "task_description": self.task_description,
            "requested_model": self.requested_model,
            "execution_backend": self.execution_backend,
            "acceptance_criteria": list(self.acceptance_criteria),
            "input_refs": list(self.input_refs),
            "bridge_request_id": self.bridge_request_id,
            "assigned_executor": self.assigned_executor,
            "assigned_reviewer": self.assigned_reviewer,
            "allowed_paths": list(self.allowed_paths),
            "allowed_commands": list(self.allowed_commands),
            "timeout": self.timeout,
            "approval_id": self.approval_id,
            "attempt_id": self.attempt_id,
            "evidence_requirements": dict(self.evidence_requirements),
        }


class V40ControlPlane:
    """Persistent V4.0 orchestrator layered directly over ``PlatformV24``."""

    def __init__(
        self,
        gw,
        *,
        sandbox_base: Optional[Path] = None,
        cli_inspection: Optional[CliInspection] = None,
        isolation_assessment: Optional[Dict[str, Any]] = None,
        auto_register: bool = True,
        candidate_token: Optional[str] = None,
        reviewer_token: Optional[str] = None,
        execution_mode: str = "BLOCKED",
    ):
        self.gw = gw
        v40_schema.ensure(gw.store, gw.clock())
        raw_sandbox = sandbox_base or os.environ.get("JJH_SANDBOX_BASE") or (gw.store.root / "v40-workspaces")
        sandbox_cand = Path(raw_sandbox)
        if os.environ.get("JJH_ENFORCE_D_DRIVE") == "1" or os.environ.get("JJH_RUNTIME_ROOT"):
            sandbox_cand.mkdir(parents=True, exist_ok=True)
            sandbox_cand = validate_d_managed_path(sandbox_cand, require_drive="D:")
        self.sandbox_base = sandbox_cand.resolve()
        self.sandbox_base.mkdir(parents=True, exist_ok=True)
        self.cli_inspection = cli_inspection if cli_inspection is not None else inspect_installed_cli()
        self.isolation_assessment = (
            isolation_assessment if isolation_assessment is not None else assess_windows_isolation()
        )
        self._active_cancels: Dict[str, threading.Event] = {}
        self.browser = JJHBrowserManager(gw)
        self.cage = self.browser.cage
        if auto_register:
            register_candidate_agent(
                gw,
                token=candidate_token,
                cli_inspection=self.cli_inspection,
                isolation_assessment=self.isolation_assessment,
                workspace_base=str(self.sandbox_base),
                execution_mode=execution_mode,
            )
            register_codex_reviewer(gw, token=reviewer_token)

    def _ensure_candidate_in_project(
        self, conn, project_id: str, *, include_reviewer: Optional[str] = None
    ) -> None:
        if (
            conn.execute(
                "SELECT 1 FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (project_id, ANTIGRAVITY_SUBJECT_ID),
            ).fetchone()
            is None
        ):
            conn.execute(
                "INSERT INTO v25_project_members(project_id,subject_id,role,created_at) VALUES(?,?,?,?)",
                (project_id, ANTIGRAVITY_SUBJECT_ID, "member", self.gw.clock()),
            )
        self.gw._set_project_grant(conn, ANTIGRAVITY_SUBJECT_ID, project_id, present=True)
        if include_reviewer:
            subj_exists = conn.execute(
                "SELECT 1 FROM v24_subjects WHERE subject_id=?", (include_reviewer,)
            ).fetchone()
            if subj_exists is not None:
                if (
                    conn.execute(
                        "SELECT 1 FROM v25_project_members WHERE project_id=? AND subject_id=?",
                        (project_id, include_reviewer),
                    ).fetchone()
                    is None
                ):
                    conn.execute(
                        "INSERT INTO v25_project_members(project_id,subject_id,role,created_at) VALUES(?,?,?,?)",
                        (project_id, include_reviewer, "operator", self.gw.clock()),
                    )
                self.gw._set_project_grant(conn, include_reviewer, project_id, present=True)

    def _task_project(self, conn, task_id: str) -> str:
        env = conn.execute(
            "SELECT project_id FROM v40_task_envelopes WHERE task_id=?", (task_id,)
        ).fetchone()
        if env is not None:
            return env["project_id"]
        link = self.gw._owned_link(conn, task_id)
        return link["project"]

    # ------------------------------------------------------------- M2 registry
    def register_agent(self, token: Optional[str] = None, execution_mode: str = "BLOCKED") -> Dict[str, Any]:
        return register_candidate_agent(
            self.gw,
            token=token,
            cli_inspection=self.cli_inspection,
            isolation_assessment=self.isolation_assessment,
            workspace_base=str(self.sandbox_base),
            execution_mode=execution_mode,
        )

    def agent_profile(self, admin_token: str) -> Dict[str, Any]:
        self.gw._admin(admin_token, "admin.read")
        return get_candidate_profile(self.gw)

    def heartbeat(self, agent_token: str, note: str = "heartbeat") -> Dict[str, Any]:
        return record_heartbeat(self.gw, agent_token, note=note)

    # ----------------------------------------------------------- M3 task/approval
    def create_task(
        self,
        submitter_token: str,
        *,
        title: str,
        task_description: str,
        idempotency_key: str,
        project_id: str = PROJECT,
        requested_model: str = "default",
        allowed_paths: Sequence[str] = (".",),
        allowed_commands: Sequence[str] = ("python", "py", "unittest"),
        timeout: int = 30,
        max_attempts: int = 2,
        require_tests: bool = True,
        minimum_tests: int = 1,
        approval_required: bool = True,
        workspace_id: Optional[str] = None,
        execution_backend: str = "antigravity_manual_handoff",
        acceptance_criteria: Sequence[str] = (),
        input_refs: Sequence[str] = (),
        bridge_request_id: Optional[str] = None,
        assigned_executor: str = ANTIGRAVITY_SUBJECT_ID,
        assigned_reviewer: str = CODEX_REVIEWER_SUBJECT_ID,
        grok_quota_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        """Create a task in JJH Builds and persist its M3 TaskPackage envelope & initial instruction."""
        if not isinstance(task_description, str) or not 1 <= len(task_description.strip()) <= 2000:
            raise APIError(400, "INVALID_TASK_DESCRIPTION")
        if type(timeout) is not int or not 1 <= timeout <= 600:
            raise APIError(400, "INVALID_TIMEOUT")
        if type(max_attempts) is not int or not 1 <= max_attempts <= 3:
            raise APIError(400, "INVALID_RETRY_POLICY")
        if not isinstance(allowed_paths, (list, tuple)) or not allowed_paths:
            raise APIError(400, "INVALID_ALLOWED_PATHS")
        if not isinstance(allowed_commands, (list, tuple)) or not allowed_commands:
            raise APIError(400, "INVALID_ALLOWED_COMMANDS")
        exec_backend = (execution_backend or "antigravity_manual_handoff").strip()
        if exec_backend not in ALLOWED_EXECUTION_BACKENDS:
            raise APIError(400, "UNSUPPORTED_EXECUTION_BACKEND")
        if not isinstance(acceptance_criteria, (list, tuple)):
            raise APIError(400, "INVALID_ACCEPTANCE_CRITERIA")
        if not isinstance(input_refs, (list, tuple)):
            raise APIError(400, "INVALID_INPUT_REFS")
        norm_criteria = [str(item).strip()[:300] for item in acceptance_criteria if str(item).strip()]
        norm_refs = [str(item).strip()[:300] for item in input_refs if str(item).strip()]
        norm_bridge_id = str(bridge_request_id).strip()[:120] if bridge_request_id else None
        norm_executor = (assigned_executor or ANTIGRAVITY_SUBJECT_ID).strip()[:64]
        norm_reviewer = (assigned_reviewer or CODEX_REVIEWER_SUBJECT_ID).strip()[:64]
        req_model = (requested_model or "default").strip()[:80] or "default"

        subject = self.gw.authenticate(submitter_token)
        self.gw._require_project_access(subject, project_id, write=True, required_scope="task.submit")

        raw_clock = self.gw.clock()
        quota_ref_now = (
            datetime.fromtimestamp(raw_clock, timezone.utc)
            if raw_clock >= 1_600_000_000
            else datetime.now(timezone.utc)
        )
        quota_eval = (
            evaluate_grok_quota_snapshot(grok_quota_snapshot, now=quota_ref_now)
            if grok_quota_snapshot is not None
            else None
        )
        if quota_eval is not None and not quota_eval.get("next_action"):
            quota_eval = {
                **quota_eval,
                "next_action": (
                    "额度检查通过"
                    if quota_eval.get("allowed")
                    else _derive_failure_next_action(quota_eval.get("reason", "QUOTA_BLOCKED"))
                ),
            }

        retry_policy = {"max_attempts": max_attempts, "retry_on": ["FAILED"]}
        evidence_req = {
            "require_tests": bool(require_tests),
            "minimum_tests": int(minimum_tests),
            "require_file_hashes": True,
            "require_host_verification": True,
        }
        v40_fp = hashlib.sha256(
            json_text(
                {
                    "project": project_id,
                    "title": title.strip(),
                    "desc": task_description.strip(),
                    "requested_model": req_model,
                    "paths": list(allowed_paths),
                    "cmds": list(allowed_commands),
                    "timeout": timeout,
                    "retry": retry_policy,
                    "evidence": evidence_req,
                    "approval_required": approval_required,
                    "execution_backend": exec_backend,
                    "acceptance_criteria": norm_criteria,
                    "input_refs": norm_refs,
                    "bridge_request_id": norm_bridge_id,
                }
            ).encode("utf-8")
        ).hexdigest()

        envelope = {
            "project": project_id,
            "title": title,
            "task_type": "python",
            "approval_required": bool(approval_required),
            "scenario": "standard",
            "channel": "api",
            "goal": f"v40:{v40_fp[:24]}:{task_description.strip()[:400]}",
        }
        task, replayed = self.gw.submit_task(submitter_token, envelope, idempotency_key)
        task_id = task["task_id"]

        with self.gw.transaction() as conn:
            self._ensure_candidate_in_project(
                conn,
                project_id,
                include_reviewer=norm_reviewer if norm_reviewer == CODEX_REVIEWER_SUBJECT_ID else None,
            )
            existing = conn.execute(
                "SELECT * FROM v40_task_envelopes WHERE task_id=?", (task_id,)
            ).fetchone()
            if existing is not None:
                if (
                    existing["task_description"] != task_description.strip()
                    or existing["project_id"] != project_id
                    or existing["requested_model"] != req_model
                    or json.loads(existing["allowed_paths_json"]) != list(allowed_paths)
                    or json.loads(existing["allowed_commands_json"]) != list(allowed_commands)
                    or existing["timeout_seconds"] != timeout
                    or (existing["execution_backend"] or "antigravity_cli") != exec_backend
                ):
                    raise APIError(409, "IDEMPOTENCY_CONFLICT")
                out = self._task_with_package(conn, task_id)
                if quota_eval is not None:
                    out["quota_gate"] = quota_eval
                return out, True

            ws_id = workspace_id or f"ws-{task_id}"
            if not _ID_RE.fullmatch(ws_id):
                raise APIError(400, "INVALID_WORKSPACE_ID")
            policy = WorkspacePolicy.create(
                ws_id,
                self.sandbox_base / ws_id,
                allowed_paths=allowed_paths,
                allowed_commands=allowed_commands,
            )
            now = self.gw.clock()
            clean_desc, red_count = sanitize_text(task_description.strip())
            conn.execute(
                """INSERT INTO v40_task_envelopes(
                    task_id,project_id,agent_id,workspace_id,workspace_root,
                    task_description,requested_model,allowed_paths_json,allowed_commands_json,
                    timeout_seconds,approval_id,idempotency_key,retry_policy_json,
                    evidence_requirements_json,execution_backend,acceptance_criteria_json,
                    input_refs_json,bridge_request_id,assigned_executor,assigned_reviewer,
                    created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    project_id,
                    ANTIGRAVITY_AGENT_ID,
                    ws_id,
                    str(policy.workspace_root),
                    task_description.strip(),
                    req_model,
                    json_text(list(allowed_paths)),
                    json_text(list(allowed_commands)),
                    timeout,
                    None,
                    idempotency_key,
                    json_text(retry_policy),
                    json_text(evidence_req),
                    exec_backend,
                    json_text(norm_criteria),
                    json_text(norm_refs),
                    norm_bridge_id,
                    norm_executor,
                    norm_reviewer,
                    now,
                ),
            )
            persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": make_event_uid(TASK_LEVEL_ATTEMPT_ID, 0, f"task_created:{task_id}"),
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": TASK_LEVEL_ATTEMPT_ID,
                        "generation": 0,
                        "seq": 1,
                        "turn_index": 0,
                        "sender_role": "user",
                        "sender_name": subject["subject_id"],
                        "event_type": "instruction",
                        "title": f"任务创建与初始指令: {title.strip()}",
                        "content_text": clean_desc,
                        "detail": {
                            "requested_model": req_model,
                            "execution_backend": exec_backend,
                            "acceptance_criteria": norm_criteria,
                            "input_refs": norm_refs,
                            "bridge_request_id": norm_bridge_id,
                            "workspace_id": ws_id,
                            "allowed_paths": list(allowed_paths),
                            "allowed_commands": list(allowed_commands),
                            "approval_required": bool(approval_required),
                        },
                        "completeness": "complete",
                        "redacted_count": red_count,
                        "created_at": now,
                    }
                ],
            )
            self.gw._event(
                conn,
                "v40.task_package_bound",
                project=project_id,
                task_id=task_id,
                subject_id=task["source_subject"],
                payload={
                    "workspace_id": ws_id,
                    "agent_id": ANTIGRAVITY_AGENT_ID,
                    "execution_backend": exec_backend,
                    "bridge_request_id": norm_bridge_id,
                    "requested_model": req_model,
                    "timeout": timeout,
                },
            )
            if quota_eval is not None and not quota_eval["allowed"]:
                from .v231_reliability import FENCE_TERMINAL, mark_fence

                q_attempt_id = "att_quota_" + uuid4().hex[:16]
                conn.execute(
                    """INSERT INTO v40_execution_attempts(
                        attempt_id,task_id,generation,agent_id,workspace_id,workspace_path,
                        execution_mode,provider,backend,requested_model,model_confirmation_status,
                        model_evidence_source,completeness_status,turns_json,
                        verifier_status,verifier_reason,reconciliation_state,
                        handoff_mode,failure_category,next_action,started_at,finished_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        q_attempt_id,
                        task_id,
                        0,
                        ANTIGRAVITY_AGENT_ID,
                        ws_id,
                        str(policy.workspace_root),
                        "BLOCKED",
                        "grokbot-quota-gate",
                        exec_backend,
                        req_model,
                        "unconfirmed",
                        "quota_gate_blocked",
                        "incomplete",
                        "[]",
                        "BLOCKED",
                        quota_eval["reason"],
                        "none",
                        "blocked",
                        "QUOTA_GATE_BLOCKED",
                        quota_eval["next_action"],
                        now,
                        now,
                    ),
                )
                mark_fence(conn, task_id, FENCE_TERMINAL, now, blocker=quota_eval["reason"])
                self.gw.api._state(conn, task_id, "failed")
                persist_timeline_events(
                    conn,
                    [
                        {
                            "event_uid": make_event_uid(q_attempt_id, 0, "quota_gate_blocked"),
                            "project_id": project_id,
                            "task_id": task_id,
                            "attempt_id": q_attempt_id,
                            "generation": 0,
                            "seq": 2,
                            "turn_index": 0,
                            "sender_role": "policy_guard",
                            "sender_name": "GrokBot Quota Gate",
                            "event_type": "permission_denied",
                            "title": f"额度门禁 fail-closed 阻断: {quota_eval['reason']}",
                            "content_text": quota_eval["next_action"],
                            "detail": quota_eval,
                            "completeness": "incomplete",
                            "redacted_count": 0,
                            "created_at": now,
                        }
                    ],
                )
                self.gw._event(
                    conn,
                    "v40.quota_blocked",
                    project=project_id,
                    task_id=task_id,
                    subject_id=subject["subject_id"],
                    payload=quota_eval,
                )
            out = self._task_with_package(conn, task_id)
            if quota_eval is not None:
                out["quota_gate"] = quota_eval
            return out, replayed

    def approve_task(
        self,
        reviewer_token: str,
        task_id: str,
        *,
        approved: bool = True,
        revision: Optional[int] = None,
        note: str = "",
    ) -> Dict[str, Any]:
        """Human/independent-reviewer approval before execution (M3 + M7)."""
        detail = self.gw.get_task(reviewer_token, task_id)
        rev = detail["revision"] if revision is None else revision
        updated = self.gw.decide_approval(reviewer_token, task_id, approved, rev)
        worker_task = self.gw.api.engine.get(task_id)
        approval_id = worker_task.get("approval_ref")
        reviewer_subj = self.gw.authenticate(reviewer_token)["subject_id"]
        now = self.gw.clock()
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            conn.execute(
                "UPDATE v40_task_envelopes SET approval_id=? WHERE task_id=?",
                (approval_id, task_id),
            )
            persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": make_event_uid(TASK_LEVEL_ATTEMPT_ID, 0, f"approval:{task_id}:{rev}:{approved}"),
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": TASK_LEVEL_ATTEMPT_ID,
                        "generation": 0,
                        "seq": 2,
                        "turn_index": 0,
                        "sender_role": "reviewer",
                        "sender_name": reviewer_subj,
                        "event_type": "approval",
                        "title": "执行前人工审批通过" if approved else "执行前人工审批拒绝",
                        "content_text": (
                            f"审批决定: {'通过 (APPROVED)' if approved else '拒绝 (REJECTED)'}"
                            + (f" · 审批单号: {approval_id}" if approval_id else "")
                            + (f" · 备注: {note}" if note else "")
                        ),
                        "detail": {"approved": approved, "approval_id": approval_id, "revision": rev, "note": note},
                        "completeness": "complete",
                        "redacted_count": 0,
                        "created_at": now,
                    }
                ],
            )
            self.gw._event(
                conn,
                "v40.execution_approved" if approved else "v40.execution_rejected",
                project=project_id,
                task_id=task_id,
                subject_id=reviewer_subj,
                payload={"approval_id": approval_id, "approved": approved},
            )
        return {**updated, "approval_id": approval_id}

    def get_task_package(self, token: str, task_id: str, attempt_id: Optional[str] = None) -> TaskPackage:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=False, required_scope="task.read")
            return self._load_package(conn, task_id, attempt_id=attempt_id)

    def _load_package(self, conn, task_id: str, attempt_id: Optional[str] = None) -> TaskPackage:
        env = conn.execute(
            "SELECT * FROM v40_task_envelopes WHERE task_id=?", (task_id,)
        ).fetchone()
        if env is None:
            raise APIError(404, "TASK_PACKAGE_NOT_FOUND")
        worker_task = self.gw.api.engine.get(task_id)
        approval_ref = worker_task.get("approval_ref")
        approval_rec = self.gw.api.store.read_approval(approval_ref) if approval_ref else None
        approved_ok = bool(approval_rec and approval_rec.get("state") == "APPROVED")
        approval_id = env["approval_id"] or (approval_ref if approved_ok else None)
        if approval_id and not env["approval_id"]:
            conn.execute(
                "UPDATE v40_task_envelopes SET approval_id=? WHERE task_id=?",
                (approval_id, task_id),
            )
        keys = set(env.keys())
        return TaskPackage(
            task_id=env["task_id"],
            project_id=env["project_id"],
            agent_id=env["agent_id"],
            workspace_id=env["workspace_id"],
            task_description=env["task_description"],
            requested_model=env["requested_model"],
            execution_backend=(env["execution_backend"] if "execution_backend" in keys else None) or "antigravity_cli",
            acceptance_criteria=tuple(json.loads(env["acceptance_criteria_json"])) if "acceptance_criteria_json" in keys and env["acceptance_criteria_json"] else (),
            input_refs=tuple(json.loads(env["input_refs_json"])) if "input_refs_json" in keys and env["input_refs_json"] else (),
            bridge_request_id=env["bridge_request_id"] if "bridge_request_id" in keys else None,
            assigned_executor=(env["assigned_executor"] if "assigned_executor" in keys else None) or ANTIGRAVITY_SUBJECT_ID,
            assigned_reviewer=(env["assigned_reviewer"] if "assigned_reviewer" in keys else None) or CODEX_REVIEWER_SUBJECT_ID,
            allowed_paths=tuple(json.loads(env["allowed_paths_json"])),
            allowed_commands=tuple(json.loads(env["allowed_commands_json"])),
            timeout=env["timeout_seconds"],
            approval_id=approval_id,
            attempt_id=attempt_id,
            evidence_requirements=json.loads(env["evidence_requirements_json"]),
        )

    def _task_with_package(self, conn, task_id: str) -> Dict[str, Any]:
        task = self.gw._task_view(conn, self.gw._owned_link(conn, task_id))
        pkg = self._load_package(conn, task_id)
        return {**task, "task_package": pkg.to_dict(), "workspace_id": pkg.workspace_id}

    # ----------------------------------------------------------- M3/M5 claim & deliver
    def claim_task_for_candidate(self, agent_token: str, task_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Claim queued & approved work for ``antigravity-candidate`` with workspace lock."""
        subject = self.gw.authenticate(agent_token)
        if subject["subject_id"] != ANTIGRAVITY_SUBJECT_ID:
            raise APIError(403, "FORBIDDEN")

        target_project = PROJECT
        if task_id is not None:
            with self.gw.transaction() as conn:
                target_project = self._task_project(conn, task_id)
                self._ensure_candidate_in_project(conn, target_project)
            detail = self.gw.get_task(agent_token, task_id)
            if detail["state"] == "awaiting_approval":
                raise APIError(409, "HUMAN_APPROVAL_REQUIRED")
            if detail["state"] == "needs_reconciliation":
                raise APIError(409, "RECONCILIATION_REQUIRED")
            with self.gw.transaction() as conn:
                env = conn.execute("SELECT * FROM v40_task_envelopes WHERE task_id=?", (task_id,)).fetchone()
                if env is not None:
                    retry_cfg = json.loads(env["retry_policy_json"])
                    attempts_count = conn.execute(
                        "SELECT COUNT(*) FROM v40_execution_attempts WHERE task_id=?", (task_id,)
                    ).fetchone()[0]
                    if attempts_count >= int(retry_cfg.get("max_attempts", 2)):
                        raise APIError(409, "RETRY_LIMIT_EXCEEDED")
        else:
            self.gw._require(subject, "execution.write", PROJECT)

        ws_name = None
        if task_id is not None:
            with self.gw.transaction() as conn:
                row = conn.execute(
                    "SELECT workspace_id FROM v40_task_envelopes WHERE task_id=?", (task_id,)
                ).fetchone()
                if row is not None:
                    ws_name = row["workspace_id"]

        work = self.gw.claim_step(agent_token, workspace=ws_name, task_id=task_id)
        if work is None:
            return None

        claimed_task_id = work["task_id"]
        with self.gw.transaction() as conn:
            pkg = self._load_package(conn, claimed_task_id, attempt_id=work["attempt_id"])
            env_row = conn.execute(
                "SELECT workspace_root, requested_model FROM v40_task_envelopes WHERE task_id=?",
                (claimed_task_id,),
            ).fetchone()
            meta = conn.execute(
                "SELECT execution_mode FROM v40_agent_metadata WHERE agent_id=?",
                (ANTIGRAVITY_AGENT_ID,),
            ).fetchone()
            exec_mode = meta["execution_mode"] if meta else "BLOCKED"
            backend_name = "mock_synthetic" if exec_mode == "MOCK_SYNTHETIC" else "antigravity_cli"
            now = self.gw.clock()
            conn.execute(
                """INSERT INTO v40_execution_attempts(
                    attempt_id,task_id,generation,agent_id,workspace_id,workspace_path,
                    execution_mode,provider,backend,requested_model,model_confirmation_status,
                    model_evidence_source,completeness_status,turns_json,
                    verifier_status,reconciliation_state,started_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    work["attempt_id"],
                    claimed_task_id,
                    work["generation"],
                    ANTIGRAVITY_AGENT_ID,
                    pkg.workspace_id,
                    env_row["workspace_root"],
                    exec_mode,
                    "google-antigravity",
                    backend_name,
                    env_row["requested_model"],
                    "unconfirmed",
                    "pending_execution",
                    "complete",
                    "[]",
                    "PENDING",
                    "none",
                    now,
                ),
            )
            conn.execute(
                "UPDATE v40_agent_metadata SET last_task_id=?, last_heartbeat_at=?, updated_at=? WHERE agent_id=?",
                (claimed_task_id, now, now, ANTIGRAVITY_AGENT_ID),
            )
            self.gw._event(
                conn,
                "v40.attempt_started",
                project=pkg.project_id,
                task_id=claimed_task_id,
                subject_id=ANTIGRAVITY_SUBJECT_ID,
                payload={
                    "attempt_id": work["attempt_id"],
                    "generation": work["generation"],
                    "workspace_id": pkg.workspace_id,
                    "execution_mode": exec_mode,
                    "requested_model": env_row["requested_model"],
                },
            )
        return {
            **work,
            "task_package": pkg.to_dict(),
            "workspace_root": env_row["workspace_root"],
            "execution_mode": exec_mode,
        }

    def workspace_isolation_for(self, task_id: str) -> WorkspaceIsolation:
        with self.gw.transaction() as conn:
            env = conn.execute(
                "SELECT * FROM v40_task_envelopes WHERE task_id=?", (task_id,)
            ).fetchone()
            if env is None:
                raise APIError(404, "TASK_PACKAGE_NOT_FOUND")
            policy = WorkspacePolicy.create(
                env["workspace_id"],
                Path(env["workspace_root"]),
                allowed_paths=json.loads(env["allowed_paths_json"]),
                allowed_commands=json.loads(env["allowed_commands_json"]),
            )
            return WorkspaceIsolation(policy)

    def submit_attempt_delivery(
        self,
        agent_token: str,
        *,
        task_id: str,
        attempt_id: str,
        generation: int,
        bundle: EvidenceBundle,
        os_isolation_required: bool,
        os_isolation_verified: bool,
        provider: str = "google-antigravity",
        backend: Optional[str] = None,
        requested_model: Optional[str] = None,
        actual_model: Optional[str] = None,
        model_display_name: Optional[str] = None,
        model_evidence_source: Optional[str] = None,
        turns_override: Optional[Sequence[TurnTranscript]] = None,
        handoff_mode: Optional[str] = None,
        runner_session_id: Optional[str] = None,
        token_usage: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Host-side verification, timeline recording, and idempotent delivery of one attempt."""
        self.gw._strict_generation(generation)
        subject = self.gw.authenticate(agent_token)
        if subject["subject_id"] != ANTIGRAVITY_SUBJECT_ID:
            raise APIError(403, "FORBIDDEN")

        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require(subject, "execution.write", project_id)
            attempt_row = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if attempt_row is None or attempt_row["task_id"] != task_id:
                raise APIError(404, "ATTEMPT_NOT_FOUND")
            lease_row = conn.execute(
                "SELECT * FROM v231_leases WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            latest_gen = conn.execute(
                "SELECT MAX(generation) FROM v231_leases WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            if lease_row is None or generation != attempt_row["generation"] or generation != latest_gen:
                self.gw._event(
                    conn,
                    "v40.delivery_rejected_fenced",
                    project=project_id,
                    task_id=task_id,
                    subject_id=ANTIGRAVITY_SUBJECT_ID,
                    payload={"attempt_id": attempt_id, "presented_generation": generation, "latest_generation": latest_gen},
                )
                raise APIError(409, "LEASE_FENCED")

            existing_ev = conn.execute(
                "SELECT * FROM v40_evidence_records WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if existing_ev is not None:
                if existing_ev["bundle_sha256"] == bundle.bundle_sha256:
                    return {
                        "idempotent_replay": True,
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "generation": generation,
                        "verifier_status": attempt_row["verifier_status"],
                        "verifier_reason": attempt_row["verifier_reason"],
                        "bundle_sha256": existing_ev["bundle_sha256"],
                        "task_state": self.gw.get_task(agent_token, task_id)["state"],
                    }
                raise APIError(409, "DUPLICATE_DELIVERY_CONFLICT")

            pkg = self._load_package(conn, task_id, attempt_id=attempt_id)
            worker_task = self.gw.api.engine.get(task_id)
            approval_ref = worker_task.get("approval_ref")
            approval_rec = self.gw.api.store.read_approval(approval_ref) if approval_ref else None
            approval_ok = bool(approval_rec and approval_rec.get("state") == "APPROVED")

        plan = VerificationPlan(
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            workspace_id=pkg.workspace_id,
            approval_id=pkg.approval_id,
            approval_granted=bool(approval_ok) or (not worker_task.get("approval_required")),
            os_isolation_required=os_isolation_required,
            os_isolation_verified=os_isolation_verified,
            require_tests=bool(pkg.evidence_requirements.get("require_tests", True)),
            minimum_tests=int(pkg.evidence_requirements.get("minimum_tests", 1)),
            require_file_changes=True,
        )
        decision: VerificationDecision = verify_execution(plan, bundle)
        now = self.gw.clock()
        recon_state = "required" if decision.status == VerificationStatus.UNKNOWN else "none"
        conv_id = bundle.parsed_stream.get("conversation_id")
        prov_status = bundle.parsed_stream.get("provider_status")
        cli_exit = bundle.process_record.get("returncode")

        eff_req_model = requested_model or pkg.requested_model or "default"
        eff_backend = backend or ("mock_synthetic" if bundle.execution_mode == "MOCK_SYNTHETIC" else "antigravity_cli")
        eff_act_model = actual_model if actual_model is not None else bundle.parsed_stream.get("actual_model")
        eff_disp_name = model_display_name if model_display_name is not None else bundle.parsed_stream.get("model_display_name")
        eff_ev_src = model_evidence_source or bundle.parsed_stream.get("model_evidence_source") or "none"

        # Build timeline events for this attempt
        if turns_override is not None:
            turns_to_record = list(turns_override)
        else:
            raw_stdout = bundle.process_record.get("stdout") or ""
            if raw_stdout.strip():
                parsed_obj = parse_stream_json(raw_stdout)
            else:
                # Rehydrate from parsed_stream summary if stdout was omitted
                from .v40_antigravity_cli import ParsedStreamJson, ParsedToolAction

                actions_rehydrated = tuple(
                    ParsedToolAction(
                        step_index=int(a.get("step_index", -1)),
                        tool_name=str(a.get("tool_name", "")),
                        state=str(a.get("state", "DONE")),
                        parameters=dict(a.get("parameters") or {}),
                        output=a.get("output"),
                        error_type=a.get("error_type"),
                        error_message=a.get("error_message"),
                        duration_seconds=a.get("duration_seconds"),
                    )
                    for a in (bundle.parsed_stream.get("actions") or [])
                )
                parsed_obj = ParsedStreamJson(
                    conversation_id=conv_id,
                    init_cwd=bundle.parsed_stream.get("init_cwd"),
                    permission_mode=bundle.parsed_stream.get("permission_mode"),
                    tools=(),
                    actions=actions_rehydrated,
                    provider_status=prov_status,
                    provider_response=bundle.parsed_stream.get("provider_response"),
                    denied_actions=tuple(bundle.parsed_stream.get("denied_actions") or ()),
                    usage=dict(bundle.parsed_stream.get("usage") or {}),
                    has_init=bool(bundle.parsed_stream.get("has_init")),
                    has_result=bool(bundle.parsed_stream.get("has_result")),
                    malformed_lines=(),
                    warnings=tuple(bundle.parsed_stream.get("warnings") or ()),
                    actual_model=eff_act_model,
                    model_display_name=eff_disp_name,
                    model_evidence_source=eff_ev_src,
                )
            if eff_act_model and not parsed_obj.actual_model:
                parsed_obj.actual_model = eff_act_model
                parsed_obj.model_evidence_source = eff_ev_src
            if eff_disp_name and not parsed_obj.model_display_name:
                parsed_obj.model_display_name = eff_disp_name
                parsed_obj.model_evidence_source = eff_ev_src
            turns_to_record = [
                TurnTranscript(
                    turn_index=1,
                    prompt=pkg.task_description,
                    requested_model=eff_req_model,
                    parsed=parsed_obj,
                    exit_code=cli_exit if type(cli_exit) is int else None,
                )
            ]

        tl_events, prov_info, comp_status = build_timeline_from_turns(
            project_id=pkg.project_id,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            agent_id=ANTIGRAVITY_AGENT_ID,
            provider=provider,
            backend=eff_backend,
            turns=turns_to_record,
            base_time=now,
        )
        # If blocked before spawn, add explicit policy_guard blocked event
        if bundle.process_record.get("blocked_before_spawn"):
            comp_status = "incomplete"
            tl_events.append(
                {
                    "event_uid": make_event_uid(attempt_id, 1, "blocked_before_spawn"),
                    "project_id": pkg.project_id,
                    "task_id": task_id,
                    "attempt_id": attempt_id,
                    "generation": generation,
                    "seq": len(tl_events) + 1,
                    "turn_index": 1,
                    "sender_role": "policy_guard",
                    "sender_name": "Policy/Guard",
                    "event_type": "permission_denied",
                    "title": f"执行前安全阻断: {decision.reason}",
                    "content_text": f"宿主机安全门禁阻止启动: {decision.reason} ({bundle.policy_denials})",
                    "detail": {"reason": decision.reason, "policy_denials": bundle.policy_denials},
                    "completeness": "incomplete",
                    "redacted_count": 0,
                    "created_at": now + 0.5,
                }
            )

        # Add host independent verifier status note
        tl_events.append(
            {
                "event_uid": make_event_uid(attempt_id, len(turns_to_record), f"verifier:{decision.status.value}"),
                "project_id": pkg.project_id,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "generation": generation,
                "seq": len(tl_events) + 1,
                "turn_index": len(turns_to_record),
                "sender_role": "system",
                "sender_name": "host:v40_verifier",
                "event_type": "status_note",
                "title": f"宿主侧独立核验结论: {decision.status.value}",
                "content_text": (
                    f"验证状态: {decision.status.value} · 原因: {decision.reason} · "
                    f"证据包 SHA-256: {bundle.bundle_sha256[:16]}…"
                ),
                "detail": {
                    "verifier_status": decision.status.value,
                    "verifier_reason": decision.reason,
                    "bundle_sha256": bundle.bundle_sha256,
                    "checks": list(decision.checks),
                },
                "completeness": comp_status,
                "redacted_count": 0,
                "created_at": now + 0.9,
            }
        )

        with self.gw.transaction() as conn:
            evidence_id = "evd_" + uuid4().hex
            conn.execute(
                """INSERT INTO v40_evidence_records(
                    evidence_id,attempt_id,task_id,generation,bundle_sha256,
                    file_hashes_json,test_receipt_json,process_record_json,
                    verifier_checks_json,verified_by,verified_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    evidence_id,
                    attempt_id,
                    task_id,
                    generation,
                    bundle.bundle_sha256,
                    json_text(bundle.file_hashes),
                    json_text(bundle.host_test_receipt.to_dict() if bundle.host_test_receipt else None),
                    json_text({k: v for k, v in bundle.process_record.items() if k not in ("stdout", "stderr")}),
                    json_text(list(decision.checks)),
                    "host:v40_verifier",
                    now,
                ),
            )
            eff_handoff_mode = handoff_mode or (
                "mock"
                if bundle.execution_mode == "MOCK_SYNTHETIC"
                else ("real_manual_handoff" if bundle.execution_mode == "REAL_MANUAL_HANDOFF" else ("blocked" if decision.status == VerificationStatus.BLOCKED else "real_auto"))
            )
            fail_cat = None if decision.status == VerificationStatus.SUCCESS else decision.reason
            next_act = None if decision.status == VerificationStatus.SUCCESS else _derive_failure_next_action(decision.reason)
            usage_payload = token_usage if token_usage is not None else (bundle.parsed_stream.get("usage") or None)
            conn.execute(
                """UPDATE v40_execution_attempts SET
                    provider=?, backend=?, requested_model=?, actual_model=?,
                    model_display_name=?, model_confirmation_status=?, model_evidence_source=?,
                    completeness_status=?, turns_json=?,
                    provider_conversation_id=?, provider_status=?, cli_exit_code=?,
                    verifier_status=?, verifier_reason=?, reconciliation_state=?,
                    evidence_bundle_json=?, handoff_mode=?, runner_session_id=?,
                    token_usage_json=?, failure_category=?, next_action=?, finished_at=?
                   WHERE attempt_id=?""",
                (
                    prov_info["provider"],
                    prov_info["backend"],
                    prov_info["requested_model"],
                    prov_info["actual_model"],
                    prov_info["model_display_name"],
                    prov_info["model_confirmation_status"],
                    prov_info["model_evidence_source"],
                    comp_status,
                    json_text(prov_info["turns"]),
                    conv_id or prov_info["provider_conversation_id"],
                    prov_status,
                    cli_exit if type(cli_exit) is int else None,
                    decision.status.value,
                    decision.reason,
                    recon_state,
                    json_text(bundle.to_dict()),
                    eff_handoff_mode,
                    runner_session_id or conv_id,
                    json_text(usage_payload) if usage_payload is not None else "{}",
                    fail_cat,
                    next_act,
                    now,
                    attempt_id,
                ),
            )
            persist_timeline_events(conn, tl_events)
            conn.execute(
                "UPDATE v40_agent_metadata SET last_result_status=?, last_heartbeat_at=?, updated_at=? WHERE agent_id=?",
                (decision.status.value, now, now, ANTIGRAVITY_AGENT_ID),
            )
            self.gw._event(
                conn,
                "v40.evidence_verified",
                project=pkg.project_id,
                task_id=task_id,
                subject_id="system:host-verifier",
                payload={
                    "attempt_id": attempt_id,
                    "generation": generation,
                    "verifier_status": decision.status.value,
                    "reason": decision.reason,
                    "bundle_sha256": bundle.bundle_sha256,
                    "model_confirmation_status": prov_info["model_confirmation_status"],
                },
            )
            if bundle.observed_violations:
                self.gw._event(
                    conn,
                    "v40.security_violation",
                    project=pkg.project_id,
                    task_id=task_id,
                    subject_id=ANTIGRAVITY_SUBJECT_ID,
                    payload={"attempt_id": attempt_id, "violations": bundle.observed_violations},
                )

        if decision.status == VerificationStatus.SUCCESS:
            summary_payload = json.dumps(
                {
                    "attempt_id": attempt_id,
                    "generation": generation,
                    "workspace_id": pkg.workspace_id,
                    "source_sha256": bundle.source_sha256,
                    "bundle_sha256": bundle.bundle_sha256,
                    "files": sorted(bundle.file_hashes.keys()),
                    "model_confirmation_status": prov_info["model_confirmation_status"],
                    "actual_model": prov_info["actual_model"],
                    "tests": {
                        "executed": bundle.host_test_receipt.executed,
                        "passed": bundle.host_test_receipt.passed,
                        "failed": bundle.host_test_receipt.failed,
                        "exit_code": bundle.host_test_receipt.exit_code,
                    } if bundle.host_test_receipt else None,
                },
                ensure_ascii=False,
            )
            task_view = self.gw.finish_step(
                agent_token, attempt_id, generation, output=summary_payload[:19000], accepted=True
            )
        elif decision.status == VerificationStatus.UNKNOWN:
            self.gw.record_effect(
                agent_token,
                attempt_id,
                generation,
                f"v40.attempt.{attempt_id[:24]}",
                "workspace.execution_uncertain",
                idempotent=False,
                detail=decision.reason[:180],
            )
            task_view = self.gw.finish_step(
                agent_token, attempt_id, generation, error="EXECUTION_INTERRUPTED"
            )
        else:
            mapped_error = (
                "EXECUTION_TIMEOUT" if bundle.process_record.get("timed_out") else "ADAPTER_ERROR"
            )
            task_view = self.gw.finish_step(
                agent_token, attempt_id, generation, error=mapped_error
            )
            if decision.status == VerificationStatus.BLOCKED and task_view["state"] in ("queued", "rework"):
                with self.gw.transaction() as conn:
                    self.gw._event(
                        conn,
                        "v40.execution_blocked",
                        project=pkg.project_id,
                        task_id=task_id,
                        subject_id="system:host-verifier",
                        payload={"attempt_id": attempt_id, "reason": decision.reason},
                    )

        return {
            "idempotent_replay": False,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "generation": generation,
            "verifier_status": decision.status.value,
            "verifier_reason": decision.reason,
            "checks": list(decision.checks),
            "bundle_sha256": bundle.bundle_sha256,
            "model_provenance": prov_info,
            "completeness_status": comp_status,
            "handoff_mode": eff_handoff_mode,
            "handoff_label": HANDOFF_LABELS.get(eff_handoff_mode, eff_handoff_mode),
            "failure_category": fail_cat,
            "next_action": next_act,
            "task_state": task_view["state"],
        }

    # --------------------------------- M1 Mock Execution & Transcript Importer
    def run_mock_attempt(
        self,
        caller_token: str,
        task_id: str,
        *,
        behavior: str = "normal",
        requested_model: Optional[str] = None,
        actual_model: Optional[str] = None,
        model_display_name: Optional[str] = None,
        model_evidence_source: Optional[str] = None,
        multi_turn_models: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Run one explicitly-labeled ``MOCK_SYNTHETIC`` attempt for ``task_id``."""
        subject = self.gw.authenticate(caller_token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)
            if "task.trigger" not in subject["scopes"] and "admin.write" not in subject["scopes"] and "execution.write" not in subject["scopes"]:
                raise APIError(403, "FORBIDDEN")

        cand_token = self.gw.credentials.get(ANTIGRAVITY_SUBJECT_ID)
        if not cand_token:
            reg = self.register_agent(execution_mode="MOCK_SYNTHETIC")
            cand_token = reg["token"]
        else:
            self.register_agent(token=cand_token, execution_mode="MOCK_SYNTHETIC")

        work = self.claim_task_for_candidate(cand_token, task_id=task_id)
        if work is None:
            raise APIError(409, "TASK_NOT_CLAIMABLE")

        attempt_id = work["attempt_id"]
        generation = work["generation"]
        iso = self.workspace_isolation_for(task_id)
        before_files, _ = iso.snapshot_files()

        proc_rec = run_synthetic_agy(
            iso,
            task_id=task_id,
            behavior=behavior,
            timeout=int(work["task_package"].get("timeout", 30)),
        )
        parsed = parse_stream_json(proc_rec.get("stdout", ""))
        if actual_model:
            parsed.actual_model = actual_model
            parsed.model_evidence_source = model_evidence_source or "synthetic_receipt:actual_model"
        elif model_display_name:
            parsed.model_display_name = model_display_name
            parsed.model_evidence_source = model_evidence_source or "synthetic_receipt:model_display_name"

        turns_override = None
        if multi_turn_models:
            turns_override = []
            for idx, m_spec in enumerate(multi_turn_models, start=1):
                t_parsed = parse_stream_json(proc_rec.get("stdout", "")) if idx == len(multi_turn_models) else parse_stream_json(
                    "\n".join([
                        json.dumps({"event": "init", "conversation_id": parsed.conversation_id or f"conv-{attempt_id[:8]}", "init": {"cwd": iso.root_real, "permission_mode": "synthetic", "tools": ["read_file"]}}),
                        json.dumps({"event": "result", "result": {"conversation_id": parsed.conversation_id or f"conv-{attempt_id[:8]}", "status": "SUCCESS", "response": m_spec.get("reply", f"第 {idx} 轮处理完成"), "denied_actions": [], "usage": {"input_tokens": 200, "output_tokens": 60, "total_tokens": 260}}}),
                    ])
                )
                t_parsed.actual_model = m_spec.get("actual_model")
                t_parsed.model_display_name = m_spec.get("model_display_name")
                t_parsed.model_evidence_source = m_spec.get("evidence_source") or ("provider_event:turn_model" if m_spec.get("actual_model") else "none")
                turns_override.append(
                    TurnTranscript(
                        turn_index=idx,
                        prompt=m_spec.get("prompt") or (work["task_package"]["task_description"] if idx == 1 else f"第 {idx} 轮模型切换继续执行"),
                        requested_model=m_spec.get("requested_model") or requested_model or work["task_package"].get("requested_model", "default"),
                        parsed=t_parsed,
                        exit_code=0,
                    )
                )

        bundle = collect_evidence(
            iso,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            execution_mode="MOCK_SYNTHETIC",
            before_files=before_files,
            process_record=proc_rec,
            parsed=parsed,
            run_host_tests=True,
            os_isolation_verified=False,
        )
        return self.submit_attempt_delivery(
            cand_token,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            bundle=bundle,
            os_isolation_required=False,
            os_isolation_verified=False,
            provider="google-antigravity",
            backend="MOCK_SYNTHETIC (本地受控模拟后端)",
            requested_model=requested_model or work["task_package"].get("requested_model", "default"),
            actual_model=actual_model,
            model_display_name=model_display_name,
            model_evidence_source=model_evidence_source,
            turns_override=turns_override,
        )

    def import_task_transcript(
        self,
        token: str,
        task_id: str,
        data: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Import a single or multi-turn ``stream-json`` log (or the real previous
        headless CLI session ``9f236495-521b-4309-bf03-acefa2800f2e``) into ``task_id``.
        """
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_TRANSCRIPT_IMPORT")
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)

        source = data.get("source", "raw_ndjson")
        if source == "previous_cli_session":
            loaded = load_previous_cli_session_logs()
            raw_ndjson = loaded["combined_ndjson"]
            prompts = loaded["prompts"]
            req_models = loaded["requested_models"]
            provider = "google-antigravity"
            backend = "antigravity-cli-headless (imported log)"
        else:
            raw_ndjson = data.get("ndjson") or ""
            if not isinstance(raw_ndjson, str) or not raw_ndjson.strip():
                raise APIError(400, "EMPTY_TRANSCRIPT_NDJSON")
            prompts = data.get("prompts") if isinstance(data.get("prompts"), list) else [data.get("prompt") or "导入会话指令"]
            req_models = data.get("requested_models") if isinstance(data.get("requested_models"), list) else [data.get("requested_model") or "default"]
            provider = str(data.get("provider") or "google-antigravity")[:64]
            backend = str(data.get("backend") or "imported_stream_json")[:80]

        turns = split_and_parse_stream_turns(
            raw_ndjson,
            prompts=prompts,
            requested_models=req_models,
            source_label=source,
        )
        if not turns:
            raise APIError(400, "NO_VALID_TURNS_IN_TRANSCRIPT")

        # Determine deterministic attempt_id so repeated imports of the same log deduplicate cleanly
        conv_id = next((t.parsed.conversation_id for t in turns if t.parsed.conversation_id), None)
        explicit_attempt_id = data.get("attempt_id")
        if explicit_attempt_id and re.fullmatch(r"[0-9a-f]{32}", str(explicit_attempt_id)):
            attempt_id = str(explicit_attempt_id)
        else:
            attempt_id = hashlib.sha256(f"import:{task_id}:{conv_id or raw_ndjson[:200]}".encode("utf-8")).hexdigest()[:32]

        now = self.gw.clock()
        with self.gw.transaction() as conn:
            pkg = self._load_package(conn, task_id)
            existing_att = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if existing_att is not None:
                generation = int(existing_att["generation"])
            else:
                max_gen = conn.execute(
                    "SELECT COALESCE(MAX(generation), 0) FROM v40_execution_attempts WHERE task_id=?",
                    (task_id,),
                ).fetchone()[0]
                generation = int(max_gen) + 100  # Imported log generation offset to avoid colliding with live leases

            tl_events, prov_info, comp_status = build_timeline_from_turns(
                project_id=project_id,
                task_id=task_id,
                attempt_id=attempt_id,
                generation=generation,
                agent_id=ANTIGRAVITY_AGENT_ID,
                provider=provider,
                backend=backend,
                turns=turns,
                base_time=now,
            )

            any_denied = any(
                bool(t.parsed.denied_actions)
                or any(a.state == "ERROR" and a.error_type == "TOOL_ERROR" for a in t.parsed.actions)
                for t in turns
            )
            v_status = "BLOCKED" if any_denied else ("UNKNOWN" if comp_status == "incomplete" else "SUCCESS")
            v_reason = (
                "REQUIRED_ACTION_DENIED (日志记录写入/命令权限被拒，但 CLI 返回 SUCCESS)"
                if any_denied
                else ("RECORD_INCOMPLETE" if comp_status == "incomplete" else "IMPORTED_TRANSCRIPT")
            )

            if existing_att is None:
                conn.execute(
                    """INSERT INTO v40_execution_attempts(
                        attempt_id,task_id,generation,agent_id,workspace_id,workspace_path,
                        execution_mode,provider,backend,requested_model,actual_model,
                        model_display_name,model_confirmation_status,model_evidence_source,
                        completeness_status,turns_json,provider_conversation_id,provider_status,
                        cli_exit_code,verifier_status,verifier_reason,reconciliation_state,
                        started_at,finished_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        attempt_id,
                        task_id,
                        generation,
                        ANTIGRAVITY_AGENT_ID,
                        pkg.workspace_id,
                        str(self.sandbox_base / pkg.workspace_id),
                        "BLOCKED",
                        prov_info["provider"],
                        prov_info["backend"],
                        prov_info["requested_model"],
                        prov_info["actual_model"],
                        prov_info["model_display_name"],
                        prov_info["model_confirmation_status"],
                        prov_info["model_evidence_source"],
                        comp_status,
                        json_text(prov_info["turns"]),
                        conv_id,
                        turns[-1].parsed.provider_status,
                        0,
                        v_status,
                        v_reason,
                        "none",
                        now,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """UPDATE v40_execution_attempts SET
                        provider=?, backend=?, requested_model=?, actual_model=?,
                        model_display_name=?, model_confirmation_status=?, model_evidence_source=?,
                        completeness_status=?, turns_json=?, provider_conversation_id=?,
                        verifier_status=?, verifier_reason=?, finished_at=?
                       WHERE attempt_id=?""",
                    (
                        prov_info["provider"],
                        prov_info["backend"],
                        prov_info["requested_model"],
                        prov_info["actual_model"],
                        prov_info["model_display_name"],
                        prov_info["model_confirmation_status"],
                        prov_info["model_evidence_source"],
                        comp_status,
                        json_text(prov_info["turns"]),
                        conv_id,
                        v_status,
                        v_reason,
                        now,
                        attempt_id,
                    ),
                )

            inserted = persist_timeline_events(conn, tl_events)
            self.gw._event(
                conn,
                "v40.transcript_imported",
                project=project_id,
                task_id=task_id,
                subject_id=subject["subject_id"],
                payload={
                    "attempt_id": attempt_id,
                    "conversation_id": conv_id,
                    "turns_count": len(turns),
                    "events_inserted": inserted,
                    "model_confirmation_status": prov_info["model_confirmation_status"],
                    "verifier_status": v_status,
                },
            )
        return {
            "task_id": task_id,
            "attempt_id": attempt_id,
            "generation": generation,
            "conversation_id": conv_id,
            "turns_count": len(turns),
            "events_inserted": inserted,
            "events_total_in_payload": len(tl_events),
            "verifier_status": v_status,
            "verifier_reason": v_reason,
            "completeness_status": comp_status,
            "model_provenance": prov_info,
        }

    def add_timeline_note(self, token: str, task_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Append a sanitized follow-up instruction or review note to a task's timeline."""
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_TIMELINE_NOTE")
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)
            event_type = str(data.get("event_type") or "review_note").strip()
            if event_type not in ("followup", "review_note", "status_note"):
                raise APIError(400, "INVALID_EVENT_TYPE")
            content_raw = str(data.get("content_text") or "").strip()
            if not content_raw or len(content_raw) > 4000:
                raise APIError(400, "INVALID_NOTE_CONTENT")
            title_raw = str(data.get("title") or ("追加指令" if event_type == "followup" else "复核备注")).strip()[:160]
            attempt_id = str(data.get("attempt_id") or TASK_LEVEL_ATTEMPT_ID).strip()

            clean_title, c1 = sanitize_text(title_raw)
            clean_text, c2 = sanitize_text(content_raw)
            role_map = {"admin": "operator", "reviewer": "reviewer", "gateway": "user", "executor": "agent"}
            sender_role = role_map.get(subject["kind"], "user")
            now = self.gw.clock()
            uid = make_event_uid(attempt_id, 1, f"manual:{subject['subject_id']}:{now}:{clean_text[:40]}")
            inserted = persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": uid,
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "generation": 0,
                        "seq": 1,
                        "turn_index": 1,
                        "sender_role": sender_role,
                        "sender_name": subject["subject_id"],
                        "event_type": event_type,
                        "title": clean_title,
                        "content_text": clean_text,
                        "detail": {"added_by": subject["subject_id"]},
                        "completeness": "complete",
                        "redacted_count": c1 + c2,
                        "created_at": now,
                    }
                ],
            )
            return {"event_uid": uid, "inserted": inserted, "redacted_count": c1 + c2}

    def get_task_timeline(
        self,
        token: str,
        task_id: str,
        *,
        attempt_id: Optional[str] = None,
        sender_role: Optional[str] = None,
        event_type: Optional[str] = None,
        turn_index: Optional[int] = None,
        q: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """Return model provenance and filterable conversation/execution timeline for ``task_id``."""
        subject = self.gw.authenticate(token)
        page_num = max(1, int(page or 1))
        size_num = max(1, min(int(page_size or 50), 200))

        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=False, required_scope="task.read")
            link = self.gw._owned_link(conn, task_id)
            task_view = self.gw._task_view(conn, link)
            env = conn.execute("SELECT * FROM v40_task_envelopes WHERE task_id=?", (task_id,)).fetchone()

            attempt_rows = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE task_id=? ORDER BY generation ASC, started_at ASC",
                (task_id,),
            ).fetchall()

            attempts_summary = []
            for r in attempt_rows:
                prov = evaluate_model_provenance(
                    provider=r["provider"],
                    backend=r["backend"],
                    agent_id=r["agent_id"],
                    requested_model=r["requested_model"],
                    actual_model=r["actual_model"],
                    model_display_name=r["model_display_name"],
                    model_evidence_source=r["model_evidence_source"],
                    conversation_id=r["provider_conversation_id"],
                    turns=json.loads(r["turns_json"] or "[]"),
                )
                attempts_summary.append(
                    {
                        "attempt_id": r["attempt_id"],
                        "generation": r["generation"],
                        "execution_mode": r["execution_mode"],
                        "verifier_status": r["verifier_status"],
                        "verifier_reason": r["verifier_reason"],
                        "reconciliation_state": r["reconciliation_state"],
                        "completeness_status": r["completeness_status"],
                        "completeness_label": COMPLETENESS_LABELS.get(r["completeness_status"], "记录完整"),
                        "started_at": r["started_at"],
                        "finished_at": r["finished_at"],
                        **prov,
                    }
                )

            selected_att = None
            if attempt_id:
                selected_att = next((a for a in attempts_summary if a["attempt_id"] == attempt_id), None)
            elif attempts_summary:
                selected_att = attempts_summary[-1]

            if selected_att is None:
                req_m = env["requested_model"] if env is not None else "default"
                base_prov = evaluate_model_provenance(
                    provider="google-antigravity",
                    backend="pending_execution",
                    agent_id=ANTIGRAVITY_AGENT_ID,
                    requested_model=req_m,
                    actual_model=None,
                    model_evidence_source="none",
                )
                selected_att = {
                    "attempt_id": TASK_LEVEL_ATTEMPT_ID,
                    "generation": 0,
                    "execution_mode": "PENDING",
                    "verifier_status": "PENDING",
                    "verifier_reason": "尚未产生执行尝试",
                    "completeness_status": "complete",
                    "completeness_label": "记录完整",
                    **base_prov,
                }

            # Query timeline events (include task-level events + selected attempt or all attempts)
            sql = "SELECT * FROM v40_timeline_events WHERE task_id=?"
            args: List[Any] = [task_id]
            if attempt_id and attempt_id != "all":
                sql += " AND attempt_id IN (?, ?)"
                args.extend([TASK_LEVEL_ATTEMPT_ID, attempt_id])
            elif selected_att["attempt_id"] != TASK_LEVEL_ATTEMPT_ID and not attempt_id:
                sql += " AND attempt_id IN (?, ?)"
                args.extend([TASK_LEVEL_ATTEMPT_ID, selected_att["attempt_id"]])

            if sender_role:
                sql += " AND sender_role=?"
                args.append(sender_role)
            if event_type:
                sql += " AND event_type=?"
                args.append(event_type)
            if turn_index is not None:
                sql += " AND turn_index=?"
                args.append(int(turn_index))
            if q:
                sql += " AND (title LIKE ? OR content_text LIKE ? OR sender_name LIKE ?)"
                args.extend([f"%{q}%", f"%{q}%", f"%{q}%"])

            sql += " ORDER BY created_at ASC, seq ASC"
            all_rows = conn.execute(sql, args).fetchall()
            total = len(all_rows)
            sliced = all_rows[(page_num - 1) * size_num : page_num * size_num]

            timeline_items = [
                {
                    "event_uid": row["event_uid"],
                    "project_id": row["project_id"],
                    "task_id": row["task_id"],
                    "attempt_id": row["attempt_id"],
                    "generation": row["generation"],
                    "seq": row["seq"],
                    "turn_index": row["turn_index"],
                    "sender_role": row["sender_role"],
                    "sender_name": row["sender_name"],
                    "event_type": row["event_type"],
                    "title": row["title"],
                    "content_text": row["content_text"],
                    "detail": json.loads(row["detail_json"] or "{}"),
                    "completeness": row["completeness"],
                    "completeness_label": COMPLETENESS_LABELS.get(row["completeness"], "记录完整"),
                    "redacted_count": row["redacted_count"],
                    "created_at": row["created_at"],
                }
                for row in sliced
            ]

            latest_raw_att = attempt_rows[-1] if attempt_rows else None
            att_keys = set(latest_raw_att.keys()) if latest_raw_att is not None else set()
            ev_row = (
                conn.execute(
                    "SELECT * FROM v40_evidence_records WHERE attempt_id=?",
                    (latest_raw_att["attempt_id"],),
                ).fetchone()
                if latest_raw_att is not None
                else None
            )
            rvp_row = conn.execute(
                "SELECT * FROM v40_review_packets WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            appr_ev = conn.execute(
                "SELECT sender_name, detail_json, created_at FROM v40_timeline_events WHERE task_id=? AND event_type='approval' ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            appr_detail = json.loads(appr_ev["detail_json"] or "{}") if appr_ev is not None else {}

            f_hashes = json.loads(ev_row["file_hashes_json"] or "{}") if ev_row is not None else {}
            artifacts_list = (
                [
                    {"path": k, "sha256": v.get("sha256"), "bytes": v.get("bytes")}
                    for k, v in sorted(f_hashes.items())
                ]
                if f_hashes
                else (json.loads(rvp_row["artifacts_json"] or "[]") if rvp_row is not None else [])
            )
            req_meta = json.loads(rvp_row["requirements_json"] or "{}") if rvp_row is not None else {}
            repro_cmds = json.loads(rvp_row["repro_commands_json"] or "[]") if rvp_row is not None else []
            expected_res = json.loads(rvp_row["expected_results_json"] or "[]") if rvp_row is not None else (
                json.loads(env["acceptance_criteria_json"] or "[]") if env is not None else []
            )
            test_rec = (
                json.loads(ev_row["test_receipt_json"])
                if (ev_row is not None and ev_row["test_receipt_json"])
                else None
            )
            deliv_note_ev = (
                conn.execute(
                    "SELECT detail_json, content_text FROM v40_timeline_events WHERE task_id=? AND attempt_id=? AND event_type='agent_reply' ORDER BY seq DESC LIMIT 1",
                    (task_id, latest_raw_att["attempt_id"]),
                ).fetchone()
                if latest_raw_att is not None
                else None
            )
            deliv_detail = json.loads(deliv_note_ev["detail_json"] or "{}") if deliv_note_ev is not None else {}
            if not repro_cmds and isinstance(deliv_detail.get("repro_commands"), list):
                repro_cmds = [str(x) for x in deliv_detail["repro_commands"]]
            if isinstance(deliv_detail.get("expected_results"), list) and not expected_res:
                expected_res = [str(x) for x in deliv_detail["expected_results"]]

            h_mode_raw = (
                latest_raw_att["handoff_mode"]
                if (latest_raw_att is not None and "handoff_mode" in att_keys and latest_raw_att["handoff_mode"])
                else (
                    "mock"
                    if (latest_raw_att is not None and latest_raw_att["execution_mode"] == "MOCK_SYNTHETIC")
                    else (
                        "real_manual_handoff"
                        if (
                            (latest_raw_att is not None and latest_raw_att["execution_mode"] == "REAL_MANUAL_HANDOFF")
                            or (env is not None and (env["execution_backend"] or "") == "antigravity_manual_handoff")
                        )
                        else "blocked"
                    )
                )
            )
            executor_subj = (
                (latest_raw_att["claimed_by"] if (latest_raw_att is not None and "claimed_by" in att_keys) else None)
                or (latest_raw_att["agent_id"] if latest_raw_att is not None else None)
                or (env["assigned_executor"] if env is not None else ANTIGRAVITY_SUBJECT_ID)
            )
            rev_dec = rvp_row["review_decision"] if rvp_row is not None else (
                "pending_independent_acceptance" if task_view["state"] == "awaiting_review" else "not_ready"
            )
            fail_reason = (
                latest_raw_att["verifier_reason"]
                if (latest_raw_att is not None and latest_raw_att["verifier_status"] != "SUCCESS")
                else (task_view.get("error") if task_view["state"] in ("failed", "cancelled") else None)
            )
            fail_cat = (
                (latest_raw_att["failure_category"] if (latest_raw_att is not None and "failure_category" in att_keys) else None)
                or fail_reason
            )
            if rev_dec == "rejected":
                fail_reason = fail_reason or "REJECTED_BY_REVIEWER"
                fail_cat = "REJECTED_BY_REVIEWER"
            next_act = (
                (rvp_row["next_action"] if (rvp_row is not None and rvp_row["next_action"]) else None)
                or (latest_raw_att["next_action"] if (latest_raw_att is not None and "next_action" in att_keys) else None)
            )
            if not next_act:
                if task_view["state"] == "awaiting_approval":
                    next_act = "等待审批：请审批角色（chatgpt-review / reviewer）确认放行后方可执行。"
                elif task_view["state"] in ("queued", "rework"):
                    next_act = "待领取：请由执行节点（antigravity-candidate / operator）人工领取并运行验证。"
                elif task_view["state"] == "running":
                    next_act = "执行中：请在 D 盘工作区完成验证并在下方提交交付物与测试回执。"
                elif task_view["state"] == "awaiting_review":
                    next_act = "待独立复核：请由 Codex 独立复核方（codex-reviewer）核对产物后提交裁决。"
                elif task_view["state"] == "succeeded":
                    next_act = "已完成并复核通过：可向 BoB / GrokBot 回报最终脱敏结论。"
                elif fail_reason:
                    next_act = _derive_failure_next_action(fail_reason)

            appr_stage_status = "skipped" if not task_view.get("approval_required") else (
                "pending"
                if task_view["state"] == "awaiting_approval"
                else (
                    "rejected"
                    if appr_detail.get("approved") is False
                    else ("approved" if (appr_ev is not None or (env is not None and env["approval_id"])) else "pending")
                )
            )
            deliv_stage_status = (
                "blocked"
                if (latest_raw_att is not None and latest_raw_att["verifier_status"] in ("BLOCKED", "FAILED", "UNKNOWN"))
                else (
                    "delivered"
                    if (ev_row is not None and latest_raw_att is not None and latest_raw_att["verifier_status"] == "SUCCESS")
                    else (
                        "claimed"
                        if (latest_raw_att is not None and task_view["state"] == "running")
                        else "waiting"
                    )
                )
            )
            workflow_stages = [
                {
                    "stage_id": "submitted",
                    "status": "completed",
                    "actor": task_view["source_subject"],
                    "timestamp": task_view["created_at"],
                    "ref": env["bridge_request_id"] if env else None,
                },
                {
                    "stage_id": "approval",
                    "status": appr_stage_status,
                    "actor": appr_ev["sender_name"] if appr_ev is not None else None,
                    "timestamp": appr_ev["created_at"] if appr_ev is not None else None,
                    "ref": (env["approval_id"] if env else None) or task_view.get("approval_ref"),
                },
                {
                    "stage_id": "delivery",
                    "status": deliv_stage_status,
                    "actor": (latest_raw_att["claimed_by"] if (latest_raw_att is not None and "claimed_by" in att_keys) else None) or (executor_subj if latest_raw_att is not None else None),
                    "timestamp": (latest_raw_att["finished_at"] if latest_raw_att is not None else None) or (latest_raw_att["claimed_at"] if (latest_raw_att is not None and "claimed_at" in att_keys) else None),
                    "claimed_at": latest_raw_att["claimed_at"] if (latest_raw_att is not None and "claimed_at" in att_keys) else None,
                    "delivered_at": latest_raw_att["finished_at"] if latest_raw_att is not None else None,
                    "ref": ev_row["bundle_sha256"] if ev_row is not None else None,
                },
                {
                    "stage_id": "review",
                    "status": rev_dec,
                    "actor": (rvp_row["reviewer_subject"] if rvp_row is not None else None) or (env["assigned_reviewer"] if env else CODEX_REVIEWER_SUBJECT_ID),
                    "timestamp": rvp_row["decided_at"] if rvp_row is not None else None,
                    "ref": rvp_row["packet_id"] if rvp_row is not None else None,
                },
            ]

            return {
                "task": {
                    "task_id": task_id,
                    "project_id": project_id,
                    "title": task_view["title"],
                    "task_description": env["task_description"] if env else task_view.get("goal", ""),
                    "state": task_view["state"],
                    "revision": task_view["revision"],
                    "source_subject": task_view["source_subject"],
                    "execution_backend": env["execution_backend"] if env else "antigravity_manual_handoff",
                    "bridge_request_id": env["bridge_request_id"] if env else None,
                    "workspace_id": env["workspace_id"] if env else None,
                    "workspace_root": env["workspace_root"] if env else None,
                    "requested_model": env["requested_model"] if env else "default",
                    "approval_id": (env["approval_id"] if env else None) or task_view.get("approval_ref"),
                    "acceptance_criteria": expected_res,
                    "assigned_executor": env["assigned_executor"] if env else ANTIGRAVITY_SUBJECT_ID,
                    "assigned_reviewer": env["assigned_reviewer"] if env else CODEX_REVIEWER_SUBJECT_ID,
                    "failure_reason": fail_reason,
                    "failure_category": fail_cat,
                    "next_action": next_act,
                    "created_at": task_view["created_at"],
                    "updated_at": task_view["updated_at"],
                },
                "workflow_stages": workflow_stages,
                "receipts": {
                    "submit_verified": bool(task_view["source_subject"] == "grokbot" or (env and env["bridge_request_id"])),
                    "submit_channel": task_view["source_subject"],
                    "bridge_request_id": env["bridge_request_id"] if env else None,
                    "final_recheck_verified": False,
                    "final_recheck_status": "pending_verification",
                },
                "delivery": {
                    "attempt_id": latest_raw_att["attempt_id"] if latest_raw_att is not None else None,
                    "generation": latest_raw_att["generation"] if latest_raw_att is not None else None,
                    "handoff_mode": h_mode_raw,
                    "handoff_label": HANDOFF_LABELS.get(h_mode_raw, h_mode_raw),
                    "executor_subject": executor_subj if latest_raw_att is not None else None,
                    "summary": deliv_note_ev["content_text"] if deliv_note_ev is not None else (req_meta.get("summary") or None),
                    "bundle_sha256": ev_row["bundle_sha256"] if ev_row is not None else None,
                    "artifacts": artifacts_list,
                    "test_receipt": test_rec,
                    "repro_commands": repro_cmds,
                    "expected_results": expected_res,
                },
                "independent_review": {
                    "packet_id": rvp_row["packet_id"] if rvp_row is not None else None,
                    "review_decision": rev_dec,
                    "review_decision_label": REVIEW_DECISION_LABELS.get(rev_dec, rev_dec),
                    "reviewer_subject": rvp_row["reviewer_subject"] if rvp_row is not None else (env["assigned_reviewer"] if env else CODEX_REVIEWER_SUBJECT_ID),
                    "review_summary": rvp_row["review_summary"] if rvp_row is not None else None,
                    "decided_at": rvp_row["decided_at"] if rvp_row is not None else None,
                    "next_action": rvp_row["next_action"] if rvp_row is not None else next_act,
                    "repro_run_log": json.loads(rvp_row["repro_run_log_json"]) if (rvp_row is not None and rvp_row["repro_run_log_json"]) else None,
                },
                "current_subject": self._subject_ui_profile(subject),
                "task_permissions": self._task_permissions(
                    subject,
                    state=task_view["state"],
                    source_subject=task_view["source_subject"],
                    executor_subject=executor_subj if latest_raw_att is not None else None,
                ),
                "attempts": attempts_summary,
                "selected_attempt_provenance": selected_att,
                "timeline": timeline_items,
                "page": page_num,
                "page_size": size_num,
                "total": total,
            }

    def export_task_timeline(
        self,
        token: str,
        task_id: str,
        *,
        attempt_id: Optional[str] = None,
        fmt: str = "markdown",
        sender_role: Optional[str] = None,
        event_type: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """Export sanitized timeline and model provenance as Markdown or JSON."""
        data = self.get_task_timeline(
            token,
            task_id,
            attempt_id=attempt_id,
            sender_role=sender_role,
            event_type=event_type,
            page=1,
            page_size=200,
        )
        sanitized_data, _ = sanitize_payload(data)
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            self.gw._event(
                conn,
                "v40.timeline_exported",
                project=data["task"]["project_id"],
                task_id=task_id,
                subject_id=subject["subject_id"],
                payload={"format": fmt, "attempt_id": attempt_id, "items": len(data["timeline"])},
            )
        if fmt.lower() in ("json", "application/json"):
            body = json.dumps(sanitized_data, ensure_ascii=False, indent=2).encode("utf-8")
            return body, "application/json; charset=utf-8"
        if fmt.lower() in ("md", "markdown", "text/markdown"):
            md = export_timeline_markdown(sanitized_data)
            return md.encode("utf-8"), "text/markdown; charset=utf-8"
        raise APIError(400, "INVALID_EXPORT_FORMAT")

    # ----------------------------------------------------------- M6 recovery & reconciliation
    def recover(self) -> Dict[str, Any]:
        """Detect interrupted/abandoned V4.0 attempts and mark them UNKNOWN for reconciliation."""
        self.gw.recover()
        recovered_attempts: List[str] = []
        now = self.gw.clock()
        with self.gw.transaction() as conn:
            pending = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE verifier_status='PENDING'"
            ).fetchall()
            for row in pending:
                attempt_id = row["attempt_id"]
                task_id = row["task_id"]
                lease_row = conn.execute(
                    "SELECT * FROM v231_leases WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
                should_mark_unknown = False
                if lease_row is None:
                    should_mark_unknown = True
                elif lease_row["state"] != "leased":
                    should_mark_unknown = True
                elif not process_alive(lease_row["owner_pid"]) or lease_row["deadline"] <= now:
                    should_mark_unknown = True

                if should_mark_unknown:
                    conn.execute(
                        """UPDATE v40_execution_attempts SET
                            verifier_status='UNKNOWN',
                            verifier_reason='HOST_OR_PROCESS_INTERRUPTED_ON_RECOVERY',
                            completeness_status='incomplete',
                            reconciliation_state='required',
                            finished_at=?
                           WHERE attempt_id=?""",
                        (now, attempt_id),
                    )
                    recovered_attempts.append(attempt_id)
                    project_id = self._task_project(conn, task_id)
                    self.gw._event(
                        conn,
                        "v40.attempt_recovered_unknown",
                        project=project_id,
                        task_id=task_id,
                        subject_id="system:recovery",
                        payload={"attempt_id": attempt_id, "generation": row["generation"]},
                    )
                    wf = conn.execute("SELECT state FROM v23_workflows WHERE task_id=?", (task_id,)).fetchone()
                    if wf is not None and wf["state"] in ("queued", "rework", "running"):
                        from .v231_reliability import FENCE_RECONCILIATION, mark_fence
                        mark_fence(conn, task_id, FENCE_RECONCILIATION, now, blocker="V40_INTERRUPTED_RECOVERY")
                        self.gw.api._state(conn, task_id, "needs_reconciliation")
                    if lease_row is not None and lease_row["state"] == "leased":
                        conn.execute(
                            "UPDATE v231_leases SET state='interrupted', resolved_at=? WHERE attempt_id=? AND state='leased'",
                            (now, attempt_id),
                        )
                    conn.execute(
                        "UPDATE v23_executions SET state='failed', error='EXECUTION_INTERRUPTED', finished_at=? WHERE id=? AND state='running'",
                        (now, attempt_id),
                    )
                    conn.execute(
                        "UPDATE v24_workspace_locks SET state='released', heartbeat_at=? WHERE attempt_id=? AND state='held'",
                        (now, attempt_id),
                    )
        browser_rec = self.browser.reconcile_runtime_statuses()
        return {
            "recovered_unknown_attempts": recovered_attempts,
            "count": len(recovered_attempts),
            "browser_reconciled": browser_rec,
        }

    def reconcile_attempt(
        self,
        admin_token: str,
        attempt_id: str,
        *,
        resolution: str,
        note: str = "",
    ) -> Dict[str, Any]:
        """Human reconciliation for UNKNOWN attempts (M6)."""
        subject = self.gw._admin(admin_token, "admin.write")
        if resolution not in ("allow_retry", "confirm_failed", "confirm_success"):
            raise APIError(400, "INVALID_RECONCILIATION_RESOLUTION")

        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise APIError(404, "ATTEMPT_NOT_FOUND")
            task_id = row["task_id"]
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True, required_scope="admin.write")
            if row["verifier_status"] != "UNKNOWN" or row["reconciliation_state"] != "required":
                raise APIError(409, "ATTEMPT_NOT_RECONCILIABLE")
            ev_rec = conn.execute(
                "SELECT * FROM v40_evidence_records WHERE attempt_id=?", (attempt_id,)
            ).fetchone()

            if resolution == "confirm_success":
                if ev_rec is None:
                    raise APIError(409, "MISSING_VERIFICATION_EVIDENCE")
                receipt = json.loads(ev_rec["test_receipt_json"])
                if not receipt or receipt.get("exit_code") != 0 or receipt.get("failed", 1) != 0 or receipt.get("executed", 0) < 1:
                    raise APIError(409, "MISSING_VERIFICATION_EVIDENCE")

            now = self.gw.clock()
            new_recon = {
                "allow_retry": "resolved_retry",
                "confirm_failed": "resolved_failed",
                "confirm_success": "resolved_success",
            }[resolution]
            new_status = "SUCCESS" if resolution == "confirm_success" else ("FAILED" if resolution == "confirm_failed" else "UNKNOWN")
            clean_note, red_c = sanitize_text(str(note)[:300])
            conn.execute(
                """UPDATE v40_execution_attempts SET
                    verifier_status=?, reconciliation_state=?, reconciled_by=?, reconciled_note=?
                   WHERE attempt_id=?""",
                (new_status, new_recon, subject["subject_id"], clean_note, attempt_id),
            )
            conn.execute(
                "UPDATE v24_workspace_locks SET state='released', heartbeat_at=? WHERE attempt_id=? AND state='held'",
                (now, attempt_id),
            )
            persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": make_event_uid(attempt_id, 1, f"reconcile:{resolution}:{now}"),
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "generation": row["generation"],
                        "seq": 99,
                        "turn_index": 1,
                        "sender_role": "operator",
                        "sender_name": subject["subject_id"],
                        "event_type": "review_note",
                        "title": f"UNKNOWN 状态人工对账: {resolution}",
                        "content_text": f"对账结论: {resolution} -> {new_status}" + (f" · 备注: {clean_note}" if clean_note else ""),
                        "detail": {"resolution": resolution, "new_status": new_status, "note": clean_note},
                        "completeness": "complete",
                        "redacted_count": red_c,
                        "created_at": now,
                    }
                ],
            )
            self.gw._event(
                conn,
                "v40.attempt_reconciled",
                project=project_id,
                task_id=task_id,
                subject_id=subject["subject_id"],
                payload={"attempt_id": attempt_id, "resolution": resolution, "note": clean_note},
            )
            wf = conn.execute("SELECT state FROM v23_workflows WHERE task_id=?", (task_id,)).fetchone()
            wf_state = wf["state"] if wf else None

        if wf_state == "needs_reconciliation":
            if resolution == "allow_retry":
                self.gw.resolve_reconciliation(admin_token, task_id, "not_applied")
            elif resolution == "confirm_failed":
                self.gw.resolve_reconciliation(admin_token, task_id, "applied")

        return self.get_attempt_detail(admin_token, attempt_id)

    # ----------------------------------------------------------- M8 final human acceptance
    def accept_delivery(
        self,
        reviewer_token: str,
        task_id: str,
        *,
        accepted: bool = True,
        note: str = "Human acceptance verified",
    ) -> Dict[str, Any]:
        """Independent reviewer final acceptance when task is ``awaiting_review``."""
        subject = self.gw.authenticate(reviewer_token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True, required_scope="approval.decide")
        detail = self.gw.get_task(reviewer_token, task_id)
        if detail["state"] != "awaiting_review":
            raise APIError(409, "TASK_NOT_AWAITING_REVIEW")

        latest_att_id = TASK_LEVEL_ATTEMPT_ID
        with self.gw.transaction() as conn:
            last_att = conn.execute(
                "SELECT attempt_id FROM v40_execution_attempts WHERE task_id=? ORDER BY generation DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if last_att is not None:
                latest_att_id = last_att["attempt_id"]
            if accepted:
                ok_ev = conn.execute(
                    """SELECT a.attempt_id, e.bundle_sha256 FROM v40_execution_attempts a
                       JOIN v40_evidence_records e ON e.attempt_id = a.attempt_id
                       WHERE a.task_id=? AND a.verifier_status='SUCCESS'
                       ORDER BY a.generation DESC LIMIT 1""",
                    (task_id,),
                ).fetchone()
                if ok_ev is None:
                    raise APIError(409, "NO_VERIFIED_EXECUTION_EVIDENCE")

        review_claim = self.gw.claim_step(reviewer_token, workspace="review-" + task_id, task_id=task_id)
        if review_claim is None or review_claim["task_id"] != task_id:
            raise APIError(409, "REVIEW_CLAIM_UNAVAILABLE")
        clean_note, red_c = sanitize_text(str(note)[:500])
        finished = self.gw.finish_step(
            reviewer_token,
            review_claim["attempt_id"],
            review_claim["generation"],
            output=clean_note,
            accepted=accepted,
        )
        now = self.gw.clock()
        with self.gw.transaction() as conn:
            persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": make_event_uid(latest_att_id, 1, f"final_review:{accepted}:{now}"),
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": latest_att_id,
                        "generation": review_claim["generation"],
                        "seq": 100,
                        "turn_index": 1,
                        "sender_role": "reviewer",
                        "sender_name": subject["subject_id"],
                        "event_type": "review_note",
                        "title": "独立复核验收通过 (SUCCEEDED)" if accepted else "独立复核退回返工 (REWORK)",
                        "content_text": f"复核决定: {'验收通过' if accepted else '退回返工'} · 备注: {clean_note}",
                        "detail": {"accepted": accepted, "note": clean_note, "final_state": finished["state"]},
                        "completeness": "complete",
                        "redacted_count": red_c,
                        "created_at": now,
                    }
                ],
            )
            self.gw._event(
                conn,
                "v40.delivery_accepted" if accepted else "v40.delivery_rejected",
                project=project_id,
                task_id=task_id,
                subject_id=subject["subject_id"],
                payload={"accepted": accepted, "note": clean_note, "final_state": finished["state"]},
            )
        return finished

    def cancel_active_task(self, token: str, task_id: str, reason: str = "TASK_CANCELLED") -> Dict[str, Any]:
        ev = self._active_cancels.get(task_id)
        if ev is not None:
            ev.set()
        res = self.gw.cancel_task(token, task_id, reason=reason)
        with self.gw.transaction() as conn:
            conn.execute(
                """UPDATE v40_execution_attempts SET
                    verifier_status='FAILED', verifier_reason=?, finished_at=?
                   WHERE task_id=? AND verifier_status='PENDING'""",
                ("CANCELLED:" + reason, self.gw.clock(), task_id),
            )
        return res

    # ----------------------------------------------------------- Query & Control Center views
    def get_attempt_detail(self, token: str, attempt_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        if "admin.read" not in subject["scopes"] and "task.read" not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            if row is None:
                raise APIError(404, "ATTEMPT_NOT_FOUND")
            project_id = self._task_project(conn, row["task_id"])
            self.gw._require_project_access(subject, project_id, write=False)
            ev = conn.execute(
                "SELECT * FROM v40_evidence_records WHERE attempt_id=?", (attempt_id,)
            ).fetchone()
            prov = evaluate_model_provenance(
                provider=row["provider"],
                backend=row["backend"],
                agent_id=row["agent_id"],
                requested_model=row["requested_model"],
                actual_model=row["actual_model"],
                model_display_name=row["model_display_name"],
                model_evidence_source=row["model_evidence_source"],
                conversation_id=row["provider_conversation_id"],
                turns=json.loads(row["turns_json"] or "[]"),
            )
            keys = set(row.keys())
            h_mode = (row["handoff_mode"] if "handoff_mode" in keys else None) or (
                "mock" if row["execution_mode"] == "MOCK_SYNTHETIC" else ("real_manual_handoff" if row["execution_mode"] == "REAL_MANUAL_HANDOFF" else "blocked")
            )
            return {
                "attempt_id": row["attempt_id"],
                "task_id": row["task_id"],
                "project_id": project_id,
                "generation": row["generation"],
                "agent_id": row["agent_id"],
                "workspace_id": row["workspace_id"],
                "execution_mode": row["execution_mode"],
                "handoff_mode": h_mode,
                "handoff_label": HANDOFF_LABELS.get(h_mode, h_mode),
                "claimed_by": row["claimed_by"] if "claimed_by" in keys else None,
                "claimed_at": row["claimed_at"] if "claimed_at" in keys else None,
                "runner_session_id": row["runner_session_id"] if "runner_session_id" in keys else None,
                "token_usage": json.loads(row["token_usage_json"]) if ("token_usage_json" in keys and row["token_usage_json"]) else None,
                "failure_category": row["failure_category"] if "failure_category" in keys else None,
                "next_action": row["next_action"] if "next_action" in keys else None,
                "provider_conversation_id": row["provider_conversation_id"],
                "provider_status": row["provider_status"],
                "cli_exit_code": row["cli_exit_code"],
                "verifier_status": row["verifier_status"],
                "verifier_reason": row["verifier_reason"],
                "reconciliation_state": row["reconciliation_state"],
                "reconciled_by": row["reconciled_by"],
                "reconciled_note": row["reconciled_note"],
                "completeness_status": row["completeness_status"],
                "completeness_label": COMPLETENESS_LABELS.get(row["completeness_status"], "记录完整"),
                "model_provenance": prov,
                "started_at": row["started_at"],
                "finished_at": row["finished_at"],
                "evidence": {
                    "evidence_id": ev["evidence_id"],
                    "bundle_sha256": ev["bundle_sha256"],
                    "file_hashes": json.loads(ev["file_hashes_json"]),
                    "test_receipt": json.loads(ev["test_receipt_json"]),
                    "process_record": json.loads(ev["process_record_json"]),
                    "verifier_checks": json.loads(ev["verifier_checks_json"]),
                    "verified_by": ev["verified_by"],
                    "verified_at": ev["verified_at"],
                } if ev is not None else None,
            }

    @staticmethod
    def _subject_ui_profile(subject: Dict[str, Any]) -> Dict[str, Any]:
        scopes = set(subject["scopes"])
        is_reviewer = subject["kind"] == "reviewer" or subject["subject_id"] in (CODEX_REVIEWER_SUBJECT_ID, "chatgpt-review")
        can_exec = (
            subject["subject_id"] != "grokbot"
            and not is_reviewer
            and (
                subject["subject_id"] == ANTIGRAVITY_SUBJECT_ID
                or "admin.write" in scopes
                or "execution.write" in scopes
            )
        )
        return {
            "subject_id": subject["subject_id"],
            "kind": subject["kind"],
            "name": subject["name"],
            "scopes": sorted(scopes),
            "project_grants": sorted(subject["project_grants"]),
            "ui_permissions": {
                "admin_read": "admin.read" in scopes,
                "approve": "approval.decide" in scopes,
                "claim": can_exec,
                "deliver": can_exec,
                "review": "approval.decide" in scopes,
                "browser_manage": "task.read" in scopes,
            },
        }

    @classmethod
    def _task_permissions(
        cls,
        subject: Dict[str, Any],
        *,
        state: str,
        source_subject: str,
        executor_subject: Optional[str],
    ) -> Dict[str, Any]:
        ui = cls._subject_ui_profile(subject)["ui_permissions"]
        sid = subject["subject_id"]
        can_approve = bool(ui["approve"] and state == "awaiting_approval")
        can_claim = bool(ui["claim"] and state in ("queued", "rework") and sid != source_subject)
        can_deliver = bool(ui["deliver"] and state in ("queued", "rework", "running") and sid != source_subject)
        can_review = bool(
            ui["review"]
            and state == "awaiting_review"
            and sid != source_subject
            and sid not in (ANTIGRAVITY_SUBJECT_ID, executor_subject)
        )
        review_block = None
        if state == "awaiting_review" and not can_review:
            if not ui["review"]:
                review_block = "REVIEW_REQUIRES_APPROVAL_DECIDE_SCOPE"
            elif sid == source_subject:
                review_block = "SUBMITTER_CANNOT_SELF_REVIEW"
            elif sid in (ANTIGRAVITY_SUBJECT_ID, executor_subject):
                review_block = "EXECUTOR_CANNOT_SELF_REVIEW"
        return {
            "can_approve": can_approve,
            "can_claim": can_claim,
            "can_deliver": can_deliver,
            "can_review": can_review,
            "approve_block_reason": None if (state != "awaiting_approval" or can_approve) else "REQUIRES_APPROVAL_DECIDE_SCOPE",
            "claim_block_reason": None if (state not in ("queued", "rework") or can_claim) else "EXECUTOR_OR_OPERATOR_REQUIRED",
            "review_block_reason": review_block,
        }

    def subject_me(self, token: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        return self._subject_ui_profile(subject)

    def _build_snapshot_payload(self, token: str, subject: Dict[str, Any], project_id: Optional[str] = None) -> Dict[str, Any]:
        grants = subject["project_grants"]
        if project_id:
            required_sc = "admin.read" if "admin.read" in subject["scopes"] else "task.read"
            self.gw._require_project_access(subject, project_id, write=False, required_scope=required_sc)
            filter_projects = [project_id]
        else:
            filter_projects = list(grants) or [PROJECT]

        profile = get_candidate_profile(self.gw)
        ph = ",".join("?" for _ in filter_projects)
        with self.gw.transaction() as conn:
            approvals = [
                {
                    "task_id": r["task_id"],
                    "title": r["title"],
                    "project": r["project"],
                    "project_id": r["project"],
                    "state": r["state"],
                    "source_subject": r["source_subject"],
                    "execution_backend": r["execution_backend"],
                    "bridge_request_id": r["bridge_request_id"],
                    "requested_model": r["requested_model"],
                    "historical_failure": (
                        {
                            "verifier_status": r["verifier_status"],
                            "failure_category": r["failure_category"] or r["verifier_reason"],
                            "verifier_reason": r["verifier_reason"],
                        }
                        if r["verifier_status"] in ("BLOCKED", "FAILED", "UNKNOWN")
                        else None
                    ),
                    "next_action": "待人工审批：审批通过后方可由执行节点领取。",
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "revision": self.gw.api.engine.get(r["task_id"])["revision"],
                }
                for r in conn.execute(
                    f"""SELECT w.task_id, w.title, l.project, w.state, l.source_subject,
                               COALESCE(e.execution_backend, 'antigravity_manual_handoff') AS execution_backend,
                               e.bridge_request_id, COALESCE(e.requested_model, 'default') AS requested_model,
                               w.created_at, w.updated_at,
                               a.verifier_status, a.failure_category, a.verifier_reason
                        FROM v23_workflows w
                        JOIN v24_task_links l ON l.task_id=w.task_id
                        LEFT JOIN v40_task_envelopes e ON e.task_id=w.task_id
                        LEFT JOIN v40_execution_attempts a ON a.attempt_id = (
                            SELECT a2.attempt_id FROM v40_execution_attempts a2
                            WHERE a2.task_id=w.task_id ORDER BY a2.generation DESC, a2.started_at DESC LIMIT 1
                        )
                        WHERE l.project IN ({ph}) AND w.state='awaiting_approval'
                        ORDER BY w.created_at DESC LIMIT 20""",
                    tuple(filter_projects),
                ).fetchall()
            ]
            queued_handoff = [
                {
                    "task_id": r["task_id"],
                    "title": r["title"],
                    "project_id": r["project_id"],
                    "state": r["state"],
                    "source_subject": r["source_subject"],
                    "execution_backend": r["execution_backend"],
                    "bridge_request_id": r["bridge_request_id"],
                    "requested_model": r["requested_model"],
                    "claimed_by": r["claimed_by"],
                    "historical_failure": (
                        {
                            "verifier_status": r["verifier_status"],
                            "failure_category": r["failure_category"] or r["verifier_reason"],
                            "verifier_reason": r["verifier_reason"],
                        }
                        if r["verifier_status"] in ("BLOCKED", "FAILED", "UNKNOWN")
                        else None
                    ),
                    "next_action": (
                        "已领取执行中：在 D 盘工作区实测后提交交付物与回执。"
                        if r["state"] == "running"
                        else "待领取：由 Antigravity 领取并在 D 盘实测后交付。"
                    ),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(
                    f"""SELECT e.task_id, w.title, e.project_id, w.state, l.source_subject,
                               COALESCE(e.execution_backend, 'antigravity_manual_handoff') AS execution_backend,
                               e.bridge_request_id, e.requested_model, w.created_at, w.updated_at,
                               a.claimed_by, a.verifier_status, a.failure_category, a.verifier_reason
                        FROM v40_task_envelopes e
                        JOIN v23_workflows w ON w.task_id=e.task_id
                        JOIN v24_task_links l ON l.task_id=e.task_id
                        LEFT JOIN v40_execution_attempts a ON a.attempt_id = (
                            SELECT a2.attempt_id FROM v40_execution_attempts a2
                            WHERE a2.task_id=e.task_id ORDER BY a2.generation DESC, a2.started_at DESC LIMIT 1
                        )
                        WHERE e.project_id IN ({ph}) AND w.state IN ('queued', 'rework', 'running')
                        ORDER BY w.updated_at DESC LIMIT 20""",
                    tuple(filter_projects),
                ).fetchall()
            ]
            pending_reconciliations = [
                {
                    "attempt_id": r["attempt_id"],
                    "task_id": r["task_id"],
                    "generation": r["generation"],
                    "verifier_reason": r["verifier_reason"],
                    "next_action": r["next_action"],
                    "started_at": r["started_at"],
                }
                for r in conn.execute(
                    f"""SELECT a.attempt_id, a.task_id, a.generation, a.verifier_reason,
                               a.next_action, a.started_at
                        FROM v40_execution_attempts a
                        JOIN v24_task_links l ON l.task_id=a.task_id
                        WHERE l.project IN ({ph}) AND a.verifier_status='UNKNOWN' AND a.reconciliation_state='required'
                        ORDER BY a.started_at DESC LIMIT 20""",
                    tuple(filter_projects),
                ).fetchall()
            ]
            awaiting_review = [
                {
                    "task_id": r["task_id"],
                    "title": r["title"],
                    "project_id": r["project"],
                    "state": r["state"],
                    "source_subject": r["source_subject"],
                    "execution_backend": r["execution_backend"],
                    "bridge_request_id": r["bridge_request_id"],
                    "executor_subject": r["executor_subject"],
                    "review_decision": r["review_decision"] or "pending_independent_acceptance",
                    "review_decision_label": REVIEW_DECISION_LABELS.get(
                        r["review_decision"] or "pending_independent_acceptance", "待独立验收"
                    ),
                    "handoff_mode": r["handoff_label"] or "real_manual_handoff",
                    "handoff_label": HANDOFF_LABELS.get(r["handoff_label"] or "", r["handoff_label"] or "待确认"),
                    "next_action": "待独立复核：请由 Codex 核验交付物并提交独立验收结论。",
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(
                    f"""SELECT w.task_id, w.title, l.project, w.state, w.created_at, w.updated_at,
                               l.source_subject,
                               COALESCE(e.execution_backend, 'antigravity_manual_handoff') AS execution_backend,
                               e.bridge_request_id,
                               p.review_decision, p.handoff_label, p.executor_subject
                        FROM v23_workflows w
                        JOIN v24_task_links l ON l.task_id=w.task_id
                        LEFT JOIN v40_task_envelopes e ON e.task_id=w.task_id
                        LEFT JOIN v40_review_packets p ON p.packet_id = (
                            SELECT p2.packet_id FROM v40_review_packets p2
                            WHERE p2.task_id=w.task_id ORDER BY p2.created_at DESC LIMIT 1
                        )
                        WHERE l.project IN ({ph}) AND w.state='awaiting_review'
                        ORDER BY w.updated_at DESC LIMIT 20""",
                    tuple(filter_projects),
                ).fetchall()
            ]
            seen_queue_ids = (
                {i["task_id"] for i in approvals}
                | {i["task_id"] for i in queued_handoff}
                | {i["task_id"] for i in awaiting_review}
            )
            blocked_or_failed = [
                {
                    "task_id": r["task_id"],
                    "title": r["title"],
                    "project_id": r["project_id"],
                    "state": r["state"],
                    "source_subject": r["source_subject"],
                    "verifier_status": r["verifier_status"],
                    "failure_category": r["failure_category"] or r["verifier_reason"],
                    "verifier_reason": r["verifier_reason"],
                    "next_action": r["next_action"] or _derive_failure_next_action(r["verifier_reason"] or r["state"]),
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(
                    f"""SELECT w.task_id, w.title, l.project AS project_id, w.state, w.updated_at, l.source_subject,
                               a.verifier_status, a.failure_category, a.verifier_reason, a.next_action
                        FROM v23_workflows w
                        JOIN v24_task_links l ON l.task_id=w.task_id
                        LEFT JOIN v40_execution_attempts a ON a.attempt_id = (
                            SELECT a2.attempt_id FROM v40_execution_attempts a2
                            WHERE a2.task_id=w.task_id ORDER BY a2.generation DESC, a2.started_at DESC LIMIT 1
                        )
                        WHERE l.project IN ({ph}) AND (
                            w.state IN ('failed', 'needs_reconciliation')
                            OR a.verifier_status IN ('BLOCKED', 'FAILED', 'UNKNOWN')
                        )
                        ORDER BY w.updated_at DESC LIMIT 20""",
                    tuple(filter_projects),
                ).fetchall()
                if r["task_id"] not in seen_queue_ids
            ]
            review_packets = [
                {
                    "packet_id": r["packet_id"],
                    "task_id": r["task_id"],
                    "project_id": r["project_id"],
                    "review_decision": r["review_decision"],
                    "review_decision_label": REVIEW_DECISION_LABELS.get(r["review_decision"], r["review_decision"]),
                    "handoff_label": r["handoff_label"],
                    "reviewer_subject": r["reviewer_subject"],
                    "review_summary": r["review_summary"],
                    "next_action": r["next_action"],
                    "created_at": r["created_at"],
                    "decided_at": r["decided_at"],
                }
                for r in conn.execute(
                    f"""SELECT packet_id, task_id, project_id, review_decision, handoff_label,
                               reviewer_subject, review_summary, next_action, created_at, decided_at
                        FROM v40_review_packets
                        WHERE project_id IN ({ph})
                        ORDER BY created_at DESC LIMIT 25""",
                    tuple(filter_projects),
                ).fetchall()
            ]
            v40_tasks = [
                {
                    "task_id": r["task_id"],
                    "project_id": r["project_id"],
                    "title": r["title"],
                    "task_description": r["task_description"],
                    "state": r["state"],
                    "source_subject": r["source_subject"],
                    "revision": self.gw.api.engine.get(r["task_id"])["revision"],
                    "requested_model": r["requested_model"],
                    "execution_backend": r["execution_backend"],
                    "bridge_request_id": r["bridge_request_id"],
                    "workspace_id": r["workspace_id"],
                    "workspace_root": r["workspace_root"],
                    "approval_id": r["approval_id"],
                    "executor_subject": r["claimed_by"] or r["assigned_executor"],
                    "handoff_mode": r["handoff_mode"] or ("real_manual_handoff" if (r["execution_backend"] or "") == "antigravity_manual_handoff" else "blocked"),
                    "handoff_label": HANDOFF_LABELS.get(r["handoff_mode"] or "", "真实人工交接" if (r["execution_backend"] or "") == "antigravity_manual_handoff" else "待确认"),
                    "failure_reason": r["verifier_reason"] if r["state"] in ("failed", "rework", "needs_reconciliation", "cancelled") or r["verifier_status"] in ("FAILED", "BLOCKED", "UNKNOWN") else None,
                    "failure_category": r["failure_category"] or (r["verifier_reason"] if r["verifier_status"] in ("FAILED", "BLOCKED", "UNKNOWN") else None),
                    "next_action": r["next_action"] or (
                        "待审批：请审批角色批准通过后方可领取。"
                        if r["state"] == "awaiting_approval"
                        else (
                            "已领取执行中：请运行验证并提交交付物。"
                            if r["state"] == "running"
                            else (
                                "待领取：由 Antigravity 桌面端人工领取并运行后交付"
                                if r["state"] in ("queued", "rework")
                                else (
                                    "待独立复核：请由 Codex 独立复现并提交验收裁决"
                                    if r["state"] == "awaiting_review"
                                    else _derive_failure_next_action(r["verifier_reason"] or r["state"])
                                )
                            )
                        )
                    ),
                    "review_decision": r["review_decision"] or ("pending_independent_acceptance" if r["state"] == "awaiting_review" else "not_ready"),
                    "review_decision_label": REVIEW_DECISION_LABELS.get(
                        r["review_decision"] or ("pending_independent_acceptance" if r["state"] == "awaiting_review" else "not_ready"),
                        "尚未进入独立复核",
                    ),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute(
                    f"""SELECT e.task_id, e.project_id, w.title, e.task_description, w.state,
                               l.source_subject, e.requested_model, e.assigned_executor,
                               COALESCE(e.execution_backend, 'antigravity_cli') AS execution_backend,
                               e.bridge_request_id, e.workspace_id, e.workspace_root, e.approval_id,
                               e.created_at, w.updated_at,
                               a.verifier_status, a.verifier_reason, a.failure_category, a.next_action,
                               a.claimed_by, a.handoff_mode,
                               p.review_decision
                        FROM v40_task_envelopes e
                        JOIN v23_workflows w ON w.task_id=e.task_id
                        JOIN v24_task_links l ON l.task_id=e.task_id
                        LEFT JOIN v40_execution_attempts a ON a.attempt_id = (
                            SELECT a2.attempt_id FROM v40_execution_attempts a2
                            WHERE a2.task_id=e.task_id ORDER BY a2.generation DESC, a2.started_at DESC LIMIT 1
                        )
                        LEFT JOIN v40_review_packets p ON p.packet_id = (
                            SELECT p2.packet_id FROM v40_review_packets p2
                            WHERE p2.task_id=e.task_id ORDER BY p2.created_at DESC LIMIT 1
                        )
                        WHERE e.project_id IN ({ph})
                        ORDER BY e.created_at DESC LIMIT 30""",
                    tuple(filter_projects),
                ).fetchall()
            ]
        can_refresh = "admin.read" in subject["scopes"] or "admin.write" in subject["scopes"]
        backend_statuses = self.list_backend_statuses(token, refresh_if_empty=can_refresh)
        if not backend_statuses:
            backend_statuses = self._compute_backend_statuses()
        browser_snap = self.browser.overview_snapshot(token, project_id=project_id)
        return {
            "current_subject": self._subject_ui_profile(subject),
            "agent": profile,
            "v40_tasks": v40_tasks,
            "queued_handoff": queued_handoff,
            "pending_approvals": approvals,
            "pending_reconciliations": pending_reconciliations,
            "awaiting_review": awaiting_review,
            "blocked_or_failed": blocked_or_failed,
            "review_packets": review_packets,
            "backend_statuses": backend_statuses,
            "browser_summary": browser_snap["counts"],
            "browser_policy_overrides": browser_snap["policy_overrides"],
            "claude_cage": self.cage.detect(),
            "d_runtime_disclosure": {
                "runtime_root": os.environ.get("JJH_RUNTIME_ROOT") or str(DEFAULT_D_RUNTIME_ROOT),
                "sandbox_base": str(self.sandbox_base),
                "browser_data_root": browser_snap["data_root"],
                "browser_cache_root": browser_snap["cache_root"],
                "known_c_drive_disclosures": list(KNOWN_C_DRIVE_DISCLOSURES),
            },
        }

    def dashboard_snapshot(self, token: str, project_id: Optional[str] = None) -> Dict[str, Any]:
        """Complete control center payload for Antigravity Node & Execution/Conversation."""
        subject = self.gw._admin(token, "admin.read")
        return self._build_snapshot_payload(token, subject, project_id=project_id)

    def workspace_snapshot(self, token: str, project_id: Optional[str] = None) -> Dict[str, Any]:
        """Role-scoped workspace snapshot for non-admin executor/reviewer subjects (forbids gateway)."""
        subject = self.gw.authenticate(token)
        if subject["kind"] == "gateway" or subject["subject_id"] == "grokbot":
            raise APIError(403, "FORBIDDEN")
        if "task.read" not in subject["scopes"] and "admin.read" not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        return self._build_snapshot_payload(token, subject, project_id=project_id)

    # ----------------------------------------------------------- Stage 1/3/4 Manual Handoff, Review, Summary, Backends
    def _ensure_candidate_credentials(self) -> str:
        cand_token = self.gw.credentials.get(ANTIGRAVITY_SUBJECT_ID)
        if not cand_token:
            reg = self.register_agent(execution_mode="BLOCKED")
            cand_token = reg["token"]
        return cand_token

    def _allowed_d_artifact_roots(self, iso: WorkspaceIsolation) -> List[Path]:
        roots = [iso.policy.workspace_root.resolve()]
        runtime_env = os.environ.get("JJH_RUNTIME_ROOT")
        if runtime_env:
            r_path = Path(runtime_env)
            if r_path.exists():
                if os.environ.get("JJH_ENFORCE_D_DRIVE") == "1":
                    roots.append(validate_d_managed_path(r_path, require_drive="D:"))
                else:
                    roots.append(r_path.resolve())
        elif DEFAULT_D_RUNTIME_ROOT.exists():
            roots.append(DEFAULT_D_RUNTIME_ROOT.resolve())
        return roots

    def _resolve_and_hash_artifacts(
        self, iso: WorkspaceIsolation, artifact_paths: Sequence[str]
    ) -> Tuple[Dict[str, Dict[str, Any]], List[str], List[str], List[str]]:
        file_hashes, _ = iso.snapshot_files()
        created: List[str] = list(sorted(file_hashes.keys()))
        violations: List[str] = []
        missing: List[str] = []
        allowed_roots = self._allowed_d_artifact_roots(iso)
        ws_root = iso.policy.workspace_root.resolve()
        enforce_d = os.environ.get("JJH_ENFORCE_D_DRIVE") == "1"

        for raw in artifact_paths:
            raw_s = str(raw or "").strip()
            if not raw_s:
                continue
            cand = Path(raw_s)
            if not cand.is_absolute():
                cand = ws_root / cand

            # Check intermediate components for reparse/symlink escape
            escaped_reparse = False
            probe = cand
            for parent in [probe, *probe.parents]:
                if parent.exists() and _is_reparse_or_symlink(parent):
                    violations.append(f"REPARSE_ESCAPE:{raw_s}")
                    escaped_reparse = True
                    break
                if any(parent.resolve() == root for root in allowed_roots):
                    break
            if escaped_reparse:
                continue

            resolved = cand.resolve(strict=False)
            under_allowed = any(_same_or_under(resolved, root) for root in allowed_roots)
            if not under_allowed:
                violations.append(f"PATH_ESCAPE:{raw_s}")
                continue
            if enforce_d and resolved.drive.upper() != "D:":
                violations.append(f"NON_D_DRIVE_ARTIFACT:{raw_s}")
                continue
            if not resolved.is_file():
                missing.append(raw_s)
                continue

            digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
            size = resolved.stat().st_size
            if _same_or_under(resolved, ws_root):
                rel_key = str(resolved.relative_to(ws_root)).replace("\\", "/")
            else:
                rel_key = f"d-runtime/{resolved.name}:{digest[:8]}"
                for root in allowed_roots[1:]:
                    if _same_or_under(resolved, root):
                        rel_key = "d-runtime/" + str(resolved.relative_to(root)).replace("\\", "/")
                        break
            file_hashes[rel_key] = {"sha256": digest, "bytes": size}
            if rel_key not in created:
                created.append(rel_key)
        return file_hashes, created, violations, missing

    @staticmethod
    def _build_manual_test_receipt(
        raw: Dict[str, Any],
        *,
        task_id: str,
        attempt_id: str,
        generation: int,
        workspace_id: str,
        source_sha256: str,
    ) -> HostTestReceipt:
        if not isinstance(raw, dict):
            raise APIError(400, "INVALID_TEST_RECEIPT")
        for key in ("exit_code", "executed", "passed", "failed", "skipped"):
            if key not in raw or type(raw[key]) is not int:
                raise APIError(400, f"INVALID_TEST_RECEIPT_{key.upper()}")
            if key != "exit_code" and raw[key] < 0:
                raise APIError(400, f"INVALID_TEST_RECEIPT_{key.upper()}")
        executed = raw["executed"]
        passed = raw["passed"]
        failed = raw["failed"]
        skipped = raw["skipped"]
        errors = raw.get("errors", 0)
        if type(errors) is not int or errors < 0:
            raise APIError(400, "INVALID_TEST_RECEIPT_ERRORS")
        if passed + failed + skipped != executed:
            raise APIError(400, "INVALID_TEST_RECEIPT_SUM")
        cmd = tuple(str(c) for c in (raw.get("command") or ("manual-handoff-verify",)))
        log_text = str(raw.get("log_text") or "")
        log_sha = raw.get("log_sha256")
        if not (isinstance(log_sha, str) and len(log_sha) == 64):
            log_sha = hashlib.sha256(log_text.encode("utf-8")).hexdigest()
        cmd_sha = hashlib.sha256(json_text(list(cmd)).encode("utf-8")).hexdigest()
        suite_sha = raw.get("suite_sha256")
        if not (isinstance(suite_sha, str) and len(suite_sha) == 64):
            suite_sha = hashlib.sha256((raw.get("runner") or "manual_handoff:" + cmd_sha).encode("utf-8")).hexdigest()
        return HostTestReceipt(
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            workspace_id=workspace_id,
            command=cmd,
            command_sha256=cmd_sha,
            suite_sha256=suite_sha,
            source_sha256=source_sha256,
            runner=str(raw.get("runner") or "manual_handoff_verifier")[:64],
            exit_code=raw["exit_code"],
            executed=executed,
            passed=passed,
            failed=failed,
            errors=errors,
            skipped=skipped,
            log_sha256=log_sha,
            log_excerpt=log_text[:1200],
            duration_ms=float(raw.get("duration_ms") or 0.0),
        )

    def _upsert_review_packet(
        self,
        conn,
        *,
        task_id: str,
        project_id: str,
        attempt_id: str,
        generation: int,
        pkg: TaskPackage,
        artifacts: List[Dict[str, Any]],
        repro_commands: Sequence[str],
        expected_results: Sequence[str],
        handoff_label: str,
        executor_subject: str,
        submitter_subject: str,
        reviewer_subject: str,
    ) -> Dict[str, Any]:
        now = self.gw.clock()
        clean_cmds = [sanitize_text(str(c))[0] for c in repro_commands if str(c).strip()]
        clean_exp = [sanitize_text(str(e))[0] for e in expected_results if str(e).strip()]
        if not clean_exp and pkg.acceptance_criteria:
            clean_exp = [sanitize_text(str(c))[0] for c in pkg.acceptance_criteria]
        canonical_handoff = handoff_label if handoff_label in HANDOFF_LABELS else "real_manual_handoff"
        req_payload = {
            "task_description": sanitize_text(pkg.task_description)[0],
            "acceptance_criteria": list(pkg.acceptance_criteria),
            "input_refs": list(pkg.input_refs),
            "execution_backend": pkg.execution_backend,
            "bridge_request_id": pkg.bridge_request_id,
            "requested_model": pkg.requested_model,
        }
        existing = conn.execute(
            "SELECT * FROM v40_review_packets WHERE task_id=? AND attempt_id=? AND generation=?",
            (task_id, attempt_id, generation),
        ).fetchone()
        if existing is None:
            packet_id = "rvp_" + uuid4().hex[:20]
            conn.execute(
                """INSERT INTO v40_review_packets(
                    packet_id,project_id,task_id,attempt_id,generation,
                    requirements_json,artifacts_json,repro_commands_json,expected_results_json,
                    handoff_label,executor_subject,submitter_subject,reviewer_subject,
                    review_decision,created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    packet_id,
                    project_id,
                    task_id,
                    attempt_id,
                    generation,
                    json_text(req_payload),
                    json_text(artifacts),
                    json_text(clean_cmds),
                    json_text(clean_exp),
                    canonical_handoff,
                    executor_subject,
                    submitter_subject,
                    reviewer_subject,
                    "pending_independent_acceptance",
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM v40_review_packets WHERE packet_id=?", (packet_id,)
            ).fetchone()
        else:
            row = existing
        return self._format_review_packet(row)

    @staticmethod
    def _format_review_packet(row) -> Dict[str, Any]:
        dec = row["review_decision"]
        h_raw = row["handoff_label"]
        return {
            "exists": True,
            "packet_id": row["packet_id"],
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "attempt_id": row["attempt_id"],
            "generation": row["generation"],
            "requirements": json.loads(row["requirements_json"] or "{}"),
            "artifacts": json.loads(row["artifacts_json"] or "[]"),
            "repro_commands": json.loads(row["repro_commands_json"] or "[]"),
            "expected_results": json.loads(row["expected_results_json"] or "[]"),
            "handoff_mode": h_raw,
            "handoff_label": HANDOFF_LABELS.get(h_raw, h_raw),
            "executor_subject": row["executor_subject"],
            "submitter_subject": row["submitter_subject"],
            "reviewer_subject": row["reviewer_subject"],
            "review_decision": dec,
            "review_decision_label": REVIEW_DECISION_LABELS.get(dec, dec),
            "review_summary": row["review_summary"],
            "next_action": row["next_action"],
            "repro_run_log": json.loads(row["repro_run_log_json"]) if row["repro_run_log_json"] else None,
            "created_at": row["created_at"],
            "decided_at": row["decided_at"],
        }

    def claim_manual_handoff(self, caller_token: str, task_id: str, *, note: str = "") -> Dict[str, Any]:
        """Explicitly claim a queued & approved task for real manual handoff execution (not autonomous CLI)."""
        subject = self.gw.authenticate(caller_token)
        if subject["subject_id"] == "grokbot":
            raise APIError(403, "REQUESTER_CANNOT_CLAIM_OWN_TASK")
        if subject["subject_id"] in (CODEX_REVIEWER_SUBJECT_ID, "chatgpt-review") or subject["kind"] == "reviewer":
            raise APIError(403, "REVIEWER_CANNOT_CLAIM_EXECUTION")
        if (
            subject["subject_id"] != ANTIGRAVITY_SUBJECT_ID
            and "admin.write" not in subject["scopes"]
            and "execution.write" not in subject["scopes"]
        ):
            raise APIError(403, "FORBIDDEN")

        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)
            self._ensure_candidate_in_project(conn, project_id)
            pkg = self._load_package(conn, task_id)

        cand_token = self._ensure_candidate_credentials()
        work = self.claim_task_for_candidate(cand_token, task_id=task_id)
        if work is None:
            raise APIError(409, "TASK_NOT_CLAIMABLE")

        now = self.gw.clock()
        clean_note, red_c = sanitize_text(str(note or "操作员/执行节点人工接单")[:500])
        with self.gw.transaction() as conn:
            conn.execute(
                """UPDATE v40_execution_attempts SET
                    execution_mode='REAL_MANUAL_HANDOFF',
                    handoff_mode='real_manual_handoff',
                    backend=?,
                    claimed_by=?,
                    claimed_at=?
                   WHERE attempt_id=?""",
                (
                    pkg.execution_backend or "antigravity_manual_handoff",
                    subject["subject_id"],
                    now,
                    work["attempt_id"],
                ),
            )
            persist_timeline_events(
                conn,
                [
                    {
                        "event_uid": make_event_uid(work["attempt_id"], 0, "manual_handoff_claimed"),
                        "project_id": project_id,
                        "task_id": task_id,
                        "attempt_id": work["attempt_id"],
                        "generation": work["generation"],
                        "seq": 1,
                        "turn_index": 0,
                        "sender_role": "system",
                        "sender_name": subject["subject_id"],
                        "event_type": "status_note",
                        "title": "人工交接已领取 (REAL_MANUAL_HANDOFF)",
                        "content_text": f"领取方: {subject['subject_id']} · 后端: {pkg.execution_backend} · 备注: {clean_note}",
                        "detail": {"claimed_by": subject["subject_id"], "handoff_mode": "real_manual_handoff"},
                        "completeness": "complete",
                        "redacted_count": red_c,
                        "created_at": now,
                    }
                ],
            )
            self.gw._event(
                conn,
                "v40.manual_handoff_claimed",
                project=project_id,
                task_id=task_id,
                subject_id=subject["subject_id"],
                payload={"attempt_id": work["attempt_id"], "generation": work["generation"], "execution_backend": pkg.execution_backend},
            )
        return {
            **work,
            "execution_mode": "REAL_MANUAL_HANDOFF",
            "handoff_mode": "real_manual_handoff",
            "handoff_label": HANDOFF_LABELS["real_manual_handoff"],
            "claimed_by": subject["subject_id"],
            "claimed_at": now,
        }

    def submit_manual_delivery(
        self,
        caller_token: str,
        task_id: str,
        *,
        attempt_id: Optional[str] = None,
        generation: Optional[int] = None,
        artifact_paths: Sequence[str] = (),
        command_logs: Sequence[str] = (),
        repro_commands: Sequence[str] = (),
        expected_results: Sequence[str] = (),
        summary: str = "",
        raw_ndjson: str = "",
        session_events: Optional[Sequence[Dict[str, Any]]] = None,
        test_receipt: Optional[Dict[str, Any]] = None,
        provider: str = "google-antigravity",
        requested_model: Optional[str] = None,
        actual_model: Optional[str] = None,
        model_display_name: Optional[str] = None,
        model_evidence_source: Optional[str] = None,
        runner_session_id: Optional[str] = None,
        token_usage: Optional[Dict[str, Any]] = None,
        process_exit_code: int = 0,
        provider_status: str = "SUCCESS",
        handoff_label_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Deliver manual handoff outputs, hash real D-drive artifacts, fail closed on incomplete/denial/missing."""
        subject = self.gw.authenticate(caller_token)
        if subject["subject_id"] == "grokbot":
            raise APIError(403, "REQUESTER_CANNOT_SUBMIT_DELIVERY")
        if subject["subject_id"] in (CODEX_REVIEWER_SUBJECT_ID, "chatgpt-review") or subject["kind"] == "reviewer":
            raise APIError(403, "REVIEWER_CANNOT_SUBMIT_DELIVERY")
        if (
            subject["subject_id"] != ANTIGRAVITY_SUBJECT_ID
            and "admin.write" not in subject["scopes"]
            and "execution.write" not in subject["scopes"]
        ):
            raise APIError(403, "FORBIDDEN")
        if type(process_exit_code) is not int:
            raise APIError(400, "INVALID_EXIT_CODE")

        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)
            if attempt_id is not None:
                att_row = conn.execute(
                    "SELECT * FROM v40_execution_attempts WHERE attempt_id=?", (attempt_id,)
                ).fetchone()
                if att_row is None or att_row["task_id"] != task_id:
                    raise APIError(404, "ATTEMPT_NOT_FOUND")
                resolved_attempt_id = attempt_id
                resolved_gen = generation if generation is not None else att_row["generation"]
            else:
                att_row = conn.execute(
                    """SELECT * FROM v40_execution_attempts
                       WHERE task_id=? AND verifier_status='PENDING'
                       ORDER BY generation DESC, started_at DESC LIMIT 1""",
                    (task_id,),
                ).fetchone()
                if att_row is None:
                    raise APIError(409, "NO_ACTIVE_ATTEMPT_TO_DELIVER")
                resolved_attempt_id = att_row["attempt_id"]
                resolved_gen = att_row["generation"]
            self.gw._strict_generation(resolved_gen)
            latest_lease = conn.execute(
                "SELECT MAX(generation) FROM v231_leases WHERE task_id=?", (task_id,)
            ).fetchone()[0]
            if resolved_gen != att_row["generation"] or (latest_lease is not None and resolved_gen != latest_lease):
                self.gw._event(
                    conn,
                    "v40.delivery_rejected_fenced",
                    project=project_id,
                    task_id=task_id,
                    subject_id=subject["subject_id"],
                    payload={"attempt_id": resolved_attempt_id, "presented_generation": resolved_gen, "latest_generation": latest_lease},
                )
                raise APIError(409, "LEASE_FENCED")
            pkg = self._load_package(conn, task_id, attempt_id=resolved_attempt_id)
            link_row = self.gw._owned_link(conn, task_id)
            submitter_subject = link_row["source_subject"]

        iso = self.workspace_isolation_for(task_id)
        file_hashes, created_keys, path_violations, missing_artifacts = self._resolve_and_hash_artifacts(iso, artifact_paths)
        observed_violations = list(path_violations)
        if missing_artifacts:
            observed_violations.append("MISSING_ARTIFACT:" + missing_artifacts[0])

        source_sha256 = compute_source_sha256(file_hashes)
        artifacts_verified = not bool(observed_violations or missing_artifacts)

        from .v40_antigravity_cli import ParsedStreamJson

        parsed_obj: ParsedStreamJson
        clean_summary, _ = sanitize_text(str(summary or "").strip())
        ds_summary: Optional[Dict[str, Any]] = None
        if raw_ndjson.strip():
            parsed_obj = parse_stream_json(raw_ndjson)
            if not (parsed_obj.provider_response or "").strip() and not clean_summary:
                parsed_obj = ParsedStreamJson(
                    conversation_id=parsed_obj.conversation_id,
                    init_cwd=parsed_obj.init_cwd,
                    permission_mode=parsed_obj.permission_mode,
                    tools=parsed_obj.tools,
                    actions=parsed_obj.actions,
                    provider_status=parsed_obj.provider_status,
                    provider_response="",
                    denied_actions=parsed_obj.denied_actions,
                    usage=parsed_obj.usage,
                    has_init=parsed_obj.has_init,
                    has_result=False,
                    malformed_lines=parsed_obj.malformed_lines,
                    warnings=parsed_obj.warnings + ("empty_provider_response",),
                    actual_model=parsed_obj.actual_model,
                    model_display_name=parsed_obj.model_display_name,
                    model_evidence_source=parsed_obj.model_evidence_source,
                )
        elif session_events is not None:
            ds_summary = parse_deepseek_session_events(session_events)
            eff_conv = runner_session_id or ds_summary.get("session_id") or f"dsh-{resolved_attempt_id[:10]}"
            asst_msgs = ds_summary.get("assistant_messages") or []
            reply_ok = bool(asst_msgs) and ds_summary.get("outcome_status") not in ("FAILED", "UNKNOWN")
            if ds_summary.get("completeness_status") == "incomplete":
                reply_ok = False
            resp_txt = "\n\n".join(asst_msgs) if asst_msgs else clean_summary
            if not asst_msgs and not clean_summary:
                resp_txt = ""
            raw_denials = ds_summary.get("tool_denials") or []
            parsed_denials = tuple(
                d if isinstance(d, dict) and ("action" in d or "display_name" in d) else {
                    "action": str((d or {}).get("tool") or (d or {}).get("reason") or "tool_denied"),
                    "display_name": str((d or {}).get("reason") or (d or {}).get("error") or (d or {}).get("tool") or "tool_denied"),
                }
                for d in raw_denials
            )
            ds_usage = ds_summary.get("usage") if isinstance(ds_summary.get("usage"), dict) else {}
            parsed_obj = ParsedStreamJson(
                conversation_id=eff_conv,
                init_cwd=iso.root_real,
                permission_mode="manual_handoff",
                tools=(),
                actions=(),
                provider_status=(
                    "BLOCKED"
                    if ds_summary.get("outcome_status") == "BLOCKED"
                    else (provider_status if (reply_ok or clean_summary) and not raw_denials else "INCOMPLETE")
                ),
                provider_response=resp_txt,
                denied_actions=parsed_denials,
                usage=token_usage or (ds_usage if "input_tokens" in ds_usage else {}),
                has_init=True,
                has_result=bool(reply_ok or clean_summary),
                malformed_lines=(),
                warnings=tuple(f"end_reason:{ds_summary.get('end_reason')}") if ds_summary.get("end_reason") not in (None, "completed") else (),
                actual_model=actual_model or ds_summary.get("actual_model"),
                model_display_name=model_display_name or ds_summary.get("model_display_name"),
                model_evidence_source=model_evidence_source or ds_summary.get("model_evidence_source") or "none",
            )
        else:
            reply_present = bool(clean_summary)
            parsed_obj = ParsedStreamJson(
                conversation_id=runner_session_id or f"handoff-{resolved_attempt_id[:10]}",
                init_cwd=iso.root_real,
                permission_mode="manual_handoff",
                tools=(),
                actions=(),
                provider_status=provider_status if reply_present else "INCOMPLETE",
                provider_response=clean_summary,
                denied_actions=(),
                usage=token_usage or {},
                has_init=True,
                has_result=reply_present,
                malformed_lines=(),
                warnings=() if reply_present else ("empty_handoff_summary",),
                actual_model=actual_model,
                model_display_name=model_display_name,
                model_evidence_source=model_evidence_source or ("manual_receipt" if actual_model else "none"),
            )

        receipt: Optional[HostTestReceipt] = None
        if test_receipt is not None:
            receipt = self._build_manual_test_receipt(
                test_receipt,
                task_id=task_id,
                attempt_id=resolved_attempt_id,
                generation=resolved_gen,
                workspace_id=pkg.workspace_id,
                source_sha256=source_sha256,
            )
        elif pkg.evidence_requirements.get("require_tests", True):
            ws_tests = [p for p in iso.policy.workspace_root.rglob("test_*.py") if p.is_file()]
            if ws_tests:
                from .v40_evidence import run_host_independent_tests
                receipt = run_host_independent_tests(
                    iso,
                    task_id=task_id,
                    attempt_id=resolved_attempt_id,
                    generation=resolved_gen,
                    file_hashes=file_hashes,
                    timeout=pkg.timeout,
                )

        policy_denials = [
            f"denied_action:{d.get('action')}:{d.get('display_name')}" if isinstance(d, dict) else str(d)
            for d in parsed_obj.denied_actions
        ]
        if ds_summary and ds_summary.get("pending_approvals"):
            policy_denials.extend(f"pending_approval:{x}" for x in ds_summary["pending_approvals"])

        eff_stream_dict = {
            "conversation_id": parsed_obj.conversation_id,
            "init_cwd": parsed_obj.init_cwd,
            "permission_mode": parsed_obj.permission_mode,
            "has_init": parsed_obj.has_init,
            "has_result": parsed_obj.has_result,
            "complete_capture": parsed_obj.complete_capture,
            "provider_status": parsed_obj.provider_status,
            "provider_response": parsed_obj.provider_response,
            "denied_actions": list(parsed_obj.denied_actions),
            "malformed_lines_count": len(parsed_obj.malformed_lines),
            "warnings": list(parsed_obj.warnings),
            "actual_model": parsed_obj.actual_model,
            "model_display_name": parsed_obj.model_display_name,
            "model_confirmation_status": parsed_obj.model_confirmation_status,
            "model_evidence_source": parsed_obj.model_evidence_source,
            "usage": parsed_obj.usage,
            "actions": [
                {
                    "step_index": a.step_index,
                    "tool_name": a.tool_name,
                    "state": a.state,
                    "parameters": a.parameters,
                    "output": a.output[:1000] if isinstance(a.output, str) else None,
                    "error_type": a.error_type,
                    "error_message": a.error_message,
                    "duration_seconds": a.duration_seconds,
                }
                for a in parsed_obj.actions
            ],
        }
        if not (parsed_obj.provider_response or "").strip() and not clean_summary:
            eff_stream_dict["complete_capture"] = False
            eff_stream_dict["provider_status"] = "INCOMPLETE"

        combined_logs = "\n".join(str(x) for x in command_logs if str(x).strip())
        proc_rec = {
            "pid": os.getpid(),
            "returncode": process_exit_code,
            "timed_out": False,
            "cancelled": False,
            "job_object_used": False,
            "job_tree_terminated": False,
            "stdout": raw_ndjson,
            "stderr": combined_logs[:4000],
            "command": list(repro_commands) if repro_commands else ["manual_handoff"],
        }
        bundle = EvidenceBundle(
            task_id=task_id,
            attempt_id=resolved_attempt_id,
            generation=resolved_gen,
            workspace_id=pkg.workspace_id,
            workspace_path=iso.root_real,
            execution_mode="REAL_MANUAL_HANDOFF",
            process_record=proc_rec,
            parsed_stream=eff_stream_dict,
            file_hashes=file_hashes,
            file_diff={"created": created_keys, "modified": [], "deleted": []},
            source_sha256=source_sha256,
            observed_violations=observed_violations,
            policy_denials=policy_denials,
            agent_ran_tests=bool(receipt is not None and receipt.executed > 0),
            host_test_receipt=receipt,
            artifacts_verified=artifacts_verified,
        )
        bundle.bundle_sha256 = bundle.compute_bundle_sha256()

        cand_token = self._ensure_candidate_credentials()
        turn_obj = TurnTranscript(
            turn_index=1,
            prompt=pkg.task_description,
            requested_model=requested_model or pkg.requested_model or "default",
            parsed=parsed_obj,
            exit_code=process_exit_code,
        )
        deliv_res = self.submit_attempt_delivery(
            cand_token,
            task_id=task_id,
            attempt_id=resolved_attempt_id,
            generation=resolved_gen,
            bundle=bundle,
            os_isolation_required=False,
            os_isolation_verified=False,
            provider=provider,
            backend=pkg.execution_backend or "antigravity_manual_handoff",
            requested_model=requested_model or pkg.requested_model,
            actual_model=parsed_obj.actual_model or actual_model,
            model_display_name=model_display_name or parsed_obj.model_display_name,
            model_evidence_source=model_evidence_source or parsed_obj.model_evidence_source,
            turns_override=[turn_obj],
            handoff_mode="real_manual_handoff" if not (policy_denials and process_exit_code == 0) else "blocked",
            runner_session_id=runner_session_id or parsed_obj.conversation_id,
            token_usage=token_usage or parsed_obj.usage or None,
        )

        artifacts_list = [
            {"path": k, "sha256": v["sha256"], "bytes": v["bytes"]}
            for k, v in sorted(file_hashes.items())
        ]
        review_packet = None
        if deliv_res["verifier_status"] == "SUCCESS":
            with self.gw.transaction() as conn:
                if att_row["claimed_by"] is None:
                    conn.execute(
                        "UPDATE v40_execution_attempts SET claimed_by=COALESCE(claimed_by, ?), claimed_at=COALESCE(claimed_at, ?) WHERE attempt_id=?",
                        (subject["subject_id"], self.gw.clock(), resolved_attempt_id),
                    )
                review_packet = self._upsert_review_packet(
                    conn,
                    task_id=task_id,
                    project_id=project_id,
                    attempt_id=resolved_attempt_id,
                    generation=resolved_gen,
                    pkg=pkg,
                    artifacts=artifacts_list,
                    repro_commands=repro_commands,
                    expected_results=expected_results,
                    handoff_label="real_manual_handoff",
                    executor_subject=subject["subject_id"],
                    submitter_subject=submitter_subject,
                    reviewer_subject=pkg.assigned_reviewer,
                )
        return {
            **deliv_res,
            "artifacts": artifacts_list,
            "review_packet": review_packet,
            "review_decision": review_packet["review_decision"] if review_packet else "not_ready",
            "review_decision_label": review_packet["review_decision_label"] if review_packet else REVIEW_DECISION_LABELS["not_ready"],
        }

    def build_or_get_review_packet(self, token: str, task_id: str) -> Dict[str, Any]:
        """Return structured Codex independent review materials for ``task_id``."""
        subject = self.gw.authenticate(token)
        if (
            "admin.read" not in subject["scopes"]
            and "approval.decide" not in subject["scopes"]
            and "task.read" not in subject["scopes"]
        ):
            raise APIError(403, "FORBIDDEN")

        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=False)
            row = conn.execute(
                "SELECT * FROM v40_review_packets WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if row is not None:
                return self._format_review_packet(row)

            wf = conn.execute("SELECT state FROM v23_workflows WHERE task_id=?", (task_id,)).fetchone()
            last_att = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE task_id=? ORDER BY generation DESC, started_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            if last_att is not None and last_att["verifier_status"] == "SUCCESS":
                ev = conn.execute(
                    "SELECT * FROM v40_evidence_records WHERE attempt_id=?", (last_att["attempt_id"],)
                ).fetchone()
                pkg = self._load_package(conn, task_id, attempt_id=last_att["attempt_id"])
                link_row = self.gw._owned_link(conn, task_id)
                f_hashes = json.loads(ev["file_hashes_json"]) if ev else {}
                artifacts_list = [
                    {"path": k, "sha256": v["sha256"], "bytes": v["bytes"]}
                    for k, v in sorted(f_hashes.items())
                ]
                h_mode = last_att["handoff_mode"] if "handoff_mode" in last_att.keys() and last_att["handoff_mode"] else (
                    "mock" if last_att["execution_mode"] == "MOCK_SYNTHETIC" else "real_manual_handoff"
                )
                return self._upsert_review_packet(
                    conn,
                    task_id=task_id,
                    project_id=project_id,
                    attempt_id=last_att["attempt_id"],
                    generation=last_att["generation"],
                    pkg=pkg,
                    artifacts=artifacts_list,
                    repro_commands=[],
                    expected_results=pkg.acceptance_criteria,
                    handoff_label=h_mode if h_mode in HANDOFF_LABELS else "real_manual_handoff",
                    executor_subject=last_att["claimed_by"] or last_att["agent_id"],
                    submitter_subject=link_row["source_subject"],
                    reviewer_subject=pkg.assigned_reviewer,
                )

            keys = set(last_att.keys()) if last_att is not None else set()
            fail_reason = last_att["verifier_reason"] if last_att is not None else None
            fail_cat = last_att["failure_category"] if ("failure_category" in keys) else fail_reason
            next_act = last_att["next_action"] if ("next_action" in keys) else None
            return {
                "exists": False,
                "task_id": task_id,
                "project_id": project_id,
                "task_state": wf["state"] if wf else None,
                "review_decision": "not_ready",
                "review_decision_label": REVIEW_DECISION_LABELS["not_ready"],
                "failure_category": fail_cat,
                "verifier_reason": fail_reason,
                "next_action": next_act or (_derive_failure_next_action(fail_reason or "") if fail_reason else "任务尚未成功交付，待执行/交接完成后生成复核包。"),
            }

    def submit_codex_review(
        self,
        reviewer_token: str,
        task_id: str,
        *,
        decision: str,
        summary: str,
        repro_run_log: Optional[Dict[str, Any]] = None,
        next_action: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Independent reviewer verdict ('approved' | 'rejected' | 'blocked') with strict separation of duties."""
        norm_dec = str(decision or "").strip().lower()
        aliases = {"approve": "approved", "reject": "rejected", "block": "blocked"}
        norm_dec = aliases.get(norm_dec, norm_dec)
        if norm_dec not in ("approved", "rejected", "blocked"):
            raise APIError(400, "INVALID_REVIEW_DECISION")

        subject = self.gw.authenticate(reviewer_token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True, required_scope="approval.decide")
            link_row = self.gw._owned_link(conn, task_id)
            last_att = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE task_id=? ORDER BY generation DESC, started_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            claimed_by = last_att["claimed_by"] if (last_att is not None and "claimed_by" in last_att.keys()) else None
            if subject["subject_id"] in (ANTIGRAVITY_SUBJECT_ID, claimed_by):
                self.gw._event(
                    conn,
                    "v40.self_review_blocked",
                    project=project_id,
                    task_id=task_id,
                    subject_id=subject["subject_id"],
                    payload={"reason": "EXECUTOR_CANNOT_SELF_REVIEW", "claimed_by": claimed_by},
                )
                raise APIError(403, "EXECUTOR_CANNOT_SELF_REVIEW")
            if subject["subject_id"] == link_row["source_subject"]:
                self.gw._event(
                    conn,
                    "v40.self_review_blocked",
                    project=project_id,
                    task_id=task_id,
                    subject_id=subject["subject_id"],
                    payload={"reason": "SUBMITTER_CANNOT_SELF_REVIEW"},
                )
                raise APIError(403, "SUBMITTER_CANNOT_SELF_REVIEW")

        packet = self.build_or_get_review_packet(reviewer_token, task_id)
        if not packet.get("exists") and norm_dec in ("approved", "rejected"):
            raise APIError(409, "NO_VERIFIED_EXECUTION_EVIDENCE")

        clean_summary, red_c = sanitize_text(str(summary or "").strip()[:800])
        if not clean_summary:
            raise APIError(400, "REVIEW_SUMMARY_REQUIRED")
        clean_repro, _ = sanitize_payload(repro_run_log or {})

        finished = None
        if norm_dec in ("approved", "rejected"):
            finished = self.accept_delivery(
                reviewer_token,
                task_id,
                accepted=(norm_dec == "approved"),
                note=clean_summary,
            )

        now = self.gw.clock()
        default_next = (
            "独立复核已通过，可向发单方回报脱敏结论。"
            if norm_dec == "approved"
            else (_derive_failure_next_action("REJECTED_BY_REVIEWER") if norm_dec == "rejected" else _derive_failure_next_action("REVIEW_BLOCKED"))
        )
        eff_next = sanitize_text(str(next_action or default_next)[:400])[0]

        with self.gw.transaction() as conn:
            if packet.get("exists"):
                conn.execute(
                    """UPDATE v40_review_packets SET
                        reviewer_subject=?, review_decision=?, review_summary=?,
                        next_action=?, repro_run_log_json=?, decided_at=?
                       WHERE packet_id=?""",
                    (
                        subject["subject_id"],
                        norm_dec,
                        clean_summary,
                        eff_next,
                        json_text(clean_repro),
                        now,
                        packet["packet_id"],
                    ),
                )
            if norm_dec == "rejected" and packet.get("attempt_id"):
                conn.execute(
                    "UPDATE v40_execution_attempts SET failure_category='REJECTED_BY_REVIEWER', next_action=? WHERE attempt_id=?",
                    (eff_next, packet["attempt_id"]),
                )
            elif norm_dec == "blocked":
                latest_att_id = packet.get("attempt_id") or TASK_LEVEL_ATTEMPT_ID
                persist_timeline_events(
                    conn,
                    [
                        {
                            "event_uid": make_event_uid(latest_att_id, 1, f"review_blocked:{now}"),
                            "project_id": project_id,
                            "task_id": task_id,
                            "attempt_id": latest_att_id,
                            "generation": int(packet.get("generation") or 0),
                            "seq": 101,
                            "turn_index": 1,
                            "sender_role": "reviewer",
                            "sender_name": subject["subject_id"],
                            "event_type": "review_note",
                            "title": "独立复核阻断 (BLOCKED)",
                            "content_text": f"复核阻断: {clean_summary} · 下一步: {eff_next}",
                            "detail": {"decision": "blocked", "next_action": eff_next},
                            "completeness": "incomplete",
                            "redacted_count": red_c,
                            "created_at": now,
                        }
                    ],
                )
                self.gw._event(
                    conn,
                    "v40.review_blocked",
                    project=project_id,
                    task_id=task_id,
                    subject_id=subject["subject_id"],
                    payload={"summary": clean_summary, "next_action": eff_next},
                )
            updated_row = (
                conn.execute("SELECT * FROM v40_review_packets WHERE packet_id=?", (packet["packet_id"],)).fetchone()
                if packet.get("exists")
                else None
            )

        return {
            "task_id": task_id,
            "decision": norm_dec,
            "decision_label": REVIEW_DECISION_LABELS[norm_dec],
            "reviewer_subject": subject["subject_id"],
            "review_summary": clean_summary,
            "next_action": eff_next,
            "task_state": finished["state"] if finished else self.gw.get_task(reviewer_token, task_id)["state"],
            "review_packet": self._format_review_packet(updated_row) if updated_row is not None else None,
        }

    def get_task_summary_for_requester(self, token: str, task_id: str) -> Dict[str, Any]:
        """Authorized, redacted status & independent-review summary for GrokBot / requester queries."""
        subject = self.gw.authenticate(token)
        if "task.read" not in subject["scopes"] and "admin.read" not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")

        task_view = self.gw.get_task(token, task_id)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=False)
            pkg = self._load_package(conn, task_id)
            att = conn.execute(
                "SELECT * FROM v40_execution_attempts WHERE task_id=? ORDER BY generation DESC, started_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            rvp = conn.execute(
                "SELECT * FROM v40_review_packets WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            ev = (
                conn.execute("SELECT * FROM v40_evidence_records WHERE attempt_id=?", (att["attempt_id"],)).fetchone()
                if att is not None
                else None
            )

        att_keys = set(att.keys()) if att is not None else set()
        if att is not None:
            h_mode = (att["handoff_mode"] if "handoff_mode" in att_keys else None) or (
                "mock"
                if att["execution_mode"] == "MOCK_SYNTHETIC"
                else ("real_manual_handoff" if att["execution_mode"] == "REAL_MANUAL_HANDOFF" else "blocked")
            )
            handler = (att["claimed_by"] if "claimed_by" in att_keys else None) or att["agent_id"]
            if att["verifier_status"] == "BLOCKED" and "quota" in str(att["verifier_reason"] or "").lower():
                handler = "grokbot-quota-gate"
                h_mode = "blocked"
            fail_reason = att["verifier_reason"] if att["verifier_status"] != "SUCCESS" else None
            fail_cat = (att["failure_category"] if "failure_category" in att_keys else None) or fail_reason
            next_act = att["next_action"] if "next_action" in att_keys else None
            prov = evaluate_model_provenance(
                provider=att["provider"],
                backend=att["backend"],
                agent_id=att["agent_id"],
                requested_model=att["requested_model"],
                actual_model=att["actual_model"],
                model_display_name=att["model_display_name"],
                model_evidence_source=att["model_evidence_source"],
                conversation_id=att["provider_conversation_id"],
                turns=json.loads(att["turns_json"] or "[]"),
            )
        else:
            h_mode = "real_manual_handoff" if pkg.execution_backend == "antigravity_manual_handoff" else "blocked"
            handler = pkg.assigned_executor
            fail_reason = None if task_view["state"] not in ("failed", "cancelled") else task_view.get("error") or task_view["state"]
            fail_cat = fail_reason
            next_act = "等待操作员审批后领取执行" if task_view["state"] == "awaiting_approval" else (
                "已入队，等待执行节点领取" if task_view["state"] == "queued" else None
            )
            prov = {
                "requested_model": pkg.requested_model,
                "actual_model": None,
                "confirmation_status": "unconfirmed",
                "confirmation_label": MODEL_CONFIRMATION_LABELS["unconfirmed"],
                "evidence_source": "pending_execution",
            }

        review_dec = rvp["review_decision"] if rvp is not None else "not_ready"
        review_summary = rvp["review_summary"] if rvp is not None else None
        review_next = rvp["next_action"] if rvp is not None else None
        if review_dec == "rejected":
            fail_reason = fail_reason or "REJECTED_BY_REVIEWER"
            fail_cat = "REJECTED_BY_REVIEWER"
            next_act = review_next or next_act
        elif fail_reason and not next_act:
            next_act = _derive_failure_next_action(fail_reason)

        artifacts = (
            [
                {"path": k, "sha256": v["sha256"], "bytes": v["bytes"]}
                for k, v in sorted(json.loads(ev["file_hashes_json"]).items())
            ]
            if ev is not None
            else []
        )
        bridge_reply = None
        if pkg.bridge_request_id:
            bridge_reply = sanitize_payload(
                {
                    "protocol": "codex-grok-tasks/1",
                    "bridge_request_id": pkg.bridge_request_id,
                    "platform_task_id": task_id,
                    "title": task_view["title"],
                    "state": task_view["state"],
                    "handler": handler,
                    "handoff_mode": h_mode,
                    "handoff_label": HANDOFF_LABELS.get(h_mode, h_mode),
                    "review_decision": review_dec,
                    "review_summary": review_summary,
                    "failure_reason": fail_reason,
                    "next_action": next_act,
                    "grokbot_channel_status": "真实 GrokBot 待验证",
                }
            )[0]
        return {
            "task_id": task_id,
            "project_id": project_id,
            "title": task_view["title"],
            "state": task_view["state"],
            "execution_backend": pkg.execution_backend,
            "bridge_request_id": pkg.bridge_request_id,
            "handler": handler,
            "handoff_mode": h_mode,
            "handoff_label": HANDOFF_LABELS.get(h_mode, h_mode),
            "grokbot_channel_status": "真实 GrokBot 待验证",
            "failure_reason": fail_reason,
            "failure_category": fail_cat,
            "next_action": next_act,
            "model_provenance": prov,
            "independent_review": {
                "packet_id": rvp["packet_id"] if rvp is not None else None,
                "status": review_dec,
                "status_label": REVIEW_DECISION_LABELS.get(review_dec, review_dec),
                "reviewer_subject": rvp["reviewer_subject"] if rvp is not None else pkg.assigned_reviewer,
                "review_summary": review_summary,
                "decided_at": rvp["decided_at"] if rvp is not None else None,
                "next_action": review_next,
                "repro_run_log": json.loads(rvp["repro_run_log_json"]) if (rvp is not None and rvp["repro_run_log_json"]) else None,
            },
            "bundle_sha256": ev["bundle_sha256"] if ev is not None else None,
            "artifacts": artifacts,
            "bridge_reply_envelope": bridge_reply,
        }

    # ----------------------------------------------------------- Stage 4 DeepSeek Harness + Stage 3 Backends & Bridge
    def run_deepseek_harness_attempt(
        self,
        caller_token: str,
        task_id: str,
        *,
        mode: str = "probe_real",
        session_events: Optional[Sequence[Dict[str, Any]]] = None,
        artifact_paths: Sequence[str] = (),
        command_logs: Sequence[str] = (),
        repro_commands: Sequence[str] = (),
        expected_results: Sequence[str] = (),
        summary: str = "",
        test_receipt: Optional[Dict[str, Any]] = None,
        runner_session_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Stage 4 DeepSeek Harness integration: honest real probe (BLOCKED) or structured session handoff."""
        norm_mode = (mode or "probe_real").strip()
        if norm_mode not in ("probe_real", "manual_session_handoff"):
            raise APIError(400, "UNSUPPORTED_DEEPSEEK_MODE")

        subject = self.gw.authenticate(caller_token)
        with self.gw.transaction() as conn:
            project_id = self._task_project(conn, task_id)
            self.gw._require_project_access(subject, project_id, write=True)

        if norm_mode == "manual_session_handoff":
            with self.gw.transaction() as conn:
                has_pending = conn.execute(
                    "SELECT 1 FROM v40_execution_attempts WHERE task_id=? AND verifier_status='PENDING' LIMIT 1",
                    (task_id,),
                ).fetchone()
            if has_pending is None:
                self.claim_manual_handoff(caller_token, task_id, note="DeepSeek Harness 会话人工交接")
            return self.submit_manual_delivery(
                caller_token,
                task_id,
                artifact_paths=artifact_paths,
                command_logs=command_logs,
                repro_commands=repro_commands,
                expected_results=expected_results,
                summary=summary,
                session_events=session_events,
                test_receipt=test_receipt,
                provider="deepseek",
                runner_session_id=runner_session_id,
                handoff_label_override="real_manual_handoff",
            )

        # Honest autonomous CLI probe -> fails closed if Electron app has no headless CLI
        inspection = inspect_deepseek_harness()
        cand_token = self._ensure_candidate_credentials()
        work = self.claim_task_for_candidate(cand_token, task_id=task_id)
        if work is None:
            raise APIError(409, "TASK_NOT_CLAIMABLE")

        attempt_id = work["attempt_id"]
        generation = work["generation"]
        iso = self.workspace_isolation_for(task_id)
        before_files, _ = iso.snapshot_files()
        reason_code = "DEEPSEEK_CLI_HEADLESS_UNSUPPORTED" if inspection.get("installed") else "DEEPSEEK_BINARY_NOT_FOUND"
        proc_rec = {
            "pid": 0,
            "returncode": None,
            "timed_out": False,
            "cancelled": False,
            "blocked_before_spawn": True,
            "job_object_used": False,
            "job_tree_terminated": False,
            "command": [inspection.get("retest_command") or "${PROVIDER_HOME}\\DeepSeek Harness.exe --help"],
            "stdout": "",
            "stderr": inspection.get("blocker_reason") or reason_code,
        }
        from .v40_antigravity_cli import ParsedStreamJson

        parsed_obj = ParsedStreamJson(
            conversation_id=None,
            init_cwd=iso.root_real,
            permission_mode="blocked",
            tools=(),
            actions=(),
            provider_status="BLOCKED",
            provider_response="",
            denied_actions=({"action": reason_code, "display_name": reason_code},),
            usage={},
            has_init=False,
            has_result=False,
            malformed_lines=(),
            warnings=(reason_code,),
            actual_model=None,
            model_display_name=None,
            model_evidence_source="none",
        )
        bundle = EvidenceBundle(
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            workspace_id=work["task_package"]["workspace_id"],
            workspace_path=iso.root_real,
            execution_mode="BLOCKED",
            process_record=proc_rec,
            parsed_stream={
                "conversation_id": None,
                "init_cwd": iso.root_real,
                "permission_mode": "blocked",
                "has_init": False,
                "has_result": False,
                "complete_capture": False,
                "provider_status": "BLOCKED",
                "provider_response": "",
                "denied_actions": [{"action": reason_code, "display_name": reason_code}],
                "malformed_lines_count": 0,
                "warnings": [reason_code],
                "actual_model": None,
                "model_display_name": None,
                "model_confirmation_status": "unconfirmed",
                "model_evidence_source": "none",
                "usage": {},
                "actions": [],
            },
            file_hashes=before_files,
            file_diff={"created": [], "modified": [], "deleted": []},
            source_sha256=compute_source_sha256(before_files),
            observed_violations=[],
            policy_denials=[reason_code],
            agent_ran_tests=False,
            host_test_receipt=None,
            artifacts_verified=True,
        )
        bundle.bundle_sha256 = bundle.compute_bundle_sha256()
        res = self.submit_attempt_delivery(
            cand_token,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            bundle=bundle,
            os_isolation_required=True,
            os_isolation_verified=False,
            provider="deepseek",
            backend="deepseek_harness",
            handoff_mode="blocked",
        )
        return {
            **res,
            "deepseek_probe": inspection,
            "quota_status": inspection.get("quota_status"),
            "retest_command": inspection.get("retest_command"),
        }

    def _compute_backend_statuses(self) -> List[Dict[str, Any]]:
        now = self.gw.clock()
        bridge_info = inspect_host_bridge()
        ds_info = inspect_deepseek_harness()
        cage_info = self.cage.detect()
        browser_info = self.browser
        from .v40_browser import detect_installed_browsers, _check_windows_policy_userdata_override

        installed_browsers = detect_installed_browsers()
        edge_ok = bool(installed_browsers.get("edge", {}).get("installed"))
        chrome_ok = bool(installed_browsers.get("chrome", {}).get("installed"))
        edge_pol = _check_windows_policy_userdata_override("edge")
        chrome_pol = _check_windows_policy_userdata_override("chrome")
        cache_root = os.environ.get("JJH_EDGE_CACHE_DIR") or str(browser_info.profiles_root)

        items = [
            {
                "backend_id": "grokbot_bridge",
                "display_name": "GrokBot / codex-grok-bridge",
                "channel_kind": "real_manual_handoff",
                "can_submit": False,
                "requires_manual_claim": True,
                "quota_status": "unknown",
                "blocker_reason": "未见真实 GrokBot 生产客户端回执（真实 GrokBot 待验证）；且桥接规则禁止后台自动轮询，需手工桥接锁协议与 10% 余量门禁。",
                "retest_command": "pwsh.exe -NoProfile -NonInteractive -File ${USER_PROFILE}\\.grokbot\\codex-grok-bridge\\tools\\bridge-lock.ps1 -Role codex -WaitSeconds 2",
                "last_verified_at": now,
                "detail": bridge_info,
            },
            {
                "backend_id": "antigravity_manual_handoff",
                "display_name": "Antigravity 人工交接执行",
                "channel_kind": "real_manual_handoff",
                "can_submit": True,
                "requires_manual_claim": True,
                "quota_status": "manual",
                "blocker_reason": None,
                "retest_command": "POST /v2/admin/antigravity/tasks/{id}/claim -> deliver",
                "last_verified_at": now,
                "detail": {"mode": "REAL_MANUAL_HANDOFF", "sandbox_base": str(self.sandbox_base)},
            },
            {
                "backend_id": "antigravity_cli",
                "display_name": "Antigravity 自动 Headless CLI",
                "channel_kind": "blocked",
                "can_submit": False,
                "requires_manual_claim": True,
                "quota_status": "unknown",
                "blocker_reason": self.isolation_assessment.get("summary") or "Windows 宿主机 OS 沙箱未通过独立验收，保持 BLOCKED。",
                "retest_command": "agy --help",
                "last_verified_at": now,
                "detail": self.cli_inspection.to_dict(),
            },
            {
                "backend_id": "codex_reviewer",
                "display_name": "Codex 独立复核节点",
                "channel_kind": "real_manual_handoff",
                "can_submit": True,
                "requires_manual_claim": True,
                "quota_status": "manual",
                "blocker_reason": None,
                "retest_command": "GET /v2/admin/antigravity/tasks/{id}/review-packet -> POST /v2/admin/antigravity/review/{id}",
                "last_verified_at": now,
                "detail": {"subject_id": CODEX_REVIEWER_SUBJECT_ID, "agent_id": CODEX_REVIEWER_AGENT_ID, "self_review_blocked": True},
            },
            {
                "backend_id": "jjh_browser_edge_chrome",
                "display_name": "JJH Browser (Edge / Chrome)",
                "channel_kind": "real_auto" if edge_ok else "blocked",
                "can_submit": edge_ok,
                "requires_manual_claim": False,
                "quota_status": "local",
                "blocker_reason": None if chrome_ok else "Edge msedge.exe 已实测可用且 D 盘隔离；本机未安装 Chrome (chrome.exe 缺失)，Chrome 实测保持未测/不可用。",
                "retest_command": "node tools/jjh-browser-desktop-smoke.mjs",
                "last_verified_at": now,
                "detail": {
                    "browsers": installed_browsers,
                    "policy_overrides": {"edge": edge_pol, "chrome": chrome_pol},
                    "data_root": str(browser_info.profiles_root),
                    "cache_root": str(cache_root),
                },
            },
            {
                "backend_id": "claude_cage",
                "display_name": "ClaudeCage Sandbox",
                "channel_kind": "blocked",
                "can_submit": False,
                "requires_manual_claim": True,
                "quota_status": "blocked",
                "blocker_reason": " / ".join(cage_info.get("missing_requirements") or []) or "ClaudeCage 宿主机/账号阻断",
                "retest_command": "${DEVTOOLS_ROOT}\\Claude-Cage\\app\\resources\\cage.exe guest-os --json && cage.exe agent call status",
                "last_verified_at": now,
                "detail": cage_info,
            },
            {
                "backend_id": "deepseek_harness",
                "display_name": "DeepSeek Harness",
                "channel_kind": "blocked",
                "can_submit": False,
                "requires_manual_claim": True,
                "quota_status": ds_info.get("quota_status", "unknown"),
                "blocker_reason": ds_info.get("blocker_reason"),
                "retest_command": ds_info.get("retest_command"),
                "last_verified_at": now,
                "detail": ds_info,
            },
        ]
        for row in items:
            row["channel_label"] = HANDOFF_LABELS.get(row["channel_kind"], row["channel_kind"])
        return items

    def refresh_backend_statuses(self, token: str) -> List[Dict[str, Any]]:
        """On-demand manual probe & SQLite snapshot of all execution/review backends (never background-polls)."""
        subject = self.gw.authenticate(token)
        if "admin.read" not in subject["scopes"] and "admin.write" not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        items = self._compute_backend_statuses()
        now = self.gw.clock()
        with self.gw.transaction() as conn:
            for item in items:
                conn.execute(
                    """INSERT INTO v40_backend_status(
                        backend_id,display_name,channel_kind,can_submit,requires_manual_claim,
                        quota_status,blocker_reason,retest_command,last_verified_at,detail_json,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(backend_id) DO UPDATE SET
                        display_name=excluded.display_name,
                        channel_kind=excluded.channel_kind,
                        can_submit=excluded.can_submit,
                        requires_manual_claim=excluded.requires_manual_claim,
                        quota_status=excluded.quota_status,
                        blocker_reason=excluded.blocker_reason,
                        retest_command=excluded.retest_command,
                        last_verified_at=excluded.last_verified_at,
                        detail_json=excluded.detail_json,
                        updated_at=excluded.updated_at""",
                    (
                        item["backend_id"],
                        item["display_name"],
                        item["channel_kind"],
                        1 if item["can_submit"] else 0,
                        1 if item["requires_manual_claim"] else 0,
                        item["quota_status"],
                        item["blocker_reason"],
                        item["retest_command"],
                        item["last_verified_at"],
                        json_text(item["detail"]),
                        now,
                    ),
                )
            self.gw._event(
                conn,
                "v40.backends_refreshed",
                project=PROJECT,
                subject_id=subject["subject_id"],
                payload={"count": len(items)},
            )
        return items

    def list_backend_statuses(self, token: str, *, refresh_if_empty: bool = True) -> List[Dict[str, Any]]:
        subject = self.gw.authenticate(token)
        if "admin.read" not in subject["scopes"] and "task.read" not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        with self.gw.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM v40_backend_status ORDER BY backend_id"
            ).fetchall()
        if not rows and refresh_if_empty:
            return self.refresh_backend_statuses(token)
        out = []
        for r in rows:
            ck = r["channel_kind"]
            out.append(
                {
                    "backend_id": r["backend_id"],
                    "display_name": r["display_name"],
                    "channel_kind": ck,
                    "channel_label": HANDOFF_LABELS.get(ck, ck),
                    "can_submit": bool(r["can_submit"]),
                    "requires_manual_claim": bool(r["requires_manual_claim"]),
                    "quota_status": r["quota_status"],
                    "blocker_reason": r["blocker_reason"],
                    "retest_command": r["retest_command"],
                    "last_verified_at": r["last_verified_at"],
                    "detail": json.loads(r["detail_json"] or "{}"),
                }
            )
        return out

    def run_bridge_contract_smoke(self, admin_token: str) -> Dict[str, Any]:
        """Run codex-grok-bridge v0.2 contract smoke inside an isolated D-drive directory (never touching host bridge)."""
        subject = self.gw._admin(admin_token, "admin.write")
        base_temp = Path(os.environ.get("JJH_TEMP_DIR") or (self.gw.store.root / "tmp-bridge-smoke"))
        if os.environ.get("JJH_ENFORCE_D_DRIVE") == "1" or os.environ.get("JJH_RUNTIME_ROOT"):
            base_temp.mkdir(parents=True, exist_ok=True)
            base_temp = validate_d_managed_path(base_temp, require_drive="D:")
        sandbox_dir = base_temp / f"bridge-smoke-{uuid4().hex[:10]}"
        sandbox_dir.mkdir(parents=True, exist_ok=True)
        res = run_isolated_d_bridge_roundtrip(sandbox_dir)
        out = {
            **res,
            "sandbox_dir": res.get("sandbox_bridge_root"),
            "lock_check": res.get("lock_test"),
        }
        with self.gw.transaction() as conn:
            self.gw._event(
                conn,
                "v40.bridge_contract_smoke",
                project=PROJECT,
                subject_id=subject["subject_id"],
                payload={
                    "ok": out.get("ok"),
                    "sandbox_bridge_root": out.get("sandbox_bridge_root"),
                    "lock_executed": bool((out.get("lock_test") or {}).get("executed")),
                },
            )
        return out
