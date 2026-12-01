# -*- coding: utf-8 -*-
"""Read-only mobile commander for the 18767 control plane.

Commands: /status, /models, /logs, /chronicle, /radar, /evolution-approvals.
18765 is retired. This tool refuses that port and does not call /v24/ or
/v2/admin/engines/antigravity_vm. It issues GET requests only: it does not
start the platform, power a VM, take or restore a snapshot, or submit a
403 approval.

Contract: GET /healthz, GET /v2/admin/health, GET /v2/admin/local-vms/snapshots,
GET /api/providers, GET /v2/admin/audit, and GET /v2/admin/evolution/*.
The approval card prints the independent POST callback and does not send it.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

SH = timezone(timedelta(hours=8))
DEFAULT_BASE = "http://127.0.0.1:18767"
RETIRED_PORT = 18765
COMMANDS = {"status", "models", "logs", "chronicle", "radar", "evolution-approvals"}
SECRET_KEYS = ("token", "secret", "password", "api_key", "apikey", "authorization", "xai")
VMS = ("VM-vm-alpha", "VM-vm-beta", "VM-vm-gamma")
PROVIDERS = ("antigravity_vm", "codex_local", "cursor_agent", "grokbot_bob", "grok")
PROVIDER_LABEL = {
    "antigravity_vm": "Antigravity",
    "codex_local": "Codex",
    "cursor_agent": "Cursor",
    "grokbot_bob": "BoB",
    "grok": "Grok",
}
CALLBACK_PATH = "/v2/admin/evolution/approvals/"


class FailLoud(Exception):
    def __init__(self, code: str, detail: str = "", payload: Any = None):
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.payload = payload


def now_label() -> str:
    return datetime.now(SH).strftime("%Y-%m-%d %H:%M:%S %z") + " Asia/Shanghai"


def to_shanghai(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    try:
        stamp = float(value)
        if stamp > 1e12:
            stamp = stamp / 1000.0
        return datetime.fromtimestamp(stamp, SH).strftime("%Y-%m-%d %H:%M:%S %z") + " Asia/Shanghai"
    except (OSError, OverflowError, TypeError, ValueError):
        return str(value)


def redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            low = str(key).lower()
            if any(part in low for part in SECRET_KEYS):
                out[key] = "<redacted>" if isinstance(value, str) and value else value
            else:
                out[key] = redact(value)
        return out
    if isinstance(obj, list):
        return [redact(item) for item in obj]
    return obj


def load_token() -> str:
    token = (os.environ.get("JJH_OPERATOR_TOKEN") or "").strip()
    if not token:
        path = (os.environ.get("JJH_OPERATOR_TOKEN_FILE") or "").strip()
        if path:
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    token = handle.read()
            except OSError as exc:
                raise FailLoud("TOKEN_FILE_UNREADABLE", str(exc)) from exc
            token = token.strip()
    if not token:
        raise FailLoud(
            "AUTH_REQUIRED",
            "Set JJH_OPERATOR_TOKEN or JJH_OPERATOR_TOKEN_FILE. "
            "Do not pass a token on the command line.",
        )
    return token


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def loopback_base(value: str) -> str:
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
                 and parsed.port is not None and parsed.username is None and parsed.password is None
                 and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise FailLoud("BASE_NOT_LOOPBACK", "Use http://127.0.0.1:<port> or http://localhost:<port>.")
    if parsed.port == RETIRED_PORT:
        raise FailLoud("BASE_RETIRED", "18765 is retired. Use http://127.0.0.1:18767.")
    return value.rstrip("/")


def request_json(base: str, path: str, headers: Optional[Dict[str, str]], timeout: float) -> Dict[str, Any]:
    if path.startswith("/v24") or "/engines/antigravity_vm" in path or "refresh=1" in path:
        raise FailLoud("RETIRED_PLANE", path)
    url = base.rstrip("/") + path
    req = urllib.request.Request(url, method="GET", headers=headers or {})
    started = now_label()
    t0 = time.perf_counter()
    try:
        with opener().open(req, timeout=timeout) as resp:
            raw = resp.read()
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError as exc:
                raise FailLoud("INVALID_JSON", f"{path} is not JSON",
                               {"body_head": raw[:200].decode("utf-8", "replace")}) from exc
            return {
                "path": path, "ok": True, "status": resp.status, "elapsed_ms": elapsed_ms,
                "started": started, "finished": now_label(), "body": redact(body),
            }
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        try:
            body = redact(json.loads(raw.decode("utf-8")))
        except ValueError:
            body = {"body_head": raw[:400].decode("utf-8", "replace")}
        error = body.get("error") if isinstance(body, dict) else None
        raise FailLoud(
            str(error or f"HTTP_{exc.code}"),
            f"{path} returned HTTP {exc.code}",
            {"path": path, "status": exc.code, "elapsed_ms": elapsed_ms,
             "started": started, "finished": now_label(), "body": body},
        ) from exc
    except urllib.error.URLError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        raise FailLoud("UPSTREAM_UNAVAILABLE", f"{path} failed: {exc.reason}",
                       {"path": path, "elapsed_ms": elapsed_ms, "started": started, "finished": now_label()}) from exc
    except TimeoutError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        raise FailLoud("TIMEOUT", f"{path} exceeded {timeout}s",
                       {"path": path, "elapsed_ms": elapsed_ms, "started": started, "finished": now_label()}) from exc


def require_status(call: Dict[str, Any], expected: int = 200) -> Any:
    if call.get("status") != expected:
        raise FailLoud("UNEXPECTED_STATUS", f"{call.get('path')} HTTP {call.get('status')}", call)
    return call["body"]


def _call_meta(call: Dict[str, Any]) -> Dict[str, Any]:
    return {key: call[key] for key in ("path", "status", "elapsed_ms", "started", "finished")}


def _auth(token: str) -> Dict[str, str]:
    return {"Authorization": "Bearer " + token, "Accept": "application/json"}


def _gather(jobs: List[Tuple[str, Dict[str, str]]], timeout: float, base: str) -> List[Dict[str, Any]]:
    results: List[Optional[Dict[str, Any]]] = [None] * len(jobs)
    errors: List[FailLoud] = []
    with ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        future_map = {
            pool.submit(request_json, base, path, headers, timeout): index
            for index, (path, headers) in enumerate(jobs)
        }
        for future in as_completed(future_map):
            index = future_map[future]
            try:
                results[index] = future.result()
            except FailLoud as exc:
                errors.append(exc)
    if errors:
        first = errors[0]
        first.payload = {"failures": [
            redact({"code": err.code, "detail": err.detail, "payload": err.payload}) for err in errors
        ]}
        raise first
    return [item for item in results if item is not None]


def _delta(value: Any) -> str:
    if isinstance(value, bool) or value is None:
        return "首次"
    if isinstance(value, (int, float)):
        return f"{value:+g}"
    return str(value)


def cmd_status(base: str, token: str, timeout: float) -> Tuple[str, Dict[str, Any]]:
    jobs = [("/healthz", {"Accept": "application/json"})]
    jobs.append(("/v2/admin/health", _auth(token)))
    jobs.extend((f"/v2/admin/local-vms/snapshots?name={name}", _auth(token)) for name in VMS)
    mixed = _gather(jobs, timeout, base)
    healthz = require_status(mixed[0])
    if not isinstance(healthz, dict) or healthz.get("status") != "ok":
        raise FailLoud("HEALTHZ_UNEXPECTED", "GET /healthz did not return {status: ok}", mixed[0])
    admin = require_status(mixed[1])
    if not isinstance(admin, dict) or admin.get("status") not in {"HEALTHY", "DEGRADED"}:
        raise FailLoud("ADMIN_HEALTH_UNEXPECTED", "GET /v2/admin/health missing status", mixed[1])
    vms = []
    for call, expected in zip(mixed[2:], VMS):
        body = require_status(call)
        if (not isinstance(body, dict) or body.get("name") != expected
                or not isinstance(body.get("powered_off"), bool)
                or not isinstance(body.get("snapshots"), list)):
            raise FailLoud("SNAPSHOT_SHAPE_INVALID", call["path"], call)
        names = []
        for row in body["snapshots"]:
            if not isinstance(row, dict) or not isinstance(row.get("name"), str):
                raise FailLoud("SNAPSHOT_SHAPE_INVALID", call["path"], call)
            names.append(row["name"])
        vms.append({"name": expected, "powered_off": body["powered_off"], "snapshots": names})
    lines = [
        "18767 /status",
        f"time     {now_label()}",
        f"healthz  {healthz.get('status')}  (GET /healthz HTTP {mixed[0]['status']}, {mixed[0]['elapsed_ms']} ms)",
        f"admin    {admin.get('status')}  mock_execution={admin.get('mock_execution')}  real_channels={admin.get('real_channels')}",
    ]
    metrics = admin.get("metrics") or {}
    if isinstance(metrics, dict) and "uptime_seconds" in metrics:
        lines.append(f"uptime   {round(float(metrics['uptime_seconds']), 1)} s")
    for vm in vms:
        power = "off" if vm["powered_off"] else "running"
        chain = " -> ".join(vm["snapshots"]) or "(none)"
        lines.append(f"{vm['name']}  power={power}  snapshots={chain}")
    payload = {
        "command": "/status", "probed_at": now_label(), "plane": "18767",
        "calls": [_call_meta(call) for call in mixed],
        "healthz": healthz, "admin_health": admin, "vms": vms,
    }
    return "\n".join(lines), payload


def cmd_models(base: str, token: str, timeout: float) -> Tuple[str, Dict[str, Any]]:
    call = request_json(base, "/api/providers", _auth(token), timeout)
    body = require_status(call)
    rows = body.get("providers") if isinstance(body, dict) else None
    if not isinstance(rows, list):
        raise FailLoud("PROVIDER_SHAPE_INVALID", "GET /api/providers", call)
    by_id = {item.get("id"): item for item in rows if isinstance(item, dict)}
    missing = [provider_id for provider_id in PROVIDERS if provider_id not in by_id]
    if missing:
        raise FailLoud("PROVIDER_MISSING", ", ".join(missing), {"ids": list(by_id)})
    lines = [
        "18767 /models",
        f"time     {now_label()}",
        "source   GET /api/providers  (ProviderRegistry; surface=engines is not a 18767 parameter)",
    ]
    summarized = []
    for provider_id in PROVIDERS:
        item = by_id[provider_id]
        extra = ""
        if provider_id == "grok" and item.get("capability") != "reserved" and item.get("status") != "reserved":
            extra = f"  (expected reserved, got capability={item.get('capability')} status={item.get('status')})"
        lines.append(
            f"{PROVIDER_LABEL[provider_id]:12}  id={provider_id:16}  status={item.get('status')}"
            f"  eligible={item.get('eligible')}  capability={item.get('capability')}{extra}"
        )
        summarized.append({
            "id": provider_id, "label": item.get("label"), "status": item.get("status"),
            "eligible": item.get("eligible"), "capability": item.get("capability"),
        })
    others = [item.get("id") for item in rows if item.get("id") not in PROVIDERS]
    if others:
        lines.append("other registry rows: " + ", ".join(str(item) for item in others))
    if call["elapsed_ms"] > 3000:
        lines.append(f"WARNING: /models took {call['elapsed_ms']} ms (> 3000 ms target).")
    payload = {
        "command": "/models", "probed_at": now_label(), "plane": "18767",
        "calls": [_call_meta(call)], "items": summarized,
        "selected": body.get("selected"), "all_ids": [item.get("id") for item in rows],
    }
    return "\n".join(lines), payload


def cmd_logs(base: str, token: str, timeout: float) -> Tuple[str, Dict[str, Any]]:
    call = request_json(base, "/v2/admin/audit?limit=20", _auth(token), timeout)
    body = require_status(call)
    if isinstance(body, list):
        events = body
        page_meta = {"shape": "array", "count": len(events)}
    elif isinstance(body, dict) and isinstance(body.get("items"), list):
        events = body["items"]
        page_meta = {"shape": "object", "keys": list(body)}
    else:
        raise FailLoud("AUDIT_SHAPE_INVALID", type(body).__name__, call)
    lines = [
        "18767 /logs",
        f"time     {now_label()}",
        f"source   GET /v2/admin/audit?limit=20  ({len(events)} events)",
    ]
    summarized = []
    for event in events:
        if not isinstance(event, dict):
            raise FailLoud("AUDIT_ITEM_INVALID", "non-object event")
        kind = event.get("type") or event.get("event_type")
        task_id = event.get("task_id")
        when = to_shanghai(event.get("created_at"))
        subject = event.get("subject_id")
        lines.append(f"- {when or '?'}  {kind}  task={task_id or '-'}  subject={subject or '-'}")
        summarized.append({
            "type": kind, "task_id": task_id, "subject_id": subject,
            "created_at": event.get("created_at"), "created_at_shanghai": when,
            "event_id": event.get("event_id") or event.get("id"),
        })
    changelog = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "CHANGELOG.md"))
    if os.path.isfile(changelog):
        lines.append("worktree changelog " + changelog)
    payload = {
        "command": "/logs", "probed_at": now_label(), "plane": "18767",
        "calls": [_call_meta(call)], "page": page_meta, "events": summarized,
        "changelog": changelog if os.path.isfile(changelog) else None,
    }
    return "\n".join(lines), payload


def _radar_lines(body: Dict[str, Any]) -> List[str]:
    live = body.get("latest")
    if not isinstance(live, dict):
        return ["latest   未采样"]
    axes = live.get("axes") if isinstance(live.get("axes"), list) else []
    by_id = {item.get("id"): item for item in axes if isinstance(item, dict)}
    lines = [f"快照 {live.get('snapshot_id')} · {live.get('computed_at')}"]
    version = live.get("scoring_version")
    if version:
        lines.append(f"scoring  {version}")
    dimensions = live.get("dimensions") if isinstance(live.get("dimensions"), list) else None
    rows = dimensions if dimensions is not None else axes
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise FailLoud("RADAR_SHAPE_INVALID", "axis row")
        axis_id = row.get("id")
        seen.add(axis_id)
        label = row.get("label") or axis_id
        status = row.get("status")
        axis = by_id.get(axis_id) if dimensions is not None else row
        if status == "待激活":
            lines.append(f"{label}  待激活")
            continue
        if status == "未采样" or axis is None:
            lines.append(f"{label}  未采样")
            continue
        if not isinstance(axis, dict) or not isinstance(axis.get("score"), (int, float)) or isinstance(axis.get("score"), bool):
            lines.append(f"{label}  未采样")
            continue
        note = "  待复验" if status == "待复验" or axis.get("status") == "待复验" else ""
        lines.append(f"{label}  {axis['score']}  {_delta(axis.get('delta'))}  证据覆盖 {axis.get('coverage')}%{note}")
    pending = live.get("pending_dimensions") if isinstance(live.get("pending_dimensions"), list) else []
    for item in pending:
        if not isinstance(item, dict) or item.get("id") in seen:
            continue
        lines.append(f"{item.get('label') or item.get('id')}  {item.get('status') or '待激活'}")
    recommendations = live.get("recommendations") if isinstance(live.get("recommendations"), list) else []
    for item in recommendations[:3]:
        if isinstance(item, dict):
            lines.append(f"- {item.get('label')} · {item.get('proposal')}（{item.get('assigned_to')}）")
    if body.get("background_error"):
        lines.append("巡检异常 " + str(body["background_error"]))
    return lines


def _callback_lines(approval_id: str) -> List[str]:
    return [
        f"callback POST {CALLBACK_PATH}{approval_id}",
        'body     {"approved": true}  or  {"approved": false}',
        "auth     independent reviewer bearer; the requester cannot self-approve",
        "gate     this read-only tool does not submit the decision",
    ]


def cmd_evolution(command: str, base: str, token: str, timeout: float) -> Tuple[str, Dict[str, Any]]:
    target = {"chronicle": "chronicle?limit=8", "radar": "radar?limit=2",
              "evolution-approvals": "approvals"}[command]
    call = request_json(base, "/v2/admin/evolution/" + target, _auth(token), timeout)
    body = require_status(call)
    if not isinstance(body, dict):
        raise FailLoud("EVOLUTION_SHAPE_INVALID", call["path"])
    lines = [f"18767 /{command}", f"time     {now_label()}"]
    if command == "radar":
        lines.extend(_radar_lines(body))
    else:
        rows = body.get("items")
        if not isinstance(rows, list):
            raise FailLoud("EVOLUTION_SHAPE_INVALID", call["path"])
        if command == "chronicle":
            for row in rows:
                if not isinstance(row, dict):
                    raise FailLoud("EVOLUTION_SHAPE_INVALID", "chronicle row")
                lines.append(f"- {row.get('occurred_at')} · {row.get('phase')} · {row.get('summary')}")
            if body.get("projection_error"):
                lines.append("导出异常 " + str(body["projection_error"]))
            if not rows:
                lines.append("暂无记录")
        else:
            lines.append("推送配置 " + str(body.get("push") or "disabled"))
            pending = [row for row in rows if isinstance(row, dict) and row.get("status") == "awaiting_approval"]
            for row in pending:
                approval_id = row.get("approval_id") or "-"
                lines.append(
                    f"- {approval_id} · {row.get('title')} · push={row.get('push_status')} · {row.get('approval_link')}"
                )
                if isinstance(approval_id, str) and approval_id.startswith(("eva_", "wfa_")):
                    lines.extend(_callback_lines(approval_id))
            if not pending:
                lines.append("暂无待审批任务")
            lines.append("callback contract POST /v2/admin/evolution/approvals/{id}  body {\"approved\": bool}")
            lines.append("receipts do not approve; decide() is the only ticket transition")
    return "\n".join(lines), {
        "command": "/" + command, "probed_at": now_label(), "plane": "18767",
        "data": body, "elapsed_ms": call["elapsed_ms"],
    }


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read-only 18767 mobile commander")
    parser.add_argument("command", help=", ".join(sorted(COMMANDS)) + " (optional slash)")
    parser.add_argument("--base", default=os.environ.get("JJH_PLATFORM_BASE") or DEFAULT_BASE)
    parser.add_argument("--timeout", type=float, default=15.0, help="per-request timeout in seconds")
    parser.add_argument("--json", action="store_true", help="print JSON instead of the text card")
    args = parser.parse_args(argv)
    command = args.command.strip().lower()
    if command.startswith("/"):
        command = command[1:]
    if command not in COMMANDS:
        raise FailLoud("UNKNOWN_COMMAND", "allowed: " + " ".join("/" + item for item in sorted(COMMANDS)))
    args.command = command
    return args


def main(argv: Optional[List[str]] = None) -> int:
    started = time.perf_counter()
    try:
        args = parse_args(sys.argv[1:] if argv is None else argv)
        args.base = loopback_base(args.base)
        token = load_token()
        if args.command == "status":
            card, payload = cmd_status(args.base, token, args.timeout)
        elif args.command == "models":
            card, payload = cmd_models(args.base, token, args.timeout)
        elif args.command == "logs":
            card, payload = cmd_logs(args.base, token, args.timeout)
        else:
            card, payload = cmd_evolution(args.command, args.base, token, args.timeout)
        total_ms = round((time.perf_counter() - started) * 1000, 1)
        payload["total_elapsed_ms"] = total_ms
        payload["target_ms"] = 3000
        payload["within_target"] = total_ms <= 3000
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(card)
            print(f"latency  {total_ms} ms  within_3s={payload['within_target']}")
        return 2 if total_ms > 3000 else 0
    except FailLoud as exc:
        total_ms = round((time.perf_counter() - started) * 1000, 1)
        report = {
            "ok": False, "error": exc.code, "detail": exc.detail, "payload": redact(exc.payload),
            "total_elapsed_ms": total_ms, "probed_at": now_label(),
        }
        print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
