"""V4.0 Stage 4: DeepSeek Harness inspection, event parser, contract runner, and safety gates.

Checks the actual installed ``${PROVIDER_HOME}\\DeepSeek Harness.exe`` desktop binary,
``${DEVTOOLS_ROOT}\\deepseek-probes\\harness-watch\\dsh-read.js``, Node 24 zstd support,
and ``${USER_PROFILE}\\.dsh\\sessions`` availability. Real autonomous headless CLI
execution remains ``BLOCKED`` until a verified headless CLI/API with quota telemetry
and OS-level workspace isolation is present, while manual backend selection, session
import/parsing, honest model/completeness provenance, and Codex independent review
run end-to-end cleanly.
"""

from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Dict, List, Optional, Sequence

from .v40_conversation import sanitize_payload, sanitize_text


DEFAULT_DEEPSEEK_EXE = Path(r"${PROVIDER_HOME}\DeepSeek Harness.exe")
DEFAULT_DSH_READ_JS = Path(r"${DEVTOOLS_ROOT}\deepseek-probes\harness-watch\dsh-read.js")
DEFAULT_DSH_SESSIONS_DIR = Path(r"${USER_PROFILE}\.dsh\sessions")


def _file_sha256_head(path: Path) -> Optional[str]:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def inspect_deepseek_harness(
    *,
    binary_override: Optional[Path] = None,
    sessions_dir_override: Optional[Path] = None,
) -> Dict[str, Any]:
    """Read-only probe of installed DeepSeek Harness capabilities, quota, and blockers."""
    exe = Path(binary_override or DEFAULT_DEEPSEEK_EXE)
    installed = exe.is_file()
    exe_sha = _file_sha256_head(exe) if installed else None

    node_path = shutil.which("node")
    zstd_supported = False
    if node_path:
        with suppress(OSError, subprocess.SubprocessError):
            probe = subprocess.run(
                [node_path, "-e", "const z=require('zlib'); process.stdout.write(String(typeof z.zstdDecompressSync==='function'))"],
                capture_output=True,
                text=True,
                timeout=5,
                shell=False,
            )
            zstd_supported = probe.returncode == 0 and probe.stdout.strip() == "true"

    sessions_root = Path(sessions_dir_override or DEFAULT_DSH_SESSIONS_DIR)
    sessions_archive_present = sessions_root.is_dir()
    session_file_count = 0
    if sessions_archive_present:
        with suppress(OSError):
            session_file_count = sum(1 for _ in sessions_root.rglob("*.jsonl.zstd"))

    missing_requirements = [
        "DeepSeek Harness 0.2.1-rc.3 为 Electron 桌面 GUI 应用，未暴露无头非交互式 --print / JSON 执行 CLI 或 HTTP 任务接口",
        "缺少独立的非付费额度查询 API，无法自动读取当前实时额度余量（quota_status=unknown）",
        "Windows 宿主缺少针对任务的 OS 级文件系统隔离沙箱（禁止在宿主开发账号下直接代跑未隔离修改/测试）",
    ]
    if not installed:
        missing_requirements.insert(0, f"未检测到可执行文件：{exe}")

    return {
        "backend_id": "deepseek_harness",
        "display_name": "DeepSeek Harness (0.2.1-rc.3)",
        "installed": installed,
        "executable_path": str(exe) if installed else None,
        "executable_sha256": exe_sha,
        "session_reader_script_present": DEFAULT_DSH_READ_JS.is_file(),
        "node_path": node_path,
        "node_zstd_supported": zstd_supported,
        "sessions_archive_present": sessions_archive_present,
        "session_archive_count": session_file_count,
        "headless_cli_supported": False,
        "real_auto_execution": "BLOCKED",
        "channel_kind": "blocked",
        "requires_manual_claim": True,
        "can_submit_contract_or_manual": True,
        "quota_status": "unknown (无自动远程额度接口，待人工核对桌面端额度)",
        "os_sandbox_ready": False,
        "blocker_reason": "; ".join(missing_requirements),
        "missing_requirements": missing_requirements,
        "retest_command": (
            "py -3 -X utf8 -B tools/launch_d_platform.py --exec "
            "py -3 -X utf8 -B -m unittest tests.test_v40_quad_workflow.V40DeepSeekHarnessTests -v"
        ),
        "future_multi_backend_plan": {
            "scope": "多后端自动派单、跨机器运行与对外部署列入后续阶段",
            "entry_conditions": [
                "已验证可编程无头执行入口或受控桥协议回执",
                "已接入可机读且带时间戳的实时额度接口",
                "OS 级工作区/容器/低权限沙箱通过独立验收",
                "跨机/外部部署获明确用户授权并配置独立 TLS/鉴权凭据",
            ],
        },
    }


def parse_deepseek_session_events(events: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Parse ``session.v4.jsonl`` event stream cleanly without faking model IDs or success."""
    session_id = None
    cwd = None
    title = None
    requested_model: Optional[str] = None
    actual_model: Optional[str] = None
    model_display_name: Optional[str] = None
    model_evidence_source = "none"
    turns: List[Dict[str, Any]] = []
    pending_approvals: Dict[str, Dict[str, Any]] = {}
    end_reason: Optional[Dict[str, Any]] = None
    tool_denials: List[Dict[str, Any]] = []
    user_messages: List[str] = []
    assistant_messages: List[str] = []
    tool_events: List[Dict[str, Any]] = []
    usage_total: Dict[str, int] = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    has_usage = False

    for idx, ev in enumerate(events or [], 1):
        if not isinstance(ev, dict):
            continue
        etype = ev.get("type")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        if etype == "session":
            session_id = ev.get("id") or session_id
            cwd = ev.get("cwd") or cwd
            if data.get("requested_model"):
                requested_model = str(data["requested_model"])
        elif etype == "session/title":
            if data.get("title"):
                title = sanitize_text(str(data["title"]))[0]
        elif etype == "turn/start":
            t_idx = int(data.get("turn") or (len(turns) + 1))
            t_req = str(data.get("requested_model") or requested_model or "default")
            turns.append(
                {
                    "turn_index": t_idx,
                    "requested_model": t_req,
                    "actual_model": None,
                    "model_display_name": None,
                    "confirmation_status": "unconfirmed",
                    "evidence_source": "none",
                }
            )
        elif etype == "turn/end":
            end_reason = data.get("reason") if isinstance(data.get("reason"), dict) else {"kind": str(data.get("reason") or "unknown")}
            # Only structured provider metadata/model_id confirms actual_model
            mid = data.get("model_id") or data.get("actual_model") or (data.get("usage") or {}).get("model_id")
            if mid and isinstance(mid, str) and mid.strip():
                actual_model = mid.strip()
                model_evidence_source = "provider_event:turn/end.model_id"
                if turns:
                    turns[-1]["actual_model"] = actual_model
                    turns[-1]["confirmation_status"] = "confirmed"
                    turns[-1]["evidence_source"] = model_evidence_source
            elif data.get("model_display_name"):
                model_display_name = str(data["model_display_name"])
                if not actual_model:
                    model_evidence_source = "turn/end.model_display_name"
                if turns:
                    turns[-1]["model_display_name"] = model_display_name
                    turns[-1]["confirmation_status"] = "display_name_only"
                    turns[-1]["evidence_source"] = "turn/end.model_display_name"
            if isinstance(data.get("usage"), dict):
                has_usage = True
                for k in ("input_tokens", "output_tokens", "total_tokens"):
                    if isinstance(data["usage"].get(k), int):
                        usage_total[k] += int(data["usage"][k])
        elif etype == "user/message":
            content = data.get("content") or (data.get("message") or {}).get("content") or []
            parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            txt = sanitize_text("\n".join(parts))[0].strip()
            if txt:
                user_messages.append(txt)
        elif etype == "assistant/message":
            msg = data.get("message") if isinstance(data.get("message"), dict) else data
            content = msg.get("content") or []
            parts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            txt = sanitize_text("\n".join(parts))[0].strip()
            if txt:
                assistant_messages.append(txt)
            meta = msg.get("metadata") if isinstance(msg.get("metadata"), dict) else {}
            mid = meta.get("model_id") or msg.get("model_id")
            if mid and isinstance(mid, str) and mid.strip():
                actual_model = mid.strip()
                model_evidence_source = "response_metadata:assistant/message.metadata.model_id"
                if turns:
                    turns[-1]["actual_model"] = actual_model
                    turns[-1]["confirmation_status"] = "confirmed"
                    turns[-1]["evidence_source"] = model_evidence_source
        elif etype == "approval/asked":
            aid = str(data.get("id") or f"apr-{idx}")
            pending_approvals[aid] = {"id": aid, "tool": data.get("toolName"), "reason": sanitize_text(str(data.get("reason") or ""))[0]}
        elif etype == "approval/decided":
            aid = str(data.get("id") or "")
            dec = pending_approvals.pop(aid, None)
            if data.get("approved") is False or data.get("decision") == "denied":
                tool_denials.append({"id": aid, "tool": (dec or {}).get("tool") or data.get("toolName"), "reason": "approval_denied"})
        elif etype == "tool/call":
            clean_ev, _ = sanitize_payload({"name": data.get("name"), "arguments": data.get("arguments")})
            tool_events.append(clean_ev)
        elif etype == "tool/result":
            clean_ev, _ = sanitize_payload(data)
            tool_events.append(clean_ev)
            if data.get("is_error") or data.get("status") in ("denied", "blocked", "TOOL_ERROR"):
                tool_denials.append({"tool": data.get("name"), "error": clean_ev.get("error") or clean_ev.get("status")})

    end_kind = (end_reason or {}).get("kind") if isinstance(end_reason, dict) else None
    incomplete = bool(
        not assistant_messages
        or pending_approvals
        or (end_kind not in (None, "completed"))
    )
    if actual_model:
        model_confirmation_status = "confirmed"
    elif model_display_name:
        model_confirmation_status = "display_name_only"
    else:
        model_confirmation_status = "unconfirmed"

    if tool_denials or pending_approvals or end_kind in ("blocked", "aborted", "interrupted"):
        outcome_status = "BLOCKED"
    elif end_kind in ("error", "max-tokens") or not assistant_messages:
        outcome_status = "FAILED"
    elif end_kind == "completed":
        outcome_status = "SUCCESS"
    else:
        outcome_status = "UNKNOWN"

    return {
        "session_id": session_id,
        "cwd": cwd,
        "title": title,
        "requested_model": requested_model or (turns[0]["requested_model"] if turns else "default"),
        "actual_model": actual_model,
        "model_display_name": model_display_name,
        "model_confirmation_status": model_confirmation_status,
        "model_evidence_source": model_evidence_source,
        "completeness_status": "incomplete" if incomplete else "complete",
        "outcome_status": outcome_status,
        "end_reason": end_kind,
        "pending_approvals": list(pending_approvals.values()),
        "tool_denials": tool_denials,
        "user_messages": user_messages,
        "assistant_messages": assistant_messages,
        "tool_events": tool_events,
        "turns": turns,
        "usage": usage_total if has_usage else {"status": "unknown"},
    }
