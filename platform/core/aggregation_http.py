"""Loopback aggregation surface. Mutations require the existing operator scope."""
import re

from .evolution_http import _queued
from .providers import SLOTS
from .service import APIError
from .v24_http import _bearer, _host_ok

PUBLIC = {"/models", "/api/aggregation/overview", "/api/system/readiness", "/api/evolution/status"}
WRITES = {"/api/aggregation/probe", "/api/aggregation/grokbot/ping", "/api/notifications/test",
          "/api/ops/chaos-dryrun", "/api/evolution/cycle", "/api/evolution/ascend"}
TOGGLE = re.compile(r"/api/aggregation/slot/([a-z0-9_]+)/toggle")


def matches(path):
    return path in PUBLIC or path in WRITES or bool(TOGGLE.fullmatch(path))


def route(handler, path):
    srv = handler.server
    aggregation, evolver, adapters = srv.aggregation, srv.autonomous, srv.aggregation_probes
    if not _host_ok(handler):
        raise APIError(400, "INVALID_HOST")
    origins = handler.headers.get_all("Origin", [])
    if origins and origins != ["http://" + handler.headers["Host"]]:
        raise APIError(403, "FORBIDDEN")
    if handler.command == "GET":
        if path == "/models":
            return 200, aggregation.models()
        if path == "/api/aggregation/overview":
            return 200, aggregation.overview()
        if path == "/api/evolution/status":
            return 200, evolver.view()
        if path == "/api/system/readiness":
            return 200, {**adapters.readiness(aggregation.overview()["slots"]),
                         "notification_test": None,
                         "mobile_approval": srv.platform_v24.evolution.push.state,
                         "supervisor": srv.supervisor_ready()}
    if handler.command != "POST" or path in PUBLIC:
        raise APIError(404, "NOT_FOUND")
    evolution = srv.platform_v24.evolution
    actor = evolution._operator(_bearer(handler))
    body = handler._body(allow_empty=True)
    if path == "/api/aggregation/probe":
        ids = body.get("slots", list(SLOTS))
        if set(body) - {"slots"} or not isinstance(ids, list) or not 1 <= len(ids) <= len(SLOTS) or any(
                not isinstance(key, str) or key not in SLOTS for key in ids):
            raise APIError(400, "INVALID_SLOTS")
        return 202, {"queued": aggregation.refresh(ids, force=True), "snapshot": aggregation.overview()}
    if match := TOGGLE.fullmatch(path):
        key = match[1]
        if key not in SLOTS:
            raise APIError(404, "NOT_FOUND")
        if key == "vm_fleet" or key in aggregation.hard_disabled:
            raise APIError(403, "PROTECTED_MONITOR")
        if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
            raise APIError(400, "INVALID_SLOT_STATE")
        with evolution.gw.transaction() as db:
            states = evolution._state(db, "aggregation_disabled") or []
            disabled = set(states)
            if body["enabled"]:
                disabled.discard(key)
            else:
                disabled.add(key)
            evolution._save_state(db, "aggregation_disabled", sorted(disabled))
            return 200, aggregation.toggle(key, body["enabled"])
    if body:
        raise APIError(400, "INVALID_BODY")
    if path == "/api/aggregation/grokbot/ping":
        return 202, {"queued": aggregation.refresh(("grokbot",), force=True)}
    if path == "/api/notifications/test":
        return 410, {"error": "NTFY_RETIRED"}
    if path == "/api/ops/chaos-dryrun":
        return 202, {"queued": evolver.submit("chaos"), "phase": evolver.view()["phase"]}
    if path == "/api/evolution/cycle":
        return 202, {"queued": evolver.submit("cycle"), "phase": evolver.view()["phase"]}
    if path == "/api/evolution/ascend":
        if evolver.view()["era"] > 1:
            return 200, evolver.view()
        job = evolver.maybe_request_era(actor)
        if job is None:
            raise APIError(409, "ERA_ASCENSION_EVIDENCE_PENDING")
        evolution._wake.set()
        return _queued(job)
    raise APIError(404, "NOT_FOUND")
