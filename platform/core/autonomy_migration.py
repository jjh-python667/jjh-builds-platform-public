"""Checkpointed Pro business task store and lossless cross-account hot-migration executor.

Every Pro real-business task persists atomic per-step checkpoints inside
``${STUDIO_ROOT}\\data\\studio-v3\\autonomy\\autonomy_tasks.sqlite3``. If the executing
account hits a 429 rate limit, circuit break, quota exhaustion, proxy disconnect, or
connection drop mid-task, the executor immediately isolates the failing account and
hot-migrates ONLY the sanitized checkpoint payload (zero session/cookie/memory
cross-contamination) to the next optimal healthy Pro account to resume from the exact
incomplete step.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from threading import Event, Lock, Thread
from time import time
from typing import Any, Callable
from uuid import uuid4

from .ai_project_memory import redact_local_paths
from .quota_router import checked_quota_path
from .service import APIError
from .studio_security import CancelToken, STRICT_SCOPE_RE, contains_sensitive_content, validate_scope_id
from .studio_storage import now as iso_now, studio_root


DEFAULT_PRO_STEPS: tuple[str, ...] = (
    "context_prepare",
    "pro_execute",
    "quality_verify",
    "package_deliverable",
)

STEP_LABELS: dict[str, str] = {
    "context_prepare": "准备任务上下文",
    "pro_execute": "执行核心业务",
    "quality_verify": "本地一致性复核",
    "package_deliverable": "整理交付结果",
}

RECOVERABLE_FAULTS = frozenset({
    "rate_limit_429",
    "quota_exhausted",
    "circuit_open",
    "proxy_disconnected",
    "connection_dropped",
    "challenge_required",
    "timeout",
})

FAULT_HUMAN_REASONS: dict[str, str] = {
    "rate_limit_429": "触发频控限流",
    "quota_exhausted": "当前额度已用尽",
    "circuit_open": "触发风控保护冷却",
    "proxy_disconnected": "代理链路中断",
    "connection_dropped": "连接意外中断",
    "challenge_required": "需要人工安全确认",
    "timeout": "响应超时",
}


class AccountStepFault(Exception):
    """Raised when a task step encounters an account/proxy/quota failure eligible for hot migration."""

    def __init__(
        self,
        fault_code: str,
        detail: str = "",
        *,
        latency_ms: float | None = None,
        side_effect_uncertain: bool = False,
        upstream_receipt_id: str = "",
    ):
        super().__init__(detail or fault_code)
        self.fault_code = fault_code if fault_code in RECOVERABLE_FAULTS else "connection_dropped"
        self.detail = detail[:200]
        self.latency_ms = latency_ms
        self.side_effect_uncertain = bool(side_effect_uncertain)
        self.upstream_receipt_id = str(upstream_receipt_id or "")[:128]


@dataclass(frozen=True)
class StepExecutionResult:
    output_snapshot: str
    latency_ms: float = 280.0
    quota_cost_pct: float = 0.0
    local_assisted_by: str = ""
    upstream_receipt_id: str = ""
    idempotency_key: str = ""
    usage: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StepReceiptEvidence:
    """Authoritative terminal evidence, including a fenced rejection for a step that did not run."""

    task_id: str
    step_index: int
    idempotency_key: str
    upstream_receipt_id: str
    committed: bool
    output_sha256: str = ""


def step_idempotency_key(task_id: str, step_index: int, step_name: str) -> str:
    """Derive a stable deterministic idempotency key per (task_id, step_index, step_name)."""
    raw = f"{task_id}:{int(step_index)}:{step_name}".encode("utf-8")
    return "idk_" + sha256(raw).hexdigest()[:24]


def _sanitize_payload_text(
    text: str,
    *,
    max_len: int | None = None,
    forbidden: tuple[str, ...] = (),
    error_status: int = 400,
) -> str:
    raw = text or ""
    if not raw.strip():
        return ""
    if contains_sensitive_content(raw, forbidden=forbidden):
        raise APIError(error_status, "STUDIO_SECRET_DETECTED")
    cleaned = redact_local_paths(raw)
    if contains_sensitive_content(cleaned, forbidden=forbidden):
        raise APIError(error_status, "STUDIO_SECRET_DETECTED")
    return cleaned[:max_len] if max_len is not None else cleaned


def _build_quiet_footnote(migration_trail: list[dict[str, Any]], total_steps: int) -> str:
    if not migration_trail:
        return ""
    last = migration_trail[-1]
    target_label = str(last.get("to_label") or last.get("to_account_id") or "备用账号")
    step_no = int(last.get("checkpoint_step_index", 0)) + 1
    if len(migration_trail) == 1:
        return f"执行中已自动切换至「{target_label}」从第 {step_no}/{total_steps} 步无损续跑完成，未丢失进度。"
    return (
        f"执行中历经 {len(migration_trail)} 次平滑换号，最终由「{target_label}」"
        f"从第 {step_no}/{total_steps} 步无损续跑完成。"
    )


class CheckpointTaskStore:
    """Crash-safe SQLite WAL store for checkpointed Pro business tasks, exclusive step leases, and full artifacts."""

    def __init__(
        self, root: Path, *, clock=time,
        receipt_verifier: Callable[[str, int, str, str], StepReceiptEvidence | None] | None = None,
    ):
        self.root = studio_root(root)
        self.autonomy_dir = checked_quota_path(self.root / "autonomy")
        self.autonomy_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = checked_quota_path(self.autonomy_dir / "autonomy_tasks.sqlite3")
        self._clock = clock
        self._receipt_verifier = receipt_verifier
        self._lock = Lock()
        self._closed = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._closed:
            raise APIError(503, "AUTONOMY_STORE_CLOSED")
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS business_tasks (
                    task_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    owner_account_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    pro_required INTEGER NOT NULL DEFAULT 1,
                    estimated_minutes REAL NOT NULL DEFAULT 5.0,
                    input_context TEXT NOT NULL,
                    steps_json TEXT NOT NULL,
                    completed_steps_json TEXT NOT NULL DEFAULT '[]',
                    next_step_index INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'queued',
                    initial_account_id TEXT NOT NULL DEFAULT '',
                    initial_account_label TEXT NOT NULL DEFAULT '',
                    current_account_id TEXT NOT NULL DEFAULT '',
                    current_account_label TEXT NOT NULL DEFAULT '',
                    migration_trail_json TEXT NOT NULL DEFAULT '[]',
                    deliverable TEXT NOT NULL DEFAULT '',
                    quiet_footnote TEXT NOT NULL DEFAULT '',
                    last_note TEXT NOT NULL DEFAULT '',
                    lease_owner TEXT NOT NULL DEFAULT '',
                    lease_step_index INTEGER NOT NULL DEFAULT -1,
                    lease_expires_at REAL NOT NULL DEFAULT 0.0,
                    lease_fencing INTEGER NOT NULL DEFAULT 0,
                    pending_idempotency_key TEXT NOT NULL DEFAULT '',
                    pending_step_index INTEGER NOT NULL DEFAULT -1,
                    reconciliation_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS step_artifacts (
                    artifact_ref TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    step_index INTEGER NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    upstream_receipt_id TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    char_len INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            cols = {row[1] for row in conn.execute("PRAGMA table_info(business_tasks)").fetchall()}
            migrations = (
                ("owner_account_id", "TEXT NOT NULL DEFAULT 'default'"),
                ("lease_owner", "TEXT NOT NULL DEFAULT ''"),
                ("lease_step_index", "INTEGER NOT NULL DEFAULT -1"),
                ("lease_expires_at", "REAL NOT NULL DEFAULT 0.0"),
                ("lease_fencing", "INTEGER NOT NULL DEFAULT 0"),
                ("pending_idempotency_key", "TEXT NOT NULL DEFAULT ''"),
                ("pending_step_index", "INTEGER NOT NULL DEFAULT -1"),
                ("reconciliation_reason", "TEXT NOT NULL DEFAULT ''"),
            )
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE business_tasks ADD COLUMN {col_name} {col_def}")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_btask_ws_owner_updated ON business_tasks(workspace_id, owner_account_id, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_step_artifacts_task ON step_artifacts(task_id, step_index)"
            )

    _SELECT_COLS = (
        "task_id, workspace_id, owner_account_id, title, task_type, pro_required, estimated_minutes, "
        "input_context, steps_json, completed_steps_json, next_step_index, state, "
        "initial_account_id, initial_account_label, current_account_id, current_account_label, "
        "migration_trail_json, deliverable, quiet_footnote, last_note, "
        "lease_owner, lease_step_index, lease_expires_at, lease_fencing, "
        "pending_idempotency_key, pending_step_index, reconciliation_reason, created_at, updated_at"
    )

    def create_task(
        self,
        *,
        workspace_id: str,
        owner_account_id: str = "default",
        title: str,
        input_context: str,
        task_type: str = "pro_coding",
        pro_required: bool = True,
        estimated_minutes: float = 5.0,
        steps: list[str] | tuple[str, ...] | None = None,
        forbidden: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        task_id = "btk_" + uuid4().hex[:16]
        clean_title = _sanitize_payload_text(title, max_len=100, forbidden=forbidden, error_status=400).strip() or "Pro 业务任务"
        clean_ctx = _sanitize_payload_text(input_context, max_len=2400, forbidden=forbidden, error_status=400)
        step_list = [str(s)[:48] for s in (steps or DEFAULT_PRO_STEPS) if str(s).strip()][:12]
        if not step_list:
            step_list = list(DEFAULT_PRO_STEPS)
        ts = iso_now()

        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                INSERT INTO business_tasks (
                    task_id, workspace_id, owner_account_id, title, task_type, pro_required, estimated_minutes,
                    input_context, steps_json, completed_steps_json, next_step_index, state,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', 0, 'queued', ?, ?)
                """,
                (
                    task_id,
                    ws,
                    owner,
                    clean_title,
                    str(task_type or "pro_coding")[:32],
                    1 if pro_required else 0,
                    max(0.5, min(120.0, float(estimated_minutes))),
                    clean_ctx,
                    json.dumps(step_list, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
        return self.get_task(task_id)  # type: ignore[return-value]

    def _row_to_dict(self, row: tuple[Any, ...]) -> dict[str, Any]:
        (
            task_id, ws, owner_acct, title, task_type, pro_req, est_min, input_ctx,
            steps_json, completed_json, next_idx, state,
            init_acct, init_label, cur_acct, cur_label,
            trail_json, deliverable, quiet_footnote, last_note,
            lease_owner, lease_step_index, lease_expires_at, lease_fencing,
            pending_idk, pending_step_idx, recon_reason, created_at, updated_at,
        ) = row
        steps = json.loads(steps_json)
        completed = json.loads(completed_json)
        trail = json.loads(trail_json)
        total = max(1, len(steps))
        done_count = min(total, len(completed))
        return {
            "task_id": task_id,
            "workspace_id": ws,
            "owner_account_id": owner_acct,
            "title": title,
            "task_type": task_type,
            "pro_required": bool(pro_req),
            "estimated_minutes": float(est_min),
            "input_context": input_ctx,
            "steps": steps,
            "completed_steps": completed,
            "next_step_index": int(next_idx),
            "progress_pct": round((done_count / total) * 100),
            "completed_count": done_count,
            "total_steps": total,
            "state": state,
            "initial_account_id": init_acct,
            "initial_account_label": init_label,
            "current_account_id": cur_acct,
            "current_account_label": cur_label,
            "migration_trail": trail,
            "migration_count": len(trail),
            "deliverable": deliverable,
            "quiet_footnote": quiet_footnote,
            "last_note": last_note,
            "lease": {
                "owner": lease_owner,
                "step_index": int(lease_step_index),
                "expires_at": float(lease_expires_at),
                "fencing": int(lease_fencing),
            },
            "reconciliation": {
                "pending": state == "awaiting_reconciliation",
                "idempotency_key": pending_idk,
                "step_index": int(pending_step_idx),
                "reason": recon_reason,
            },
            "created_at": created_at,
            "updated_at": updated_at,
        }

    def get_task(
        self,
        task_id: str,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                f"SELECT {self._SELECT_COLS} FROM business_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        if row is None:
            return None
        task = self._row_to_dict(row)
        if workspace_id is not None and task["workspace_id"] != workspace_id:
            return None
        if owner_account_id is not None and task["owner_account_id"] != owner_account_id:
            return None
        return task

    def require_task_for_scope(
        self,
        task_id: str,
        *,
        workspace_id: str,
        owner_account_id: str,
    ) -> dict[str, Any]:
        """Fetch task and strictly enforce (workspace_id, owner_account_id) ownership."""
        task = self.get_task(task_id)
        if task is None:
            raise APIError(404, "AUTONOMY_TASK_NOT_FOUND")
        if task["workspace_id"] != workspace_id or task["owner_account_id"] != owner_account_id:
            raise APIError(403, "FORBIDDEN")
        return task

    def get_artifact(self, artifact_ref: str) -> dict[str, Any] | None:
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT artifact_ref, task_id, step_index, idempotency_key,
                       upstream_receipt_id, content, sha256, char_len, created_at
                FROM step_artifacts WHERE artifact_ref=?
                """,
                (artifact_ref,),
            ).fetchone()
        if row is None:
            return None
        return {
            "artifact_ref": row[0],
            "task_id": row[1],
            "step_index": int(row[2]),
            "idempotency_key": row[3],
            "upstream_receipt_id": row[4],
            "content": row[5],
            "sha256": row[6],
            "char_len": int(row[7]),
            "created_at": row[8],
        }

    def list_tasks(
        self,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        sql = f"SELECT {self._SELECT_COLS} FROM business_tasks"
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id is not None:
            clauses.append("workspace_id=?")
            params.append(validate_scope_id(workspace_id, "workspace_id"))
        if owner_account_id is not None:
            clauses.append("owner_account_id=?")
            params.append(validate_scope_id(owner_account_id, "owner_account_id"))
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY updated_at DESC, rowid DESC LIMIT ?"
        params.append(max(1, min(int(limit), 100)))
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def assign_account(self, task_id: str, account_id: str, account_label: str, *, state: str = "running") -> None:
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT initial_account_id FROM business_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                return
            init_acct = row[0] or account_id
            conn.execute(
                """
                UPDATE business_tasks
                SET initial_account_id=?,
                    initial_account_label=CASE WHEN initial_account_label='' THEN ? ELSE initial_account_label END,
                    current_account_id=?,
                    current_account_label=?,
                    state=?,
                    updated_at=?
                WHERE task_id=? AND lease_owner='' AND state NOT IN ('awaiting_reconciliation', 'succeeded')
                """,
                (init_acct, account_label, account_id, account_label, state, ts, task_id),
            )

    def acquire_step_lease(
        self,
        task_id: str,
        *,
        step_index: int,
        lease_owner: str,
        ttl_s: float = 120.0,
    ) -> dict[str, Any]:
        """Acquire an exclusive step lease bound to the exact expected cursor (step_index)."""
        now_ts = float(self._clock())
        expires_at = now_ts + max(1.0, float(ttl_s))
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT steps_json, next_step_index, state, lease_owner, lease_expires_at, lease_fencing
                FROM business_tasks WHERE task_id=?
                """,
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            steps = json.loads(row[0])
            cur_cursor = int(row[1])
            state = str(row[2])
            cur_owner = str(row[3] or "")
            cur_exp = float(row[4] or 0.0)
            cur_fencing = int(row[5] or 0)
            if state == "awaiting_reconciliation":
                raise APIError(409, "AUTONOMY_RECONCILIATION_REQUIRED")
            if state == "succeeded":
                raise APIError(409, "AUTONOMY_TASK_COMPLETED")
            if cur_cursor != int(step_index) or not (0 <= int(step_index) < len(steps)):
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            if cur_owner:
                code = "AUTONOMY_STEP_LEASE_CONFLICT" if cur_exp > now_ts else "AUTONOMY_RECONCILIATION_REQUIRED"
                raise APIError(409, code)
            next_fencing = cur_fencing + 1
            cur = conn.execute(
                """
                UPDATE business_tasks
                SET lease_owner=?, lease_step_index=?, lease_expires_at=?, lease_fencing=?,
                    state='running', updated_at=?
                WHERE task_id=? AND next_step_index=?
                  AND state IN ('queued', 'running', 'migrating')
                  AND lease_owner=''
                """,
                (
                    lease_owner,
                    int(step_index),
                    expires_at,
                    next_fencing,
                    ts,
                    task_id,
                    int(step_index),
                ),
            )
            if cur.rowcount != 1:
                raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")
            step_name = str(steps[int(step_index)])
            return {
                "task_id": task_id,
                "step_index": int(step_index),
                "step_name": step_name,
                "lease_owner": lease_owner,
                "lease_fencing": next_fencing,
                "lease_expires_at": expires_at,
                "idempotency_key": step_idempotency_key(task_id, int(step_index), step_name),
            }

    def renew_step_lease(
        self,
        task_id: str,
        *,
        step_index: int,
        lease_owner: str,
        lease_fencing: int,
        ttl_s: float = 60.0,
    ) -> dict[str, Any]:
        """Atomically extend an active step lease only if caller still owns the exact fencing token."""
        now_ts = float(self._clock())
        new_exp = now_ts + max(1.0, float(ttl_s))
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE business_tasks
                SET lease_expires_at=?, updated_at=?
                WHERE task_id=? AND next_step_index=? AND state='running'
                  AND lease_owner=? AND lease_fencing=? AND lease_expires_at > ?
                """,
                (
                    new_exp,
                    ts,
                    task_id,
                    int(step_index),
                    lease_owner,
                    int(lease_fencing),
                    now_ts,
                ),
            )
            if cur.rowcount != 1:
                raise APIError(409, "AUTONOMY_STEP_LEASE_LOST")
        return {
            "task_id": task_id,
            "step_index": int(step_index),
            "lease_owner": lease_owner,
            "lease_fencing": int(lease_fencing),
            "lease_expires_at": new_exp,
        }

    def release_step_lease(
        self,
        task_id: str,
        *,
        lease_owner: str,
        lease_fencing: int | None = None,
    ) -> None:
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            if lease_fencing is None:
                conn.execute(
                    """
                    UPDATE business_tasks
                    SET lease_owner='', lease_step_index=-1, lease_expires_at=0.0, updated_at=?
                    WHERE task_id=? AND lease_owner=?
                    """,
                    (ts, task_id, lease_owner),
                )
            else:
                conn.execute(
                    """
                    UPDATE business_tasks
                    SET lease_owner='', lease_step_index=-1, lease_expires_at=0.0, updated_at=?
                    WHERE task_id=? AND lease_owner=? AND lease_fencing=?
                    """,
                    (ts, task_id, lease_owner, int(lease_fencing)),
                )

    def mark_awaiting_reconciliation(
        self,
        task_id: str,
        *,
        step_index: int,
        idempotency_key: str,
        reason: str,
        lease_owner: str,
        lease_fencing: int,
        upstream_receipt_id: str = "",
    ) -> dict[str, Any]:
        """Atomically transition lease + task state to awaiting_reconciliation in ONE transaction (zero race window)."""
        ts = iso_now()
        reason_text = str(reason or "side_effect_uncertain")[:200]
        if upstream_receipt_id:
            reason_text = f"{reason_text} (receipt={str(upstream_receipt_id)[:64]})"[:200]
        note = f"第 {int(step_index) + 1} 步外部执行结果尚未确认，已暂停等待对账（幂等键 {idempotency_key[:16]}），严禁盲目重跑。"
        with self._lock, closing(self._connect()) as conn, conn:
            cur = conn.execute(
                """
                UPDATE business_tasks
                SET state='awaiting_reconciliation', pending_idempotency_key=?,
                    pending_step_index=?, reconciliation_reason=?,
                    lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                    last_note=?, updated_at=?
                WHERE task_id=? AND next_step_index=? AND state='running'
                  AND lease_owner=? AND lease_fencing=?
                """,
                (idempotency_key, step_index, reason_text, note[:240], ts,
                 task_id, step_index, lease_owner, lease_fencing),
            )
            if cur.rowcount != 1:
                raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")
        return self.get_task(task_id)  # type: ignore[return-value]

    def reconcile_step(
        self,
        task_id: str,
        *,
        step_index: int,
        idempotency_key: str,
        committed: bool,
        output_snapshot: str = "",
        account_id: str = "",
        account_label: str = "",
        latency_ms: float = 0.0,
        upstream_receipt_id: str = "",
        expected_output_sha256: str = "",
        forbidden: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Atomically verify & resolve awaiting_reconciliation with mandatory verifiable receipts and SHA-256."""
        idk = str(idempotency_key or "").strip()[:64]
        receipt_id = upstream_receipt_id.strip() if isinstance(upstream_receipt_id, str) else ""
        if len(receipt_id) > 128 or contains_sensitive_content(receipt_id, forbidden=forbidden):
            raise APIError(400, "AUTONOMY_INVALID_RECEIPT")
        exp_sha = str(expected_output_sha256 or "").strip().lower()
        # Successful results and terminal rejections both require independent upstream evidence.
        if not receipt_id:
            raise APIError(400, "AUTONOMY_RECEIPT_REQUIRED")
        clean_out = ""
        artifact_hash = ""
        if committed:
            if len(exp_sha) != 64 or any(c not in "0123456789abcdef" for c in exp_sha):
                raise APIError(400, "AUTONOMY_SHA256_REQUIRED")
            clean_out = _sanitize_payload_text(output_snapshot, max_len=None, forbidden=forbidden, error_status=502)
            artifact_hash = sha256(clean_out.encode("utf-8")).hexdigest()
            if artifact_hash != exp_sha:
                raise APIError(409, "AUTONOMY_ARTIFACT_INTEGRITY_ERROR")

        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                f"SELECT {self._SELECT_COLS} FROM business_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise APIError(404, "AUTONOMY_TASK_NOT_FOUND")
            task = self._row_to_dict(row)
            completed = list(task["completed_steps"])

            # Strict idempotent replay detection for already-reconciled committed step (receipt + sha256 BOTH verified!)
            if committed:
                existing_cp = next(
                    (cp for cp in completed if int(cp.get("step_index", -1)) == int(step_index)),
                    None,
                )
                if existing_cp is not None:
                    if (
                        existing_cp.get("idempotency_key") == idk
                        and existing_cp.get("upstream_receipt_id") == receipt_id
                        and existing_cp.get("artifact_sha256") == artifact_hash
                        and existing_cp.get("artifact_sha256") == exp_sha
                    ):
                        return task
                    raise APIError(409, "AUTONOMY_IDEMPOTENCY_CONFLICT")

            lease = task["lease"]
            expired_run = task["state"] == "running" and lease["owner"] and lease["expires_at"] <= self._clock()
            if task["state"] != "awaiting_reconciliation" and not expired_run:
                raise APIError(409, "AUTONOMY_NOT_AWAITING_RECONCILIATION")
            if int(task["next_step_index"]) != int(step_index):
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            recon = task["reconciliation"]
            if expired_run:
                expected_key = step_idempotency_key(task_id, step_index, task["steps"][step_index])
            else:
                if int(recon["step_index"]) != int(step_index):
                    raise APIError(409, "AUTONOMY_RECONCILIATION_MISMATCH")
                expected_key = recon["idempotency_key"]
            if expected_key != idk:
                raise APIError(409, "AUTONOMY_RECONCILIATION_MISMATCH")

            if self._receipt_verifier is None:
                raise APIError(503, "AUTONOMY_RECEIPT_VERIFIER_NOT_CONFIGURED")
            try:
                evidence = self._receipt_verifier(task_id, step_index, idk, receipt_id)
            except Exception as exc:
                raise APIError(503, "AUTONOMY_RECEIPT_VERIFICATION_UNAVAILABLE") from exc
            expected = StepReceiptEvidence(task_id, step_index, idk, receipt_id, committed, artifact_hash)
            if evidence != expected:
                raise APIError(409, "AUTONOMY_UPSTREAM_RECEIPT_MISMATCH")

            if expired_run:
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET state='awaiting_reconciliation', pending_idempotency_key=?, pending_step_index=?,
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0
                    WHERE task_id=? AND state='running' AND next_step_index=?
                      AND lease_owner=? AND lease_fencing=? AND lease_expires_at<=?
                    """,
                    (idk, step_index, task_id, step_index, lease["owner"], lease["fencing"], self._clock()),
                )
                if cur.rowcount != 1:
                    raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")

            if committed:
                step_name = str(task["steps"][int(step_index)])
                existing_art = conn.execute(
                    "SELECT upstream_receipt_id, sha256 FROM step_artifacts "
                    "WHERE task_id=? AND step_index=? AND idempotency_key=?",
                    (task_id, int(step_index), idk),
                ).fetchone()
                if existing_art is not None and (existing_art[0] != receipt_id or existing_art[1] != artifact_hash):
                    raise APIError(409, "AUTONOMY_IDEMPOTENCY_CONFLICT")

                artifact_ref = f"art_{task_id}_{int(step_index)}_{artifact_hash[:12]}"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO step_artifacts (
                        artifact_ref, task_id, step_index, idempotency_key,
                        upstream_receipt_id, content, sha256, char_len, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        artifact_ref,
                        task_id,
                        int(step_index),
                        idk,
                        receipt_id,
                        clean_out,
                        artifact_hash,
                        len(clean_out),
                        ts,
                    ),
                )
                completed.append({
                    "step_index": int(step_index),
                    "step_name": step_name,
                    "step_label": STEP_LABELS.get(step_name, step_name),
                    "output_snapshot": clean_out,
                    "artifact_ref": artifact_ref,
                    "artifact_sha256": artifact_hash,
                    "artifact_char_len": len(clean_out),
                    "idempotency_key": idk,
                    "upstream_receipt_id": receipt_id,
                    "executed_by_account_id": account_id or task["current_account_id"],
                    "executed_by_label": account_label or task["current_account_label"],
                    "latency_ms": round(float(latency_ms), 1),
                    "local_assisted_by": "reconciled",
                    "completed_at": ts,
                })
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET completed_steps_json=?, next_step_index=?, state='queued',
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                        pending_idempotency_key='', pending_step_index=-1, reconciliation_reason='',
                        last_note='对账核验上游回执已生效，安全推进检查点。', updated_at=?
                    WHERE task_id=? AND state='awaiting_reconciliation'
                      AND next_step_index=? AND pending_idempotency_key=?
                    """,
                    (
                        json.dumps(completed, ensure_ascii=False),
                        int(step_index) + 1,
                        ts,
                        task_id,
                        int(step_index),
                        idk,
                    ),
                )
                if cur.rowcount != 1:
                    raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            else:
                note_uncommitted = f"对账核验回执 {receipt_id[:24]} 确认外部未生效，已恢复等待续跑。"
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET state='queued', pending_idempotency_key='', pending_step_index=-1,
                        reconciliation_reason='', last_note=?, updated_at=?
                    WHERE task_id=? AND state='awaiting_reconciliation'
                      AND next_step_index=? AND pending_idempotency_key=?
                    """,
                    (note_uncommitted[:240], ts, task_id, int(step_index), idk),
                )
                if cur.rowcount != 1:
                    raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
        return self.get_task(task_id)  # type: ignore[return-value]

    def commit_step_checkpoint(
        self,
        task_id: str,
        *,
        step_index: int,
        step_name: str,
        output_snapshot: str,
        account_id: str,
        account_label: str,
        latency_ms: float,
        local_assisted_by: str = "",
        expected_cursor: int | None = None,
        lease_owner: str | None = None,
        lease_fencing: int | None = None,
        idempotency_key: str = "",
        upstream_receipt_id: str = "",
        forbidden: tuple[str, ...] = (),
        next_state: str | None = None,
    ) -> dict[str, Any]:
        """Atomically persist one full step artifact and advance cursor strictly via WHERE next_step_index = expected_cursor."""
        expected = int(step_index) if expected_cursor is None else int(expected_cursor)
        if int(step_index) != expected:
            raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
        clean_out = _sanitize_payload_text(output_snapshot, max_len=None, forbidden=forbidden, error_status=502)
        artifact_hash = sha256(clean_out.encode("utf-8")).hexdigest()
        idk = idempotency_key or step_idempotency_key(task_id, int(step_index), step_name)
        receipt_id = upstream_receipt_id.strip() if isinstance(upstream_receipt_id, str) else ""
        if len(receipt_id) > 128 or contains_sensitive_content(receipt_id, forbidden=forbidden):
            raise APIError(400, "AUTONOMY_INVALID_RECEIPT")
        artifact_ref = f"art_{task_id}_{int(step_index)}_{artifact_hash[:12]}"
        ts = iso_now()

        now_ts = float(self._clock())
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                """
                SELECT completed_steps_json, next_step_index, lease_owner, lease_fencing, lease_expires_at, state
                FROM business_tasks WHERE task_id=?
                """,
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            completed = json.loads(row[0])
            cur_cursor = int(row[1])
            row_lease_owner = str(row[2] or "")
            row_lease_fencing = int(row[3] or 0)
            row_lease_exp = float(row[4] or 0.0)
            row_state = str(row[5] or "")

            if cur_cursor != expected:
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            if any(int(entry.get("step_index", -1)) == expected for entry in completed):
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            if lease_owner is not None:
                if row_lease_owner != lease_owner:
                    raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")
                if lease_fencing is not None and row_lease_fencing != int(lease_fencing):
                    raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")
                if row_lease_exp < now_ts:
                    raise APIError(409, "AUTONOMY_STEP_LEASE_LOST")

            existing_art = conn.execute(
                "SELECT upstream_receipt_id, sha256 FROM step_artifacts "
                "WHERE task_id=? AND step_index=? AND idempotency_key=?",
                (task_id, expected, idk),
            ).fetchone()
            if existing_art is not None and (existing_art[0] != receipt_id or existing_art[1] != artifact_hash):
                raise APIError(409, "AUTONOMY_IDEMPOTENCY_CONFLICT")

            conn.execute(
                """
                INSERT OR REPLACE INTO step_artifacts (
                    artifact_ref, task_id, step_index, idempotency_key,
                    upstream_receipt_id, content, sha256, char_len, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_ref,
                    task_id,
                    expected,
                    idk,
                    receipt_id,
                    clean_out,
                    artifact_hash,
                    len(clean_out),
                    ts,
                ),
            )
            completed.append({
                "step_index": expected,
                "step_name": step_name,
                "step_label": STEP_LABELS.get(step_name, step_name),
                "output_snapshot": clean_out,
                "artifact_ref": artifact_ref,
                "artifact_sha256": artifact_hash,
                "artifact_char_len": len(clean_out),
                "idempotency_key": idk,
                "upstream_receipt_id": receipt_id,
                "executed_by_account_id": account_id,
                "executed_by_label": account_label,
                "latency_ms": round(float(latency_ms), 1),
                "local_assisted_by": local_assisted_by,
                "completed_at": ts,
            })
            # Strictly advance by +1 on verified expected cursor + active unexpired fenced lease!
            next_idx = expected + 1
            target_state = next_state or row_state
            if lease_owner is not None:
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET completed_steps_json=?, next_step_index=?, state=?,
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                        pending_idempotency_key='', pending_step_index=-1, reconciliation_reason='',
                        updated_at=?
                    WHERE task_id=? AND next_step_index=? AND lease_owner=? AND lease_fencing=? AND lease_expires_at >= ?
                    """,
                    (
                        json.dumps(completed, ensure_ascii=False),
                        next_idx,
                        target_state,
                        ts,
                        task_id,
                        expected,
                        lease_owner,
                        row_lease_fencing,
                        now_ts,
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET completed_steps_json=?, next_step_index=?, state=?,
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                        pending_idempotency_key='', pending_step_index=-1, reconciliation_reason='',
                        updated_at=?
                    WHERE task_id=? AND next_step_index=?
                    """,
                    (
                        json.dumps(completed, ensure_ascii=False),
                        next_idx,
                        target_state,
                        ts,
                        task_id,
                        expected,
                    ),
                )
            if cur.rowcount != 1:
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
        return self.get_task(task_id)  # type: ignore[return-value]

    def record_migration(
        self,
        task_id: str,
        *,
        from_account_id: str,
        from_label: str,
        to_account_id: str,
        to_label: str,
        reason: str,
        checkpoint_step_index: int,
        completed_steps_preserved: int,
        lease_owner: str | None = None,
        lease_fencing: int | None = None,
    ) -> dict[str, Any]:
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT migration_trail_json, steps_json, next_step_index, lease_owner, lease_fencing "
                "FROM business_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            if int(row[2]) != int(checkpoint_step_index):
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
            if lease_owner is not None and (str(row[3] or "") != lease_owner or (lease_fencing is not None and int(row[4] or 0) != int(lease_fencing))):
                raise APIError(409, "AUTONOMY_STEP_LEASE_CONFLICT")
            trail = json.loads(row[0])
            total_steps = max(1, len(json.loads(row[1])))
            trail.append({
                "from_account_id": from_account_id,
                "from_label": from_label,
                "to_account_id": to_account_id,
                "to_label": to_label,
                "reason": reason,
                "reason_label": FAULT_HUMAN_REASONS.get(reason, "账号状态波动"),
                "checkpoint_step_index": int(checkpoint_step_index),
                "completed_steps_preserved": int(completed_steps_preserved),
                "timestamp": ts,
            })
            footnote = _build_quiet_footnote(trail, total_steps)
            if lease_owner is not None and lease_fencing is not None:
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET state='migrating',
                        current_account_id=?,
                        current_account_label=?,
                        migration_trail_json=?,
                        quiet_footnote=?,
                        last_note=?,
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                        updated_at=?
                    WHERE task_id=? AND next_step_index=? AND lease_owner=? AND lease_fencing=?
                    """,
                    (
                        to_account_id,
                        to_label,
                        json.dumps(trail, ensure_ascii=False),
                        footnote,
                        footnote,
                        ts,
                        task_id,
                        int(checkpoint_step_index),
                        lease_owner,
                        int(lease_fencing),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE business_tasks
                    SET state='migrating',
                        current_account_id=?,
                        current_account_label=?,
                        migration_trail_json=?,
                        quiet_footnote=?,
                        last_note=?,
                        lease_owner='', lease_step_index=-1, lease_expires_at=0.0,
                        updated_at=?
                    WHERE task_id=? AND next_step_index=?
                    """,
                    (
                        to_account_id,
                        to_label,
                        json.dumps(trail, ensure_ascii=False),
                        footnote,
                        footnote,
                        ts,
                        task_id,
                        int(checkpoint_step_index),
                    ),
                )
            if cur.rowcount != 1:
                raise APIError(409, "AUTONOMY_CURSOR_CONFLICT")
        return self.get_task(task_id)  # type: ignore[return-value]

    def finalize_task(
        self,
        task_id: str,
        *,
        state: str,
        deliverable: str = "",
        last_note: str = "",
    ) -> dict[str, Any]:
        ts = iso_now()
        clean_deliverable = _sanitize_payload_text(deliverable, max_len=None, error_status=502) if deliverable else ""
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT migration_trail_json, steps_json FROM business_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Task not found: {task_id}")
            trail = json.loads(row[0])
            total_steps = max(1, len(json.loads(row[1])))
            footnote = _build_quiet_footnote(trail, total_steps) if state == "succeeded" else ""
            conn.execute(
                """
                UPDATE business_tasks
                SET state=?, deliverable=?, quiet_footnote=CASE WHEN ?!='' THEN ? ELSE quiet_footnote END,
                    last_note=?, lease_owner='', lease_step_index=-1, lease_expires_at=0.0, updated_at=?
                WHERE task_id=? AND lease_owner='' AND state NOT IN ('awaiting_reconciliation', 'succeeded')
                """,
                (state, clean_deliverable, footnote, footnote, last_note[:240], ts, task_id),
            )
        return self.get_task(task_id)  # type: ignore[return-value]


def sanitize_checkpoint_handoff(
    task: dict[str, Any],
    *,
    store: CheckpointTaskStore | None = None,
    step_index: int | None = None,
    idempotency_key: str = "",
) -> dict[str, Any]:
    """Extract lossless, cross-account-safe checkpoint state with full artifacts & 64-hex SHA-256 digests."""
    completed_out = []
    for s in task.get("completed_steps", ()):
        art_ref = str(s.get("artifact_ref") or "")
        snapshot = str(s.get("output_snapshot") or "")
        if store is not None and art_ref:
            stored = store.get_artifact(art_ref)
            if stored is not None:
                snapshot = str(stored["content"])
        clean_snap = _sanitize_payload_text(snapshot, max_len=None, error_status=502)
        full_sha = sha256(clean_snap.encode("utf-8")).hexdigest()
        recorded_sha = str(s.get("artifact_sha256") or "")
        if recorded_sha and len(recorded_sha) == 64 and recorded_sha != full_sha:
            raise APIError(409, "AUTONOMY_ARTIFACT_INTEGRITY_ERROR")
        completed_out.append({
            "step_index": int(s["step_index"]),
            "step_name": str(s["step_name"]),
            "output_snapshot": clean_snap,
            "artifact_ref": art_ref,
            "artifact_sha256": full_sha,
            "artifact_char_len": len(clean_snap),
            "idempotency_key": str(s.get("idempotency_key") or ""),
            "upstream_receipt_id": str(s.get("upstream_receipt_id") or ""),
        })

    next_idx = int(task["next_step_index"]) if step_index is None else int(step_index)
    steps = task.get("steps") or ()
    cur_idk = idempotency_key
    if not cur_idk and 0 <= next_idx < len(steps):
        cur_idk = step_idempotency_key(task["task_id"], next_idx, str(steps[next_idx]))

    return {
        "task_id": task["task_id"],
        "workspace_id": task["workspace_id"],
        "title": task["title"],
        "task_type": task["task_type"],
        "input_context": _sanitize_payload_text(task["input_context"], max_len=None, error_status=400),
        "next_step_index": next_idx,
        "step_idempotency_key": cur_idk,
        "completed_steps": completed_out,
    }


def execute_with_hot_migration(
    store: CheckpointTaskStore,
    task_id: str,
    *,
    select_account: Callable[[dict[str, Any], set[str]], dict[str, Any] | None],
    verify_isolation_and_proxy: Callable[[str], tuple[bool, str]],
    run_step: Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult],
    on_step_success: Callable[[dict[str, Any], StepExecutionResult], None],
    on_account_fault: Callable[[dict[str, Any], AccountStepFault, int], None],
    max_migrations: int = 5,
    runner_id: str = "",
    lease_ttl_s: float = 60.0,
    lease_renew_interval_s: float | None = None,
    on_lease_lost: Callable[[str, int, str, int], bool] | None = None,
) -> dict[str, Any]:
    """Execute fenced steps. The stop hook must confirm the bound operation has terminated before returning True."""
    task = store.get_task(task_id)
    if task is None:
        raise KeyError(f"Task not found: {task_id}")
    if task["state"] == "succeeded":
        return task
    if task["state"] == "awaiting_reconciliation":
        return task

    run_tag = runner_id or ("run_" + uuid4().hex[:10])
    failed_accounts: set[str] = set()
    migrations_used = 0
    selected = select_account(task, failed_accounts)
    if selected is None:
        return store.finalize_task(
            task_id,
            state="blocked_no_account",
            last_note="当前暂无满足条件的高权益健康账号，进度已保留，待恢复后可自动续跑。",
        )

    store.assign_account(task_id, selected["account_id"], selected["label"], state="running")
    task = store.get_task(task_id)  # type: ignore[assignment]

    steps = list(task["steps"])
    step_idx = int(task["next_step_index"])
    effective_ttl = max(1.0, float(lease_ttl_s))
    renew_every = (
        max(0.05, float(lease_renew_interval_s))
        if lease_renew_interval_s is not None
        else max(0.05, effective_ttl / 3.0)
    )

    while step_idx < len(steps):
        step_name = steps[step_idx]
        account_id = selected["account_id"]
        lease_owner = f"{run_tag}:{account_id}"
        idk = step_idempotency_key(task_id, step_idx, step_name)

        # Acquire exclusive step lease bound to expected cursor BEFORE running step
        lease = store.acquire_step_lease(task_id, step_index=step_idx, lease_owner=lease_owner, ttl_s=effective_ttl)
        fencing = int(lease["lease_fencing"])

        # Start background fenced lease heartbeat with IMMEDIATE active cancel/kill on lease loss!
        hb_stop = Event()
        lease_lost = Event()
        step_cancel = CancelToken()
        step_thread: Thread | None = None

        def _stop_lost_step() -> None:
            step_cancel.set(deadline_s=0.05)
            try:
                stopped = on_lease_lost is not None and on_lease_lost(task_id, step_idx, lease_owner, fencing)
            except Exception as exc:
                raise APIError(503, "AUTONOMY_STEP_TERMINATION_UNCONFIRMED") from exc
            if stopped is not True:
                raise APIError(503, "AUTONOMY_STEP_TERMINATION_UNCONFIRMED")
            if step_thread is not None:
                step_thread.join(timeout=1.0)
                if step_thread.is_alive():
                    raise APIError(503, "AUTONOMY_STEP_TERMINATION_UNCONFIRMED")
            try:
                store.mark_awaiting_reconciliation(
                    task_id, step_index=step_idx, idempotency_key=idk,
                    reason="AUTONOMY_STEP_LEASE_LOST", lease_owner=lease_owner, lease_fencing=fencing,
                )
            except APIError as exc:
                if exc.code != "AUTONOMY_STEP_LEASE_CONFLICT":
                    raise
                raise APIError(409, "AUTONOMY_STEP_LEASE_LOST") from exc
            raise APIError(409, "AUTONOMY_STEP_LEASE_LOST")

        def _lease_heartbeat(
            _tid=task_id, _idx=step_idx, _owner=lease_owner, _fence=fencing, _ttl=effective_ttl, _iv=renew_every
        ) -> None:
            while not hb_stop.wait(_iv):
                try:
                    store.renew_step_lease(
                        _tid, step_index=_idx, lease_owner=_owner, lease_fencing=_fence, ttl_s=_ttl
                    )
                except Exception:
                    lease_lost.set()
                    step_cancel.set(deadline_s=0.05)
                    return

        hb_thread = Thread(target=_lease_heartbeat, name=f"lease-hb-{task_id[-6:]}", daemon=True)
        hb_thread.start()

        # Fail-closed proxy & isolation verification before EVERY single step (零裸连 / 零串号)
        try:
            proxy_ok, proxy_code = verify_isolation_and_proxy(account_id)
            if not proxy_ok:
                fault_kind = "proxy_disconnected" if "PROXY" in proxy_code or "DIRECT" in proxy_code else "circuit_open"
                raise AccountStepFault(fault_kind, detail=proxy_code)

            sanitized_handoff = sanitize_checkpoint_handoff(
                task, store=store, step_index=step_idx, idempotency_key=idk
            )
            sanitized_handoff["_cancel_token"] = step_cancel
            sanitized_handoff["_lease_owner"] = lease_owner
            sanitized_handoff["_lease_fencing"] = fencing
            if lease_lost.is_set():
                _stop_lost_step()

            # Run step on a monitored thread so lease loss aborts IMMEDIATELY instead of waiting for natural return!
            step_done = Event()
            step_box: dict[str, Any] = {}

            def _run_step_worker() -> None:
                try:
                    if not step_cancel.is_set():
                        step_box["result"] = run_step(selected, step_idx, step_name, sanitized_handoff)
                except BaseException as exc:
                    step_box["error"] = exc
                finally:
                    step_done.set()

            step_thread = Thread(target=_run_step_worker, name=f"step-exec-{task_id[-6:]}", daemon=True)
            step_thread.start()
            while not step_done.wait(0.02):
                if lease_lost.is_set():
                    _stop_lost_step()
            if lease_lost.is_set():
                _stop_lost_step()
            if "error" in step_box:
                raise step_box["error"]
            result = step_box["result"]
        except AccountStepFault as fault:
            hb_stop.set()
            hb_thread.join(timeout=1.0)
            if lease_lost.is_set():
                _stop_lost_step()
            failed_accounts.add(account_id)
            on_account_fault(selected, fault, step_idx)

            # Uncertain external side effect -> ATOMIC fenced transition to awaiting_reconciliation (NO pre-release race!)
            if fault.side_effect_uncertain:
                return store.mark_awaiting_reconciliation(
                    task_id,
                    step_index=step_idx,
                    idempotency_key=idk,
                    reason=fault.detail or fault.fault_code,
                    lease_owner=lease_owner,
                    lease_fencing=fencing,
                    upstream_receipt_id=fault.upstream_receipt_id,
                )

            if migrations_used >= max_migrations:
                store.release_step_lease(task_id, lease_owner=lease_owner, lease_fencing=fencing)
                return store.finalize_task(
                    task_id,
                    state="blocked_no_account",
                    last_note="多次换号后暂未找到可用通道，已保留已完成步骤进度。",
                )

            replacement = select_account(task, failed_accounts)
            if replacement is None:
                store.release_step_lease(task_id, lease_owner=lease_owner, lease_fencing=fencing)
                return store.finalize_task(
                    task_id,
                    state="blocked_no_account",
                    last_note="原账号已自动隔离保护，当前暂无其他可用高权益账号，已完成进度已安全保存。",
                )

            migrations_used += 1
            # Atomically verify fencing, clear lease, and persist migration state BEFORE running on replacement!
            store.record_migration(
                task_id,
                from_account_id=selected["account_id"],
                from_label=selected["label"],
                to_account_id=replacement["account_id"],
                to_label=replacement["label"],
                reason=fault.fault_code,
                checkpoint_step_index=step_idx,
                completed_steps_preserved=len(task["completed_steps"]),
                lease_owner=lease_owner,
                lease_fencing=fencing,
            )
            selected = replacement
            store.assign_account(task_id, selected["account_id"], selected["label"], state="running")
            task = store.get_task(task_id)  # type: ignore[assignment]
            # Retry the EXACT incomplete step_idx on replacement account — ZERO lost or duplicated steps!
            continue
        except Exception:
            hb_stop.set()
            hb_thread.join(timeout=1.0)
            if not lease_lost.is_set():
                if step_thread is None:
                    store.release_step_lease(task_id, lease_owner=lease_owner, lease_fencing=fencing)
                else:
                    store.mark_awaiting_reconciliation(
                        task_id, step_index=step_idx, idempotency_key=idk, reason="execution_failed",
                        lease_owner=lease_owner, lease_fencing=fencing,
                    )
            raise
        finally:
            hb_stop.set()
            hb_thread.join(timeout=1.0)

        if lease_lost.is_set():
            _stop_lost_step()

        # The final fence can fail even after the last successful heartbeat.
        try:
            task = store.commit_step_checkpoint(
                task_id,
                step_index=step_idx,
                step_name=step_name,
                output_snapshot=result.output_snapshot,
                account_id=selected["account_id"],
                account_label=selected["label"],
                latency_ms=result.latency_ms,
                local_assisted_by=result.local_assisted_by,
                expected_cursor=step_idx,
                lease_owner=lease_owner,
                lease_fencing=fencing,
                idempotency_key=result.idempotency_key or idk,
                upstream_receipt_id=result.upstream_receipt_id,
            )
        except APIError as exc:
            if exc.code in {"AUTONOMY_STEP_LEASE_LOST", "AUTONOMY_STEP_LEASE_CONFLICT"}:
                _stop_lost_step()
            store.mark_awaiting_reconciliation(
                task_id, step_index=step_idx, idempotency_key=idk, reason="checkpoint_rejected",
                lease_owner=lease_owner, lease_fencing=fencing,
            )
            raise
        on_step_success(selected, result)
        step_idx = int(task["next_step_index"])

    # Merge checkpoint snapshots cleanly into final deliverable (untruncated references preserved)
    deliverable_lines = [
        f"已完成「{task['title']}」（共 {len(steps)} 个子步骤全部校验通过）。"
    ]
    for cp in task["completed_steps"]:
        deliverable_lines.append(f"- {cp['step_label']}：{cp['output_snapshot']}")
    deliverable = "\n".join(deliverable_lines)

    return store.finalize_task(
        task_id,
        state="succeeded",
        deliverable=deliverable,
        last_note="任务已高质量交付。" if not task["migration_trail"] else task["quiet_footnote"],
    )
