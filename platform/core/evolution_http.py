"""HTTP contract for chronicle evidence, inspection and independent review."""
import re

from .service import APIError

PREFIX = "/v2/admin/evolution"
APPROVAL = re.compile(r"/approvals/((?:eva|wfa)_[0-9a-f]{32})")
JOB = re.compile(r"/jobs/(evj_[0-9a-f]{32})")
EVIDENCE = re.compile(r"/evidence/([a-z0-9-]{1,60})")


def _queued(job, payload=None):
    body = {**(payload or {}), "job": job}
    if job and job["status"] == "awaiting_approval":
        return 403, {**body, "ok": False, "status": "awaiting_approval", "error": "EVOLUTION_APPROVAL_REQUIRED",
                     "message": "系统写操作已进入独立审批队列。",
                     "approval_id": job["approval_id"], "approval_link": job["approval_link"]}
    return (202 if job and job["status"] in {"queued", "running"} else 200), body


def barrier_response(gateway, token, operation, intent):
    engine = getattr(gateway, "evolution", None)
    job = engine.block_write(token, operation, intent) if engine else None
    if job is None:
        return None
    return 403, {"ok": False, "error": job["result"]["reason"], "job": job,
                 "approval_id": job["approval_id"], "approval_link": job["approval_link"]}


def route(handler, gateway, token, path, query):
    method = handler.command
    tail = path[len(PREFIX):]
    engine = getattr(gateway, "evolution", None)
    if engine is None:
        gateway.authenticate(token)
        if tail == "/approvals" and method == "GET":
            return 200, {"enabled": False, "items": []}
        raise APIError(404, "EVOLUTION_NOT_ENABLED")

    if method == "GET":
        if tail == "/chronicle":
            return 200, engine.chronicle(token, query.get("limit", 30), query.get("before"))
        if tail == "/radar":
            return 200, engine.radar(token, query.get("limit", 12), query.get("before"))
        if tail == "/approvals":
            return 200, {"enabled": True, **engine.approvals(token)}
        matched = JOB.fullmatch(tail)
        if matched:
            return 200, engine.job(token, matched[1])
        matched = EVIDENCE.fullmatch(tail)
        if matched:
            return 200, engine.artifact(token, matched[1])
    if method == "POST":
        if tail == "/events":
            result = engine.ingest(token, handler._body())
            return (201 if result["recorded"] and not result["replayed"] else 200), result
        if tail == "/recompute":
            if handler._body(allow_empty=True):
                raise APIError(400, "INVALID_BODY")
            result = engine.recompute(token)
            status, body = _queued(result["job"], result)
            return (200 if status == 202 else status), body
        if tail == "/jobs":
            return _queued(engine.request_job(token, handler._body()))
        match = APPROVAL.fullmatch(tail)
        if match:
            return 200, {"job": engine.decide(token, match[1], handler._body())}
    raise APIError(404, "NOT_FOUND")
