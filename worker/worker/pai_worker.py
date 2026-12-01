"""PAI Stage-0 合成任务 Worker（设计演示，不产生真实系统副作用）。

边界
----
* 只读写本仓库 `runs/`、`demo-repo/` 与 `inputs/`；
* 低风险执行器仅 `demo.check` / `demo.noop` / `asset.validate`（资产字段校验）；
  资产校验对记录单次有界读取，摘要比对与内容校验绑定同一份读取内容；
* 高风险动作（远程执行、工作区外写、购买、改配置、改模型路由）只追加
  `effect-journal.jsonl` 模拟记录，绝不真实执行；
* 凭证只以句柄 `cred://vault/<alias>` 出现，票据只存在于内存变量；
* 存储可插拔：默认 `pai_storage.FileStore`（既有 `runs/` 文件布局，单进程内锁 +
  单调 revision 的 CAS）；显式传入 `pai_storage.SqliteStore` 时，任务状态、成功结果、
  审计事件与运行日志在同一 SQLite 事务里提交，同库写入用 `BEGIN IMMEDIATE` 串行化，
  跨进程可用。跨机/分布式锁与文件后端跨进程互斥仍未实现（见 INTEGRATION.md）。
"""
import hashlib
import json
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_WORKER_DIR = str(Path(__file__).resolve().parent)
if _WORKER_DIR not in sys.path:   # 本仓库无包结构，按脚本目录导入同层模块
    sys.path.insert(0, _WORKER_DIR)
import asset_validate  # noqa: E402  (资产字段契约唯一权威源)
import pai_storage  # noqa: E402  (文件 / SQLite 存储后端)
from pai_errors import (  # noqa: E402,F401  (仍可通过 pw.* 引用同一异常类型)
    ContractViolation,
    ExecError,
    TransitionError,
)

SCHEMA_TASK = "pai.task/v1"
SCHEMA_APPROVAL = "pai.approval/v1"
SCHEMA_RESULT = "pai.result/v1"
SCHEMA_ACCEPTANCE = "pai.acceptance/v1"

STATES = ("CREATED", "QUEUED", "RUNNING", "AWAITING_APPROVAL",
          "SUCCEEDED", "FAILED", "CANCELLED")
TERMINAL = {"SUCCEEDED", "FAILED", "CANCELLED"}
ALLOWED = {
    "CREATED": {"QUEUED", "CANCELLED"},
    "QUEUED": {"RUNNING", "AWAITING_APPROVAL", "CANCELLED"},
    "RUNNING": {"SUCCEEDED", "FAILED", "CANCELLED"},
    "AWAITING_APPROVAL": {"QUEUED", "FAILED", "CANCELLED"},
}

LOW_RISK_ACTIONS = {"demo.check", "demo.noop", "asset.validate"}
HIGH_RISK_ACTIONS = {
    "system.exec_remote",
    "system.write_outside_workspace",
    "purchase.order",
    "config.change",
    "model.route.change",
}
KNOWN_ACTIONS = LOW_RISK_ACTIONS | HIGH_RISK_ACTIONS

# 人工恢复（recover）的保守白名单与固定失败码。
# 只对「已确认没有审批/凭证绑定」的现有低风险动作开放；高风险/远程/购买/改配置
# 即使 lease 过期也不自动恢复，必须人工看现场。白名单只能通过代码评审扩展。
RECOVER_CODE = "WORKER_INTERRUPTED"
RECOVERABLE_ACTIONS = frozenset(LOW_RISK_ACTIONS)

CRED_REF_RE = re.compile(r"^cred://[a-z0-9][a-z0-9-]{0,31}/[a-z0-9][a-z0-9-]{0,31}$")
SECRET_KEY_RE = re.compile(
    r"(pass(word|wd)?|secret|token|api[_-]?key|private[_-]?key|access[_-]?key|"
    r"credential|authorization|bearer|cookie|session[_-]?key)",
    re.IGNORECASE,
)
DENY_KEYS = {
    "password", "passwd", "pwd", "secret", "client_secret", "token",
    "access_token", "refresh_token", "api_key", "apikey", "private_key",
    "access_key", "secret_key", "authorization", "bearer", "cookie",
    "session_key", "credential", "credentials",
}
ALLOWED_REF_KEYS = {"credential_ref", "approval_ref"}
ACTION_KEYS = {"kind", "target_scope", "params", "inputs_digest"}
PARAM_KEYS = {"timeout_s", "expect", "write_paths", "note", "asset_path"}


# ---------------------------------------------------------------- 基础工具
def utcnow():
    return datetime.now(timezone.utc)


def iso(dt):
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse_iso(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%S.%fZ").replace(
        tzinfo=timezone.utc)


def canonical_bytes(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def digest(obj):
    return "sha256:" + sha256_hex(canonical_bytes(obj))


def digest_text(text):
    return "sha256:" + sha256_hex(text.encode("utf-8"))


def action_digest(action):
    return digest({k: action.get(k) for k in ACTION_KEYS})


# ---------------------------------------------------------------- 契约校验
def _check_secret_keys(obj, path=""):
    if isinstance(obj, dict):
        for key, value in obj.items():
            lower = key.lower()
            if lower not in ALLOWED_REF_KEYS and (
                    lower in DENY_KEYS or SECRET_KEY_RE.search(lower)):
                # 键名/路径不受信，不写进错误细节。
                raise ContractViolation("SECRET_FIELD_FORBIDDEN", "denied-key")
            _check_secret_keys(value, f"{path}/{key}")
    elif isinstance(obj, list):
        for index, value in enumerate(obj):
            _check_secret_keys(value, f"{path}[{index}]")


def validate_action(action):
    if not isinstance(action, dict) or set(action) != ACTION_KEYS:
        raise ContractViolation("BAD_ACTION_SHAPE")
    if action["kind"] not in KNOWN_ACTIONS:
        raise ContractViolation("UNKNOWN_ACTION", "unlisted-kind")
    scope = action["target_scope"]
    if not isinstance(scope, list) or not scope or not all(
            isinstance(s, str) and re.match(r"^[a-z]+:[a-z0-9_./-]+$", s)
            for s in scope):
        raise ContractViolation("BAD_TARGET_SCOPE")
    params = action["params"]
    if not isinstance(params, dict):
        raise ContractViolation("BAD_PARAMS")
    unknown = set(params) - PARAM_KEYS
    if unknown:
        # 参数键名不受信：不把键名写进错误细节。
        raise ContractViolation("UNKNOWN_PARAM", "unlisted-param")
    if action["kind"] == "asset.validate":
        # 路径在契约层先做语法拒绝；真实包含性校验在执行层（resolve 后仍须在工作区内）。
        try:
            asset_validate.check_rel_path(
                params.get("asset_path", asset_validate.DEFAULT_ASSET_PATH))
        except asset_validate.AssetPathError as exc:
            raise ContractViolation("BAD_ASSET_PATH", str(exc)) from None
    elif "asset_path" in params:
        raise ContractViolation("UNKNOWN_PARAM", "asset_path")
    if "timeout_s" in params and not (
            isinstance(params["timeout_s"], int) and 1 <= params["timeout_s"] <= 300):
        raise ContractViolation("BAD_TIMEOUT")
    if "write_paths" in params and not (
            isinstance(params["write_paths"], list)
            and all(isinstance(p, str) and p and not p.startswith("/")
                    and ".." not in p for p in params["write_paths"])):
        raise ContractViolation("BAD_WRITE_PATHS")
    inputs_digest = action["inputs_digest"]
    if not isinstance(inputs_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", inputs_digest):
        raise ContractViolation("BAD_INPUTS_DIGEST")


def validate_create_payload(payload):
    if not isinstance(payload, dict):
        raise ContractViolation("PAYLOAD_NOT_OBJECT")
    _check_secret_keys(payload)
    allowed = {"schema", "request_key", "action", "max_attempts",
               "credential_ref"}
    unknown = set(payload) - allowed
    if unknown:
        raise ContractViolation("UNKNOWN_FIELD", "unlisted-field")
    request_key = payload.get("request_key")
    if not (isinstance(request_key, str) and 8 <= len(request_key) <= 128):
        raise ContractViolation("BAD_REQUEST_KEY")
    validate_action(payload.get("action"))
    max_attempts = payload.get("max_attempts", 1)
    if not (isinstance(max_attempts, int) and 1 <= max_attempts <= 5):
        raise ContractViolation("BAD_MAX_ATTEMPTS")
    credential_ref = payload.get("credential_ref")
    if credential_ref is not None and not CRED_REF_RE.match(credential_ref):
        raise ContractViolation("BAD_CREDENTIAL_REF", "invalid-ref")


# ---------------------------------------------------------------- 存储
# 存储由 `pai_storage.py` 提供：默认 FileStore（既有 runs/ 文件布局），
# 显式选择时可用 SqliteStore（任务/结果/审计/日志同事务）。
# 默认行为与改造前一致：`Engine(root)` 仍然落到文件后端。


class Broker:
    """凭证 broker 桩：票据只存内存；retire 后不可再用。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._live = {}
        self._all_for_test = []

    def issue(self, *, task_id, approval_id, action_digest):
        token = "sk-synth-" + uuid.uuid4().hex
        audit_id = "ba_" + uuid.uuid4().hex[:12]
        with self._lock:
            self._live[audit_id] = token
            self._all_for_test.append(token)
        return audit_id, token

    def retire(self, audit_id):
        with self._lock:
            self._live.pop(audit_id, None)

    def all_tokens_for_test(self):
        with self._lock:
            return list(self._all_for_test)


# ---------------------------------------------------------------- 引擎
class Engine:
    def __init__(self, root, clock=None, store=None):
        # 默认文件后端；调用方可以传入 pai_storage.SqliteStore(root, db_path)
        # 显式启用 SQLite 事务后端。
        self.store = store if store is not None else pai_storage.FileStore(root)
        self.clock = clock or utcnow

    def close(self):
        self.store.close()

    def _now(self):
        return self.clock()

    def _now_iso(self):
        return iso(self._now())

    # ---- 查询
    def get(self, task_id):
        task = self.store.read_task(task_id)
        if task is None:
            raise ContractViolation("TASK_NOT_FOUND", task_id)
        return task

    def ledger(self, task_id):
        return self.store.read_events(task_id)

    def _record(self, task_id, type_, from_state, to_state, task,
                payload=None, actor="worker:local"):
        seq = self.store.count_events(task_id)
        payload = payload or {}
        event = {
            "task_id": task_id,
            "seq": seq + 1,
            "revision": task["revision"],
            "type": type_,
            "from": from_state,
            "to": to_state,
            "at": self._now_iso(),
            "actor": actor,
            "payload_digest": digest(payload),
        }
        event["event_id"] = "sha256:" + sha256_hex(canonical_bytes(event))
        self.store.append_event(task_id, event)
        return event

    def _save(self, task):
        task["updated_at"] = self._now_iso()
        self.store.write_task(task)

    def _guard(self, task_id, to_state, expected_revision):
        task = self.get(task_id)
        if task["state"] in TERMINAL:
            raise TransitionError("TERMINAL_IMMUTABLE", task["state"])
        if to_state not in ALLOWED.get(task["state"], set()):
            raise TransitionError("ILLEGAL_TRANSITION",
                                  f'{task["state"]}->{to_state}')
        if expected_revision is not None and task["revision"] != expected_revision:
            raise TransitionError("REVISION_CONFLICT",
                                  f'{task["revision"]}!={expected_revision}')
        return task

    def _requested_scope(self, task):
        params = task["action"]["params"]
        return {
            "resources": list(task["action"]["target_scope"]),
            "max_seconds": int(params.get("timeout_s", 5)),
            "max_attempts": int(task["max_attempts"]),
            "write_paths": list(params.get("write_paths", [])),
        }

    # ---- 创建与幂等
    def create(self, payload):
        validate_create_payload(payload)
        with self.store.transaction():
            key_hash = sha256_hex(payload["request_key"].encode("utf-8"))[:32]
            existing_id = self.store.get_request_index(key_hash)
            if existing_id:
                return self.get(existing_id), True
            task_id = "tsk_" + uuid.uuid4().hex[:16]
            now = self._now_iso()
            task = {
                "schema": SCHEMA_TASK,
                "task_id": task_id,
                "request_key": payload["request_key"],
                "state": "CREATED",
                "revision": 1,
                "attempt": 0,
                "max_attempts": payload.get("max_attempts", 1),
                "created_at": now,
                "updated_at": now,
                "action": dict(payload["action"]),
                "approval_ref": None,
                "credential_ref": payload.get("credential_ref"),
                "lease": None,
                "result_ref": None,
                "error": None,
                "cancel": None,
                "acceptance": {
                    "status": "PENDING",
                    "reviewer_id": None,
                    "decided_at": None,
                    "note_digest": None,
                },
            }
            self.store.write_task(task)
            self.store.put_request_index(key_hash, task_id,
                                         payload["request_key"])
            self._record(task_id, "task.created", None, "CREATED", task,
                         {"request_key": payload["request_key"]})
            self.store.append_log(task_id,
                                  f"{now}|CREATED|task_id={task_id}")
            return task, False

    # ---- 状态迁移
    def enqueue(self, task_id, expected_revision=None):
        with self.store.transaction():
            task = self._guard(task_id, "QUEUED", expected_revision)
            previous = task["state"]
            task["state"] = "QUEUED"
            task["revision"] += 1
            self._save(task)
            self._record(task_id, "state.transition", previous, "QUEUED", task)
            self.store.append_log(task_id, f"{self._now_iso()}|QUEUED|")
            return task

    def request_cancel(self, task_id, reason_code="USER_CANCELLED",
                       requested_by="human:synthetic-reviewer"):
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] in TERMINAL:
                self._record(task_id, "cancel.ignored", task["state"],
                             task["state"], task,
                             {"reason_code": reason_code,
                              "winner": task["state"]})
                self.store.append_log(
                    task_id,
                    f"{self._now_iso()}|CANCEL_IGNORED|winner={task['state']}")
                return "ignored", task
            previous = task["state"]
            task["state"] = "CANCELLED"
            task["revision"] += 1
            task["cancel"] = {
                "requested_at": self._now_iso(),
                "requested_by": requested_by,
                "reason_code": reason_code,
            }
            task["lease"] = None
            self._save(task)
            self._record(task_id, "state.transition", previous, "CANCELLED",
                         task, {"reason_code": reason_code})
            self.store.append_log(task_id, f"{self._now_iso()}|CANCELLED|"
                                           f"{reason_code}|from={previous}")
            return "cancelled", task

    def claim(self, task_id):
        with self.store.transaction():
            task = self._guard(task_id, "RUNNING", None)
            if task["attempt"] + 1 > task["max_attempts"]:
                raise TransitionError("ATTEMPTS_EXHAUSTED")
            timeout_s = int(task["action"]["params"].get("timeout_s", 5))
            previous = task["state"]
            task["state"] = "RUNNING"
            task["attempt"] += 1
            task["revision"] += 1
            task["lease"] = {
                "owner": "worker:local",
                "expires_at": iso(self._now() + timedelta(
                    seconds=timeout_s + 30)),
            }
            self._save(task)
            self._record(task_id, "state.transition", previous, "RUNNING",
                         task, {"attempt": task["attempt"]})
            self.store.append_log(task_id, f"{self._now_iso()}|RUNNING|"
                                           f"attempt={task['attempt']}")
            return task

    def complete(self, task_id, expected_revision, result):
        # 结果 + 任务终态 + 成功事件 + 日志在同一个事务里提交：要么全有，要么全无。
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] == "CANCELLED":
                return "superseded", task
            self._guard(task_id, "SUCCEEDED", expected_revision)
            record = dict(result)
            record.update({
                "schema": SCHEMA_RESULT,
                "task_id": task_id,
                "attempt": task["attempt"],
                "state": "SUCCEEDED",
                "finished_at": self._now_iso(),
            })
            self.store.write_artifact(task_id, "result.json", record)
            task["state"] = "SUCCEEDED"
            task["revision"] += 1
            task["result_ref"] = f"runs/{task_id}/result.json"
            task["lease"] = None
            self._save(task)
            self._record(task_id, "state.transition", "RUNNING", "SUCCEEDED",
                         task, {"result_digest": digest(record)})
            self.store.append_log(task_id, f"{self._now_iso()}|SUCCEEDED|"
                                           f"exit_code={record.get('exit_code')}")
            return "succeeded", task

    def fail(self, task_id, expected_revision, code, detail=None):
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] == "CANCELLED":
                return "superseded", task
            self._guard(task_id, "FAILED", expected_revision)
            previous = task["state"]
            task["state"] = "FAILED"
            task["revision"] += 1
            task["error"] = {
                "code": code,
                "detail_digest": digest({"detail": detail}) if detail else None,
                "at": self._now_iso(),
            }
            task["lease"] = None
            self._save(task)
            self._record(task_id, "state.transition", previous, "FAILED", task,
                         {"code": code})
            self.store.append_log(task_id, f"{self._now_iso()}|FAILED|{code}")
            return "failed", task

    # ---- 审批
    def request_approval(self, task_id, expected_revision=None):
        with self.store.transaction():
            task = self._guard(task_id, "AWAITING_APPROVAL", expected_revision)
            approval = {
                "schema": SCHEMA_APPROVAL,
                "approval_id": "apr_" + uuid.uuid4().hex[:16],
                "task_id": task_id,
                "action_digest": action_digest(task["action"]),
                "scope": self._requested_scope(task),
                "state": "PENDING",
                "approver_id": None,
                "issued_at": None,
                "expires_at": None,
                "nonce": None,
                "single_use": True,
            }
            self.store.write_approval(approval)
            previous = task["state"]
            task["state"] = "AWAITING_APPROVAL"
            task["revision"] += 1
            task["approval_ref"] = approval["approval_id"]
            self._save(task)
            self._record(task_id, "state.transition", previous,
                         "AWAITING_APPROVAL", task,
                         {"approval_id": approval["approval_id"]})
            self.store.append_log(task_id, f"{self._now_iso()}|AWAITING_APPROVAL|"
                                           f"{approval['approval_id']}")
            return task, approval

    def grant_approval(self, task_id, approver_id="human:synthetic-reviewer",
                       approved=True, expires_in_s=300, scope_override=None,
                       digest_override=None, expected_revision=None):
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] != "AWAITING_APPROVAL":
                raise TransitionError("NOT_AWAITING_APPROVAL", task["state"])
            if expected_revision is not None and task["revision"] != expected_revision:
                raise TransitionError("REVISION_CONFLICT")
            approval_id = task.get("approval_ref")
            if not approval_id:
                raise TransitionError("APPROVAL_REF_MISSING")
            approval = self.store.read_approval(approval_id)
            if approval is None:
                raise TransitionError("APPROVAL_NOT_FOUND")
            now = self._now()
            if approved:
                approval["state"] = "APPROVED"
                approval["approver_id"] = approver_id
                approval["issued_at"] = iso(now)
                approval["expires_at"] = iso(now + timedelta(seconds=expires_in_s))
                approval["nonce"] = uuid.uuid4().hex
                if scope_override is not None:
                    approval["scope"] = scope_override
                if digest_override is not None:
                    approval["action_digest"] = digest_override
                self.store.write_approval(approval)
                task["state"] = "QUEUED"
                task["revision"] += 1
                self._save(task)
                self._record(task_id, "approval.granted", "AWAITING_APPROVAL",
                             "QUEUED", task, {"approval_id": approval_id})
                self.store.append_log(task_id, f"{self._now_iso()}|APPROVED|"
                                               f"{approval_id}")
            else:
                approval["state"] = "REJECTED"
                approval["approver_id"] = approver_id
                approval["issued_at"] = iso(now)
                self.store.write_approval(approval)
                task["state"] = "FAILED"
                task["revision"] += 1
                task["error"] = {"code": "APPROVAL_REJECTED",
                                 "detail_digest": None,
                                 "at": self._now_iso()}
                self._save(task)
                self._record(task_id, "state.transition", "AWAITING_APPROVAL",
                             "FAILED", task, {"code": "APPROVAL_REJECTED"})
                self.store.append_log(task_id, f"{self._now_iso()}|FAILED|"
                                               f"APPROVAL_REJECTED")
            return task

    def verify_approval(self, task):
        """执行前校验；成功即消耗 nonce。返回 (ok, code)。"""
        approval_id = task.get("approval_ref")
        if not approval_id:
            return False, "APPROVAL_REQUIRED"
        approval = self.store.read_approval(approval_id)
        if approval is None:
            return False, "APPROVAL_NOT_FOUND"
        if approval["state"] != "APPROVED":
            return False, "APPROVAL_NOT_APPROVED"
        if approval["task_id"] != task["task_id"]:
            return False, "APPROVAL_TASK_MISMATCH"
        if approval["action_digest"] != action_digest(task["action"]):
            return False, "APPROVAL_ACTION_MISMATCH"
        requested = self._requested_scope(task)
        scope = approval["scope"]
        if not set(requested["resources"]) <= set(scope.get("resources", [])):
            return False, "APPROVAL_SCOPE_EXCEEDED"
        if requested["max_seconds"] > int(scope.get("max_seconds", 0)):
            return False, "APPROVAL_SCOPE_EXCEEDED"
        if requested["max_attempts"] > int(scope.get("max_attempts", 0)):
            return False, "APPROVAL_SCOPE_EXCEEDED"
        approved_paths = scope.get("write_paths", [])
        for wanted in requested["write_paths"]:
            if not any(wanted == base or wanted.startswith(base.rstrip("/") + "/")
                       for base in approved_paths):
                return False, "APPROVAL_SCOPE_EXCEEDED"
        if not approval.get("expires_at"):
            return False, "APPROVAL_NOT_APPROVED"
        if parse_iso(approval["expires_at"]) <= self._now():
            return False, "APPROVAL_EXPIRED"
        nonce = approval.get("nonce")
        if not nonce:
            return False, "APPROVAL_NOT_APPROVED"
        if not self.store.consume_nonce(nonce, self._now_iso()):
            return False, "APPROVAL_REPLAY"
        return True, "OK"

    def revise_action(self, task_id, action, expected_revision=None):
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] != "QUEUED":
                raise TransitionError("ACTION_LOCKED", task["state"])
            if expected_revision is not None and task["revision"] != expected_revision:
                raise TransitionError("REVISION_CONFLICT")
            validate_action(action)
            task["action"] = dict(action)
            task["revision"] += 1
            self._save(task)
            self._record(task_id, "action.revised", "QUEUED", "QUEUED", task,
                         {"action_digest": action_digest(action)})
            self.store.append_log(task_id, f"{self._now_iso()}|ACTION_REVISED|")
            return task

    # ---- 人工验收
    def accept(self, task_id, reviewer_id, decision, note="",
               expected_revision=None):
        decision = str(decision).lower()
        if decision not in ("accepted", "rejected"):
            raise ContractViolation("BAD_DECISION", decision)
        if not reviewer_id:
            raise ContractViolation("REVIEWER_REQUIRED")
        with self.store.transaction():
            task = self.get(task_id)
            if task["state"] != "SUCCEEDED":
                raise TransitionError("NOT_ACCEPTABLE", task["state"])
            if expected_revision is not None and task["revision"] != expected_revision:
                raise TransitionError("REVISION_CONFLICT")
            if task["acceptance"]["status"] != "PENDING":
                raise TransitionError("ALREADY_DECIDED")
            record = {
                "schema": SCHEMA_ACCEPTANCE,
                "task_id": task_id,
                "reviewer_id": reviewer_id,
                "decision": decision.upper(),
                "decided_at": self._now_iso(),
                "note_digest": digest({"note": note}),
            }
            self.store.write_artifact(task_id, "acceptance.json", record)
            task["acceptance"] = {
                "status": decision.upper(),
                "reviewer_id": reviewer_id,
                "decided_at": record["decided_at"],
                "note_digest": record["note_digest"],
            }
            task["revision"] += 1
            self._save(task)
            self._record(task_id, "acceptance.recorded", "SUCCEEDED",
                         "SUCCEEDED", task,
                         {"decision": decision.upper()})
            self.store.append_log(task_id, f"{record['decided_at']}|"
                                           f"ACCEPTANCE_{decision.upper()}|"
                                           f"{reviewer_id}")
            return task

    # ---- 人工恢复：中断 RUNNING 任务（显式、SQLite 专用、绝不自动重跑/消费审批）
    def recover_interrupted(self, task_id, expected_revision=None):
        """把**已过期 RUNNING** 的低风险任务原子标为 FAILED / WORKER_INTERRUPTED。

        只允许同时满足以下全部条件的任务（任何一条不满足都拒绝，且不做修改）：

        * 存储是显式 SQLite 后端（`recover` 是显式人工运维动作，文件后端不支持）；
        * `state == RUNNING`（终态、QUEUED、AWAITING_APPROVAL 一律拒绝）；
        * `lease.expires_at` 可解析且已过期（健康租约、缺租约、坏租约一律拒绝）；
        * 动作属于 `RECOVERABLE_ACTIONS`（现有低风险白名单）；
        * `approval_ref` 与 `credential_ref` 均为空（不碰审批/凭证，也不消费 nonce）。

        授予的写入范围只有一个事务：tasks 行的状态/revision/lease/error/recovery、
        一条 `state.transition` 审计事件与一行运行日志。**不**写结果、**不**重跑执行器、
        **不**删除既有附属产物、**不**改幂等索引与审批/nonce 表。

        revision fence（旧执行者）：
        * 迟到 `complete` / `fail` 会被 `_guard` 的 TERMINAL_IMMUTABLE 挡住，
          结果写入发生在守卫之后，因此不会落盘；
        * 执行器的附属证据写入走 `_evidence_artifact/_evidence_line/_evidence_log`，
          在 SQLite 模式下逐次校验 `state=RUNNING 且 revision==本次 claim 的 revision`；
          recover 让 revision 前进后，旧执行者的后续证据写入被丢弃。
        """
        if self.store.kind != "sqlite":
            raise ContractViolation("RECOVER_REQUIRES_SQLITE")
        with self.store.transaction():
            task = self.get(task_id)
            previous = task["state"]
            previous_revision = task["revision"]
            if previous in TERMINAL:
                # 与 _guard 的终态拒绝保持同一异常类型，库级调用方只需捕获
                # TransitionError 就能覆盖所有状态机拒绝。
                raise TransitionError("TERMINAL_IMMUTABLE", previous)
            if previous != "RUNNING":
                raise TransitionError("RECOVER_NOT_RUNNING", previous)
            if expected_revision is not None and previous_revision != expected_revision:
                raise TransitionError("REVISION_CONFLICT",
                                      f"{previous_revision}!={expected_revision}")
            if task.get("approval_ref"):
                raise ContractViolation("RECOVER_APPROVAL_BOUND")
            if task.get("credential_ref"):
                raise ContractViolation("RECOVER_CREDENTIAL_BOUND")
            kind = task["action"]["kind"]
            if kind not in RECOVERABLE_ACTIONS:
                raise ContractViolation("RECOVER_UNSAFE_ACTION")
            # 防御性一致性检查：正常情况下 RUNNING 任务不可能已有 result.json
            # （成功结果与 SUCCEEDED 在同一事务里提交）；若出现说明库被外部改写，
            # 交给人工检查，不自动覆盖。
            if self.store.artifact_exists(task_id, "result.json"):
                raise ContractViolation("RECOVER_RESULT_PRESENT")
            lease = task.get("lease")
            expires_text = lease.get("expires_at") if isinstance(lease, dict) else None
            if not isinstance(expires_text, str) or not expires_text:
                raise ContractViolation("LEASE_NOT_EXPIRED", "missing-lease")
            try:
                expires_at = parse_iso(expires_text)
            except (TypeError, ValueError):
                # 坏租约无法证明已过期：拒绝，不回显可疑原文。
                raise ContractViolation("LEASE_NOT_EXPIRED",
                                        "malformed-lease") from None
            if expires_at > self._now():
                raise ContractViolation("LEASE_NOT_EXPIRED", "healthy-lease")

            at = self._now_iso()
            task["state"] = "FAILED"
            task["revision"] = previous_revision + 1
            task["lease"] = None
            # 显式清空：正常 RUNNING 任务不会有结果引用，这里再兜一层，
            # 保证“恢复后的任务绝不指向任何结果”。
            task["result_ref"] = None
            task["error"] = {
                "code": RECOVER_CODE,
                "detail_digest": None,
                "at": at,
                "source": "recover",
            }
            task["recovery"] = {
                "at": at,
                "previous_revision": previous_revision,
                "previous_lease_expires_at": iso(expires_at),
            }
            self._save(task)
            event = self._record(
                task_id, "state.transition", previous, "FAILED", task,
                {"code": RECOVER_CODE, "recovered": True,
                 "previous_revision": previous_revision},
                actor="human:manual-recover")
            self.store.append_log(
                task_id,
                f"{at}|FAILED|{RECOVER_CODE}|recovered|"
                f"revision={previous_revision}->{task['revision']}|"
                f"lease_expired_at={iso(expires_at)}")
            return task, event

    # ---- 执行器附属写入的 revision 栅栏（仅 SQLite 后端启用）
    def _execution_fence_ok(self, task_id, expected_revision):
        """旧执行者是否仍持有执行权：state=RUNNING 且 revision 未前进。

        文件后端保持既有行为（无跨进程栅栏，见 README「并发边界」）。
        """
        if self.store.kind != "sqlite":
            return True
        task = self.store.read_task(task_id)
        return (task is not None and task["state"] == "RUNNING"
                and task["revision"] == expected_revision)

    def _evidence_artifact(self, task_id, expected_revision, name, obj):
        """执行器 JSON 证据写入：SQLite 下与栅栏校验同事务，失权则丢弃。"""
        if self.store.kind != "sqlite":
            self.store.write_artifact(task_id, name, obj)
            return True
        with self.store.transaction():
            if not self._execution_fence_ok(task_id, expected_revision):
                return False
            self.store.write_artifact(task_id, name, obj)
            return True

    def _evidence_line(self, task_id, expected_revision, name, obj):
        if self.store.kind != "sqlite":
            self.store.append_artifact_line(task_id, name, obj)
            return True
        with self.store.transaction():
            if not self._execution_fence_ok(task_id, expected_revision):
                return False
            self.store.append_artifact_line(task_id, name, obj)
            return True

    def _evidence_log(self, task_id, expected_revision, line):
        if self.store.kind != "sqlite":
            self.store.append_log(task_id, line)
            return True
        with self.store.transaction():
            if not self._execution_fence_ok(task_id, expected_revision):
                return False
            self.store.append_log(task_id, line)
            return True

    # ---- 执行器（全部为合成动作）
    def _execute(self, task, ticket, audit_id, expected_revision):
        kind = task["action"]["kind"]
        params = task["action"]["params"]
        started = time.perf_counter()

        def elapsed():
            return int((time.perf_counter() - started) * 1000)

        if kind in HIGH_RISK_ACTIONS:
            entry = {
                "at": self._now_iso(),
                "action": kind,
                "simulated": True,
                "task_id": task["task_id"],
                "approval_id": task.get("approval_ref"),
                "credential_audit_id": audit_id,
            }
            self._evidence_line(task["task_id"], expected_revision,
                                "effect-journal.jsonl", entry)
            return {"exit_code": 0, "matched": True, "simulated": True,
                    "duration_ms": elapsed()}
        if kind == "asset.validate":
            return self._execute_asset(task, elapsed, expected_revision)
        if kind == "demo.noop":
            return {"exit_code": 0, "matched": True, "duration_ms": elapsed()}
        if kind == "demo.check":
            expect = params.get("expect", "OK")
            text = (self.store.root / "demo-repo" / "input.txt").read_text(
                encoding="utf-8").strip()
            if text != expect:
                raise ExecError("CHECK_MISMATCH", {
                    "expected": expect,
                    "actual_sha256": digest_text(text),
                })
            return {"exit_code": 0, "matched": True, "duration_ms": elapsed()}
        raise ExecError("EXECUTOR_NOT_ALLOWED", {"kind": kind})

    def _execute_asset(self, task, elapsed, expected_revision):
        """资产校验执行器：单次有界读取；摘要比对与内容校验都基于同一份读取内容。

        附属证据（asset-report / asset-summary / 运行日志）在终态事务**之前**写；
        SQLite 后端下这些写入逐次经过 revision 栅栏，执行权被 recover/取消夺走后
        不会再落库（见 `_evidence_*`）。
        """
        params = task["action"]["params"]
        rel = params.get("asset_path", asset_validate.DEFAULT_ASSET_PATH)
        expected_digest = task["action"]["inputs_digest"]

        def write_invalid(exc, content_digest):
            report = {
                "schema": asset_validate.SCHEMA_REPORT,
                "ok": False,
                "asset_path": rel,
                "issue_count": len(exc.issues),
                "issues": exc.issues,
                "checked_at": self._now_iso(),
            }
            if content_digest is not None:
                report["inputs_digest"] = content_digest
            self._evidence_artifact(task["task_id"], expected_revision,
                                    "asset-report.json", report)
            self._evidence_log(task["task_id"], expected_revision,
                               f"{self._now_iso()}|ASSET_INVALID|"
                               f"codes={','.join(exc.codes())}|issue_count="
                               f"{len(exc.issues)}")
            return ExecError("ASSET_VALIDATION_FAILED",
                             {"codes": exc.codes(),
                              "issue_count": len(exc.issues)})

        try:
            path = asset_validate.resolve_asset_path(self.store.root, rel)
            data = asset_validate.read_asset_bytes(path)
        except asset_validate.AssetPathError as exc:
            self._evidence_log(task["task_id"], expected_revision,
                               f"{self._now_iso()}|ASSET_PATH_REJECTED|{exc.code}")
            raise ExecError(exc.code, {"asset_path": rel}) from None
        try:
            text = asset_validate.decode_asset_bytes(data)
        except asset_validate.AssetRecordInvalid as exc:
            # 非 UTF-8：内容无法参与摘要绑定，但仍是明确任务失败。
            raise write_invalid(exc, None) from None
        actual_digest = digest_text(text)
        if actual_digest != expected_digest:
            # 提交时登记的输入摘要与执行时读到的内容不一致：拒绝执行。
            # 日志只写摘要前缀（受信哈希），不写文件内容。
            self._evidence_log(task["task_id"], expected_revision,
                               f"{self._now_iso()}|INPUTS_DIGEST_MISMATCH|"
                               f"actual={actual_digest[7:19]}")
            raise ExecError("INPUTS_DIGEST_MISMATCH", None)
        try:
            summary = asset_validate.validate_asset_text(text)
        except asset_validate.AssetRecordInvalid as exc:
            raise write_invalid(exc, actual_digest) from None
        self._evidence_artifact(task["task_id"], expected_revision,
                                "asset-summary.json", summary)
        self._evidence_artifact(task["task_id"], expected_revision,
                                "asset-report.json", {
                                    "schema": asset_validate.SCHEMA_REPORT,
                                    "ok": True,
                                    "asset_path": rel,
                                    "inputs_digest": actual_digest,
                                    "issue_count": 0,
                                    "issues": [],
                                    "summary_digest": digest(summary),
                                    "checked_at": self._now_iso(),
                                })
        self._evidence_log(task["task_id"], expected_revision,
                           f"{self._now_iso()}|ASSET_OK|"
                           f"field_valid={summary['field_valid']}|"
                           f"record_digest={summary['record_digest'][7:19]}")
        return {
            "exit_code": 0,
            "matched": True,
            "duration_ms": elapsed(),
            "asset": {
                "record_digest": summary["record_digest"],
                "field_valid": summary["field_valid"],
                "asset_summary_ref": f"runs/{task['task_id']}/asset-summary.json",
                "asset_report_ref": f"runs/{task['task_id']}/asset-report.json",
            },
        }

    def run(self, task_id, broker):
        task = self.claim(task_id)
        base_revision = task["revision"]
        kind = task["action"]["kind"]
        if kind in HIGH_RISK_ACTIONS or task.get("approval_ref"):
            ok, code = self.verify_approval(task)
            if not ok:
                return self.fail(task_id, base_revision, code)
        audit_id = None
        ticket = None
        outcome = None
        try:
            if task.get("credential_ref"):
                audit_id, ticket = broker.issue(
                    task_id=task_id,
                    approval_id=task.get("approval_ref") or "",
                    action_digest=action_digest(task["action"]),
                )
                if not ticket.startswith("sk-synth-"):
                    raise ExecError("BROKER_BAD_TICKET")
            result = self._execute(task, ticket, audit_id, base_revision)
            result["credential_audit_id"] = audit_id
            result["approval_id"] = task.get("approval_ref")
            outcome = self.complete(task_id, base_revision, result)
        except ExecError as exc:
            outcome = self.fail(task_id, base_revision, exc.code, exc.detail)
        finally:
            ticket = None   # 票据离开作用域，不写盘
            if audit_id:
                broker.retire(audit_id)
        return outcome