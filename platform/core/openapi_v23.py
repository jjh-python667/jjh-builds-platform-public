"""Build the V2.3 OpenAPI document from the unchanged legacy contract."""
from copy import deepcopy


TEXT = {"type": "string"}
INTEGER = {"type": "integer"}
BOOL = {"type": "boolean"}
TIME = {"type": "number", "description": "Unix time in seconds"}


def ref(name):
    return {"$ref": "#/components/schemas/" + name}


def enum(*values):
    return {"type": "string", "enum": list(values)}


def array(items):
    return {"type": "array", "items": items}


def record(fields, required=None):
    return {"type": "object", "additionalProperties": False, "properties": fields,
            "required": list(fields) if required is None else required}


def content(schema):
    return {"content": {"application/json": {"schema": schema}}}


def operation(name, response, *, role="operator or reviewer", errors=(),
              success=(200,), body=None, optional_body=False, identifier=None, key=False):
    statuses = {400, 401, 403, 500, 503, *errors}
    if body:
        statuses |= {408, 413, 415}
    responses = {
        str(code): {"description": {200: "OK", 201: "Created", 204: "No eligible work"}[code],
                    **(content(response) if code != 204 else {})}
        for code in success
    }
    descriptions = {400: "Invalid request", 401: "Authentication required", 403: "Role denied",
                    404: "Resource unavailable", 408: "Request timeout", 409: "Conflict",
                    413: "Body too large", 415: "JSON required", 500: "Internal error",
                    503: "Storage unavailable"}
    responses.update({str(code): {"description": descriptions[code], **content(ref("Error"))}
                      for code in sorted(statuses)})
    result = {"operationId": name, "security": [{"localBearer": []}],
              "x-required-role": role, "responses": responses}
    if body:
        result["requestBody"] = {"required": not optional_body, **content(ref(body))}
    parameters = []
    if identifier:
        parameters.append({"in": "path", "name": "id", "required": True,
                           "schema": {"type": "string", "pattern": identifier}})
    if key:
        parameters.append({"in": "header", "name": "Idempotency-Key", "required": True,
                           "schema": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{8,128}$"}})
    if parameters:
        result["parameters"] = parameters
    return result


def extend(legacy):
    doc = deepcopy(legacy)
    doc["info"].update(version="2.3.0", description="Loopback synthetic workflows and legacy task API",
                       **{"x-jjh-release": "2.3.1"})
    capabilities = {"capabilities": array(enum("python.write", "python.review")),
                    "supported_task_types": array(enum("python"))}
    agent_input = {"name": {"type": "string", "minLength": 1, "maxLength": 80},
                   "provider": enum("mock"), "adapter_type": enum("mock"),
                   "status": enum("online", "offline", "disabled"),
                   "project_permissions": array(enum("demo")), **capabilities}
    states = ("queued", "awaiting_approval", "awaiting_reassignment", "running",
              "awaiting_review", "rework", "needs_reconciliation", "succeeded", "failed", "cancelled")
    nullable = {**TEXT, "nullable": True}
    workflow = {"task_id": TEXT, "title": TEXT, "project": enum("demo"),
                "state": enum(*states), "task_type": enum("python"),
                "cycle": INTEGER, "created_at": TIME, "updated_at": TIME,
                "revision": INTEGER, "approval_required": BOOL, "result": nullable, "error": nullable}
    doc["components"]["schemas"].update({
        "V23AgentCreate": record(agent_input, ["name", "capabilities"]),
        "V23AgentPatch": {**record(agent_input, []), "minProperties": 1},
        "V23Agent": record({**agent_input, "status": enum("online", "offline", "disabled", "busy"),
                            "agent_id": TEXT, "created_at": TIME, "updated_at": TIME}),
        "V23Capabilities": record({"agent_id": TEXT, **capabilities}),
        "V23WorkflowCreate": record({"title": {"type": "string", "minLength": 1, "maxLength": 120},
                                     "task_type": enum("python"), "approval_required": BOOL,
                                     "scenario": enum("standard", "failure_once")}, ["title"]),
        "V23Workflow": record(workflow),
        "V23WorkflowDetail": record({**workflow, "executions": array(ref("V23Execution")),
                                      "audit": array(ref("V23Event")),
                                      "handoffs": array(ref("V23Handoff")),
                                      "blocker": nullable}),
        "V23WorkflowSummary": record(dict.fromkeys(states, INTEGER)),
        "V23Execution": record({"id": TEXT, "task_id": TEXT, "agent_id": TEXT, "phase": enum("write", "review"),
                                "cycle": INTEGER, "attempt": INTEGER, "started_at": TIME, "deadline": TIME,
                                "state": enum("running", "succeeded", "changes_requested", "failed",
                                              "timed_out", "interrupted", "cancelled"),
                                "finished_at": {**TIME, "nullable": True}, "output": nullable, "error": nullable,
                                "duration_ms": {"type": "number", "nullable": True},
                                "attempt_id": TEXT, "generation": INTEGER, "lease_state": nullable}),
        "V23Handoff": record({"handoff_id": TEXT, "task_id": TEXT, "project": enum("demo"),
                              "source_agent": TEXT, "target_agent": TEXT, "reason": TEXT,
                              "phase": enum("write", "review"), "cycle": INTEGER,
                              "from_attempt": {**INTEGER, "nullable": True},
                              "to_attempt": {**INTEGER, "nullable": True},
                              "state": enum("recorded", "accepted", "rejected", "superseded"),
                              "detail": {"type": "object", "nullable": True},
                              "created_at": TIME, "accepted_at": {**TIME, "nullable": True}}),
        "V23Event": record({"id": INTEGER, "project": enum("demo"), "task_id": nullable,
                            "actor": TEXT, "event": TEXT, "detail": {"type": "object"}, "at": TIME}),
        "V23Approval": record({"approved": BOOL, "revision": {**INTEGER, "minimum": 1, "maximum": 2147483647}}),
        "V23Reassign": record({"agent_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,64}$"},
                               "reason": {"type": "string", "minLength": 1, "maxLength": 120}},
                              ["agent_id"]),
        "V23Reconciliation": record({"resolution": enum("applied", "not_applied")}),
        "V23Empty": record({}),
    })
    agent, task = ref("V23Agent"), ref("V23Workflow")
    agent_id, task_id = "^[A-Za-z0-9_-]{1,64}$", "^tsk_[0-9a-f]{16}$"
    doc["paths"].update({
        "/v1/agents": {
            "get": operation("v23Agents", array(agent)),
            "post": operation("v23Register", agent, body="V23AgentCreate", role="operator", success=(201,)),
        },
        "/v1/agents/{id}": {
            "get": operation("v23Agent", agent, identifier=agent_id, errors=(404,)),
            "patch": operation("v23UpdateAgent", agent, identifier=agent_id, errors=(404, 409),
                               role="operator", body="V23AgentPatch"),
        },
        "/v1/agents/{id}/disable": {
            "post": operation("v23DisableAgent", agent, identifier=agent_id, errors=(404, 409),
                              role="operator", body="V23Empty", optional_body=True),
        },
        "/v1/agents/{id}/capabilities": {
            "get": operation("v23Capabilities", ref("V23Capabilities"), identifier=agent_id, errors=(404,)),
        },
        "/v1/workflows": {
            "get": operation("v23Workflows", array(task)),
            "post": operation("v23Submit", task, body="V23WorkflowCreate", role="operator", key=True,
                              success=(200, 201), errors=(404, 409)),
        },
        "/v1/workflows/{id}": {
            "get": operation("v23Workflow", ref("V23WorkflowDetail"), identifier=task_id, errors=(404,)),
        },
        "/v1/workflows/{id}/approval": {
            "post": operation("v23Approve", task, body="V23Approval", identifier=task_id,
                              role="reviewer", errors=(404, 409)),
        },
        "/v1/workflows/{id}/cancel": {
            "post": operation("v23Cancel", ref("V23WorkflowDetail"), identifier=task_id,
                              role="operator", body="V23Empty", optional_body=True,
                              errors=(400, 404, 409)),
        },
        "/v1/workflows/{id}/reassign": {
            "post": operation("v23Reassign", ref("V23WorkflowDetail"), identifier=task_id,
                              role="operator", body="V23Reassign", errors=(400, 403, 404, 409)),
        },
        "/v1/workflows/{id}/reconciliation": {
            "post": operation("v23Reconcile", ref("V23WorkflowDetail"), identifier=task_id,
                              role="operator", body="V23Reconciliation",
                              errors=(400, 404, 409)),
        },
        "/v1/workflows/step": {
            "post": operation("v23Step", ref("V23WorkflowDetail"), role="operator", success=(200, 204),
                              body="V23Empty", optional_body=True),
        },
        "/v1/workflow-summary": {"get": operation("v23Summary", ref("V23WorkflowSummary"))},
        "/v1/workflow-audit": {"get": operation("v23Audit", array(ref("V23Event")))},
    })
    return doc
