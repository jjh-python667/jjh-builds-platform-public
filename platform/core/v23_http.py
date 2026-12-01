"""HTTP routes for the opt-in V2.3 local prototype."""
from pathlib import Path
import re

from .service import ACTOR, APIError


AGENT = re.compile(r"/v1/agents/([A-Za-z0-9_-]{1,64})(?:/(disable|capabilities))?")
WORKFLOW = re.compile(
    r"/v1/workflows/(tsk_[0-9a-f]{16})(?:/(approval|cancel|reassign|reconciliation))?")
AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"),
          "/console.css": ("console.css", "text/css; charset=utf-8"),
          "/console.js": ("console.js", "text/javascript; charset=utf-8")}
ROOT = Path(__file__).parent / "web"


def route(handler, key_pattern):
    method, path = handler.command, handler.path
    api = handler.server.orchestrator
    if not re.fullmatch(r"(127\.0\.0\.1|localhost)(?::[0-9]+)?", handler.headers.get("Host", "")):
        raise APIError(400, "INVALID_HOST")
    if method == "GET" and path in STATIC:
        name, mime = STATIC[path]
        return 200, ((ROOT / name).read_bytes(), mime)
    agent, workflow = AGENT.fullmatch(path), WORKFLOW.fullmatch(path)
    approval = method == "POST" and workflow and workflow[2] == "approval"
    allowed = ("operator", "reviewer") if method == "GET" else ("reviewer",) if approval else ("operator",)
    marker = ACTOR.set(handler._identity(allowed))
    try:
        if method != "GET":
            api.ensure_writable()
        if path == "/v1/agents" or agent:
            data = (handler._body(allow_empty=bool(agent and agent[2] == "disable"))
                    if method in ("POST", "PATCH") else None)
            with api.transaction() as conn:
                registry = api.agents
                if path == "/v1/agents":
                    if method == "GET":
                        return 200, registry.list(conn)
                    if method == "POST":
                        return 201, registry.create(conn, data)
                if agent:
                    agent_id, action = agent.groups()
                    if method == "GET":
                        info = registry.get(conn, agent_id)
                        if action == "capabilities":
                            return 200, {key: info[key] for key in
                                         ("agent_id", "capabilities", "supported_task_types")}
                        if action is None:
                            return 200, info
                    if method == "PATCH" and action is None:
                        return 200, registry.update(conn, agent_id, data)
                    if method == "POST" and action == "disable":
                        if data:
                            raise APIError(400, "INVALID_AGENT")
                        return 200, registry.update(conn, agent_id, {"status": "disabled"})
        if path == "/v1/workflows":
            if method == "GET":
                return 200, api.listing()
            if method == "POST":
                keys = handler.headers.get_all("Idempotency-Key", [])
                if len(keys) != 1 or not key_pattern.fullmatch(keys[0]):
                    raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
                result, replay = api.create(keys[0], handler._body())
                return (200 if replay else 201), result
        if method == "POST" and path == "/v1/workflows/step":
            if handler._body(allow_empty=True):
                raise APIError(400, "INVALID_STEP")
            result = api.step()
            return (204, None) if result is None else (200, result)
        if workflow:
            task_id, action = workflow.groups()
            if method == "GET" and action is None:
                return 200, api.detail(task_id)
            if approval:
                data = handler._body()
                if (set(data) != {"approved", "revision"} or type(data["approved"]) is not bool
                        or type(data["revision"]) is not int or not 1 <= data["revision"] <= 2**31 - 1):
                    raise APIError(400, "INVALID_APPROVAL")
                return 200, api.approve(task_id, data["approved"], data["revision"])
            if method == "POST" and action == "cancel":
                if handler._body(allow_empty=True):
                    raise APIError(400, "INVALID_CANCEL")
                return 200, api.cancel(task_id)
            if method == "POST" and action == "reassign":
                data = handler._body()
                if (set(data) - {"agent_id", "reason"}
                        or not isinstance(data.get("agent_id"), str)
                        or not AGENT_ID.fullmatch(data["agent_id"])
                        or ("reason" in data and (not isinstance(data["reason"], str)
                            or not 1 <= len(data["reason"].strip()) <= 120))):
                    raise APIError(400, "INVALID_REASSIGNMENT")
                return 200, api.reassign(task_id, data["agent_id"], data.get("reason"))
            if method == "POST" and action == "reconciliation":
                data = handler._body()
                if (set(data) != {"resolution"}
                        or data["resolution"] not in ("applied", "not_applied")):
                    raise APIError(400, "INVALID_RECONCILIATION")
                return 200, api.resolve_reconciliation(task_id, data["resolution"])
        if path == "/v1/workflow-summary" and method == "GET":
            return 200, api.summary()
        if path == "/v1/workflow-audit" and method == "GET":
            return 200, api.audit()
        raise APIError(404, "NOT_FOUND")
    finally:
        ACTOR.reset(marker)
