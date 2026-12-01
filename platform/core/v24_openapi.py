"""Generate the OpenAPI 3 contract for the synthetic V2.4 task gateway.

MOCK ONLY: the document describes an in-process mock contract.  It declares a
loopback-style mock service credential but this project starts no listener and
makes no network calls.

The document is generated from ``core.v24_gateway.GATEWAY_OPERATIONS`` and the
server-side subject registry, so route ids, required scopes and the permission
matrix cannot drift between implementation and contract.  Tests compare the
committed ``docs/architecture/V2.4-GrokBot-Mock-Contract.json`` file with a
freshly generated document.
"""
from hashlib import sha256
from pathlib import Path
import json

from .v24_gateway import (
    GATEWAY_OPERATIONS,
    NOTIFICATION_KINDS,
    NOTIFICATION_PAYLOAD_KEYS,
)
from .v24_identity import (
    ALL_SCOPES,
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
    default_registry,
)

CONTRACT_PATH = Path(__file__).resolve().parent.parent / "docs" / "architecture" \
    / "V2.4-GrokBot-Mock-Contract.json"

ERROR_DESCRIPTIONS = {
    400: "Invalid request",
    401: "Missing or invalid mock service credential",
    403: "Scope, principal kind or project grant denied",
    404: "Resource unknown or not visible to this subject",
    409: "State or idempotency conflict",
    410: "Lease expired / stale execution",
}

SUCCESS_DESCRIPTIONS = {200: "OK", 201: "Created"}

PATH_PATTERNS = {
    "task_id": r"^tsk_[0-9a-f]{16}$",
    "workflow_id": r"^wf_[a-z0-9_]{3,40}$",
    "execution_id": r"^exe_[0-9a-f]{16}$",
    "notification_id": r"^ntf_[0-9a-f]{16}$",
}


# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------

def text(**extra):
    return {"type": "string", **extra}


def integer(**extra):
    return {"type": "integer", **extra}


def boolean(**extra):
    return {"type": "boolean", **extra}


def number(**extra):
    return {"type": "number", **extra}


def enum(*values):
    return {"type": "string", "enum": list(values)}


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def array(items):
    return {"type": "array", "items": items}


def obj(fields, required=None, additional=False):
    schema = {"type": "object", "additionalProperties": additional,
              "properties": fields}
    if required is not None:
        schema["required"] = list(required)
    return schema


def build_schemas():
    return {
        "Error": obj({"status": integer(minimum=100, maximum=599),
                      "code": text()}, ["status", "code"]),
        "TaskInput": obj({
            "title": text(minLength=1, maxLength=120),
            "intent": text(minLength=1, maxLength=200),
            "task_type": enum("python.build", "python.review"),
            "project_id": enum("demo", "demo-grok"),
            "priority": enum("low", "normal", "high"),
            "approval_required": boolean(),
        }, ["title", "intent", "task_type", "project_id", "priority",
            "approval_required"]),
        "SubmitRequest": obj({
            "channel": enum("qq", "bilibili"),
            "channel_user_id": text(pattern=r"^[A-Za-z0-9_.:-]{1,64}$"),
            "event_id": text(pattern=r"^[A-Za-z0-9_.:-]{1,128}$"),
            "occurred_at": number(description="Unix time in seconds"),
            "task": ref("TaskInput"),
        }, ["channel", "channel_user_id", "event_id", "occurred_at", "task"]),
        "TaskView": obj({
            "task_id": text(pattern=r"^tsk_[0-9a-f]{16}$"),
            "project_id": enum("demo", "demo-grok"),
            "task_type": enum("python.build", "python.review"),
            "title": text(),
            "priority": enum("low", "normal", "high"),
            "state": enum("awaiting_approval", "queued", "running",
                          "awaiting_review", "succeeded", "failed", "cancelled"),
            "approval_required": boolean(),
            "approval_state": enum("not_required", "pending", "approved",
                                   "rejected"),
            "submitted_by": text(),
            "channel": enum("qq", "bilibili", "workflow"),
            "created_at": number(),
            "updated_at": number(),
            "attempts": integer(minimum=0),
            "executor": {**text(), "nullable": True},
            "error": {**text(), "nullable": True},
            "result_available": boolean(),
            "cancel_requested": boolean(),
        }),
        "SubmitResult": obj({"task": ref("TaskView"), "replay": boolean()},
                            ["task", "replay"]),
        "TaskList": obj({"tasks": array(ref("TaskView"))}, ["tasks"]),
        "TaskResult": obj({
            "task_id": text(),
            "state": enum("succeeded"),
            "result": obj({
                "summary": text(),
                "artifacts": array(obj({"kind": text(), "digest": text()})),
                "executed_by": text(),
                "reviewed_by": text(),
                "accepted_at": number(),
                "simulated": boolean(),
                "usage": obj({"input_tokens": integer(minimum=0),
                              "output_tokens": integer(minimum=0),
                              "cost_micros": integer(minimum=0)}),
            }),
        }, ["task_id", "state", "result"]),
        "WorkflowTrigger": obj({
            "idempotency_key": text(minLength=8, maxLength=128),
        }, []),
        "ApprovalDecision": obj({"approved": boolean()}, ["approved"]),
        "ReviewDecision": obj({"accepted": boolean()}, ["accepted"]),
        "NotificationSend": obj({
            "task_id": text(),
            "kind": enum(*sorted(NOTIFICATION_KINDS)),
            "message": text(minLength=1, maxLength=200),
            "event_id": text(pattern=r"^[A-Za-z0-9_.:-]{1,128}$"),
        }, ["task_id", "kind", "message", "event_id"]),
        "NotificationView": obj({
            "notification_id": text(pattern=r"^ntf_[0-9a-f]{16}$"),
            "kind": enum("status", "handoff", "result", "failure"),
            "task_id": text(),
            "project_id": enum("demo", "demo-grok"),
            "state": enum("pending", "acked"),
            "created_at": number(),
            "acked_at": {**number(), "nullable": True},
            "payload": obj({}, additional=True),
        }),
        "NotificationList": obj({
            "notifications": array(ref("NotificationView")),
        }, ["notifications"]),
        "AuditList": obj({"entries": array(obj({}, additional=True))},
                         ["entries"]),
        "ExecutionClaim": obj({"project_id": enum("demo", "demo-grok")}, []),
        "ExecutionAssignment": obj({
            "assignment": {
                "nullable": True,
                "type": "object",
                "additionalProperties": True,
                "properties": {},
            },
        }, ["assignment"]),
        "ExecutionOutcome": obj({
            "output": obj({}, additional=True),
            "succeeded": boolean(),
            "error": {**text(maxLength=80), "nullable": True},
        }, ["output", "succeeded"]),
        "SchedulerReceipt": obj({
            "processed": integer(minimum=0),
            "tasks": array(ref("TaskView")),
        }, ["processed", "tasks"]),
    }


# ---------------------------------------------------------------------------
# Path item helpers
# ---------------------------------------------------------------------------

def _responses(spec):
    responses = {}
    for status in spec.success_statuses:
        entry = {"description": SUCCESS_DESCRIPTIONS.get(status, "OK")}
        if spec.response_schema and spec.response_schema != "None":
            entry["content"] = {"application/json": {
                "schema": ref(spec.response_schema)}}
        responses[str(status)] = entry
    for status in sorted(set(spec.error_statuses)):
        responses[str(status)] = {
            "description": ERROR_DESCRIPTIONS.get(status, "Error"),
            "content": {"application/json": {"schema": ref("Error")}},
        }
    return responses


def _operation(spec):
    operation = {
        "operationId": spec.operation_id,
        "summary": spec.summary,
        "tags": [spec.audience],
        "security": [{"mockServiceCredential": []}],
        "x-audience": spec.audience,
        "x-required-scopes": list(spec.required_scopes),
        "x-allowed-kinds": list(spec.allowed_kinds),
        "x-response-schema": spec.response_schema,
        "responses": _responses(spec),
    }
    if spec.internal:
        operation["x-internal"] = True
    parameters = [
        {
            "name": name,
            "in": "path",
            "required": True,
            "schema": text(pattern=PATH_PATTERNS[name]),
        }
        for name in spec.path_params
    ]
    if parameters:
        operation["parameters"] = parameters
    if spec.request_schema and spec.request_schema != "None":
        operation["requestBody"] = {
            "required": spec.operation_id not in ("WorkflowTrigger",
                                                  "ExecutionClaim"),
            "content": {"application/json": {
                "schema": ref(spec.request_schema)}},
        }
    return operation


def build_document(registry=None):
    """Build the deterministic OpenAPI document for the mock gateway."""
    registry = registry if registry is not None else default_registry()
    paths = {}
    for spec in GATEWAY_OPERATIONS:
        paths.setdefault(spec.path, {})[spec.method] = _operation(spec)
    subject_matrix = registry.matrix()
    operation_matrix = {
        spec.operation_id: {
            "method": spec.method.upper(),
            "path": spec.path,
            "audience": spec.audience,
            "required_scopes": list(spec.required_scopes),
            "allowed_kinds": list(spec.allowed_kinds),
            "internal": spec.internal,
        }
        for spec in GATEWAY_OPERATIONS
    }
    document = {
        "openapi": "3.0.3",
        "info": {
            "title": "JJH Builds V2.4 Unified Task Gateway (GrokBot Mock)",
            "version": "2.4.0-mock",
            "description": (
                "Synthetic OpenAPI 3 contract for the V2.4 GrokBot mock. "
                "No network, no real Grok API, no QQ/Bilibili delivery, no "
                "production configuration. Service credentials are synthetic "
                "and resolved server-side; unknown or unauthorized resources "
                "return 404 to prevent enumeration."),
            "x-synthetic": True,
        },
        "servers": [{
            "url": "http://127.0.0.1:0/mock",
            "description": "In-process mock contract; no listener is started",
        }],
        "tags": [
            {"name": "adapter", "description": "GrokBot adapter-facing gateway operations"},
            {"name": "reviewer", "description": "Independent reviewer operations"},
            {"name": "admin", "description": "Deny-by-default administrative operations"},
            {"name": "internal", "description": "Internal execution plane; never adapter-facing"},
        ],
        "paths": paths,
        "components": {
            "securitySchemes": {
                "mockServiceCredential": {
                    "type": "apiKey",
                    "in": "header",
                    "name": "Authorization",
                    "description": (
                        "Synthetic mock credential resolved server-side to a "
                        "subject; client-asserted roles are ignored."),
                },
            },
            "schemas": build_schemas(),
        },
        "x-synthetic": True,
        "x-network": "none",
        "x-mock-only": True,
        "x-default-deny": True,
        "x-known-scopes": sorted(ALL_SCOPES),
        "x-permission-matrix": subject_matrix,
        "x-operation-matrix": operation_matrix,
        "x-guardrails": {
            "gateway_only": True,
            "no_shell_operation": True,
            "no_filesystem_operation": True,
            "no_network": True,
            "forbidden_grokbot_scopes": [
                SCOPE_ADMIN, SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE,
                SCOPE_APPROVAL_DECIDE, SCOPE_REVIEW_ACCEPT,
                SCOPE_SCHEDULER_RUN],
            "grokbot_default_scopes": sorted(
                subject_matrix["service:grokbot"]["scopes"]),
            "notification_payload_whitelist": sorted(NOTIFICATION_PAYLOAD_KEYS),
        },
        "x-route-digest": sha256(
            "|".join(sorted("%s %s %s %s" % (
                spec.method.upper(), spec.path, spec.operation_id,
                ",".join(spec.required_scopes))
                for spec in GATEWAY_OPERATIONS)).encode("utf-8")
        ).hexdigest(),
        "x-blocked": [
            "T2 Harness production authorization is not approved",
            "real Grok API credentials are not provisioned",
            "real QQ/Bilibili channel binding is not authorized",
            "V2.3 Orchestrator / database binding is out of scope for this mock",
        ],
    }
    return document


def dump_contract(document):
    """Canonical serialization used for the committed contract file."""
    return json.dumps(document, sort_keys=True, indent=2,
                      ensure_ascii=False) + "\n"


def write_contract(path=None, registry=None):
    target = Path(path) if path is not None else CONTRACT_PATH
    payload = dump_contract(build_document(registry))
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return target