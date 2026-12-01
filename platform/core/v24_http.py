"""HTTP routes for the V2.4 unified gateway, dashboard, V4.0 Antigravity M1,
M2 JJH Browser, and M3 ClaudeCage execution plane."""
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl

from .codex_dual_open import guest_setup
from .ai_workbench import AI_ECO_METHODS
from .service import APIError


TASK = re.compile(r"/v2/tasks/(tsk_[0-9a-f]{16})(?:/(result|summary|cancel|approval|trigger|reconciliation))?")
ATTEMPT = re.compile(r"/v2/execution/([0-9a-f]{32})/(finish|renew|effect)")
HANDOFF = re.compile(r"/v2/handoffs/(hnd_[0-9a-f]{32})/(accept|reject)")
NOTIFICATION = re.compile(r"/v2/notifications/(ntf_[0-9a-f]{32})/ack")
PROJECT = re.compile(r"/v2/projects(?:/([a-z0-9][a-z0-9-]{1,31}))?")
MEMBER = re.compile(r"/v2/projects/([a-z0-9][a-z0-9-]{1,31})/members(?:/([a-z0-9][a-z0-9-]{1,63}))?")
ADMIN_AGENT_STATUS = re.compile(r"/v2/admin/agents/([A-Za-z0-9_-]{1,64})/status")
ADMIN_AGENT_DETAIL = re.compile(r"/v2/admin/agents/([A-Za-z0-9_-]{1,64})")
ADMIN_PROJECT_STATS = re.compile(r"/v2/admin/projects/([a-z0-9][a-z0-9-]{1,31})/stats")
ADMIN_MODEL_STATUS = re.compile(r"/v2/admin/models/([A-Za-z0-9_-]{1,64})/status")
ADMIN_MODEL_PRIORITY = re.compile(r"/v2/admin/models/([A-Za-z0-9_-]{1,64})/priority")
INGRESS = re.compile(r"/v2/ingress/(qq|bilibili|api)")
ALERT_ACK = re.compile(r"/v2/admin/alerts/(\d+)/ack")
SEND_CONFIRM = re.compile(r"/v2/admin/sends/(\d+)/confirm")
AGY_EVIDENCE = re.compile(r"/v2/admin/antigravity/evidence/([0-9a-f]{32})")
AGY_RECONCILE = re.compile(r"/v2/admin/antigravity/reconcile/([0-9a-f]{32})")
AGY_ACCEPT = re.compile(r"/v2/admin/antigravity/accept/(tsk_[0-9a-f]{16})")
AGY_REVIEW = re.compile(r"/v2/admin/antigravity/review/(tsk_[0-9a-f]{16})")
AGY_DECISION = re.compile(
    r"/v2/admin/antigravity/tasks/(tsk_[0-9a-f]{16})/decisions(?:/([0-9a-f]{32})(/select)?)?"
)
AGY_TASK_ACTION = re.compile(
    r"/v2/admin/antigravity/tasks/(tsk_[0-9a-f]{16})/(execute|claim|deliver|deepseek|review-packet|timeline|timeline/note|timeline/export|transcript/import)"
)
BROWSER_PROFILE = re.compile(r"/v2/admin/browser/profiles/([0-9a-f]{32})(?:/(launch|close|focus|template))?")
BROWSER_TEMPLATE_INST = re.compile(r"/v2/admin/browser/templates/(btpl_[0-9a-f]{20})/instantiate")
CAGE_WS_ACTION = re.compile(r"/v2/admin/cage/workspaces/(cws_[0-9a-f]{20})(?:/(start|stop|cleanup))?")

ADMIN = {
    "/v2/admin/overview": "overview",
    "/v2/admin/tasks": "admin_tasks",
    "/v2/admin/executions": "admin_executions",
    "/v2/admin/approvals": "admin_approvals",
    "/v2/admin/models": "admin_models",
    "/v2/admin/costs": "admin_cost",
    "/v2/admin/audit": "admin_audit",
    "/v2/admin/locks": "admin_locks",
    "/v2/admin/outbox": "admin_outbox",
    "/v2/admin/handoffs": "admin_handoffs",
    "/v2/admin/health": "health",
    "/v2/admin/config": "admin_config",
    "/v2/admin/budgets": "budgets",
    "/v2/admin/messages": "messages",
    "/v2/admin/services": "services",
    "/v2/admin/alerts": "alerts",
    "/v2/admin/antigravity": "admin_antigravity_dashboard",
    "/v2/admin/browser": "admin_browser_dashboard",
    "/v2/admin/cage": "admin_cage_dashboard",
}
STATIC = {
    "/legacy": ("v24.html", "text/html; charset=utf-8"),
    "/legacy/": ("v24.html", "text/html; charset=utf-8"),
    "/legacy-entry.js": ("legacy_entry.js", "text/javascript; charset=utf-8"),
    "/v24.css": ("v24.css", "text/css; charset=utf-8"),
    "/v24.js": ("v24.js", "text/javascript; charset=utf-8"),
    "/v24/env": ("env_diag.html", "text/html; charset=utf-8"),
    "/v24/env.js": ("env_diag.js", "text/javascript; charset=utf-8"),
    "/v24/probe": ("probe.html", "text/html; charset=utf-8"),
    "/v24/probe.js": ("probe.js", "text/javascript; charset=utf-8"),
}
WEB = Path(__file__).parent / "web"


def _bearer(handler):
    values = handler.headers.get_all("Authorization", [])
    if len(values) != 1:
        raise APIError(401, "AUTH_REQUIRED")
    scheme, _, token = values[0].partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise APIError(401, "AUTH_REQUIRED")
    return token


def _host_ok(handler):
    return (
        re.fullmatch(
            r"(127\.0\.0\.1|localhost)(?::[0-9]+)?",
            handler.headers.get("Host", ""),
        )
        is not None
    )


def _require_v40(gw, token, scope="admin.read"):
    if getattr(gw, "v40", None) is None:
        gw._require(gw.authenticate(token), scope)
        raise APIError(404, "V40_NOT_ENABLED")
    return gw.v40


def _asset_operator(handler, gw, token, *, mutate=False):
    subject = gw.authenticate(token)
    if subject["subject_id"] != "operator":
        raise APIError(403, "FORBIDDEN")
    if mutate and handler.headers.get("Origin") != "http://" + handler.headers["Host"]:
        raise APIError(403, "FORBIDDEN")
    vms = getattr(handler.server, "local_vms", None)
    if vms is None:
        raise APIError(503, "VM_HOST_TOOL_MISSING")
    def legacy_profiles():
        projects = sorted(gw.authenticate(token)["project_grants"])
        if not projects or getattr(gw, "v40", None) is None:
            return []
        placeholders = ",".join("?" for _ in projects)
        with gw.transaction() as db:
            return [dict(row) for row in db.execute(
                "SELECT profile_id, name, purpose, archived FROM v40_browser_profiles "
                "WHERE project_id IN (" + placeholders + ")", projects
            )]
    return vms, legacy_profiles


def _save_browser_with_asset_metadata(handler, gw, token, profile_id, save):
    body = handler._body()
    if not body.keys() & {"proxy_endpoint", "proxy_region", "proxy_expires_on", "force_proxy_conflict"}:
        return save(body)
    vms, legacy = _asset_operator(handler, gw, token, mutate=True)
    return vms.guard_browser_save(profile_id, body, legacy, lambda: save(body))


def route(handler):
    """Entry point used by core.http_api when V2.4 / V4.0 is enabled."""
    method = handler.command
    raw_path = handler.path
    path = raw_path.split("?", 1)[0]
    gw = handler.server.platform_v24
    if not _host_ok(handler):
        raise APIError(400, "INVALID_HOST")
    if method == "GET" and path in ("/v24", "/v24/"):
        return 308, (b"", "text/plain; charset=utf-8", (("Location", "/legacy"),))
    if method == "GET" and path in STATIC:
        name, mime = STATIC[path]
        content = (WEB / name).read_bytes()
        if path in ("/legacy", "/legacy/") and _query(raw_path).get("view") in {
            "local-vms", "browser", "dual-track", "quota", "tasks", "health", "config", "dispatch", "ai-eco", "locks", "cage",
        }:
            content = content.replace(b"</head>", b'<script src="/legacy-entry.js" defer></script>\n</head>', 1)
        return 200, (content, mime)
    if path == "/v24/env-echo" and method == "GET":
        from http.cookies import CookieError, SimpleCookie
        c = SimpleCookie()
        try:
            c.load(handler.headers.get("Cookie", ""))
        except CookieError:
            pass
        return 200, {
            "host": handler.headers.get("Host", ""),
            "user_agent": handler.headers.get("User-Agent", ""),
            "accept_language": handler.headers.get("Accept-Language", ""),
            "sec_ch_ua": handler.headers.get("Sec-CH-UA", ""),
            "cookies_present": sorted(c.keys()),
            "probe_cookie": c["jjh_ab_probe"].value if "jjh_ab_probe" in c else None,
        }
    if path == "/v24/probe-cookie" and method in ("GET", "POST"):
        from http.cookies import CookieError, SimpleCookie
        q = _query(raw_path)
        headers_out = []
        if method == "POST" or "set" in q:
            raw_val = str(q.get("set") or "")
            if not raw_val and method == "POST":
                body = handler._body(allow_empty=True)
                raw_val = str(body.get("value") or "")
            safe_val = re.sub(r"[^A-Za-z0-9_.:-]", "", raw_val)[:120]
            if not safe_val:
                raise APIError(400, "INVALID_PROBE_VALUE")
            headers_out.append((
                "Set-Cookie",
                f"jjh_ab_probe={safe_val}; Path=/; Max-Age=3600; HttpOnly; SameSite=Strict",
            ))
            payload = {"ok": True, "cookie_written": safe_val}
        else:
            c = SimpleCookie()
            try:
                c.load(handler.headers.get("Cookie", ""))
            except CookieError:
                pass
            payload = {
                "ok": True,
                "probe_cookie": c["jjh_ab_probe"].value if "jjh_ab_probe" in c else None,
            }
        raw_bytes = json.dumps(payload, allow_nan=False).encode("utf-8")
        return 200, (raw_bytes, "application/json", tuple(headers_out))
    if path == "/v2/dispatch/ready" and method == "GET":
        ready = getattr(handler.server, "phase2_dispatch", None) is not None
        return (200 if ready else 503), {"dispatch_ready": ready}
    if path == "/v2/openapi.json" and method == "GET":
        from .v24_openapi_v2 import build_document

        return 200, build_document()
    ingress_match = INGRESS.fullmatch(path)
    if ingress_match and method == "POST":
        channel = ingress_match[1]
        token = None
        try:
            token = _bearer(handler)
            message, replay = gw.pipeline.ingest_verified(
                token,
                channel,
                handler._body(),
                handler.headers.get_all("X-JJH-Timestamp", []),
                handler.headers.get_all("X-JJH-Signature", []),
            )
        except APIError as error:
            gw.pipeline.audit_denial(token, channel, error)
            raise
        return (200 if replay else 201), message
    token = _bearer(handler)
    from . import evolution_http

    if path.startswith(evolution_http.PREFIX + "/"):
        return evolution_http.route(handler, gw, token, path, _query(raw_path))
    if path.startswith("/v2/admin/vm-pair/"):
        action = path[len("/v2/admin/vm-pair/"):]
        if (method, action) not in {("GET", "status"), ("POST", "rest"), ("POST", "rest-all"),
                                    ("POST", "probe"), ("POST", "projects")}:
            raise APIError(404, "NOT_FOUND")
        _asset_operator(handler, gw, token, mutate=method == "POST")
        if action in {"rest", "rest-all"}:
            blocked = evolution_http.barrier_response(gw, token, "vm_power", "vm-pair/" + action)
            if blocked:
                return blocked
        if getattr(handler.server, "fleet", None) is not None and action in {"rest", "rest-all"}:
            raise APIError(409, "FLEET_MANAGED_POWER")
        from .vm_pair import execute
        return 200, execute(action, handler._body(allow_empty=True) if method == "POST" else {})
    if path.startswith("/v2/admin/dispatch/"):
        action = path[len("/v2/admin/dispatch/"):]
        if (method, action) not in {
            ("GET", "status"), ("POST", "start"), ("POST", "withdraw"),
            ("GET", "projects"),
            ("POST", "project/status"), ("POST", "project/create"), ("POST", "bailian/test"), ("POST", "codex/test"),
        } and not (method == "GET" and re.fullmatch(r"jobs/[0-9a-f]{32}", action)):
            raise APIError(404, "NOT_FOUND")
        _asset_operator(handler, gw, token, mutate=method == "POST")
        dispatcher = getattr(handler.server, "phase2_dispatch", None)
        if dispatcher is None:
            raise APIError(503, "DISPATCH_RESTART_REQUIRED")
        body = handler._body(allow_empty=True) if method == "POST" else {}
        if action == "start" and body.get("mode") == "host":
            blocked = evolution_http.barrier_response(gw, token, "dispatch", "dispatch/start")
            if blocked:
                return blocked
        return (202 if action == "start" else 200), dispatcher.execute(action, body)
    if path.startswith("/v2/admin/ai-eco/"):
        action = path.removeprefix("/v2/admin/ai-eco/")
        if method not in AI_ECO_METHODS.get(action, ()):
            raise APIError(404, "NOT_FOUND")
        vms, _ = _asset_operator(handler, gw, token, mutate=method == "POST")
        body = handler._body() if method == "POST" else _query(raw_path)
        return 200, vms.ai_workbench.execute(action, method, body)
    if path == "/v2/admin/codex-dual-open" and method in ("GET", "POST"):
        vms, _ = _asset_operator(handler, gw, token, mutate=method == "POST")
        if method == "GET":
            return 200, vms.codex_dual.status()
        if handler._body(allow_empty=True):
            raise APIError(400, "CODEX_DUAL_REQUEST_INVALID")
        blocked = evolution_http.barrier_response(gw, token, "vm_guest", "codex-dual-open")
        if blocked:
            return blocked
        return 202, vms.codex_dual.open_both()
    if path == "/v2/admin/codex-dual-open/guest-setup" and method == "GET":
        _asset_operator(handler, gw, token)
        return 200, guest_setup()
    if path == "/v2/admin/dual-track" and method == "GET":
        vms, legacy = _asset_operator(handler, gw, token)
        return 200, vms.snapshot(legacy)
    if path == "/v2/admin/dual-track/vm-account" and method == "GET":
        vms, _ = _asset_operator(handler, gw, token)
        return 200, vms.account_profile(_query(raw_path).get("name", ""))
    if path == "/v2/admin/dual-track/backup" and method == "GET":
        vms, legacy = _asset_operator(handler, gw, token)
        return 200, vms.backup_inventory(legacy)
    if path == "/v2/admin/dual-track/proxy-ping" and method == "POST":
        vms, legacy = _asset_operator(handler, gw, token, mutate=True)
        return 200, vms.ping_proxy(handler._body(), legacy)
    if path == "/v2/admin/dual-track/asset-settings" and method == "POST":
        vms, legacy = _asset_operator(handler, gw, token, mutate=True)
        return 200, vms.update_asset_quick_settings(
            handler._body(), legacy, getattr(handler.server, "local_browser_console", None)
        )
    if path == "/v2/admin/dual-track/proxy-presets" and method == "POST":
        vms, _ = _asset_operator(handler, gw, token, mutate=True)
        return 200, vms.save_proxy_preset(handler._body())
    if path == "/v2/admin/dual-track/managed-profile" and method == "POST":
        vms, legacy = _asset_operator(handler, gw, token, mutate=True)
        console = getattr(handler.server, "local_browser_console", None)
        if console is None:
            raise APIError(503, "BROWSER_CONSOLE_UNAVAILABLE")
        return 200, vms.save_managed_profile(handler._body(), legacy, console)
    if path == "/v2/admin/local-vms" or path.startswith("/v2/admin/local-vms/"):
        action = path.removeprefix("/v2/admin/local-vms").removeprefix("/")
        protected = {
            "start": "vm_power", "shutdown": "vm_power", "create": "vm_power",
            "snapshots/take": "vm_snapshot", "snapshots/restore": "vm_snapshot",
            "handoff": "vm_guest", "handoff-run": "vm_guest", "chrome-probe": "vm_guest",
            "dispatch": "vm_guest",
        }
        if method == "POST" and action in protected and getattr(gw, "evolution", None):
            _asset_operator(handler, gw, token, mutate=True)
            blocked = evolution_http.barrier_response(gw, token, protected[action], "local-vms/" + action)
            if blocked:
                return blocked
        if (method == "POST" and action in {"start", "shutdown", "create", "handoff", "handoff-run",
                                             "snapshots/take", "snapshots/restore"}
                and getattr(handler.server, "fleet", None) is not None):
            _asset_operator(handler, gw, token, mutate=True)
            raise APIError(409, "FLEET_MANAGED_POWER")
        vmware = getattr(getattr(handler.server, "local_vms", None), "vmware", None)
        if vmware is not None:
            if action == "chrome-probe" and method in {"GET", "POST"}:
                _asset_operator(handler, gw, token, mutate=method == "POST")
                probe = getattr(handler.server, "vm_chrome_probe", None)
                if probe is None:
                    raise APIError(503, "VM_CHROME_PROBE_UNAVAILABLE")
                return (202 if method == "POST" else 200), probe.operator(
                    method, handler._body() if method == "POST" else {},
                    _query(raw_path).get("name", "VM-vm-alpha"),
                )
            if (method, action) == ("GET", "status"):
                _asset_operator(handler, gw, token)
                return 200, vmware.status()
            if action == "dispatch" or action.startswith("dispatch/"):
                _asset_operator(handler, gw, token, mutate=method == "POST")
                return 200, vmware.dispatch(method, action, handler._body() if method == "POST" else {})
            if (method, action) == ("GET", "snapshots"):
                _asset_operator(handler, gw, token)
                return 200, vmware.snapshots("list", {"name": _query(raw_path).get("name")})
            if (method, action) == ("POST", "snapshots/restore"):
                _asset_operator(handler, gw, token, mutate=True)
                return 200, vmware.snapshots("restore", handler._body())
            if action in {"create", "handoff", "handoff-run", "snapshots/take"} and method == "POST":
                _asset_operator(handler, gw, token, mutate=True)
                raise APIError(409, "VM_MANAGER_ACTION_UNSUPPORTED")
        if method == "GET" and action in ("handoff-plan", "handoff-note", "handoff-run", "snapshots"):
            vms, legacy = _asset_operator(handler, gw, token)
            if action == "handoff-run":
                return 200, vms.handoff.status()
            body = {"name": _query(raw_path).get("name")}
            if action == "handoff-plan":
                return 200, vms.handoff_plan(body, legacy)
            if action == "snapshots":
                return 200, vms.vm_snapshots(body)
            return 200, vms.handoff_note(body)
        if method == "POST" and action in ("handoff-note", "handoff-run", "snapshots/take", "snapshots/restore"):
            vms, legacy = _asset_operator(handler, gw, token, mutate=True)
            body = handler._body()
            if action == "handoff-note":
                return 200, vms.handoff_note(body, save=True)
            if action == "handoff-run":
                return 202, vms.start_handoff(body, legacy)
            return 200, vms.vm_snapshots(body, action.split("/")[-1])
        if method == "GET" and not action:
            action = "list"
        elif method != "POST" or action not in {
            "create", "start", "shutdown", "refresh", "settings", "handoff", "share-preview",
        }:
            raise APIError(404, "NOT_FOUND")
        vms, legacy = _asset_operator(handler, gw, token, mutate=method == "POST")
        body = {} if action in ("list", "refresh") else handler._body()
        return (201 if action == "create" else 200), vms.execute(action, body, legacy)
    if path == "/v2/admin/local-browser-console/open" and method == "POST":
        subject = gw.authenticate(token)
        if subject["subject_id"] != "operator":
            raise APIError(403, "FORBIDDEN")
        if handler.headers.get("Origin") != "http://" + handler.headers["Host"]:
            raise APIError(403, "FORBIDDEN")
        console = getattr(handler.server, "local_browser_console", None)
        if console is None:
            raise APIError(503, "BROWSER_CONSOLE_UNAVAILABLE")
        try:
            return 200, {"url": console.open()}
        except FileNotFoundError:
            raise APIError(503, "BROWSER_INSTALL_MISSING")
        except TimeoutError:
            raise APIError(503, "BROWSER_SHUTDOWN_PENDING")
        except (OSError, RuntimeError, ValueError, TimeoutError):
            raise APIError(503, "BROWSER_CONSOLE_UNAVAILABLE")
    if path == "/v2/me" and method == "GET":
        fleet = getattr(handler.server, "fleet", None)
        fleet_enabled = fleet is not None
        fleet_read_only = bool(getattr(fleet, "read_only", False))
        if getattr(gw, "v40", None) is not None:
            me_payload = dict(gw.v40.subject_me(token))
            me_payload["fleet_enabled"] = fleet_enabled
            if getattr(getattr(handler.server, "local_vms", None), "vmware", None) is not None:
                me_payload["vm_manager_enabled"] = True
                if getattr(handler.server, "vm_chrome_probe", None) is not None:
                    me_payload["vm_chrome_probe_enabled"] = True
            if fleet_read_only:
                me_payload["fleet_read_only"] = True
            return 200, me_payload
        subj = gw.authenticate(token)
        return 200, {
            "subject_id": subj["subject_id"],
            "kind": subj["kind"],
            "name": subj["name"],
            "scopes": sorted(subj["scopes"]),
            "project_grants": sorted(subj["project_grants"]),
            "fleet_enabled": fleet_enabled,
            "ui_permissions": {
                "admin_read": "admin.read" in subj["scopes"],
                "approve": "approval.decide" in subj["scopes"],
                "claim": False,
                "deliver": False,
                "review": "approval.decide" in subj["scopes"],
                "browser_manage": "task.read" in subj["scopes"],
            },
        }
    if path == "/v2/workspace/snapshot" and method == "GET":
        v40 = _require_v40(gw, token, "task.read")
        return 200, v40.workspace_snapshot(token, project_id=_query(handler.path).get("project"))
    task_match, attempt_match = TASK.fullmatch(path), ATTEMPT.fullmatch(path)
    handoff_match, notification_match = HANDOFF.fullmatch(path), NOTIFICATION.fullmatch(path)
    if path == "/v2/tasks":
        if method == "POST":
            keys = handler.headers.get_all("Idempotency-Key", [])
            if len(keys) != 1:
                raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
            task, replay = gw.submit_task(token, handler._body(), keys[0])
            return (200 if replay else 201), task
        if method == "GET":
            query = _query(handler.path)
            if "cursor" in query:
                return 200, gw.cursor_tasks(
                    token, query.get("cursor"), query.get("limit", 20), query.get("state")
                )
            if "page" in query:
                return 200, gw.page_tasks(
                    token, query.get("page"), query.get("page_size"), query.get("state")
                )
            return 200, gw.list_tasks(
                token, query.get("state"), query.get("limit", 50), project=query.get("project")
            )
    if task_match:
        task_id, action = task_match.groups()
        if method == "GET" and action is None:
            return 200, gw.get_task(token, task_id)
        if method == "GET" and action == "result":
            return 200, gw.get_result(token, task_id)
        if method == "GET" and action == "summary":
            return 200, _require_v40(gw, token, "task.read").get_task_summary_for_requester(token, task_id)
        if method == "POST" and action == "cancel":
            data = handler._body(allow_empty=True)
            if set(data) - {"reason"} or (
                data.get("reason") is not None and not isinstance(data.get("reason"), str)
            ):
                raise APIError(400, "INVALID_CANCEL")
            return 200, gw.cancel_task(token, task_id, data.get("reason") or "TASK_CANCELLED")
        if method == "POST" and action == "approval":
            data = handler._body()
            if set(data) != {"approved", "revision"}:
                raise APIError(400, "INVALID_APPROVAL")
            if getattr(gw, "v40", None) is not None:
                return 200, gw.v40.approve_task(
                    token, task_id, approved=data["approved"], revision=data["revision"]
                )
            return 200, gw.decide_approval(token, task_id, data["approved"], data["revision"])
        if method == "POST" and action == "trigger":
            if handler._body(allow_empty=True):
                raise APIError(400, "INVALID_TRIGGER")
            detail = gw.trigger_workflow(token, task_id)
            return (204, None) if detail is None else (200, detail)
        if method == "POST" and action == "reconciliation":
            data = handler._body()
            if set(data) != {"resolution"}:
                raise APIError(400, "INVALID_RECONCILIATION")
            return 200, gw.resolve_reconciliation(token, task_id, data["resolution"])
    if path == "/v2/execution/claim" and method == "POST":
        data = handler._body(allow_empty=True)
        if set(data) - {"workspace"} or (
            data.get("workspace") is not None and not isinstance(data.get("workspace"), str)
        ):
            raise APIError(400, "INVALID_CLAIM")
        work = gw.claim_step(token, data.get("workspace"))
        return (204, None) if work is None else (200, work)
    if attempt_match:
        attempt_id, action = attempt_match.groups()
        data = handler._body()
        if action == "renew":
            if set(data) - {"generation", "extend"} or "generation" not in data:
                raise APIError(400, "INVALID_RENEW")
            return 200, gw.renew_step(token, attempt_id, data["generation"], data.get("extend"))
        if action == "finish":
            allowed = {"generation", "output", "accepted", "error"}
            if not {"generation"} <= set(data) <= allowed:
                raise APIError(400, "INVALID_FINISH")
            return 200, gw.finish_step(
                token,
                attempt_id,
                data["generation"],
                output=data.get("output", ""),
                accepted=data.get("accepted", False),
                error=data.get("error", ""),
            )
        if action == "effect":
            allowed = {"generation", "effect_key", "kind", "idempotent", "detail"}
            if not {"generation", "effect_key", "kind"} <= set(data) <= allowed:
                raise APIError(400, "INVALID_EFFECT")
            return 200, gw.record_effect(
                token,
                attempt_id,
                data["generation"],
                data["effect_key"],
                data["kind"],
                idempotent=data.get("idempotent", True),
                detail=data.get("detail", ""),
            )
    if path == "/v2/notifications" and method == "GET":
        return 200, gw.notifications(token, _query(handler.path).get("limit", 50))
    if notification_match and method == "POST":
        if handler._body(allow_empty=True):
            raise APIError(400, "INVALID_ACK")
        return 200, gw.ack_notification(token, notification_match[1])
    if path == "/v2/handoffs":
        if method == "GET":
            return 200, gw.list_handoffs(token, _query(handler.path).get("task_id"))
        if method == "POST":
            return 201, gw.create_handoff(token, handler._body())
    if handoff_match and method == "POST":
        data = handler._body(allow_empty=True)
        if set(data) - {"reason"}:
            raise APIError(400, "INVALID_HANDOFF_DECISION")
        accepted = handoff_match[2] == "accept"
        return 200, gw.decide_handoff(token, handoff_match[1], accepted, data.get("reason"))
    if path == "/v2/agents" and method == "GET":
        return 200, gw.list_agents(token)
    project_match = PROJECT.fullmatch(path)
    member_match = MEMBER.fullmatch(path)
    if path == "/v2/projects":
        if method == "GET":
            return 200, gw.list_projects(token)
        if method == "POST":
            return 201, gw.create_project(token, handler._body())
    if project_match and project_match[1]:
        if method == "GET":
            return 200, gw._project_view(token, project_match[1])
        if method in ("POST", "PATCH"):
            return 200, gw.update_project(token, project_match[1], handler._body())
    if member_match:
        project_id, subject_id = member_match.groups()
        if method == "POST" and subject_id is None:
            return 200, gw.add_project_member(token, project_id, handler._body())
        if subject_id is not None and method in ("DELETE", "POST"):
            if method == "POST" and handler._body(allow_empty=True):
                raise APIError(400, "INVALID_MEMBER")
            return 200, gw.remove_project_member(token, project_id, subject_id)
    if path == "/v2/admin/budgets":
        if method == "GET":
            return 200, gw.list_budgets(token)
        if method == "POST":
            return 200, gw.set_budget(token, handler._body())
    agent_status = ADMIN_AGENT_STATUS.fullmatch(path)
    if agent_status and method == "POST":
        data = handler._body()
        if set(data) != {"status"}:
            raise APIError(400, "INVALID_AGENT_STATUS")
        return 200, gw.admin_agent_status(token, agent_status[1], data["status"])
    agent_detail = ADMIN_AGENT_DETAIL.fullmatch(path)
    if agent_detail and method == "GET" and not agent_status:
        return 200, gw.admin_agent_detail(token, agent_detail[1])
    project_stats = ADMIN_PROJECT_STATS.fullmatch(path)
    if project_stats and method == "GET":
        return 200, gw.project_stats(token, project_stats[1])
    if path == "/v2/admin/audit/export" and method == "GET":
        query = _query(handler.path)
        return 200, gw.audit_export_csv(
            token,
            query.get("type"),
            query.get("task_id"),
            query.get("limit", 1000),
            project=query.get("project", "demo"),
            subject_id=query.get("subject_id"),
            q=query.get("q"),
        )
    if path == "/v2/admin/sends" and method == "GET":
        return 200, gw.pipeline.send_records(token, _query(handler.path).get("limit", 100))

    # ------------------------------------------------- V4.0 M1 Antigravity routes
    if path == "/v2/admin/antigravity/tasks" and method == "POST":
        v40 = _require_v40(gw, token, "task.submit")
        data = handler._body()
        header_keys = handler.headers.get_all("Idempotency-Key", [])
        idem = header_keys[0] if len(header_keys) == 1 else str(data.get("idempotency_key") or "")
        if not idem:
            raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
        task_view, replayed = v40.create_task(
            token,
            title=str(data.get("title") or ""),
            task_description=str(data.get("task_description") or data.get("title") or ""),
            idempotency_key=idem,
            project_id=str(data.get("project_id") or "demo"),
            requested_model=str(data.get("requested_model") or "default"),
            allowed_paths=tuple(data.get("allowed_paths") or (".",)),
            allowed_commands=tuple(data.get("allowed_commands") or ("python", "py", "unittest")),
            timeout=int(data.get("timeout", 30)),
            max_attempts=int(data.get("max_attempts", 2)),
            require_tests=bool(data.get("require_tests", True)),
            minimum_tests=int(data.get("minimum_tests", 1)),
            approval_required=bool(data.get("approval_required", True)),
            execution_backend=str(data.get("execution_backend") or "antigravity_manual_handoff"),
            acceptance_criteria=tuple(data.get("acceptance_criteria") or ()),
            input_refs=tuple(data.get("input_refs") or ()),
            bridge_request_id=data.get("bridge_request_id"),
            assigned_executor=str(data.get("assigned_executor") or "antigravity-candidate"),
            assigned_reviewer=str(data.get("assigned_reviewer") or "codex-reviewer"),
            grok_quota_snapshot=data.get("grok_quota_snapshot"),
        )
        return (200 if replayed else 201), task_view

    decision = AGY_DECISION.fullmatch(path)
    if decision:
        from .relay_decision_deck import decision_route

        return decision_route(getattr(handler.server, "studio", None), handler, gw, token, *decision.groups())
    agy_task_act = AGY_TASK_ACTION.fullmatch(path)
    if agy_task_act:
        task_id, subaction = agy_task_act.groups()
        if subaction == "execute" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            data = handler._body(allow_empty=True)
            return 200, v40.run_mock_attempt(
                token,
                task_id,
                behavior=str(data.get("behavior") or "normal"),
                requested_model=data.get("requested_model"),
                actual_model=data.get("actual_model"),
                model_display_name=data.get("model_display_name"),
                model_evidence_source=data.get("model_evidence_source"),
                multi_turn_models=data.get("multi_turn_models"),
            )
        if subaction == "claim" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            data = handler._body(allow_empty=True)
            return 200, v40.claim_manual_handoff(
                token, task_id, note=str(data.get("note") or "")
            )
        if subaction == "deliver" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            data = handler._body()
            return 200, v40.submit_manual_delivery(
                token,
                task_id,
                attempt_id=data.get("attempt_id"),
                generation=data.get("generation"),
                artifact_paths=tuple(data.get("artifact_paths") or ()),
                command_logs=tuple(data.get("command_logs") or ()),
                repro_commands=tuple(data.get("repro_commands") or ()),
                expected_results=tuple(data.get("expected_results") or ()),
                summary=str(data.get("summary") or ""),
                raw_ndjson=str(data.get("raw_ndjson") or ""),
                session_events=data.get("session_events"),
                test_receipt=data.get("test_receipt"),
                provider=str(data.get("provider") or "google-antigravity"),
                requested_model=data.get("requested_model"),
                actual_model=data.get("actual_model"),
                model_display_name=data.get("model_display_name"),
                model_evidence_source=data.get("model_evidence_source"),
                runner_session_id=data.get("runner_session_id"),
                token_usage=data.get("token_usage"),
                process_exit_code=data.get("process_exit_code", 0),
                provider_status=str(data.get("provider_status") or "SUCCESS"),
            )
        if subaction == "deepseek" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            data = handler._body(allow_empty=True)
            return 200, v40.run_deepseek_harness_attempt(
                token,
                task_id,
                mode=str(data.get("mode") or "probe_real"),
                session_events=data.get("session_events"),
                artifact_paths=tuple(data.get("artifact_paths") or ()),
                command_logs=tuple(data.get("command_logs") or ()),
                repro_commands=tuple(data.get("repro_commands") or ()),
                expected_results=tuple(data.get("expected_results") or ()),
                summary=str(data.get("summary") or ""),
                test_receipt=data.get("test_receipt"),
                runner_session_id=data.get("runner_session_id"),
            )
        if subaction == "review-packet" and method == "GET":
            v40 = _require_v40(gw, token, "task.read")
            return 200, v40.build_or_get_review_packet(token, task_id)
        if subaction == "timeline" and method == "GET":
            v40 = _require_v40(gw, token, "task.read")
            q = _query(handler.path)
            return 200, v40.get_task_timeline(
                token,
                task_id,
                attempt_id=q.get("attempt_id"),
                sender_role=q.get("sender_role"),
                event_type=q.get("event_type"),
                turn_index=int(q["turn_index"]) if q.get("turn_index") and q["turn_index"].isdigit() else None,
                q=q.get("q"),
                page=int(q.get("page", 1)),
                page_size=int(q.get("page_size", 50)),
            )
        if subaction == "timeline/note" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            return 201, v40.add_timeline_note(token, task_id, handler._body())
        if subaction == "transcript/import" and method == "POST":
            v40 = _require_v40(gw, token, "task.read")
            return 200, v40.import_task_transcript(token, task_id, handler._body(allow_empty=True))
        if subaction == "timeline/export" and method == "GET":
            v40 = _require_v40(gw, token, "task.read")
            q = _query(handler.path)
            return 200, v40.export_task_timeline(
                token,
                task_id,
                attempt_id=q.get("attempt_id"),
                fmt=q.get("format", "markdown"),
                sender_role=q.get("sender_role"),
                event_type=q.get("event_type"),
            )

    agy_ev = AGY_EVIDENCE.fullmatch(path)
    if agy_ev and method == "GET":
        v40 = _require_v40(gw, token, "admin.read")
        return 200, v40.get_attempt_detail(token, agy_ev[1])
    agy_rec = AGY_RECONCILE.fullmatch(path)
    if agy_rec and method == "POST":
        v40 = _require_v40(gw, token, "admin.write")
        data = handler._body()
        if not {"resolution"} <= set(data) <= {"resolution", "note"}:
            raise APIError(400, "INVALID_RECONCILIATION")
        return 200, v40.reconcile_attempt(
            token, agy_rec[1], resolution=data["resolution"], note=data.get("note", "")
        )
    agy_acc = AGY_ACCEPT.fullmatch(path)
    if agy_acc and method == "POST":
        v40 = _require_v40(gw, token, "approval.decide")
        data = handler._body()
        if not {"accepted"} <= set(data) <= {"accepted", "note"} or type(data.get("accepted")) is not bool:
            raise APIError(400, "INVALID_APPROVAL")
        return 200, v40.accept_delivery(
            token, agy_acc[1], accepted=data["accepted"], note=data.get("note", "Reviewed")
        )
    agy_rev = AGY_REVIEW.fullmatch(path)
    if agy_rev and method == "POST":
        v40 = _require_v40(gw, token, "approval.decide")
        data = handler._body()
        return 200, v40.submit_codex_review(
            token,
            agy_rev[1],
            decision=str(data.get("decision") or ""),
            summary=str(data.get("summary") or ""),
            repro_run_log=data.get("repro_run_log"),
            next_action=data.get("next_action"),
        )
    if path == "/v2/admin/backends/status" and method == "GET":
        v40 = _require_v40(gw, token, "admin.read")
        return 200, v40.list_backend_statuses(token)
    if path == "/v2/admin/backends/refresh" and method == "POST":
        v40 = _require_v40(gw, token, "admin.read")
        handler._body(allow_empty=True)
        return 200, v40.refresh_backend_statuses(token)
    if path == "/v2/admin/bridge/smoke" and method == "POST":
        v40 = _require_v40(gw, token, "admin.write")
        handler._body(allow_empty=True)
        return 200, v40.run_bridge_contract_smoke(token)

    # ------------------------------------------------- V4.0 M2 JJH Browser routes
    if path == "/v2/admin/browser/profiles":
        v40 = _require_v40(gw, token, "task.read")
        if method == "GET":
            q = _query(handler.path)
            return 200, v40.browser.list_profiles(
                token,
                project_id=q.get("project"),
                group_name=q.get("group"),
                tag=q.get("tag"),
                include_archived=q.get("include_archived") in ("1", "true", "yes"),
                q=q.get("q"),
            )
        if method == "POST":
            return 201, _save_browser_with_asset_metadata(
                handler, gw, token, None, lambda body: v40.browser.create_profile(token, body)
            )

    bprof_match = BROWSER_PROFILE.fullmatch(path)
    if bprof_match:
        v40 = _require_v40(gw, token, "task.read")
        prof_id, b_act = bprof_match.groups()
        if b_act is None and method == "GET":
            return 200, v40.browser.get_profile(token, prof_id)
        if b_act is None and method in ("POST", "PATCH"):
            return 200, _save_browser_with_asset_metadata(
                handler, gw, token, prof_id, lambda body: v40.browser.update_profile(token, prof_id, body)
            )
        if b_act in ("launch", "focus") and method == "POST":
            data = handler._body(allow_empty=True)
            proxy_server = data.get("proxy_server") if isinstance(data, dict) else None
            require_proxy = bool(data.get("require_proxy", False)) if isinstance(data, dict) else False
            proxy_guard_fn = None

            # Enforce mandatory proxy & tenant binding whenever this profile belongs to an Autonomy-managed account
            autonomy = getattr(handler.server, "autonomy", None)
            if autonomy is not None and hasattr(autonomy, "find_account_by_profile"):
                bound = autonomy.find_account_by_profile(prof_id)
                if bound is not None:
                    from .studio_security import authorize_tenant_scope

                    subject = gw.authenticate(token)
                    ws, owner = authorize_tenant_scope(
                        handler.server, token, subject, requested_workspace=bound["workspace_id"]
                    )
                    if bound["workspace_id"] != ws or bound["owner_account_id"] != owner:
                        raise APIError(403, "FORBIDDEN")
                    bound_proxy = bound["proxy_address"]
                    if proxy_server and str(proxy_server).strip().lower() != bound_proxy.lower():
                        raise APIError(403, "DIRECT_CONNECT_BLOCKED")
                    proxy_server = bound_proxy
                    require_proxy = True
                    acct_id_bound = bound["account_id"]
                    proxy_guard_fn = lambda aid=acct_id_bound, eng=autonomy: eng.verify_account_proxy(
                        aid, allow_probe=True
                    )

            if b_act == "launch":
                return 200, v40.browser.launch_profile(
                    token,
                    prof_id,
                    url=data.get("url") if isinstance(data, dict) else None,
                    headless=bool(data.get("headless", False)) if isinstance(data, dict) else False,
                    executable_override=data.get("executable_override") if isinstance(data, dict) else None,
                    enable_devtools=bool(data.get("enable_devtools", False)) if isinstance(data, dict) else False,
                    allow_already_running_focus=(
                        bool(data.get("allow_already_running_focus", False)) if isinstance(data, dict) else False
                    ),
                    proxy_server=proxy_server,
                    require_proxy=require_proxy,
                    proxy_guard_fn=proxy_guard_fn,
                )
            return 200, v40.browser.focus_profile(
                token,
                prof_id,
                proxy_server=proxy_server,
                require_proxy=require_proxy,
                proxy_guard_fn=proxy_guard_fn,
            )
        if b_act == "close" and method == "POST":
            handler._body(allow_empty=True)
            return 200, v40.browser.close_profile(token, prof_id)
        if b_act == "template" and method == "GET":
            return 200, v40.browser.export_template_from_profile(token, prof_id)
    if path == "/v2/admin/browser/reconcile" and method == "POST":
        v40 = _require_v40(gw, token, "task.read")
        handler._body(allow_empty=True)
        return 200, v40.browser.reconcile_runtime_statuses()

    if path == "/v2/admin/browser/templates":
        v40 = _require_v40(gw, token, "task.read")
        if method == "GET":
            return 200, v40.browser.list_templates(token, project_id=_query(handler.path).get("project"))
        if method == "POST":
            return 201, v40.browser.create_template(token, handler._body())

    btpl_inst = BROWSER_TEMPLATE_INST.fullmatch(path)
    if btpl_inst and method == "POST":
        v40 = _require_v40(gw, token, "task.read")
        data = handler._body()
        return 201, v40.browser.create_profile_from_template(
            token, btpl_inst[1], str(data.get("name") or "")
        )

    if path == "/v2/admin/browser/qa" and method == "POST":
        v40 = _require_v40(gw, token, "task.read")
        data = handler._body()
        return 200, v40.browser.run_authorized_qa_check(
            token,
            project_id=str(data.get("project_id") or "demo"),
            url=str(data.get("url") or ""),
            allowed_domains=data.get("allowed_domains") or (),
            expected_lang=data.get("expected_lang"),
        )

    if path == "/v2/admin/browser/verify-isolation" and method == "POST":
        v40 = _require_v40(gw, token, "task.read")
        data = handler._body(allow_empty=True)
        try:
            return 200, v40.browser.verify_session_isolation(
                token,
                project_id=str(data.get("project_id") or "demo"),
                browser_type=str(data.get("browser_type") or "edge"),
                desktop_mode=bool(data.get("desktop_mode", False)),
            )
        except RuntimeError as exc:
            msg = str(exc)
            if msg.startswith("BROWSER_ISOLATED_DIR_UNCONFIRMED"):
                raise APIError(409, "BROWSER_ISOLATED_DIR_UNCONFIRMED", detail=msg[:400]) from exc
            raise APIError(502, "BROWSER_ISOLATION_STEP_FAILED", detail=msg[:400]) from exc

    # ------------------------------------------------- V4.0 M3 ClaudeCage routes
    if path == "/v2/admin/cage/workspaces":
        v40 = _require_v40(gw, token, "task.read")
        if method == "GET":
            return 200, v40.cage.list_workspaces(token, project_id=_query(handler.path).get("project"))
        if method == "POST":
            data = handler._body()
            return 201, v40.cage.create_workspace(
                token, str(data.get("project_id") or "demo"), data
            )

    cage_act = CAGE_WS_ACTION.fullmatch(path)
    if cage_act:
        v40 = _require_v40(gw, token, "task.read")
        cws_id, c_op = cage_act.groups()
        if c_op is None and method == "GET":
            return 200, v40.cage.get_workspace_status(token, cws_id)
        if c_op == "start" and method == "POST":
            data = handler._body(allow_empty=True)
            return 200, v40.cage.start_workspace(
                token, cws_id, simulate=str(data.get("simulate") or "success")
            )
        if c_op == "stop" and method == "POST":
            handler._body(allow_empty=True)
            return 200, v40.cage.stop_workspace(token, cws_id)
        if c_op == "cleanup" and method == "POST":
            handler._body(allow_empty=True)
            return 200, v40.cage.cleanup_workspace(token, cws_id)

    send_confirm = SEND_CONFIRM.fullmatch(path)
    if send_confirm and method == "POST":
        data = handler._body()
        if set(data) != {"resolution"}:
            raise APIError(400, "INVALID_CONFIRMATION")
        return 200, gw.pipeline.confirm_send(
            token, int(send_confirm[1]), data["resolution"]
        )
    alert_ack = ALERT_ACK.fullmatch(path)
    if alert_ack and method == "POST":
        if handler._body(allow_empty=True):
            raise APIError(400, "INVALID_ACK")
        return 200, gw.supervisor.ack_alert(token, int(alert_ack[1]))
    model_status = ADMIN_MODEL_STATUS.fullmatch(path)
    if model_status and method == "POST":
        data = handler._body()
        if set(data) != {"status"}:
            raise APIError(400, "INVALID_MODEL_STATUS")
        return 200, gw.admin_model_status(token, model_status[1], data["status"])
    model_priority = ADMIN_MODEL_PRIORITY.fullmatch(path)
    if model_priority and method == "POST":
        data = handler._body()
        if set(data) != {"priority"}:
            raise APIError(400, "INVALID_MODEL_PRIORITY")
        return 200, gw.admin_model_priority(token, model_priority[1], data["priority"])
    if path in ADMIN and method == "GET":
        name = ADMIN[path]
        query = _query(handler.path)
        if name == "admin_audit":
            project = query.get("project", "demo")
            if "cursor" in query or {"type", "task_id", "subject_id", "q"} & query.keys():
                return 200, gw.cursor_audit(
                    token,
                    query.get("cursor"),
                    query.get("limit", 50),
                    query.get("type"),
                    query.get("task_id"),
                    query.get("subject_id"),
                    query.get("q"),
                    project=project,
                )
            if "page" in query:
                return 200, gw.page_admin_audit(
                    token, query.get("page"), query.get("page_size"), project=project
                )
            return 200, gw.admin_audit(token, query.get("limit", 100), project=project)
        if name in ("admin_tasks", "admin_executions", "admin_outbox"):
            if "cursor" in query and name == "admin_tasks":
                return 200, gw.cursor_tasks(
                    token,
                    query.get("cursor"),
                    query.get("limit", 20),
                    query.get("state"),
                    scope="admin.read",
                )
            if "page" in query:
                page_method = {
                    "admin_tasks": "page_admin_tasks",
                    "admin_executions": "page_admin_executions",
                    "admin_outbox": "page_admin_outbox",
                }[name]
                return 200, getattr(gw, page_method)(
                    token, query.get("page"), query.get("page_size")
                )
            return 200, getattr(gw, name)(token, query.get("limit", 100))
        if name == "health":
            return 200, gw.health(token)
        if name == "admin_cost" and "group" in query:
            return 200, gw.cost_report(token, query["group"])
        if name == "budgets":
            return 200, gw.list_budgets(token)
        if name == "messages":
            return 200, gw.pipeline.list_messages(
                token, query.get("page", 1), query.get("page_size", 20), query.get("state")
            )
        if name == "services":
            return 200, gw.supervisor.list_services(token)
        if name == "alerts":
            return 200, gw.supervisor.alerts(token, query.get("state"))
        if name in ("admin_antigravity_dashboard", "admin_browser_dashboard", "admin_cage_dashboard"):
            return 200, getattr(gw, name)(token, project_id=query.get("project"))
        return 200, getattr(gw, name)(token)
    raise APIError(404, "NOT_FOUND")


def _query(path):
    _, _, raw = path.partition("?")
    return dict(parse_qsl(raw, keep_blank_values=True))
