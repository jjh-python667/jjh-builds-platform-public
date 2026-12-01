"""Operator-only loopback HTTP routes for Line 2 Autonomous Warming & Pro Business Dispatch (/api/studio/autonomy/*)."""

from __future__ import annotations

import re
from threading import Lock
from urllib.parse import parse_qs, urlsplit

from .ai_ecosystem import _open_verified
from .autonomy_engine import AutonomyEngine
from .quota_http import _check_loopback_and_csrf
from .service import APIError
from .studio_memory import BgeM3Embedder, local_hash_embed
from .studio_security import (
    authorize_tenant_scope,
    contains_sensitive_content,
    has_global_ops_access,
    screen_and_whitelist_dict,
)
from .studio_storage import STUDIO_ROOT
from .v24_http import _bearer


_INIT_LOCK = Lock()

AUTONOMY_ACCOUNT_PATH = re.compile(
    r"/autonomy/accounts/([A-Za-z0-9_.-]{2,48})(?:/(toggle|resolve|launch|probe|observation))?"
)
AUTONOMY_TASK_PATH = re.compile(r"/autonomy/tasks/(btk_[a-f0-9]{16})(?:/(resume|reconcile))?")

ACCOUNT_VIEW_FIELDS = frozenset({
    "account_id", "workspace_id", "label", "profile_id", "proxy_masked", "proxy_ready",
    "managed_locked", "login_verified", "needs_human", "human_reason", "tier", "tier_label",
    "pro_capable", "remaining_quota_pct", "pool", "status_label", "health_pct", "updated_at",
})
SUMMARY_VIEW_FIELDS = frozenset({
    "total_accounts", "managed_count", "business_count", "warming_count", "cooling_count",
    "attention_count", "paused_count", "capsule_text", "capsule_tone", "recent_task_count",
    "recent_migrations", "executor_configured", "executor_status_label",
})
TASK_VIEW_FIELDS = frozenset({
    "task_id", "workspace_id", "owner_account_id", "title", "task_type", "pro_required",
    "estimated_minutes", "input_context", "steps", "completed_steps", "next_step_index",
    "progress_pct", "completed_count", "total_steps", "state", "initial_account_id",
    "initial_account_label", "current_account_id", "current_account_label", "migration_trail",
    "migration_count", "deliverable", "quiet_footnote", "last_note", "lease", "reconciliation",
    "created_at", "updated_at",
})
LAUNCH_VIEW_FIELDS = frozenset({
    "launched", "mode", "account_id", "profile_id", "proxy_masked", "proxy_ready",
    "entry_url", "detail", "pid",
})


def _fields(body, expected, *, optional=()):
    keys = set(body)
    allowed = expected | set(optional)
    if not expected <= keys or not keys <= allowed:
        raise APIError(400, "STUDIO_INVALID_REQUEST")


def _safe_text(value, limit, *, optional=False, forbidden=()):
    if not isinstance(value, str):
        raise APIError(400, "STUDIO_INVALID_TEXT")
    value = value.strip()
    if (
        (not optional and not value)
        or len(value) > limit
        or any(not ch.isprintable() and ch not in "\t\r\n" for ch in value)
    ):
        raise APIError(400, "STUDIO_INVALID_TEXT")
    if contains_sensitive_content(value, forbidden=forbidden):
        raise APIError(400, "STUDIO_SECRET_DETECTED")
    return value


def _screen_outbound(payload, *, allowed_fields=None, forbidden=()):
    """Unified outbound secret screening + field whitelist for every autonomy HTTP response."""
    if isinstance(payload, dict) and allowed_fields is not None:
        return screen_and_whitelist_dict(payload, allowed_fields=allowed_fields, forbidden=forbidden)
    if contains_sensitive_content(payload, forbidden=forbidden):
        raise APIError(502, "STUDIO_SECRET_DETECTED")
    return payload


def get_autonomy(server) -> AutonomyEngine:
    """Return the server-bound AutonomyEngine, initializing lazily inside the Studio E-drive data root."""
    existing = getattr(server, "autonomy", None)
    if existing is not None:
        return existing
    with _INIT_LOCK:
        existing = getattr(server, "autonomy", None)
        if existing is not None:
            return existing
        studio = getattr(server, "studio", None)
        managed_open = None
        if studio is not None:
            root = studio.workspace.root
            models = getattr(studio, "models", None)
            open_req = getattr(models, "_open", _open_verified)
            if open_req is _open_verified and getattr(studio, "local_models", None) is not None:
                managed_open = studio.local_models.open
            mem = getattr(studio, "memory", None)
            embedder = getattr(mem, "embedder", None)
            if embedder is None:
                embedder = (
                    BgeM3Embedder(embed_fn=local_hash_embed)
                    if open_req is not _open_verified
                    else BgeM3Embedder()
                )
        else:
            root = STUDIO_ROOT
            open_req = _open_verified
            embedder = BgeM3Embedder()
        # Hard proxy boundary: do NOT wire user-space Codex CLI into multi-account Autonomy!
        engine = AutonomyEngine(
            root,
            embedder=embedder,
            open_request=managed_open or open_req,
            enable_local_llm=True if managed_open is not None else None,
        )
        server.autonomy = engine
        return engine


def _vault_secrets(server) -> tuple[str, ...]:
    studio = getattr(server, "studio", None)
    models = getattr(studio, "models", None) if studio is not None else None
    vault = getattr(models, "vault", None) if models is not None else None
    if vault is None:
        return ()
    try:
        return tuple(vault.read().values())
    except Exception:
        return ()


def _authorize_autonomy_scope(handler, server, token: str, auth: dict, *, body: dict | None = None) -> tuple[str, str]:
    """Derive strict (workspace_id, owner_account_id) exclusively from principal & explicit grants."""
    qs = parse_qs(urlsplit(handler.path).query, keep_blank_values=False)
    if "owner_account_id" in qs or "account_id" in qs:
        raise APIError(403, "FORBIDDEN")
    if isinstance(body, dict) and "owner_account_id" in body:
        raise APIError(403, "FORBIDDEN")
    req_ws = None
    if isinstance(body, dict) and "workspace_id" in body:
        req_ws = body.get("workspace_id")
    elif "workspace_id" in qs:
        req_ws = qs["workspace_id"][0]
    # Note: body may legitimately carry managed `account_id` on POST /autonomy/accounts,
    # so we already rejected `owner_account_id` above and pass body=None to authorize_tenant_scope.
    return authorize_tenant_scope(server, token, auth, requested_workspace=req_ws, body=None)


def route(handler, clean_path: str):
    """Handle /api/studio/autonomy/* with strict loopback, CSRF Origin, and compound (workspace_id, account_id) auth."""
    method = handler.command
    mutating = method != "GET"
    _check_loopback_and_csrf(handler, mutating=mutating)
    if mutating and handler.headers.get_all("Origin", []) != ["http://" + handler.headers["Host"]]:
        raise APIError(403, "FORBIDDEN")

    token = _bearer(handler)
    server = handler.server
    auth = server.platform_v24.authenticate(token)
    if auth["subject_id"] != "operator":
        raise APIError(403, "FORBIDDEN")

    autonomy = get_autonomy(server)
    path = clean_path.removeprefix("/api/studio")
    forbidden = (token, *_vault_secrets(server))

    if method == "GET":
        qs = parse_qs(urlsplit(handler.path).query, keep_blank_values=False)
        if path == "/autonomy/diagnostics/global":
            if not has_global_ops_access(auth):
                raise APIError(403, "FORBIDDEN")
            diag = autonomy.diagnostics_view(include_global=True, server=server)
            return 200, _screen_outbound({"global_ops": diag["global_ops"]}, forbidden=forbidden)

        ws, owner = _authorize_autonomy_scope(handler, server, token, auth)
        if path == "/autonomy/summary":
            return 200, _screen_outbound(
                autonomy.summary_view(workspace_id=ws, owner_account_id=owner, server=server),
                allowed_fields=SUMMARY_VIEW_FIELDS,
                forbidden=forbidden,
            )
        if path == "/autonomy/accounts":
            items = [
                _screen_outbound(row, allowed_fields=ACCOUNT_VIEW_FIELDS, forbidden=forbidden)
                for row in autonomy.accounts_view(workspace_id=ws, owner_account_id=owner, server=server)
            ]
            return 200, {"items": items}
        if path == "/autonomy/tasks":
            items = [
                _screen_outbound(row, allowed_fields=TASK_VIEW_FIELDS, forbidden=forbidden)
                for row in autonomy.tasks.list_tasks(workspace_id=ws, owner_account_id=owner, limit=25)
            ]
            return 200, {"items": items}
        if path == "/autonomy/diagnostics":
            wants_global = qs.get("include_global", ["0"])[0] in ("1", "true")
            if wants_global and not has_global_ops_access(auth):
                raise APIError(403, "FORBIDDEN")
            diag = autonomy.diagnostics_view(
                workspace_id=ws,
                owner_account_id=owner,
                include_global=has_global_ops_access(auth),
                server=server,
            )
            return 200, _screen_outbound(diag, forbidden=forbidden)
        task_match = AUTONOMY_TASK_PATH.fullmatch(path)
        if task_match and not task_match[2]:
            task = autonomy.tasks.require_task_for_scope(
                task_match[1], workspace_id=ws, owner_account_id=owner
            )
            return 200, _screen_outbound(task, allowed_fields=TASK_VIEW_FIELDS, forbidden=forbidden)
        raise APIError(404, "NOT_FOUND")

    if method != "POST":
        raise APIError(404, "NOT_FOUND")

    body = handler._body(allow_empty=True)
    ws, owner = _authorize_autonomy_scope(handler, server, token, auth, body=body)

    if path == "/autonomy/accounts":
        _fields(
            body,
            {"label", "profile_id", "proxy_endpoint"},
            optional={
                "account_id", "workspace_id", "entitlement_tier", "remaining_quota_pct",
                "proxy_required", "login_verified", "managed_locked", "timezone",
                "slot_ref", "vm_id", "maturity_score",
            },
        )
        label = _safe_text(body["label"], 48, forbidden=forbidden)
        profile_id = _safe_text(body["profile_id"], 64, forbidden=forbidden)
        proxy_raw = _safe_text(body["proxy_endpoint"], 256, optional=False, forbidden=forbidden)
        for bool_key in ("proxy_required", "login_verified", "managed_locked"):
            if bool_key in body and type(body[bool_key]) is not bool:
                raise APIError(400, "AUTONOMY_INVALID_FIELD")
        created = autonomy.register_account(
            label=label,
            profile_id=profile_id,
            proxy_endpoint_raw=proxy_raw,
            account_id=body.get("account_id"),
            workspace_id=ws,
            owner_account_id=owner,
            entitlement_tier=str(body.get("entitlement_tier", "pro")),
            remaining_quota_pct=float(body.get("remaining_quota_pct", 100.0)),
            proxy_required=bool(body.get("proxy_required", True)),
            login_verified=bool(body.get("login_verified", True)),
            managed_locked=bool(body.get("managed_locked", True)),
            timezone_name=str(body.get("timezone", "America/Los_Angeles")),
            slot_ref=str(body.get("slot_ref", "")),
            vm_id=str(body.get("vm_id", "")),
            maturity_score=float(body.get("maturity_score", 65.0)),
        )
        return 201, _screen_outbound(created, allowed_fields=ACCOUNT_VIEW_FIELDS, forbidden=forbidden)

    acct_match = AUTONOMY_ACCOUNT_PATH.fullmatch(path)
    if acct_match and acct_match[2]:
        acct_id, action = acct_match[1], acct_match[2]
        if action == "toggle":
            _fields(body, {"locked"}, optional={"workspace_id"})
            if type(body["locked"]) is not bool:
                raise APIError(400, "AUTONOMY_INVALID_FIELD")
            return 200, _screen_outbound(
                autonomy.toggle_managed(acct_id, locked=body["locked"], workspace_id=ws, owner_account_id=owner),
                allowed_fields=ACCOUNT_VIEW_FIELDS,
                forbidden=forbidden,
            )
        if action == "resolve":
            _fields(body, set(), optional={"workspace_id", "entitlement_tier", "remaining_quota_pct", "restore_proxy"})
            if "restore_proxy" in body and type(body["restore_proxy"]) is not bool:
                raise APIError(400, "AUTONOMY_INVALID_FIELD")
            return 200, _screen_outbound(
                autonomy.confirm_human_resolved(
                    acct_id,
                    entitlement_tier=body.get("entitlement_tier"),
                    remaining_quota_pct=body.get("remaining_quota_pct"),
                    restore_proxy=bool(body.get("restore_proxy", True)),
                    workspace_id=ws,
                    owner_account_id=owner,
                ),
                allowed_fields=ACCOUNT_VIEW_FIELDS,
                forbidden=forbidden,
            )
        if action == "launch":
            _fields(body, set(), optional={"workspace_id"})
            return 200, _screen_outbound(
                autonomy.launch_isolated_environment(
                    acct_id, server=server, token=token, workspace_id=ws, owner_account_id=owner
                ),
                allowed_fields=LAUNCH_VIEW_FIELDS,
                forbidden=forbidden,
            )
        if action == "probe":
            _fields(
                body,
                set(),
                optional={
                    "workspace_id", "entitlement_tier", "remaining_quota_pct",
                    "proxy_reachable", "latency_ms", "live_tcp_probe", "probe_receipt_id",
                },
            )
            return 200, _screen_outbound(
                autonomy.probe_account(
                    acct_id,
                    entitlement_tier=body.get("entitlement_tier"),
                    remaining_quota_pct=body.get("remaining_quota_pct"),
                    proxy_reachable=body.get("proxy_reachable"),
                    latency_ms=body.get("latency_ms"),
                    live_tcp_probe=bool(body.get("live_tcp_probe", False)),
                    probe_receipt_id=str(body.get("probe_receipt_id") or ""),
                    workspace_id=ws,
                    owner_account_id=owner,
                    server=server,
                ),
                allowed_fields=ACCOUNT_VIEW_FIELDS,
                forbidden=forbidden,
            )
        if action == "observation":
            _fields(
                body,
                set(),
                optional={
                    "workspace_id", "latency_ms", "rate_limited", "challenge", "layout_drift",
                    "error", "proxy_error", "clean_response", "idle_duration_s",
                    "interaction_depth", "dom_summary", "error_hint", "screenshot_b64",
                    "page_url_path", "receipt_id",
                },
            )
            obs = {k: v for k, v in body.items() if k != "workspace_id"}
            if contains_sensitive_content(obs, forbidden=forbidden):
                raise APIError(400, "STUDIO_SECRET_DETECTED")
            res = autonomy.ingest_anomaly_observation(
                acct_id, obs, workspace_id=ws, owner_account_id=owner, server=server
            )
            return 200, _screen_outbound(res, forbidden=forbidden)

    if path == "/autonomy/tasks":
        _fields(
            body,
            {"title", "input_context"},
            optional={"workspace_id", "task_type", "pro_required", "estimated_minutes", "steps"},
        )
        title = _safe_text(body["title"], 80, forbidden=forbidden)
        input_context = _safe_text(body["input_context"], 2400, forbidden=forbidden)
        if "pro_required" in body and type(body["pro_required"]) is not bool:
            raise APIError(400, "AUTONOMY_INVALID_FIELD")
        steps = body.get("steps")
        if steps is not None and (not isinstance(steps, list) or not all(isinstance(s, str) for s in steps)):
            raise APIError(400, "AUTONOMY_INVALID_FIELD")
        receipt = autonomy.submit_and_run_business_task(
            title=title,
            input_context=input_context,
            workspace_id=ws,
            owner_account_id=owner,
            task_type=str(body.get("task_type", "pro_coding")),
            pro_required=bool(body.get("pro_required", True)),
            estimated_minutes=float(body.get("estimated_minutes", 6.0)),
            steps=steps,
            server=server,
            forbidden=forbidden,
        )
        return 201, _screen_outbound(receipt, allowed_fields=TASK_VIEW_FIELDS, forbidden=forbidden)

    task_match = AUTONOMY_TASK_PATH.fullmatch(path)
    if task_match and task_match[2] == "resume":
        _fields(body, set(), optional={"workspace_id"})
        res = autonomy.run_task(task_match[1], workspace_id=ws, owner_account_id=owner, server=server)
        return 200, _screen_outbound(res, allowed_fields=TASK_VIEW_FIELDS, forbidden=forbidden)
    if task_match and task_match[2] == "reconcile":
        _fields(
            body,
            {"step_index", "idempotency_key", "committed"},
            optional={"workspace_id", "output_snapshot", "upstream_receipt_id", "expected_output_sha256", "latency_ms"},
        )
        if type(body["committed"]) is not bool or type(body["step_index"]) is not int:
            raise APIError(400, "AUTONOMY_INVALID_FIELD")
        autonomy.tasks.require_task_for_scope(task_match[1], workspace_id=ws, owner_account_id=owner)
        out_snap = _safe_text(body.get("output_snapshot", ""), 65536, optional=True, forbidden=forbidden)
        res = autonomy.tasks.reconcile_step(
            task_match[1],
            step_index=body["step_index"],
            idempotency_key=str(body["idempotency_key"]),
            committed=body["committed"],
            output_snapshot=out_snap,
            upstream_receipt_id=_safe_text(body.get("upstream_receipt_id", ""), 128, optional=True, forbidden=forbidden),
            expected_output_sha256=str(body.get("expected_output_sha256") or ""),
            latency_ms=float(body.get("latency_ms") or 0.0),
            forbidden=forbidden,
        )
        return 200, _screen_outbound(res, allowed_fields=TASK_VIEW_FIELDS, forbidden=forbidden)

    if path == "/autonomy/tick":
        _fields(body, set(), optional={"workspace_id", "force_warming"})
        if "force_warming" in body and type(body["force_warming"]) is not bool:
            raise APIError(400, "AUTONOMY_INVALID_FIELD")
        res = autonomy.tick(
            server=server,
            force_warming=bool(body.get("force_warming", False)),
            workspace_id=ws,
            owner_account_id=owner,
        )
        return 200, _screen_outbound(res, forbidden=forbidden)

    if path == "/autonomy/drill/failover":
        _fields(body, set(), optional={"workspace_id", "fault_type"})
        res = autonomy.run_isolated_drill(
            fault_type=str(body.get("fault_type") or "rate_limit_429"),
            workspace_id=ws,
        )
        return 200, _screen_outbound(res, forbidden=forbidden)

    raise APIError(404, "NOT_FOUND")
