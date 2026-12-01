"""Real GrokBot Desktop CLI connector for JJH Builds V4.0 Control Center.

Provides non-interactive, fail-closed subcommands (`quota`, `submit`, `status`,
`summary`) designed to be invoked directly from Windows PowerShell 7 by GrokBot
Desktop (`BoB`) or an operator without embedding Bearer tokens in chat text,
CLI command lines, git repos, logs, or screenshots.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.d_runtime import DEFAULT_D_RUNTIME_ROOT
from core.v40_bridges import evaluate_grok_quota_snapshot
from core.v40_conversation import sanitize_payload, sanitize_text


DEFAULT_CLIENT_CONFIG = DEFAULT_D_RUNTIME_ROOT / "secrets" / "grokbot-client.json"
DEFAULT_QUOTA_SNAPSHOT = Path(r"${WORK_CACHE_ROOT}\GrokBotOps\quota-snapshot.json")
DEFAULT_CAPTURE_SCRIPT = Path(r"${WORK_CACHE_ROOT}\GrokBotOps\capture-quota.ps1")
DEFAULT_PWSH_EXE = Path(r"${DEVTOOLS_ROOT}\PowerShell7\pwsh.exe")


def _find_pwsh() -> Optional[str]:
    if DEFAULT_PWSH_EXE.is_file():
        return str(DEFAULT_PWSH_EXE)
    return shutil.which("pwsh")


def load_client_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    path = Path(config_path or os.environ.get("JJH_GROKBOT_CONFIG") or DEFAULT_CLIENT_CONFIG)
    if not path.is_file():
        raise FileNotFoundError(
            f"GrokBot client config not found at {path}. "
            "Start the JJH Builds platform server first (`py -3 -X utf8 -B tools/launch_d_platform.py --serve --port 18767`) "
            "to generate the D-drive loopback config."
        )
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    token = str(data.get("grokbot_token") or "").strip()
    base_url = str(data.get("base_url") or "http://127.0.0.1:18767").rstrip("/")
    if not token:
        raise ValueError(f"grokbot_token missing inside {path}")
    return {
        "config_path": str(path),
        "base_url": base_url,
        "project_id": str(data.get("project_id") or "demo"),
        "grokbot_token": token,
        "quota_snapshot_path": str(data.get("quota_snapshot_path") or DEFAULT_QUOTA_SNAPSHOT),
        "capture_quota_script": str(data.get("capture_quota_script") or DEFAULT_CAPTURE_SCRIPT),
    }


def inspect_quota_file(
    quota_path: Path,
    *,
    capture: bool = False,
    capture_script: Optional[Path] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Read (or read-only UI-capture) ``quota-snapshot.json`` without calling models."""
    capture_note = None
    if capture:
        pwsh = _find_pwsh()
        script = Path(capture_script or DEFAULT_CAPTURE_SCRIPT)
        if not pwsh or not script.is_file():
            return {
                "ok": False,
                "error_code": "QUOTA_CAPTURE_UNAVAILABLE",
                "snapshot_path": str(quota_path),
                "quota_gate": {"allowed": False, "mode": "unknown", "reason": "capture_script_or_pwsh_missing"},
                "next_action": "请确认 PowerShell 7 与 ${WORK_CACHE_ROOT}\\GrokBotOps\\capture-quota.ps1 存在，或打开 Grok Bot「设置 → 用量与账单」后手动运行 capture-quota.ps1。",
            }
        quota_path.parent.mkdir(parents=True, exist_ok=True)
        proc = subprocess.run(
            [pwsh, "-NoProfile", "-NonInteractive", "-File", str(script), "-Destination", str(quota_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
        )
        if proc.returncode != 0:
            err_msg, _ = sanitize_text((proc.stderr or proc.stdout or "").strip())
            return {
                "ok": False,
                "error_code": "QUOTA_CAPTURE_FAILED",
                "snapshot_path": str(quota_path),
                "quota_gate": {"allowed": False, "mode": "unknown", "reason": "ui_panel_not_ready"},
                "detail": err_msg[:300],
                "next_action": "未调用任何模型。请先在 Grok Bot 打开「设置 → 用量与账单」页面，再重试采样额度。",
            }
        capture_note = "captured_readonly_from_grok_bot_ui"

    if not quota_path.is_file():
        return {
            "ok": False,
            "error_code": "QUOTA_SNAPSHOT_MISSING",
            "snapshot_path": str(quota_path),
            "quota_gate": {"allowed": False, "mode": "unknown", "reason": "quota_invalid_or_missing"},
            "next_action": "额度快照文件不存在。请先在 Grok Bot 打开「设置 → 用量与账单」并运行 capture-quota.ps1。",
        }

    try:
        snapshot = json.loads(quota_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return {
            "ok": False,
            "error_code": "QUOTA_SNAPSHOT_INVALID",
            "snapshot_path": str(quota_path),
            "quota_gate": {"allowed": False, "mode": "unknown", "reason": "quota_invalid_or_missing"},
            "detail": type(exc).__name__,
            "next_action": "额度快照 JSON 无法解析，请重新运行 read-only capture-quota.ps1 采样。",
        }

    ref_now = now or datetime.now(timezone.utc)
    gate = evaluate_grok_quota_snapshot(snapshot, now=ref_now)
    age_seconds: Optional[float] = None
    try:
        raw_ts = str(snapshot.get("checked_at") or "").strip()
        if raw_ts.endswith("Z"):
            raw_ts = raw_ts[:-1] + "+00:00"
        age_seconds = round((ref_now - datetime.fromisoformat(raw_ts)).total_seconds(), 1)
    except Exception:
        age_seconds = None

    next_action = "额度充足且快照有效，可执行发单。"
    if not gate["allowed"]:
        reason = gate.get("reason")
        if reason == "preserve_last_10_percent":
            next_action = f"已使用 {gate.get('used_percent')}%（>=90% 保留阈值），fail-closed 暂停自动派发，等待额度恢复后再发。"
        elif reason == "quota_snapshot_stale_or_future":
            next_action = f"额度快照已过期（距今 {age_seconds}s > 900s）。请在 Grok Bot 打开「设置 → 用量与账单」并运行 capture-quota.ps1 刷新后发单。"
        else:
            next_action = "额度快照字段无效或缺少签名来源，fail-closed 阻断。"

    return {
        "ok": bool(gate["allowed"]),
        "error_code": None if gate["allowed"] else "QUOTA_GATE_BLOCKED",
        "snapshot_path": str(quota_path),
        "capture_note": capture_note,
        "age_seconds": age_seconds,
        "quota_gate": gate,
        "snapshot": sanitize_payload(snapshot)[0],
        "next_action": next_action,
    }


def _http_json(
    base_url: str,
    method: str,
    path: str,
    token: str,
    *,
    body: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    req_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }
    raw_body: Optional[bytes] = None
    if body is not None:
        req_headers["Content-Type"] = "application/json; charset=utf-8"
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if headers:
        req_headers.update(headers)
    req = Request(url, data=raw_body, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        err_text = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(err_text)
        except ValueError:
            parsed = {"error": f"HTTP_{exc.code}", "detail": err_text[:300]}
        clean, _ = sanitize_payload(parsed)
        raise RuntimeError(f"HTTP_{exc.code}: {json.dumps(clean, ensure_ascii=False)}") from exc
    except URLError as exc:
        raise RuntimeError(
            f"JJH Builds server unreachable at {base_url}: {exc.reason}. "
            "Start server via `py -3 -X utf8 -B tools/launch_d_platform.py --serve --port 18766`."
        ) from exc


def cmd_submit(args: argparse.Namespace) -> int:
    cfg = load_client_config(args.config)
    quota_path = Path(args.quota_file or cfg["quota_snapshot_path"])
    quota_check = inspect_quota_file(
        quota_path,
        capture=args.capture_quota,
        capture_script=Path(cfg["capture_quota_script"]),
    )
    if not quota_check["ok"] and not args.record_quota_block_on_server:
        print(json.dumps(sanitize_payload(quota_check)[0], ensure_ascii=False, indent=2))
        return 3

    bridge_req_id = (args.bridge_request_id or str(uuid4())).lower()
    digest = hashlib.sha256(
        f"{args.project_id or cfg['project_id']}|{args.title}|{args.task_description}|{bridge_req_id}".encode("utf-8")
    ).hexdigest()[:20]
    idem_key = args.idempotency_key or f"gb-{digest}"
    criteria: List[str] = [s.strip() for s in (args.acceptance or "").split(";") if s.strip()]
    if not criteria:
        criteria = [
            "Edge双配置Cookie与localStorage相互隔离",
            "关闭重开后持久化验证通过",
            "全部运行数据与临时文件收敛在D盘受管目录",
        ]

    payload: Dict[str, Any] = {
        "project_id": args.project_id or cfg["project_id"],
        "title": args.title,
        "task_description": args.task_description or args.title,
        "requested_model": args.requested_model,
        "execution_backend": args.execution_backend,
        "bridge_request_id": bridge_req_id,
        "acceptance_criteria": criteria,
        "grok_quota_snapshot": quota_check.get("snapshot"),
    }
    resp = _http_json(
        cfg["base_url"],
        "POST",
        "/v2/admin/antigravity/tasks",
        cfg["grokbot_token"],
        body=payload,
        headers={"Idempotency-Key": idem_key},
    )
    task_id = resp["task_id"]
    out = sanitize_payload(
        {
            "ok": resp.get("state") != "failed",
            "task_id": task_id,
            "bridge_request_id": bridge_req_id,
            "idempotency_key": idem_key,
            "project_id": resp.get("project") or cfg["project_id"],
            "title": resp.get("title"),
            "state": resp.get("state"),
            "execution_backend": args.execution_backend,
            "quota_gate": resp.get("quota_gate") or quota_check["quota_gate"],
            "control_center_url": f"{cfg['base_url']}/v24/",
            "query_status_cmd": f"pwsh -NoProfile -NonInteractive -File \"{Path(__file__).with_name('jjh-grokbot-task.ps1')}\" -Action Status -TaskId {task_id}",
            "query_summary_cmd": f"pwsh -NoProfile -NonInteractive -File \"{Path(__file__).with_name('jjh-grokbot-task.ps1')}\" -Action Summary -TaskId {task_id}",
            "next_action": "请操作员在控制中心审批放行后，由 Antigravity 桌面端人工领取并交付，再由 Codex 独立复核。",
        }
    )[0]
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 3


def cmd_query(args: argparse.Namespace) -> int:
    cfg = load_client_config(args.config)
    summary = _http_json(cfg["base_url"], "GET", f"/v2/tasks/{args.task_id}/summary", cfg["grokbot_token"])
    out = sanitize_payload(summary)[0]
    if args.action == "status":
        compact = {
            "task_id": out.get("task_id"),
            "title": out.get("title"),
            "state": out.get("state"),
            "handler": out.get("handler"),
            "handoff_label": out.get("handoff_label"),
            "grokbot_channel_status": out.get("grokbot_channel_status"),
            "independent_review_status": (out.get("independent_review") or {}).get("status_label"),
            "failure_reason": out.get("failure_reason"),
            "next_action": out.get("next_action"),
        }
        print(json.dumps(compact, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["quota", "submit", "status", "summary"])
    p.add_argument("--config", type=Path, default=None, help="Override D-drive grokbot-client.json path.")
    p.add_argument("--quota-file", type=Path, default=None, help="Override quota-snapshot.json path.")
    p.add_argument("--capture-quota", action="store_true", help="Read-only UI capture via capture-quota.ps1 before checking quota.")
    p.add_argument("--record-quota-block-on-server", action="store_true", help="Also submit blocked snapshot to platform server to persist QUOTA_GATE_BLOCKED task record.")
    p.add_argument("--project-id", default=None)
    p.add_argument("--title", default="验证 JJH Browser 的两个 Edge 配置是否隔离")
    p.add_argument(
        "--task-description",
        default="在 D 盘受管目录创建或运行两个独立 JJH Browser Edge 配置，验证 Cookie 与 localStorage 隔离、关闭重开持久化及真实桌面 Edge 执行证据。",
    )
    p.add_argument("--requested-model", default="default")
    p.add_argument("--execution-backend", default="antigravity_manual_handoff")
    p.add_argument("--acceptance", default="")
    p.add_argument("--bridge-request-id", default=None)
    p.add_argument("--idempotency-key", default=None)
    p.add_argument("--task-id", default=None)
    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.action == "quota":
            cfg_quota = Path(args.quota_file) if args.quota_file else None
            if cfg_quota is None:
                try:
                    cfg_quota = Path(load_client_config(args.config)["quota_snapshot_path"])
                except FileNotFoundError:
                    cfg_quota = DEFAULT_QUOTA_SNAPSHOT
            res = inspect_quota_file(cfg_quota, capture=args.capture_quota)
            print(json.dumps(sanitize_payload(res)[0], ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 3
        if args.action == "submit":
            return cmd_submit(args)
        if not args.task_id:
            print(json.dumps({"ok": False, "error": "TASK_ID_REQUIRED"}), file=sys.stderr)
            return 2
        return cmd_query(args)
    except Exception as exc:
        clean_err, _ = sanitize_text(str(exc))
        print(json.dumps({"ok": False, "error": clean_err}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
