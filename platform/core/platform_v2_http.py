"""Single-entry routes for local chat, shared memory and protected VM scheduling."""
import re
from secrets import token_hex
from urllib.parse import parse_qs, urlsplit

from .command_dispatcher import TASK_PATH
from .evolution_http import _queued
from .intelligence.safety_conformal import PROTECTED_FLEET
from .mcp_shared_memory import MCP_VERSIONS, rpc
from .service import APIError
from .v24_http import _bearer, _host_ok

PATHS = {"/v1/models", "/v1/chat/completions", "/api/memory/mcp", "/warmup"}
GOALS_PATH = re.compile(r"/api/goals(?:/(wf_[a-f0-9]{32})(?:/(pause|resume|cancel))?)?")

COMMAND_PATHS = {"/api/dispatch/executors", "/api/dispatch/tasks", "/api/vm/entitlements",
                 "/api/vm/entitlements/sync", "/api/vm/entitlements/probe", "/api/vm/guest-credentials", "/api/vm/health", "/api/platform/evidence"}


def matches(path, server):
    return path in PATHS or (getattr(server, "commands", None) is not None
                            and (path in COMMAND_PATHS or bool(TASK_PATH.fullmatch(path)))) or (
        path == "/api/operations/settings" and getattr(server, "operations_settings", None) is not None) or (
        getattr(server, "goals", None) is not None and bool(GOALS_PATH.fullmatch(path)))


MEMORY = """# 18767 项目长期记忆 · v2

- 以可复验运行记录为依据，保持反 PPT、反刷分和低耗定向测试。
- 18767 是唯一入口。平台新增状态共用现有 SQLite WAL，Studio 工作库保持隔离。
- OpenAI API 与 Grok API 停用。DeepSeek 与阿里百炼使用进程或用户环境优先、DPAPI 回退。本地订阅链路单独核验。
- 用户离开断网时保持本机服务。缓存、日志剪枝、FTS5 记忆继续工作，外网请求静默降级和退避。
- 双脑权责：Codex 审查、落地和验收；BoB 提供运行诊断和独立复核。跨角色批准留存审计。
- 498、499、501 保持关机保护，先核验 NAT、出口和 CBF 水位=1，事务内单机互斥。
- 北京时间 22:00–23:30 签发次日 01:00–05:00 的非整点单次排期。白天使用短时手动单机审批。断网记录 SKIPPED_OFFLINE，默认仅 dry-run。
- 监护只看回环 /healthz。登录自启使用 ExamplePlatform-18767 计划任务。
"""


def route(handler, path):
    service = handler.server.platform_v2
    if not _host_ok(handler):
        raise APIError(400, "INVALID_HOST")
    origin = handler.headers.get_all("Origin", [])
    if origin and origin != ["http://" + handler.headers["Host"]]:
        raise APIError(403, "FORBIDDEN")
    method = handler.command
    if goal := GOALS_PATH.fullmatch(path):
        actor = service.evolution._operator(_bearer(handler))
        return handler.server.goals.route(handler, actor, goal)
    if path == "/api/operations/settings":
        if method != "GET":
            raise APIError(404, "NOT_FOUND")
        service.evolution._operator(_bearer(handler))
        return 200, handler.server.operations_settings.view()
    match = TASK_PATH.fullmatch(path)
    if path in COMMAND_PATHS or match:
        commands = handler.server.commands
        ledger = handler.server.entitlements
        if path == "/api/vm/entitlements" and method == "GET":
            return 200, {"items": ledger.rows()}
        token = _bearer(handler)
        actor = service.evolution._operator(token)
        if path in {"/api/vm/guest-credentials", "/api/vm/health"} and (actor != "operator" or handler.client_address[0] not in ("127.0.0.1", "::1")):
            raise APIError(403, "FORBIDDEN")
        if path == "/api/vm/guest-credentials":
            if method == "GET":
                return 200, {"items": [ledger.credential_status(name) for name in sorted(PROTECTED_FLEET)]}
            if method == "POST":
                body = handler._body()
                if not isinstance(body, dict) or set(body) != {"vm_id", "username", "password"}:
                    raise APIError(400, "INVALID_GUEST_CREDENTIALS")
                return 200, ledger.credential_status(body.pop("vm_id"), body)
        if path == "/api/vm/health":
            if method == "GET":
                query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
                if not query:
                    return 200, {"items": [ledger.history(name) for name in sorted(PROTECTED_FLEET)]}
                if (set(query) != {"vm_id", "job_id"} or any(len(values) != 1 for values in query.values())
                        or not re.fullmatch(r"evj_[a-f0-9]{32}", query["job_id"][0])):
                    raise APIError(400, "INVALID_HEALTH_TASK")
                return 200, ledger.history(query["vm_id"][0], query["job_id"][0])
            if method == "POST":
                body = handler._body()
                if not isinstance(body, dict):
                    raise APIError(400, "INVALID_HEALTH_TASK")
                if set(body) == {"vm_ids"}:
                    names = body["vm_ids"]
                    if (not isinstance(names, list) or not 1 <= len(names) <= len(PROTECTED_FLEET)
                            or any(not isinstance(name, str) or name not in PROTECTED_FLEET for name in names)
                            or len(set(names)) != len(names)):
                        raise APIError(400, "INVALID_HEALTH_TASK")
                    with service.gateway.transaction() as db:
                        jobs = [handler.server.warmup.request_manual(actor, name, "live", intent="probe",
                                  delay=index * 180, db=db) for index, name in enumerate(names)]
                    service.evolution._wake.set()
                    if any(job["status"] == "awaiting_approval" for job in jobs):
                        return 403, {"status": "awaiting_approval", "error": "EVOLUTION_APPROVAL_REQUIRED", "jobs": jobs}
                    return 202, {"status": "queued", "jobs": jobs}
                if set(body) == {"vm_id", "job_id", "action"} and body["action"] in ("cancel", "handoff"):
                    current = ledger.history(body["vm_id"])
                    if not current["job_id"] or body["job_id"] != current["job_id"]:
                        raise APIError(409, "VM_HEALTH_JOB_MISMATCH")
                    if body["action"] == "cancel":
                        handler.server.warmup.cancel(current["job_id"])
                    elif current["status"] == "RISK_PAUSED":
                        ledger.step(current["job_id"], "HANDOFF_ACKNOWLEDGED", "OPERATOR_ACKNOWLEDGED")
                    else:
                        raise APIError(409, "VM_HEALTH_NOT_PAUSED")
                    return 200, ledger.history(body["vm_id"])
                raise APIError(400, "INVALID_HEALTH_TASK")
        if path == "/api/platform/evidence":
            from .platform_evidence import evidence, sync_daemon
            console = getattr(handler.server, "local_browser_console", None)
            if method == "GET":
                return 200, evidence(service, console)
            if method == "POST" and not handler._body(allow_empty=True):
                return 200, sync_daemon(service, console)
        if path == "/api/dispatch/executors" and method == "GET":
            return 200, commands.executors()
        if path == "/api/dispatch/tasks":
            if method == "GET":
                return 200, {"items": commands.list(actor)}
            if method == "POST":
                task = commands.submit(actor, token, handler._body())
                if task["status"] == "awaiting_approval":
                    return 403, {"error": "EVOLUTION_APPROVAL_REQUIRED", "task": task,
                                 "approval_id":task["approval_id"],"approval_link":task["approval_link"]}
                return 202, {"task": task}
        if match:
            if not match[2] and method == "GET":
                return 200, commands.get(actor, match[1])
            if match[2] and method == "POST":
                return 200, commands.cancel(actor, match[1])
        if path in {"/api/vm/entitlements/sync", "/api/vm/entitlements/probe"} and method == "POST":
            body = handler._body(allow_empty=True)
            if path.endswith("/sync") and not body:
                return 200, {"items": ledger.sync()}
            if path.endswith("/probe") and set(body) == {"vm_id"} and isinstance(body["vm_id"],str):
                name = body["vm_id"]
                if ledger.probe_running(name):
                    return 200, {"items": ledger.rows()}
                job = handler.server.warmup.request_manual(actor, name, "live", intent="probe")
                service.evolution._wake.set()
                return _queued(job)
            raise APIError(400,"VM_ENTITLEMENTS_INVALID_REQUEST")
        raise APIError(404,"NOT_FOUND")
    if path == "/v1/models" and method == "GET":
        return 200, service.models()
    if (path == "/v1/chat/completions" and method != "POST"
            or path == "/warmup" and method not in ("GET", "POST")
            or path == "/v1/models"):
        raise APIError(404, "NOT_FOUND")
    has_auth = bool(handler.headers.get_all("Authorization"))
    if path == "/api/memory/mcp":
        if method != "POST":
            return 405, (b"", "application/json", (("Allow", "POST"),))
        version = handler.headers.get("MCP-Protocol-Version")
        if version is not None and version not in MCP_VERSIONS:
            raise APIError(400, "UNSUPPORTED_MCP_PROTOCOL_VERSION")
        token = _bearer(handler) if has_auth else None
        principal = service.gateway.authenticate(token) if token else None
        if principal and principal["subject_id"] not in {"operator", "grokbot"}:
            raise APIError(403, "FORBIDDEN")
        extra = (token,) if token else ()
        message = handler._body()
        if service.sensitive(message, extra):
            raise APIError(400, "INVALID_MEMORY_MESSAGE")
        result = rpc(service, message, principal)
        if result is not None and service.sensitive(result, extra):
            raise APIError(409, "SENSITIVE_MEMORY_RESULT")
        return (200, result) if result is not None else (202, (b"", "application/json"))

    if path == "/warmup" and method == "GET":
        warmup = handler.server.warmup
        if has_auth:
            try:
                service.evolution._operator(_bearer(handler))
            except APIError as exc:
                if exc.status != 403:
                    raise
            else:
                return 200, warmup.view()
        return 200, warmup.summary()

    token = _bearer(handler)
    actor = service.evolution._operator(token)
    if path == "/v1/chat/completions":
        trace_id = token_hex(16)
        handler.studio_traceparent = f"00-{trace_id}-{token_hex(8)}-01"
        return service.complete(handler._body(), actor, token, trace_id=trace_id)
    result = handler.server.warmup.request(actor, handler._body())
    service.evolution._wake.set()
    return _queued(result)
