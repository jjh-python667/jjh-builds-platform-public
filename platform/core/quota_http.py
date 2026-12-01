"""Loopback HTTP routes for the Unified Quota Router (/api/quota/*)."""

from __future__ import annotations

from threading import Lock
from typing import Any, Dict, Set

from .quota_router import QuotaRouter, _UNSET
from .service import APIError


_INIT_LOCK = Lock()

_READ_SUBJECTS: Set[str] = {
    "operator",
    "chatgpt-review",
    "codex-reviewer",
    "codex",
    "antigravity-candidate",
    "deepseek",
}
_REPORT_SUBJECTS: Set[str] = {
    "operator",
    "codex",
    "antigravity-candidate",
    "grokbot",
}
_REPORT_KEYS: Set[str] = {
    "slot_id",
    "stage",
    "remaining_pct",
    "reset_at",
    "cooldown_seconds",
    "rate_limited",
    "error",
    "recover_now",
    "manual",
    "reason",
    "source",
    "output_text",
    "exit_code",
}
_SELECT_KEYS: Set[str] = {
    "slot_type",
    "strategy",
    "exclude_slots",
    "record_activation",
}
_FAILOVER_KEYS: Set[str] = {
    "from_slot",
    "slot_type",
    "cooldown_seconds",
    "reset_at",
    "remaining_pct",
    "reason",
    "strategy",
}


def _check_loopback_and_csrf(handler, *, mutating: bool) -> None:
    from .v24_http import _host_ok

    bind_ip, _ = handler.server.server_address
    if bind_ip != "127.0.0.1" or handler.client_address[0] != "127.0.0.1":
        raise APIError(400, "INVALID_HOST")
    host_values = handler.headers.get_all("Host", [])
    if len(host_values) != 1 or not _host_ok(handler):
        raise APIError(400, "INVALID_HOST")
    if mutating:
        origins = handler.headers.get_all("Origin", [])
        if origins and origins != ["http://" + host_values[0]]:
            raise APIError(403, "FORBIDDEN")
        fetch_sites = handler.headers.get_all("Sec-Fetch-Site", [])
        if fetch_sites and fetch_sites not in (["same-origin"], ["none"]):
            raise APIError(403, "FORBIDDEN")


def _authenticate_caller(handler, *, mutating: bool) -> Dict[str, Any]:
    gw = getattr(handler.server, "platform_v24", None)
    if gw is not None:
        from .v24_http import _bearer

        token = _bearer(handler)
        subj = gw.authenticate(token)
        sid = subj["subject_id"]
        scopes = subj.get("scopes") or set()
        if not mutating:
            if "admin.read" not in scopes and sid not in _READ_SUBJECTS:
                raise APIError(403, "FORBIDDEN")
        else:
            if "admin.write" not in scopes and sid not in _REPORT_SUBJECTS:
                raise APIError(403, "FORBIDDEN")
        return {"subject_id": sid, "is_operator": sid == "operator" or "admin.write" in scopes}

    allowed = ("operator",) if mutating else ("operator", "reviewer")
    actor = handler._identity(allowed)
    return {"subject_id": actor, "is_operator": actor == "local:operator"}


def _get_router(server) -> QuotaRouter:
    existing = getattr(server, "quota_router", None)
    if existing is not None:
        return existing
    with _INIT_LOCK:
        existing = getattr(server, "quota_router", None)
        if existing is None:
            fallback_dir = server.platform.engine.root / "quota_runtime"
            existing = QuotaRouter(
                runtime_dir=fallback_dir,
                fleet_getter=lambda: getattr(server, "fleet", None),
            )
            server.quota_router = existing
        return existing


def _require_bool(body: Dict[str, Any], key: str, default: bool = False) -> bool:
    val = body.get(key, default)
    if not isinstance(val, bool):
        raise APIError(400, "INVALID_QUOTA_FIELD", detail=f"{key} must be a boolean")
    return val


def route(handler):
    """Dispatch /api/quota/* HTTP requests."""
    method = handler.command
    clean_path = handler.path.split("?", 1)[0]
    mutating = method != "GET"

    _check_loopback_and_csrf(handler, mutating=mutating)
    caller = _authenticate_caller(handler, mutating=mutating)
    router = _get_router(handler.server)

    try:
        if (method, clean_path) == ("GET", "/api/quota/status"):
            return 200, router.status()

        if (method, clean_path) == ("POST", "/api/quota/report"):
            body = handler._body()
            unknown = set(body) - _REPORT_KEYS
            if unknown or "slot_id" not in body:
                raise APIError(400, "INVALID_QUOTA_REPORT")
            manual = _require_bool(body, "manual", False)
            recover_now = _require_bool(body, "recover_now", False)
            if (manual or recover_now) and not caller["is_operator"]:
                raise APIError(403, "FORBIDDEN")
            if "output_text" in body and body["output_text"] is not None:
                if not isinstance(body["output_text"], str):
                    raise APIError(400, "INVALID_QUOTA_FIELD", detail="output_text must be a string")
                exit_code = body.get("exit_code", 0)
                if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                    raise APIError(400, "INVALID_QUOTA_FIELD", detail="exit_code must be an integer")
                return 200, router.ingest_cli_output(
                    body["slot_id"],
                    body["output_text"],
                    exit_code=exit_code,
                    source=str(body.get("source") or caller["subject_id"]),
                )

            reset_arg = body["reset_at"] if "reset_at" in body else _UNSET
            return 200, router.report(
                body["slot_id"],
                stage=body.get("stage"),
                remaining_pct=body.get("remaining_pct"),
                reset_at=reset_arg,
                cooldown_seconds=body.get("cooldown_seconds"),
                rate_limited=_require_bool(body, "rate_limited", False),
                error=_require_bool(body, "error", False),
                recover_now=recover_now,
                manual=manual,
                reason=str(body.get("reason") or ""),
                source=str(body.get("source") or caller["subject_id"]),
            )

        if (method, clean_path) == ("POST", "/api/quota/select"):
            body = handler._body(allow_empty=True)
            if set(body) - _SELECT_KEYS:
                raise APIError(400, "INVALID_QUOTA_SELECT")
            record_act = _require_bool(body, "record_activation", False)
            if record_act and not caller["is_operator"] and caller["subject_id"] not in _REPORT_SUBJECTS:
                raise APIError(403, "FORBIDDEN")
            exclude = body.get("exclude_slots") or ()
            if not isinstance(exclude, list):
                if exclude != ():
                    raise APIError(400, "INVALID_QUOTA_SELECT")
            selected = router.select_best_slot(
                str(body.get("slot_type") or "codex"),
                strategy=str(body.get("strategy") or "hybrid"),
                exclude_slots=exclude,
                record_activation=record_act,
            )
            return 200, {
                "selected_slot": selected,
                "available": selected is not None,
            }

        if (method, clean_path) == ("POST", "/api/quota/failover"):
            body = handler._body(allow_empty=True)
            if set(body) - _FAILOVER_KEYS:
                raise APIError(400, "INVALID_QUOTA_FAILOVER")
            return 200, router.failover(
                body.get("from_slot"),
                slot_type=body.get("slot_type"),
                cooldown_seconds=body.get("cooldown_seconds"),
                reset_at=body.get("reset_at"),
                remaining_pct=body.get("remaining_pct"),
                reason=str(body.get("reason") or "MANUAL_FAILOVER"),
                strategy=str(body.get("strategy") or "hybrid"),
                source=caller["subject_id"],
            )
    except APIError:
        raise
    except ValueError as exc:
        raise APIError(400, "QUOTA_REQUEST_INVALID", detail=str(exc)[:160]) from None
    except TimeoutError:
        raise APIError(503, "QUOTA_STATE_BUSY") from None
    except OSError:
        raise APIError(503, "QUOTA_UNAVAILABLE") from None

    raise APIError(404, "NOT_FOUND")
