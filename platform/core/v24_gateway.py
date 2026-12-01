"""Unified Task Gateway for the synthetic V2.4 GrokBot mock.

MOCK ONLY: standard library, in-memory state, no network calls, no real Grok
API, no QQ/Bilibili integration, no filesystem access.  Every example and
credential in this module is synthetic.

Security model
--------------
* The gateway is the only submission/query/notification path.  Callers pass a
  mock service credential; :class:`core.v24_identity.IdentityRegistry`
  resolves it to a frozen subject **server-side**.  No request field can assert
  a role, subject id or project grant.
* Authorization is ``scope + kind + project grant``.  Unknown resources,
  resources outside the caller's projects, and resources the caller may not
  see all return ``404`` so they cannot be enumerated.
* The internal execution plane (claim/finish/scheduler/backend) is a separate
  surface: it is not part of the GrokBot adapter contract, and the adapter
  receives a restricted :class:`GatewayClient` facade with exactly six
  operations.  ``MockExamplePlatformBackend`` additionally requires an internal
  capability object owned by the gateway.
* The notification outbox is append-only, deduplicated by event id, and its
  payloads are whitelisted so they never contain credentials, raw prompts or
  private paths.
* ``GrokBot`` defaults to submit/read/status/notification/trigger only.  It
  has no admin, execute, result-write, approve, review, scheduler, shell or
  filesystem capability.  The gateway exposes no shell or filesystem
  operation at all.
"""
from dataclasses import dataclass, field
from hashlib import sha256
from threading import RLock
from time import time
from uuid import uuid4
import json
import math
import re

from .v24_identity import (
    ALL_PROJECTS,
    ALL_TASK_TYPES,
    CHANNELS,
    KIND_AGENT,
    KIND_REVIEWER,
    KIND_SERVICE,
    KIND_USER,
    SCOPE_ADMIN,
    SCOPE_APPROVAL_DECIDE,
    SCOPE_NOTIFICATION_ACK,
    SCOPE_NOTIFICATION_RECEIVE,
    SCOPE_NOTIFICATION_SEND,
    SCOPE_REVIEW_ACCEPT,
    SCOPE_SCHEDULER_RUN,
    SCOPE_TASK_CANCEL,
    SCOPE_TASK_EXECUTE,
    SCOPE_TASK_READ,
    SCOPE_TASK_RESULT_WRITE,
    SCOPE_TASK_SUBMIT,
    SCOPE_WORKFLOW_TRIGGER,
    V24Error,
    default_registry,
    mask_ref,
)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EVENT_WINDOW_SECONDS = 300.0
CLOCK_SKEW_SECONDS = 60.0
EXECUTION_TIMEOUT_SECONDS = 60.0

STATE_AWAITING_APPROVAL = "awaiting_approval"
STATE_QUEUED = "queued"
STATE_RUNNING = "running"
STATE_AWAITING_REVIEW = "awaiting_review"
STATE_SUCCEEDED = "succeeded"
STATE_FAILED = "failed"
STATE_CANCELLED = "cancelled"

ALL_STATES = frozenset({STATE_AWAITING_APPROVAL, STATE_QUEUED, STATE_RUNNING,
                        STATE_AWAITING_REVIEW, STATE_SUCCEEDED, STATE_FAILED,
                        STATE_CANCELLED})
CANCELLABLE_STATES = frozenset({STATE_AWAITING_APPROVAL, STATE_QUEUED,
                                STATE_RUNNING, STATE_AWAITING_REVIEW})
PRIORITIES = frozenset({"low", "normal", "high"})
NOTIFICATION_KINDS = frozenset({"status", "handoff", "result", "failure"})

_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_EVENT_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")

SUBMIT_KEYS = frozenset({"channel", "channel_user_id", "event_id",
                         "occurred_at", "task"})
TASK_KEYS = frozenset({"title", "intent", "task_type", "project_id",
                       "priority", "approval_required"})
NOTIFICATION_PAYLOAD_KEYS = frozenset({"task_id", "project_id", "state", "kind",
                                       "message", "error_code", "result_ref"})


# ---------------------------------------------------------------------------
# Operation contract table (single source for gateway routes + OpenAPI)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OperationSpec:
    """One gateway operation, its audience and its required authorization."""

    operation_id: str
    method: str
    method_name: str
    path: str
    audience: str
    required_scopes: tuple
    allowed_kinds: tuple
    summary: str
    request_schema: str = ""
    response_schema: str = ""
    path_params: tuple = ()
    success_statuses: tuple = (200,)
    error_statuses: tuple = ()
    internal: bool = False


GATEWAY_OPERATIONS = (
    OperationSpec(
        "submitTask", "post", "submit_task", "/v2.4/gateway/tasks", "adapter",
        (SCOPE_TASK_SUBMIT,), (KIND_SERVICE,),
        "Submit a structured task received from QQ/Bilibili",
        "SubmitRequest", "SubmitResult", success_statuses=(200, 201),
        error_statuses=(400, 401, 403, 404, 409),
    ),
    OperationSpec(
        "listTasks", "get", "list_tasks", "/v2.4/gateway/tasks", "adapter",
        (SCOPE_TASK_READ,), (KIND_SERVICE, KIND_USER),
        "List tasks the caller is authorized to see",
        "None", "TaskList", error_statuses=(401, 403),
    ),
    OperationSpec(
        "getTaskStatus", "get", "get_task_status",
        "/v2.4/gateway/tasks/{task_id}/status", "adapter",
        (SCOPE_TASK_READ,), (KIND_SERVICE, KIND_USER, KIND_AGENT, KIND_REVIEWER),
        "Query execution status of one authorized task",
        "None", "TaskView", path_params=("task_id",),
        error_statuses=(401, 403, 404),
    ),
    OperationSpec(
        "getTaskResult", "get", "get_task_result",
        "/v2.4/gateway/tasks/{task_id}/result", "adapter",
        (SCOPE_TASK_READ,), (KIND_SERVICE, KIND_USER, KIND_AGENT, KIND_REVIEWER),
        "Return the final result of one authorized succeeded task",
        "None", "TaskResult", path_params=("task_id",),
        error_statuses=(401, 403, 404, 409),
    ),
    OperationSpec(
        "cancelTask", "post", "cancel_task",
        "/v2.4/gateway/tasks/{task_id}/cancel", "adapter",
        (SCOPE_TASK_CANCEL,), (KIND_SERVICE, KIND_USER),
        "Cancel an authorized non-terminal task",
        "None", "TaskView", path_params=("task_id",),
        error_statuses=(401, 403, 404, 409),
    ),
    OperationSpec(
        "triggerWorkflow", "post", "trigger_workflow",
        "/v2.4/gateway/workflows/{workflow_id}/trigger", "adapter",
        (SCOPE_WORKFLOW_TRIGGER,), (KIND_SERVICE,),
        "Trigger an approved workflow definition",
        "WorkflowTrigger", "SubmitResult", path_params=("workflow_id",),
        error_statuses=(401, 403, 404, 409),
    ),
    OperationSpec(
        "sendNotification", "post", "send_notification",
        "/v2.4/gateway/notifications", "adapter",
        (SCOPE_NOTIFICATION_SEND,), (KIND_SERVICE,),
        "Send a mock notification for an authorized task",
        "NotificationSend", "NotificationView",
        error_statuses=(400, 401, 403, 404),
    ),
    OperationSpec(
        "receiveNotifications", "get", "receive_notifications",
        "/v2.4/gateway/notifications", "adapter",
        (SCOPE_NOTIFICATION_RECEIVE,), (KIND_SERVICE,),
        "Receive pending notifications addressed to the caller",
        "None", "NotificationList", error_statuses=(401, 403),
    ),
    OperationSpec(
        "ackNotification", "post", "acknowledge_notification",
        "/v2.4/gateway/notifications/{notification_id}/ack", "adapter",
        (SCOPE_NOTIFICATION_ACK,), (KIND_SERVICE,),
        "Acknowledge a delivered handoff/result notification",
        "None", "NotificationView", path_params=("notification_id",),
        error_statuses=(401, 403, 404),
    ),
    OperationSpec(
        "decideApproval", "post", "decide_approval",
        "/v2.4/gateway/tasks/{task_id}/approval", "reviewer",
        (SCOPE_APPROVAL_DECIDE,), (KIND_REVIEWER,),
        "Approve or reject a task awaiting human/reviewer approval",
        "ApprovalDecision", "TaskView", path_params=("task_id",),
        error_statuses=(401, 403, 404, 409),
    ),
    OperationSpec(
        "acceptReview", "post", "accept_review",
        "/v2.4/gateway/tasks/{task_id}/review", "reviewer",
        (SCOPE_REVIEW_ACCEPT,), (KIND_REVIEWER,),
        "Independently accept or reject an executed task",
        "ReviewDecision", "TaskView", path_params=("task_id",),
        error_statuses=(401, 403, 404, 409),
    ),
    OperationSpec(
        "readAudit", "get", "read_audit", "/v2.4/gateway/audit", "admin",
        (SCOPE_ADMIN,), (), "Read the append-only gateway audit trail",
        "None", "AuditList", error_statuses=(401, 403),
    ),
    OperationSpec(
        "claimExecution", "post", "claim_execution",
        "/v2.4/internal/executions/claim", "internal",
        (SCOPE_TASK_EXECUTE,), (KIND_AGENT,),
        "Claim the next queued task for an executor (internal plane)",
        "ExecutionClaim", "ExecutionAssignment", internal=True,
        error_statuses=(401, 403, 404),
    ),
    OperationSpec(
        "finishExecution", "post", "finish_execution",
        "/v2.4/internal/executions/{execution_id}/finish", "internal",
        (SCOPE_TASK_RESULT_WRITE,), (KIND_AGENT,),
        "Finish a leased execution (internal plane)",
        "ExecutionOutcome", "TaskView", path_params=("execution_id",),
        internal=True, error_statuses=(401, 403, 404, 409, 410),
    ),
    OperationSpec(
        "runPending", "post", "run_pending",
        "/v2.4/internal/scheduler/run", "internal",
        (SCOPE_SCHEDULER_RUN,), (KIND_AGENT,),
        "Run the mock scheduler once over queued tasks (internal plane)",
        "None", "SchedulerReceipt", internal=True,
        error_statuses=(401, 403),
    ),
    OperationSpec(
        "inspectNotificationOutbox", "get",
        "inspect_notification_outbox", "/v2.4/internal/notifications", "admin",
        (SCOPE_ADMIN,), (),
        "Inspect the raw mock notification outbox (admin/internal test read)",
        "None", "NotificationList", internal=True,
        error_statuses=(401, 403),
    ),
)

OPERATIONS_BY_ID = {spec.operation_id: spec for spec in GATEWAY_OPERATIONS}

#: Public gateway helper methods that are host provisioning/introspection, not
#: routes.  Everything else public on the gateway must be a registered route.
_GATEWAY_HELPERS = frozenset({"adapter_client", "registered_operations",
                              "guardrails"})


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BypassDenied(Exception):
    """Raised when the mock execution backend is called outside the gateway."""


# ---------------------------------------------------------------------------
# In-memory records
# ---------------------------------------------------------------------------

@dataclass
class TaskRecord:
    task_id: str
    project_id: str
    task_type: str
    title: str
    intent: str
    priority: str
    approval_required: bool
    approval_state: str
    state: str
    submitted_by: str
    ingress_service: str
    channel: str
    channel_ref: str
    event_id: str
    idem_key: str
    fingerprint: str
    created_at: float
    updated_at: float
    attempts: int = 0
    executor: str = ""
    execution_attempt: int = 0
    execution_output: dict = field(default_factory=dict)
    result: dict = field(default_factory=dict)
    error: str = ""
    cancel_requested: bool = False


@dataclass
class ExecutionRecord:
    execution_id: str
    task_id: str
    project_id: str
    executor: str
    attempt: int
    state: str
    started_at: float
    deadline: float
    finished_at: float = 0.0
    output: dict = field(default_factory=dict)
    error: str = ""


@dataclass
class NotificationRecord:
    notification_id: str
    event_id: str
    kind: str
    task_id: str
    project_id: str
    recipient: str
    state: str
    created_at: float
    acked_at: float = 0.0
    payload: dict = field(default_factory=dict)
    delivery_attempts: int = 0


class GatewayStore:
    """Shared in-memory state.

    Passing the same store to a second gateway simulates a mock restart: tasks,
    executions, the notification outbox and the audit trail survive, while the
    process-local objects (credentials, adapter target cache) do not.
    """

    def __init__(self):
        self.lock = RLock()
        self.tasks = {}
        self.executions = {}
        self.notifications = {}
        self.notification_order = []
        self.notification_events = {}
        self.idempotency = {}
        self.audit = []
        self.workflows = {}
        self.audit_seq = 0
        self.execution_seq = 0

    def next_execution_id(self):
        self.execution_seq += 1
        return "exe_" + sha256(
            ("v24-exec-%d" % self.execution_seq).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Mock execution backend (gateway-only)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BackendOutcome:
    succeeded: bool
    output: dict
    error: str
    usage: dict


class MockExamplePlatformBackend:
    """Deterministic execution simulation callable only by the gateway.

    The gateway owns an opaque capability object and passes it on every call.
    An adapter (or any other component) has no reference to the gateway's
    backend and cannot forge the capability object, so there is no adapter path
    to execution.
    """

    def __init__(self, internal_key):
        if internal_key is None:
            raise ValueError("internal capability required")
        self._key = internal_key
        self.calls = []

    def simulate(self, assignment, internal_key):
        if internal_key is not self._key:
            raise BypassDenied(
                "MockExamplePlatformBackend is gateway-only: missing internal capability")
        if not isinstance(assignment, dict):
            raise BypassDenied("invalid assignment")
        self.calls.append({
            "task_id": assignment.get("task_id"),
            "execution_id": assignment.get("execution_id"),
            "attempt": assignment.get("attempt"),
        })
        haystack = ("%s %s" % (assignment.get("title", ""),
                               assignment.get("intent", ""))).lower()
        if "fail" in haystack:
            return BackendOutcome(
                succeeded=False,
                output={},
                error="MOCK_EXECUTION_FAILED",
                usage={"input_tokens": 0, "output_tokens": 0,
                       "cost_micros": 0},
            )
        digest = sha256(("mock-build\0%s\0%s" % (assignment.get("task_id"),
                                                 assignment.get("attempt")))
                        .encode("utf-8")).hexdigest()
        return BackendOutcome(
            succeeded=True,
            output={
                "summary": "Mock Python artifact produced by the synthetic executor",
                "artifacts": [{"kind": "patch", "digest": "sha256:" + digest}],
            },
            error="",
            usage={"input_tokens": 0, "output_tokens": 0, "cost_micros": 0},
        )


# ---------------------------------------------------------------------------
# Restricted adapter-facing client
# ---------------------------------------------------------------------------

class GatewayClient:
    """The only object a :class:`GrokBotAdapter` may talk to.

    Exactly six operations, all routed through the gateway with the mock
    service credential.  No backend, execution, approval, admin or scheduler
    surface is reachable here.
    """

    __slots__ = ("_gateway", "_credential")

    ADAPTER_METHODS = ("submit_task", "get_task_status", "get_task_result",
                       "cancel_task", "receive_notification",
                       "acknowledge_handoff")

    def __init__(self, gateway, credential):
        self._gateway = gateway
        self._credential = credential

    def submit_task(self, envelope):
        return self._gateway.submit_task(self._credential, envelope)

    def get_task_status(self, task_id):
        return self._gateway.get_task_status(self._credential, task_id)

    def get_task_result(self, task_id):
        return self._gateway.get_task_result(self._credential, task_id)

    def cancel_task(self, task_id):
        return self._gateway.cancel_task(self._credential, task_id)

    def receive_notification(self):
        return self._gateway.receive_notifications(self._credential)

    def acknowledge_handoff(self, notification_id):
        return self._gateway.acknowledge_notification(self._credential,
                                                      notification_id)


# ---------------------------------------------------------------------------
# Unified Task Gateway
# ---------------------------------------------------------------------------

class UnifiedTaskGateway:
    """The single authorized path into the JJH Builds mock task system."""

    def __init__(self, registry=None, store=None, clock=None,
                 execution_timeout=EXECUTION_TIMEOUT_SECONDS,
                 event_window=EVENT_WINDOW_SECONDS):
        self._registry = registry if registry is not None else default_registry()
        self._store = store if store is not None else GatewayStore()
        self._clock = clock if clock is not None else time
        self._execution_timeout = float(execution_timeout)
        self._event_window = float(event_window)
        self._guard = object()
        self._backend = MockExamplePlatformBackend(self._guard)
        with self._store.lock:
            self._seed_workflows()

    # -- host helpers ------------------------------------------------------
    def adapter_client(self, credential):
        """Provision the restricted client handed to an adapter (host side)."""
        self._registry.authenticate(credential)
        return GatewayClient(self, credential)

    def registered_operations(self):
        return GATEWAY_OPERATIONS

    def guardrails(self):
        return {
            "synthetic": True,
            "network": "none",
            "gateway_only": True,
            "adapter_operations": [
                spec.operation_id for spec in GATEWAY_OPERATIONS
                if spec.audience == "adapter"],
            "internal_operations": [
                spec.operation_id for spec in GATEWAY_OPERATIONS
                if spec.internal],
            "admin_operations": [
                spec.operation_id for spec in GATEWAY_OPERATIONS
                if spec.audience == "admin"],
            "forbidden_adapter_scopes": [
                SCOPE_ADMIN, SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE,
                SCOPE_APPROVAL_DECIDE, SCOPE_REVIEW_ACCEPT, SCOPE_SCHEDULER_RUN],
            "no_shell_operation": True,
            "no_filesystem_operation": True,
            "notification_payload_whitelist": sorted(NOTIFICATION_PAYLOAD_KEYS),
        }

    # -- infrastructure ----------------------------------------------------
    def _now(self):
        return float(self._clock())

    def _seed_workflows(self):
        if self._store.workflows:
            return
        self._store.workflows.update({
            "wf_demo_build": {
                "workflow_id": "wf_demo_build", "project_id": "demo",
                "name": "Demo Python build pipeline",
                "task_type": "python.build", "approval_state": "approved",
                "approved_by": "reviewer:chatgpt",
                "approval_ref": "apr_demo_build_001",
            },
            "wf_demo_pending": {
                "workflow_id": "wf_demo_pending", "project_id": "demo",
                "name": "Demo pipeline awaiting approval",
                "task_type": "python.build", "approval_state": "pending",
                "approved_by": "", "approval_ref": "",
            },
            "wf_grok_build": {
                "workflow_id": "wf_grok_build", "project_id": "demo-grok",
                "name": "Grok channel Python build pipeline",
                "task_type": "python.build", "approval_state": "approved",
                "approved_by": "reviewer:chatgpt",
                "approval_ref": "apr_grok_build_001",
            },
        })

    def _audit(self, actor, action, status, task_id=None, project_id=None,
               detail=None):
        self._store.audit_seq += 1
        entry = {
            "seq": self._store.audit_seq,
            "at": self._now(),
            "actor": actor or "anonymous",
            "action": action,
            "status": int(status),
            "task_id": task_id or "",
            "project_id": project_id or "",
            "detail": detail or {},
        }
        self._store.audit.append(entry)
        if len(self._store.audit) > 5000:
            del self._store.audit[:2500]
        return entry

    def _authorize(self, credential, scope, kinds=None):
        try:
            subject = self._registry.authenticate(credential)
        except V24Error as error:
            self._audit(None, "auth.rejected", error.status,
                        detail={"code": error.code})
            raise
        if scope not in subject.scopes:
            self._audit(subject.subject_id, "authz.denied", 403,
                        detail={"code": "SCOPE_DENIED", "scope": scope})
            raise V24Error(403, "SCOPE_DENIED")
        if kinds and subject.kind not in kinds:
            self._audit(subject.subject_id, "authz.denied", 403,
                        detail={"code": "PRINCIPAL_KIND_DENIED"})
            raise V24Error(403, "PRINCIPAL_KIND_DENIED")
        if subject.kind == KIND_SERVICE and not subject.projects:
            raise V24Error(403, "NO_PROJECT_GRANT")
        return subject

    def _project_allowed(self, subject, project):
        if project not in subject.projects:
            self._audit(subject.subject_id, "authz.denied", 404,
                        detail={"code": "PROJECT_UNAVAILABLE"})
            raise V24Error(404, "PROJECT_UNAVAILABLE")

    def _load_task(self, subject, task_id):
        task = self._store.tasks.get(task_id)
        if task is None or task.project_id not in subject.projects \
                or not self._visible(subject, task):
            self._audit(subject.subject_id, "task.denied", 404,
                        detail={"code": "NOT_FOUND"})
            raise V24Error(404, "NOT_FOUND")
        return task

    @staticmethod
    def _visible(subject, task):
        subject_id = subject.subject_id
        if subject_id == task.submitted_by:
            return True
        if subject_id == task.ingress_service:
            return True
        if subject_id == task.executor and task.executor:
            return True
        if subject.kind == KIND_REVIEWER:
            if task.state == STATE_AWAITING_APPROVAL \
                    and SCOPE_APPROVAL_DECIDE in subject.scopes:
                return True
            if task.state in (STATE_AWAITING_REVIEW, STATE_SUCCEEDED,
                              STATE_FAILED) \
                    and SCOPE_REVIEW_ACCEPT in subject.scopes:
                return True
        return False

    @staticmethod
    def _task_view(task):
        return {
            "task_id": task.task_id,
            "project_id": task.project_id,
            "task_type": task.task_type,
            "title": task.title,
            "priority": task.priority,
            "state": task.state,
            "approval_required": task.approval_required,
            "approval_state": task.approval_state,
            "submitted_by": task.submitted_by,
            "channel": task.channel,
            "created_at": task.created_at,
            "updated_at": task.updated_at,
            "attempts": task.attempts,
            "executor": task.executor or None,
            "error": task.error or None,
            "result_available": task.state == STATE_SUCCEEDED,
            "cancel_requested": task.cancel_requested,
        }

    @staticmethod
    def _notification_view(notification):
        return {
            "notification_id": notification.notification_id,
            "kind": notification.kind,
            "task_id": notification.task_id,
            "project_id": notification.project_id,
            "state": notification.state,
            "created_at": notification.created_at,
            "acked_at": notification.acked_at or None,
            "payload": dict(notification.payload),
        }

    # -- notifications -----------------------------------------------------
    @staticmethod
    def _sanitize_payload(payload):
        if not isinstance(payload, dict):
            raise V24Error(400, "INVALID_NOTIFICATION")
        clean = {}
        for key, value in payload.items():
            if key not in NOTIFICATION_PAYLOAD_KEYS:
                raise V24Error(400, "INVALID_NOTIFICATION")
            if isinstance(value, bool):
                clean[key] = value
            elif isinstance(value, (int, float)) and math.isfinite(float(value)):
                clean[key] = value
            elif isinstance(value, str) and len(value) <= 200:
                if "credential" in value.lower() or "token=" in value.lower():
                    raise V24Error(400, "INVALID_NOTIFICATION")
                clean[key] = value
            else:
                raise V24Error(400, "INVALID_NOTIFICATION")
        return clean

    def _append_notification(self, task, kind, suffix, payload):
        event_id = "%s:%s:%s" % (task.task_id, kind, suffix)
        existing = self._store.notification_events.get(event_id)
        if existing is not None:
            return self._store.notifications[existing], True
        clean = self._sanitize_payload(payload)
        notification_id = "ntf_" + sha256(event_id.encode("utf-8")).hexdigest()[:16]
        notification = NotificationRecord(
            notification_id=notification_id,
            event_id=event_id,
            kind=kind,
            task_id=task.task_id,
            project_id=task.project_id,
            recipient=task.ingress_service,
            state="pending",
            created_at=self._now(),
            payload=clean,
        )
        self._store.notifications[notification_id] = notification
        self._store.notification_order.append(notification_id)
        self._store.notification_events[event_id] = notification_id
        self._audit(notification.recipient, "notification.queued", 200,
                    task_id=task.task_id, project_id=task.project_id,
                    detail={"notification_id": notification_id, "kind": kind})
        return notification, False

    # -- submission --------------------------------------------------------
    def _validate_submit_request(self, request):
        if not isinstance(request, dict) or set(request) != SUBMIT_KEYS:
            raise V24Error(400, "INVALID_SUBMIT")
        channel = request.get("channel")
        channel_user_id = request.get("channel_user_id")
        event_id = request.get("event_id")
        occurred_at = request.get("occurred_at")
        task_data = request.get("task")
        if channel not in CHANNELS:
            raise V24Error(400, "INVALID_SUBMIT")
        if (not isinstance(channel_user_id, str)
                or not _ID_RE.fullmatch(channel_user_id)):
            raise V24Error(400, "INVALID_SUBMIT")
        if not isinstance(event_id, str) or not _EVENT_RE.fullmatch(event_id):
            raise V24Error(400, "INVALID_SUBMIT")
        if isinstance(occurred_at, bool) or not isinstance(occurred_at,
                                                           (int, float)) \
                or not math.isfinite(float(occurred_at)) or occurred_at < 0:
            raise V24Error(400, "INVALID_SUBMIT")
        if not isinstance(task_data, dict) or set(task_data) != TASK_KEYS:
            raise V24Error(400, "INVALID_SUBMIT")
        title = task_data.get("title")
        intent = task_data.get("intent")
        task_type = task_data.get("task_type")
        project_id = task_data.get("project_id")
        priority = task_data.get("priority")
        approval_required = task_data.get("approval_required")
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 120
                or not isinstance(intent, str) or not 1 <= len(intent.strip()) <= 200
                or task_type not in ALL_TASK_TYPES
                or project_id not in ALL_PROJECTS
                or priority not in PRIORITIES
                or type(approval_required) is not bool):
            raise V24Error(400, "INVALID_SUBMIT")
        return {
            "channel": channel,
            "channel_user_id": channel_user_id,
            "event_id": event_id,
            "occurred_at": float(occurred_at),
            "task": {
                "title": title.strip(),
                "intent": intent.strip(),
                "task_type": task_type,
                "project_id": project_id,
                "priority": priority,
                "approval_required": approval_required,
            },
        }

    @staticmethod
    def _fingerprint(task_data):
        canonical = json.dumps(task_data, sort_keys=True,
                               separators=(",", ":"), ensure_ascii=False)
        return sha256(canonical.encode("utf-8")).hexdigest()

    def submit_task(self, credential, envelope):
        request = self._validate_submit_request(envelope)
        task_data = request["task"]
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_SUBMIT,
                                      kinds=(KIND_SERVICE,))
            channel_user = self._registry.resolve_channel(
                request["channel"], request["channel_user_id"])
            project = task_data["project_id"]
            if project not in subject.projects \
                    or project not in channel_user.projects:
                self._audit(subject.subject_id, "authz.denied", 404,
                            project_id=project,
                            detail={"code": "PROJECT_UNAVAILABLE"})
                raise V24Error(404, "PROJECT_UNAVAILABLE")
            idem_key = "sub:" + sha256(
                ("%s\0%s\0%s" % (subject.subject_id, project,
                                 request["event_id"])).encode("utf-8")
            ).hexdigest()
            fingerprint = self._fingerprint(task_data)
            existing_id = self._store.idempotency.get(idem_key)
            if existing_id is not None:
                task = self._store.tasks[existing_id]
                if task.fingerprint != fingerprint:
                    self._audit(subject.subject_id, "task.idempotency_conflict",
                                409, task_id=task.task_id, project_id=project,
                                detail={"event_id": request["event_id"]})
                    raise V24Error(409, "IDEMPOTENCY_CONFLICT")
                if task.project_id not in channel_user.projects:
                    raise V24Error(404, "PROJECT_UNAVAILABLE")
                self._audit(subject.subject_id, "task.replayed", 200,
                            task_id=task.task_id, project_id=project)
                return {"task": self._task_view(task), "replay": True}
            now = self._now()
            occurred_at = request["occurred_at"]
            if occurred_at > now + CLOCK_SKEW_SECONDS \
                    or now - occurred_at > self._event_window:
                self._audit(subject.subject_id, "task.rejected", 400,
                            project_id=project,
                            detail={"code": "EVENT_EXPIRED"})
                raise V24Error(400, "EVENT_EXPIRED")
            task_id = "tsk_" + sha256(
                ("v24\0" + idem_key).encode("utf-8")).hexdigest()[:16]
            approval_state = "pending" if task_data["approval_required"] \
                else "not_required"
            state = STATE_AWAITING_APPROVAL if task_data["approval_required"] \
                else STATE_QUEUED
            task = TaskRecord(
                task_id=task_id,
                project_id=project,
                task_type=task_data["task_type"],
                title=task_data["title"],
                intent=task_data["intent"],
                priority=task_data["priority"],
                approval_required=task_data["approval_required"],
                approval_state=approval_state,
                state=state,
                submitted_by=channel_user.subject_id,
                ingress_service=subject.subject_id,
                channel=request["channel"],
                channel_ref=mask_ref(request["channel_user_id"]),
                event_id=request["event_id"],
                idem_key=idem_key,
                fingerprint=fingerprint,
                created_at=now,
                updated_at=now,
            )
            self._store.tasks[task_id] = task
            self._store.idempotency[idem_key] = task_id
            self._audit(subject.subject_id, "task.submitted", 201,
                        task_id=task_id, project_id=project,
                        detail={"state": state,
                                "channel": request["channel"],
                                "approval_required": task.approval_required})
            return {"task": self._task_view(task), "replay": False}

    # -- reads -------------------------------------------------------------
    def list_tasks(self, credential):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_READ)
            tasks = [task for task in self._store.tasks.values()
                     if task.project_id in subject.projects
                     and self._visible(subject, task)]
            tasks.sort(key=lambda item: (item.created_at, item.task_id))
            return {"tasks": [self._task_view(task) for task in tasks[:100]]}

    def get_task_status(self, credential, task_id):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_READ)
            task = self._load_task(subject, task_id)
            return self._task_view(task)

    def get_task_result(self, credential, task_id):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_READ)
            task = self._load_task(subject, task_id)
            if task.state != STATE_SUCCEEDED or not task.result:
                raise V24Error(409, "RESULT_UNAVAILABLE")
            return {"task_id": task.task_id, "state": task.state,
                    "result": dict(task.result)}

    # -- lifecycle ---------------------------------------------------------
    def cancel_task(self, credential, task_id):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_CANCEL)
            task = self._load_task(subject, task_id)
            if subject.subject_id not in (task.submitted_by,
                                          task.ingress_service):
                raise V24Error(404, "NOT_FOUND")
            if task.state not in CANCELLABLE_STATES:
                raise V24Error(409, "TASK_NOT_CANCELLABLE")
            task.state = STATE_CANCELLED
            task.cancel_requested = True
            task.updated_at = self._now()
            for execution in self._store.executions.values():
                if execution.task_id == task.task_id \
                        and execution.state == "running":
                    execution.state = "cancelled"
                    execution.finished_at = self._now()
            self._audit(subject.subject_id, "task.cancelled", 200,
                        task_id=task.task_id, project_id=task.project_id)
            return self._task_view(task)

    def trigger_workflow(self, credential, workflow_id, idempotency_key=None):
        if idempotency_key is not None and (
                not isinstance(idempotency_key, str)
                or not 8 <= len(idempotency_key) <= 128
                or not re.fullmatch(r"[A-Za-z0-9_.:-]+", idempotency_key)):
            raise V24Error(400, "INVALID_IDEMPOTENCY_KEY")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_WORKFLOW_TRIGGER,
                                      kinds=(KIND_SERVICE,))
            workflow = self._store.workflows.get(workflow_id)
            if workflow is None:
                raise V24Error(404, "NOT_FOUND")
            self._project_allowed(subject, workflow["project_id"])
            if workflow["approval_state"] != "approved":
                self._audit(subject.subject_id, "workflow.denied", 409,
                            project_id=workflow["project_id"],
                            detail={"code": "WORKFLOW_NOT_APPROVED",
                                    "workflow_id": workflow_id})
                raise V24Error(409, "WORKFLOW_NOT_APPROVED")
            idem_key = None
            if idempotency_key is not None:
                idem_key = "wf:" + sha256(
                    ("%s\0%s\0%s" % (subject.subject_id, workflow_id,
                                     idempotency_key)).encode("utf-8")
                ).hexdigest()
                existing_id = self._store.idempotency.get(idem_key)
                if existing_id is not None:
                    task = self._store.tasks[existing_id]
                    self._audit(subject.subject_id, "workflow.replayed", 200,
                                task_id=task.task_id,
                                project_id=task.project_id)
                    return {"task": self._task_view(task), "replay": True}
            now = self._now()
            if idem_key is not None:
                task_id = "tsk_" + sha256(
                    ("v24\0" + idem_key).encode("utf-8")).hexdigest()[:16]
            else:
                task_id = "tsk_" + uuid4().hex[:16]
            task = TaskRecord(
                task_id=task_id,
                project_id=workflow["project_id"],
                task_type=workflow["task_type"],
                title="%s (approved workflow trigger)" % workflow["name"],
                intent="Triggered from approved workflow %s" % workflow_id,
                priority="normal",
                approval_required=True,
                approval_state="approved",
                state=STATE_QUEUED,
                submitted_by=subject.subject_id,
                ingress_service=subject.subject_id,
                channel="workflow",
                channel_ref="",
                event_id="wf:" + uuid4().hex,
                idem_key=idem_key or "",
                fingerprint=sha256(
                    (workflow_id + "\0" + subject.subject_id).encode("utf-8")
                ).hexdigest(),
                created_at=now,
                updated_at=now,
            )
            self._store.tasks[task_id] = task
            if idem_key is not None:
                self._store.idempotency[idem_key] = task_id
            self._audit(subject.subject_id, "workflow.triggered", 201,
                        task_id=task_id, project_id=task.project_id,
                        detail={"workflow_id": workflow_id})
            return {"task": self._task_view(task), "replay": False}

    # -- approvals and independent review ---------------------------------
    def decide_approval(self, credential, task_id, approved):
        if type(approved) is not bool:
            raise V24Error(400, "INVALID_APPROVAL")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_APPROVAL_DECIDE,
                                      kinds=(KIND_REVIEWER,))
            task = self._load_task(subject, task_id)
            if task.state != STATE_AWAITING_APPROVAL:
                raise V24Error(409, "NOT_AWAITING_APPROVAL")
            if subject.subject_id in (task.submitted_by, task.ingress_service):
                raise V24Error(403, "SELF_APPROVAL_DENIED")
            task.updated_at = self._now()
            if approved:
                task.approval_state = "approved"
                task.state = STATE_QUEUED
                self._audit(subject.subject_id, "approval.granted", 200,
                            task_id=task.task_id, project_id=task.project_id)
            else:
                task.approval_state = "rejected"
                task.state = STATE_FAILED
                task.error = "APPROVAL_REJECTED"
                self._append_notification(
                    task, "failure", "approval",
                    {"task_id": task.task_id, "project_id": task.project_id,
                     "state": task.state, "kind": "failure",
                     "error_code": "APPROVAL_REJECTED"})
                self._audit(subject.subject_id, "approval.rejected", 200,
                            task_id=task.task_id, project_id=task.project_id)
            return self._task_view(task)

    def accept_review(self, credential, task_id, accepted):
        if type(accepted) is not bool:
            raise V24Error(400, "INVALID_REVIEW")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_REVIEW_ACCEPT,
                                      kinds=(KIND_REVIEWER,))
            task = self._load_task(subject, task_id)
            if task.state != STATE_AWAITING_REVIEW:
                raise V24Error(409, "NOT_AWAITING_REVIEW")
            if task.executor == subject.subject_id:
                raise V24Error(403, "INDEPENDENT_REVIEW_REQUIRED")
            task.updated_at = self._now()
            if accepted:
                output = dict(task.execution_output)
                task.result = {
                    "summary": output.get("summary", ""),
                    "artifacts": output.get("artifacts", []),
                    "executed_by": task.executor,
                    "reviewed_by": subject.subject_id,
                    "accepted_at": task.updated_at,
                    "simulated": True,
                    "usage": output.get("usage", {}),
                }
                task.state = STATE_SUCCEEDED
                self._append_notification(
                    task, "result", "review",
                    {"task_id": task.task_id, "project_id": task.project_id,
                     "state": task.state, "kind": "result",
                     "result_ref": "res_" + task.task_id[-8:]})
                self._audit(subject.subject_id, "review.accepted", 200,
                            task_id=task.task_id, project_id=task.project_id)
            else:
                task.state = STATE_FAILED
                task.error = "REVIEW_REJECTED"
                self._append_notification(
                    task, "failure", "review",
                    {"task_id": task.task_id, "project_id": task.project_id,
                     "state": task.state, "kind": "failure",
                     "error_code": "REVIEW_REJECTED"})
                self._audit(subject.subject_id, "review.rejected", 200,
                            task_id=task.task_id, project_id=task.project_id)
            return self._task_view(task)

    # -- notification outbox ----------------------------------------------
    def send_notification(self, credential, task_id, kind, message, event_id):
        if kind not in NOTIFICATION_KINDS:
            raise V24Error(400, "INVALID_NOTIFICATION")
        if (not isinstance(message, str) or not 1 <= len(message.strip()) <= 200
                or not isinstance(event_id, str)
                or not _EVENT_RE.fullmatch(event_id)):
            raise V24Error(400, "INVALID_NOTIFICATION")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_NOTIFICATION_SEND,
                                      kinds=(KIND_SERVICE,))
            task = self._load_task(subject, task_id)
            notification, replay = self._append_notification(
                task, kind, "send:" + event_id,
                {"task_id": task.task_id, "project_id": task.project_id,
                 "state": task.state, "kind": kind,
                 "message": message.strip()})
            return {"notification": self._notification_view(notification),
                    "replay": replay}

    def receive_notifications(self, credential):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_NOTIFICATION_RECEIVE,
                                      kinds=(KIND_SERVICE,))
            pending = [
                self._store.notifications[notification_id]
                for notification_id in self._store.notification_order
                if self._store.notifications[notification_id].recipient
                == subject.subject_id
                and self._store.notifications[notification_id].state == "pending"
            ]
            pending.sort(key=lambda item: (item.created_at,
                                           item.notification_id))
            return {"notifications": [self._notification_view(item)
                                      for item in pending]}

    def acknowledge_notification(self, credential, notification_id):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_NOTIFICATION_ACK,
                                      kinds=(KIND_SERVICE,))
            notification = self._store.notifications.get(notification_id)
            if notification is None \
                    or notification.recipient != subject.subject_id:
                raise V24Error(404, "NOT_FOUND")
            idempotent = notification.state == "acked"
            if not idempotent:
                notification.state = "acked"
                notification.acked_at = self._now()
                notification.delivery_attempts += 1
                self._audit(subject.subject_id, "notification.acked", 200,
                            task_id=notification.task_id,
                            project_id=notification.project_id,
                            detail={"notification_id": notification_id})
            return {"notification": self._notification_view(notification),
                    "idempotent": idempotent}

    # -- admin / internal inspection --------------------------------------
    def read_audit(self, credential, limit=100):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise V24Error(400, "INVALID_LIMIT")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_ADMIN)
            entries = [dict(entry) for entry in
                       self._store.audit[-limit:]]
            self._audit(subject.subject_id, "audit.read", 200,
                        detail={"count": len(entries)})
            return {"entries": entries}

    def inspect_notification_outbox(self, credential, limit=100):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise V24Error(400, "INVALID_LIMIT")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_ADMIN)
            items = [self._store.notifications[notification_id]
                     for notification_id in self._store.notification_order[-limit:]]
            self._audit(subject.subject_id, "notification.outbox_read", 200,
                        detail={"count": len(items)})
            return {"notifications": [self._notification_view(item)
                                      for item in items]}

    # -- internal execution plane -----------------------------------------
    def _select_executor(self, task):
        candidates = []
        for subject in self._registry.subjects():
            if not subject.enabled or subject.kind != KIND_AGENT:
                continue
            if task.project_id not in subject.projects:
                continue
            if task.task_type not in subject.capabilities:
                continue
            if not (SCOPE_TASK_EXECUTE in subject.scopes
                    and SCOPE_TASK_RESULT_WRITE in subject.scopes):
                continue
            candidates.append(subject)
        candidates.sort(key=lambda item: (
            1 if SCOPE_SCHEDULER_RUN in item.scopes else 0,
            item.subject_id))
        return candidates[0] if candidates else None

    def _start_execution(self, subject, task):
        task.attempts += 1
        task.execution_attempt = task.attempts
        task.executor = subject.subject_id
        task.state = STATE_RUNNING
        task.updated_at = self._now()
        execution = ExecutionRecord(
            execution_id=self._store.next_execution_id(),
            task_id=task.task_id,
            project_id=task.project_id,
            executor=subject.subject_id,
            attempt=task.attempts,
            state="running",
            started_at=self._now(),
            deadline=self._now() + self._execution_timeout,
        )
        self._store.executions[execution.execution_id] = execution
        self._audit(subject.subject_id, "execution.claimed", 200,
                    task_id=task.task_id, project_id=task.project_id,
                    detail={"execution_id": execution.execution_id,
                            "attempt": execution.attempt})
        return execution

    @staticmethod
    def _assignment_view(execution, task):
        return {
            "execution_id": execution.execution_id,
            "task_id": task.task_id,
            "project_id": task.project_id,
            "task_type": task.task_type,
            "attempt": execution.attempt,
            "deadline": execution.deadline,
            "title": task.title,
            "intent": task.intent,
            "priority": task.priority,
        }

    def _validate_outcome(self, output, succeeded, error):
        if type(succeeded) is not bool:
            raise V24Error(400, "INVALID_OUTCOME")
        if not succeeded:
            if not isinstance(error, str) or not 1 <= len(error) <= 80:
                raise V24Error(400, "INVALID_OUTCOME")
            return {"output": {}, "error": error}
        if not isinstance(output, dict) or set(output) - {"summary",
                                                          "artifacts"}:
            raise V24Error(400, "INVALID_OUTCOME")
        summary = output.get("summary")
        artifacts = output.get("artifacts", [])
        if not isinstance(summary, str) or not 1 <= len(summary) <= 200:
            raise V24Error(400, "INVALID_OUTCOME")
        if not isinstance(artifacts, list) or len(artifacts) > 3:
            raise V24Error(400, "INVALID_OUTCOME")
        clean_artifacts = []
        for artifact in artifacts:
            if (not isinstance(artifact, dict)
                    or set(artifact) != {"kind", "digest"}
                    or not isinstance(artifact["kind"], str)
                    or not _DIGEST_RE.fullmatch(artifact["digest"])):
                raise V24Error(400, "INVALID_OUTCOME")
            clean_artifacts.append({"kind": artifact["kind"][:32],
                                     "digest": artifact["digest"]})
        return {"output": {"summary": summary, "artifacts": clean_artifacts,
                           "usage": {"input_tokens": 0, "output_tokens": 0,
                                     "cost_micros": 0}},
                "error": ""}

    def _apply_outcome(self, execution, result, succeeded):
        task = self._store.tasks[execution.task_id]
        now = self._now()
        execution.finished_at = now
        task.updated_at = now
        if succeeded:
            execution.state = "succeeded"
            task.execution_output = dict(result["output"])
            task.state = STATE_AWAITING_REVIEW
            self._append_notification(
                task, "handoff", "execution:%d" % execution.attempt,
                {"task_id": task.task_id, "project_id": task.project_id,
                 "state": task.state, "kind": "handoff",
                 "message": "Task awaits independent review"})
            self._audit(execution.executor, "execution.succeeded", 200,
                        task_id=task.task_id, project_id=task.project_id,
                        detail={"execution_id": execution.execution_id,
                                "attempt": execution.attempt})
        else:
            execution.state = "failed"
            execution.error = result["error"]
            task.state = STATE_FAILED
            task.error = result["error"]
            self._append_notification(
                task, "failure", "execution:%d" % execution.attempt,
                {"task_id": task.task_id, "project_id": task.project_id,
                 "state": task.state, "kind": "failure",
                 "error_code": task.error})
            self._audit(execution.executor, "execution.failed", 200,
                        task_id=task.task_id, project_id=task.project_id,
                        detail={"execution_id": execution.execution_id,
                                "error": task.error})
        return task

    def claim_execution(self, credential, project_id=None):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_EXECUTE,
                                      kinds=(KIND_AGENT,))
            if project_id is not None:
                if not isinstance(project_id, str):
                    raise V24Error(400, "INVALID_PROJECT")
                self._project_allowed(subject, project_id)
            candidates = [task for task in self._store.tasks.values()
                          if task.state == STATE_QUEUED
                          and task.project_id in subject.projects
                          and task.task_type in subject.capabilities
                          and (project_id is None
                               or task.project_id == project_id)]
            candidates.sort(key=lambda item: (item.created_at, item.task_id))
            if not candidates:
                return {"assignment": None}
            task = candidates[0]
            if task.approval_required and task.approval_state != "approved":
                raise V24Error(409, "APPROVAL_REQUIRED")
            execution = self._start_execution(subject, task)
            return {"assignment": self._assignment_view(execution, task)}

    def finish_execution(self, credential, execution_id, output, succeeded,
                         error=None):
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_TASK_RESULT_WRITE,
                                      kinds=(KIND_AGENT,))
            execution = self._store.executions.get(execution_id)
            if execution is None or execution.executor != subject.subject_id:
                raise V24Error(404, "NOT_FOUND")
            if execution.state == "cancelled":
                raise V24Error(409, "TASK_CANCELLED")
            if execution.state != "running":
                raise V24Error(409, "EXECUTION_NOT_ACTIVE")
            task = self._store.tasks[execution.task_id]
            now = self._now()
            if now > execution.deadline:
                execution.state = "timed_out"
                execution.finished_at = now
                if task.state == STATE_RUNNING \
                        and task.executor == subject.subject_id:
                    task.state = STATE_QUEUED
                    task.executor = ""
                    task.updated_at = now
                self._audit(subject.subject_id, "execution.timed_out", 409,
                            task_id=execution.task_id,
                            project_id=execution.project_id,
                            detail={"execution_id": execution_id})
                raise V24Error(409, "LEASE_EXPIRED")
            if task.state == STATE_CANCELLED:
                execution.state = "cancelled"
                execution.finished_at = now
                raise V24Error(409, "TASK_CANCELLED")
            if task.state != STATE_RUNNING \
                    or task.executor != subject.subject_id \
                    or task.execution_attempt != execution.attempt:
                execution.state = "stale"
                execution.finished_at = now
                raise V24Error(409, "STALE_EXECUTION")
            result = self._validate_outcome(output, succeeded, error)
            task = self._apply_outcome(execution, result, succeeded)
            return self._task_view(task)

    def run_pending(self, credential, limit=8):
        if type(limit) is not int or not 1 <= limit <= 50:
            raise V24Error(400, "INVALID_LIMIT")
        with self._store.lock:
            subject = self._authorize(credential, SCOPE_SCHEDULER_RUN,
                                      kinds=(KIND_AGENT,))
            processed = []
            for _ in range(limit):
                queued = [task for task in self._store.tasks.values()
                          if task.state == STATE_QUEUED
                          and task.project_id in subject.projects]
                queued.sort(key=lambda item: (item.created_at, item.task_id))
                executed = False
                for task in queued:
                    executor = self._select_executor(task)
                    if executor is None:
                        continue
                    if task.approval_required and task.approval_state != "approved":
                        continue
                    execution = self._start_execution(executor, task)
                    assignment = self._assignment_view(execution, task)
                    outcome = self._backend.simulate(assignment, self._guard)
                    result = self._validate_outcome(
                        outcome.output, outcome.succeeded, outcome.error)
                    self._apply_outcome(execution, result,
                                        outcome.succeeded)
                    processed.append(self._task_view(task))
                    executed = True
                    break
                if not executed:
                    break
            self._audit(subject.subject_id, "scheduler.run", 200,
                        detail={"processed": len(processed)})
            return {"processed": len(processed),
                    "tasks": processed}