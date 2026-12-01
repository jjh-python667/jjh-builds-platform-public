"""V4.0 M1: Execution & Conversation Timeline, Model Provenance Verifier,
Secret Sanitizer, Multi-Turn Stream-JSON Importer, and Markdown/JSON Exporter.

Guarantees:
* Only marks ``actual_model`` as ``confirmed`` (``实际模型已确认``) when structured
  provider events, response metadata, or verifiable execution receipts provide
  an explicit model identifier.
* When only a display name is returned without a model ID, marks
  ``display_name_only`` (``仅展示名称，模型 ID 未确认``).
* When no model identifier is returned (e.g. ``agy`` 1.5.x ``stream-json`` logs
  that only emit ``usage`` token counts), marks ``unconfirmed``
  (``实际模型未确认``) with an explicit reason.
* Supports per-turn model tracking and ``model_switch`` events when fallback or
  switching occurs across turns.
* Deduplicates repeated timeline events by deterministic ``event_uid`` and marks
  ``incomplete`` (``记录不完整``) when visible responses are empty or streams are
  truncated.
* Scrubs tokens, API keys, passwords, cookies, and auth query parameters before
  SQLite storage and before Markdown/JSON export.
"""
from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .v23_agents import json_text
from .v40_antigravity_cli import ParsedStreamJson, parse_stream_json


# ------------------------------------------------------------ Secret Sanitizer
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._\-~+/]{8,}=*")
_API_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{16,}|glpat-[A-Za-z0-9_-]{12,}|xox[baprs]-[A-Za-z0-9-]{10,})\b"
)
_ENV_KEY_RE = re.compile(
    r"(?i)\b((?:JJH_[A-Z0-9_]*KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|GOOGLE_API_KEY|API_TOKEN|ACCESS_TOKEN|SECRET_KEY|PASSWORD)\s*[:=]\s*)([^\s,;\"'}\]]+)"
)
_COOKIE_HEADER_RE = re.compile(r"(?im)^(\s*(?:Set-Cookie|Cookie)\s*:\s*)(.+)$")
_COOKIE_INLINE_RE = re.compile(r"(?i)\b((?:Set-Cookie|Cookie)\s*:\s*)([^\r\n;\"']+(?:;\s*[^\r\n\"']+)*)")
_AUTH_QUERY_RE = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|id_token|api_key|apikey|key|secret|password|passwd|sig|signature|code|auth)=)([^&#\s\"')>]+)"
)
_JSON_SECRET_FIELD_RE = re.compile(
    r'(?i)("(?:password|passwd|secret|token|access_token|refresh_token|api_key|apikey|authorization|cookie|set-cookie|session_token|client_secret)"\s*:\s*")([^"]+)(")'
)
_SENSITIVE_DICT_KEYS = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "authorization",
        "cookie",
        "set-cookie",
        "session_token",
        "client_secret",
        "private_key",
    }
)


def sanitize_text(value: Any) -> Tuple[str, int]:
    """Scrub tokens, API keys, passwords, cookies, and auth query parameters."""
    if value is None:
        return "", 0
    text = str(value)
    if not text:
        return "", 0
    total_redactions = 0

    def _sub(pattern: re.Pattern, repl: str, src: str) -> str:
        nonlocal total_redactions
        new_text, count = pattern.subn(repl, src)
        total_redactions += count
        return new_text

    text = _sub(_BEARER_RE, r"\1[REDACTED_TOKEN]", text)
    text = _sub(_API_KEY_RE, "[REDACTED_KEY]", text)
    text = _sub(_ENV_KEY_RE, r"\1[REDACTED_SECRET]", text)
    text = _sub(_COOKIE_HEADER_RE, r"\1[REDACTED_COOKIE]", text)
    text = _sub(_COOKIE_INLINE_RE, r"\1[REDACTED_COOKIE]", text)
    text = _sub(_AUTH_QUERY_RE, r"\1[REDACTED_AUTH_PARAM]", text)
    text = _sub(_JSON_SECRET_FIELD_RE, r"\1[REDACTED_SECRET]\3", text)
    return text, total_redactions


def sanitize_payload(obj: Any) -> Tuple[Any, int]:
    """Recursively sanitize a JSON-like structure and return ``(sanitized, count)``."""
    if isinstance(obj, dict):
        out: Dict[str, Any] = {}
        count = 0
        for k, v in obj.items():
            key_str = str(k)
            if key_str.lower().strip() in _SENSITIVE_DICT_KEYS:
                out[key_str] = "[REDACTED_SECRET]"
                count += 1
            else:
                sv, sc = sanitize_payload(v)
                out[key_str] = sv
                count += sc
        return out, count
    if isinstance(obj, (list, tuple)):
        out_list = []
        count = 0
        for item in obj:
            sv, sc = sanitize_payload(item)
            out_list.append(sv)
            count += sc
        return out_list, count
    if isinstance(obj, str):
        return sanitize_text(obj)
    return obj, 0


# --------------------------------------------------------- Model Provenance
MODEL_CONFIRMATION_LABELS = {
    "confirmed": "实际模型已确认",
    "display_name_only": "仅返回展示名称（模型 ID 未确认）",
    "unconfirmed": "实际模型未确认",
}

COMPLETENESS_LABELS = {
    "complete": "记录完整",
    "incomplete": "记录不完整",
}


def evaluate_model_provenance(
    *,
    provider: str = "google-antigravity",
    backend: str = "mock_synthetic",
    agent_id: str = "antigravity-candidate",
    requested_model: Optional[str] = None,
    actual_model: Optional[str] = None,
    model_display_name: Optional[str] = None,
    model_evidence_source: Optional[str] = None,
    conversation_id: Optional[str] = None,
    turns: Optional[Sequence[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute honest model confirmation status and user-visible labels."""
    req = (requested_model or "").strip() or "default"
    act = (actual_model or "").strip() or None
    disp = (model_display_name or "").strip() or None
    ev_src = (model_evidence_source or "").strip() or "none"

    # Only mark confirmed when both an explicit actual_model ID and a verifiable
    # structured evidence source exist.
    verifiable_sources = (
        "init.",
        "step_update.",
        "result.",
        "provider_event:",
        "response_metadata:",
        "execution_receipt:",
        "synthetic_receipt:",
    )
    has_verifiable_source = any(ev_src.startswith(prefix) for prefix in verifiable_sources)

    if act and has_verifiable_source:
        status = "confirmed"
    elif disp or (act and not has_verifiable_source):
        status = "display_name_only"
        if not disp and act:
            disp = act
            act = None
    else:
        status = "unconfirmed"
        act = None
        if ev_src == "none":
            ev_src = "unconfirmed: 后端日志仅含执行步骤与用量，未提供可校验模型 ID"

    turn_records = list(turns or [])
    fallback_count = sum(1 for t in turn_records if t.get("fallback_from") or t.get("switched"))

    return {
        "provider": provider or "google-antigravity",
        "backend": backend or "mock_synthetic",
        "agent_id": agent_id or "antigravity-candidate",
        "requested_model": req,
        "requested_model_label": "默认（按配置）" if req == "default" else req,
        "actual_model": act,
        "actual_model_label": (
            act
            if status == "confirmed"
            else (f"{disp}（未确认模型 ID）" if status == "display_name_only" else "实际模型未确认")
        ),
        "model_display_name": disp,
        "model_confirmation_status": status,
        "model_confirmation_label": MODEL_CONFIRMATION_LABELS[status],
        "model_evidence_source": ev_src,
        "provider_conversation_id": conversation_id,
        "turns": turn_records,
        "fallback_or_switch_count": fallback_count,
    }


def make_event_uid(attempt_id: str, turn_index: int, dedupe_key: str) -> str:
    raw = f"{attempt_id}:{turn_index}:{dedupe_key}".encode("utf-8")
    return "tev_" + hashlib.sha256(raw).hexdigest()[:28]


# ----------------------------------------- Multi-Turn Stream-JSON Transcript Parser
@dataclass
class TurnTranscript:
    turn_index: int
    prompt: Optional[str]
    requested_model: str
    parsed: ParsedStreamJson
    exit_code: Optional[int] = None
    source_label: str = "stream-json"


def split_and_parse_stream_turns(
    raw_text: str,
    *,
    prompts: Sequence[str] = (),
    requested_models: Sequence[str] = (),
    source_label: str = "stream-json",
) -> List[TurnTranscript]:
    """Split a single or multi-turn ``stream-json`` log into ``TurnTranscript`` items.

    Whenever a new ``{"event":"init"...}`` appears after steps/results have already
    been seen, or when explicit turn boundaries are present, starts a new turn.
    """
    chunks: List[List[str]] = []
    current: List[str] = []
    seen_event_in_current = False
    seen_post_init_in_current = False

    for line in (raw_text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        is_init = False
        if stripped.startswith("{"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict) and obj.get("event") == "init":
                    is_init = True
            except ValueError:
                pass
        if is_init and seen_event_in_current and seen_post_init_in_current:
            chunks.append(current)
            current = [stripped]
            seen_event_in_current = True
            seen_post_init_in_current = False
            continue
        current.append(stripped)
        if stripped.startswith("{"):
            seen_event_in_current = True
            if not is_init:
                seen_post_init_in_current = True

    if current:
        chunks.append(current)

    turns: List[TurnTranscript] = []
    for idx, lines in enumerate(chunks, start=1):
        parsed = parse_stream_json("\n".join(lines))
        prompt = prompts[idx - 1] if idx - 1 < len(prompts) else None
        req_model = requested_models[idx - 1] if idx - 1 < len(requested_models) else "default"
        turns.append(
            TurnTranscript(
                turn_index=idx,
                prompt=prompt,
                requested_model=req_model or "default",
                parsed=parsed,
                source_label=source_label,
            )
        )
    return turns


def build_timeline_from_turns(
    *,
    project_id: str,
    task_id: str,
    attempt_id: str,
    generation: int,
    agent_id: str,
    provider: str,
    backend: str,
    turns: Sequence[TurnTranscript],
    base_time: float,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], str]:
    """Convert one or more ``TurnTranscript`` objects into sanitized timeline rows,
    attempt-level model provenance, and overall ``completeness_status``.
    """
    events: List[Dict[str, Any]] = []
    seq = 0
    overall_complete = True
    turn_provenance_list: List[Dict[str, Any]] = []
    prev_actual_or_req: Optional[str] = None
    last_conv_id: Optional[str] = None
    confirmed_models: List[str] = []
    display_names: List[str] = []
    evidence_sources: List[str] = []

    def add_event(
        *,
        turn_index: int,
        dedupe_key: str,
        sender_role: str,
        sender_name: str,
        event_type: str,
        title: str,
        content_text: str,
        detail: Dict[str, Any],
        completeness: str = "complete",
    ):
        nonlocal seq
        seq += 1
        clean_title, c1 = sanitize_text(title)
        clean_text, c2 = sanitize_text(content_text)
        clean_detail, c3 = sanitize_payload(detail)
        events.append(
            {
                "event_uid": make_event_uid(attempt_id, turn_index, dedupe_key),
                "project_id": project_id,
                "task_id": task_id,
                "attempt_id": attempt_id,
                "generation": generation,
                "seq": seq,
                "turn_index": turn_index,
                "sender_role": sender_role,
                "sender_name": sender_name,
                "event_type": event_type,
                "title": clean_title[:200] or event_type,
                "content_text": clean_text[:8000],
                "detail": clean_detail,
                "completeness": completeness,
                "redacted_count": c1 + c2 + c3,
                "created_at": base_time + seq * 0.01,
            }
        )

    for turn in turns:
        t_idx = turn.turn_index
        p = turn.parsed
        if p.conversation_id:
            last_conv_id = p.conversation_id

        # 1. User instruction or follow-up instruction
        if turn.prompt:
            add_event(
                turn_index=t_idx,
                dedupe_key=f"prompt:{t_idx}",
                sender_role="user",
                sender_name="operator",
                event_type="instruction" if t_idx == 1 else "followup",
                title="用户初始指令" if t_idx == 1 else f"第 {t_idx} 轮追加指令",
                content_text=turn.prompt,
                detail={
                    "turn_index": t_idx,
                    "requested_model": turn.requested_model,
                    "conversation_id": p.conversation_id,
                },
            )

        # 2. Warnings (e.g. sandbox unavailable fallback to request-review)
        for w_idx, w_text in enumerate(p.warnings, start=1):
            add_event(
                turn_index=t_idx,
                dedupe_key=f"warn:{w_idx}:{w_text[:60]}",
                sender_role="policy_guard",
                sender_name="Policy/Guard",
                event_type="status_note",
                title="运行环境与沙箱降级提示",
                content_text=w_text,
                detail={"warning_index": w_idx, "permission_mode": p.permission_mode},
            )

        # 3. Check model provenance & fallback/switch across turns
        t_conf = p.model_confirmation_status
        t_act = p.actual_model
        t_disp = p.model_display_name
        t_ev = (
            p.model_evidence_source
            if p.model_evidence_source != "none"
            else "unconfirmed: stream-json 仅含步骤与 token 用量，未提供模型 ID"
        )
        if t_act:
            confirmed_models.append(t_act)
            evidence_sources.append(p.model_evidence_source)
        elif t_disp:
            display_names.append(t_disp)
            evidence_sources.append(p.model_evidence_source)

        current_model_marker = t_act or t_disp or turn.requested_model
        switched_from = None
        if prev_actual_or_req and current_model_marker != prev_actual_or_req and (t_act or turn.requested_model != "default"):
            switched_from = prev_actual_or_req
            add_event(
                turn_index=t_idx,
                dedupe_key=f"model_switch:{t_idx}:{switched_from}->{current_model_marker}",
                sender_role="system",
                sender_name="ModelRouter",
                event_type="model_switch",
                title=f"模型切换 / 回退（第 {t_idx} 轮）",
                content_text=f"由 {switched_from} 切换至 {current_model_marker}（确认状态：{MODEL_CONFIRMATION_LABELS[t_conf]}）",
                detail={
                    "turn_index": t_idx,
                    "fallback_from": switched_from,
                    "requested_model": turn.requested_model,
                    "actual_model": t_act,
                    "confirmation_status": t_conf,
                    "evidence_source": t_ev,
                },
            )
        prev_actual_or_req = current_model_marker

        turn_provenance_list.append(
            {
                "turn_index": t_idx,
                "requested_model": turn.requested_model,
                "actual_model": t_act,
                "model_display_name": t_disp,
                "confirmation_status": t_conf,
                "confirmation_label": MODEL_CONFIRMATION_LABELS[t_conf],
                "evidence_source": t_ev,
                "fallback_from": switched_from,
                "switched": bool(switched_from),
                "usage": p.usage,
                "permission_mode": p.permission_mode,
            }
        )

        # 4. Tool actions & results / permission denials
        for act in p.actions:
            target = (
                act.parameters.get("Path")
                or act.parameters.get("path")
                or act.parameters.get("DirectoryPath")
                or act.parameters.get("CommandLine")
                or ""
            )
            add_event(
                turn_index=t_idx,
                dedupe_key=f"tool_call:{act.step_index}:{act.tool_name}",
                sender_role="agent",
                sender_name=agent_id,
                event_type="tool_call",
                title=f"工具调用 #{act.step_index}: {act.tool_name}",
                content_text=f"调用 {act.tool_name}" + (f" 目标: {target}" if target else ""),
                detail={
                    "step_index": act.step_index,
                    "tool_name": act.tool_name,
                    "parameters": act.parameters,
                    "duration_seconds": act.duration_seconds,
                },
            )
            if act.state == "ERROR" and act.error_type == "TOOL_ERROR":
                add_event(
                    turn_index=t_idx,
                    dedupe_key=f"perm_denied:{act.step_index}:{act.tool_name}",
                    sender_role="policy_guard",
                    sender_name="Policy/Guard",
                    event_type="permission_denied",
                    title=f"权限阻断 #{act.step_index}: {act.tool_name}",
                    content_text=f"动作 {act.tool_name} 被拒绝 ({act.error_type}): {act.error_message or '未授权操作'}",
                    detail={
                        "step_index": act.step_index,
                        "tool_name": act.tool_name,
                        "target": str(target),
                        "error_type": act.error_type,
                        "error_message": act.error_message,
                        "permission_mode": p.permission_mode,
                    },
                )
            else:
                out_preview = (act.output or "").strip()
                if len(out_preview) > 600:
                    out_preview = out_preview[:600] + " … [已截断]"
                add_event(
                    turn_index=t_idx,
                    dedupe_key=f"tool_result:{act.step_index}:{act.tool_name}",
                    sender_role="tool",
                    sender_name=f"tool:{act.tool_name}",
                    event_type="tool_result",
                    title=f"工具结果 #{act.step_index}: {act.tool_name} ({act.state})",
                    content_text=out_preview or f"{act.tool_name} 执行状态: {act.state}",
                    detail={
                        "step_index": act.step_index,
                        "tool_name": act.tool_name,
                        "state": act.state,
                        "error_type": act.error_type,
                        "error_message": act.error_message,
                    },
                )

        # 5. Summary denied_actions on result
        for d_idx, d_item in enumerate(p.denied_actions, start=1):
            action_name = d_item.get("action") or "unknown"
            disp_name = d_item.get("display_name") or action_name
            add_event(
                turn_index=t_idx,
                dedupe_key=f"result_denied:{t_idx}:{d_idx}:{action_name}",
                sender_role="policy_guard",
                sender_name="Policy/Guard",
                event_type="permission_denied",
                title=f"本轮结果记录阻断动作: {disp_name} ({action_name})",
                content_text=(
                    f"提供方结果返回 status={p.provider_status}，但记录到权限阻断动作 "
                    f"{disp_name} ({action_name})；平台拒绝将该轮直接认定为成功。"
                ),
                detail={"denied_action": d_item, "provider_status": p.provider_status},
            )

        # 6. Agent visible reply & completeness check
        resp_text = (p.provider_response or "").strip()
        turn_complete = p.complete_capture and bool(resp_text)
        if not turn_complete:
            overall_complete = False
        if resp_text:
            add_event(
                turn_index=t_idx,
                dedupe_key=f"reply:{t_idx}",
                sender_role="agent",
                sender_name=agent_id,
                event_type="agent_reply",
                title=f"代理可见回复（第 {t_idx} 轮）",
                content_text=resp_text,
                detail={
                    "provider_status": p.provider_status,
                    "usage": p.usage,
                    "actual_model": t_act,
                    "model_confirmation_status": t_conf,
                },
                completeness="complete" if p.complete_capture else "incomplete",
            )
        else:
            reason_msg = (
                "记录不完整：提供方返回空可见回复（response 为空字符串）"
                if p.has_result
                else "记录不完整：缺少 result 结束事件或流式输出中断"
            )
            add_event(
                turn_index=t_idx,
                dedupe_key=f"reply_incomplete:{t_idx}",
                sender_role="agent",
                sender_name=agent_id,
                event_type="agent_reply",
                title=f"代理回复缺失 / 记录不完整（第 {t_idx} 轮）",
                content_text=reason_msg,
                detail={
                    "provider_status": p.provider_status,
                    "has_init": p.has_init,
                    "has_result": p.has_result,
                    "malformed_lines_count": len(p.malformed_lines),
                    "usage": p.usage,
                },
                completeness="incomplete",
            )

    # Compute overall model provenance across turns
    all_confirmed = len(confirmed_models) == len(turns) and len(turns) > 0
    unique_confirmed = list(dict.fromkeys(confirmed_models))
    unique_disp = list(dict.fromkeys(display_names))
    unique_req = list(dict.fromkeys(t.requested_model for t in turns if t.requested_model))

    overall_req = " -> ".join(unique_req) if unique_req else "default"
    overall_act = " -> ".join(unique_confirmed) if all_confirmed else None
    overall_disp = " -> ".join(unique_disp) if (not all_confirmed and unique_disp) else None
    overall_ev = (
        "; ".join(dict.fromkeys(evidence_sources))
        if (all_confirmed or overall_disp)
        else "none"
    )

    provenance = evaluate_model_provenance(
        provider=provider,
        backend=backend,
        agent_id=agent_id,
        requested_model=overall_req,
        actual_model=overall_act,
        model_display_name=overall_disp,
        model_evidence_source=overall_ev,
        conversation_id=last_conv_id,
        turns=turn_provenance_list,
    )
    completeness_status = "complete" if overall_complete else "incomplete"
    return events, provenance, completeness_status


def persist_timeline_events(conn, events: Sequence[Dict[str, Any]]) -> int:
    """Idempotently insert timeline events into ``v40_timeline_events`` (deduped by ``event_uid``)."""
    inserted = 0
    max_seq_row = None
    if events:
        first = events[0]
        max_seq_row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM v40_timeline_events WHERE task_id=? AND attempt_id=?",
            (first["task_id"], first["attempt_id"]),
        ).fetchone()
    base_seq = int(max_seq_row[0]) if max_seq_row else 0

    for item in events:
        exists = conn.execute(
            "SELECT 1 FROM v40_timeline_events WHERE event_uid=?",
            (item["event_uid"],),
        ).fetchone()
        if exists is not None:
            continue
        base_seq += 1
        conn.execute(
            """INSERT INTO v40_timeline_events(
                event_uid, project_id, task_id, attempt_id, generation, seq, turn_index,
                sender_role, sender_name, event_type, title, content_text, detail_json,
                completeness, redacted_count, created_at
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                item["event_uid"],
                item["project_id"],
                item["task_id"],
                item["attempt_id"],
                int(item["generation"]),
                base_seq,
                int(item.get("turn_index", 1)),
                item["sender_role"],
                item["sender_name"],
                item["event_type"],
                item["title"],
                item["content_text"],
                json_text(item.get("detail") or {}),
                item.get("completeness", "complete"),
                int(item.get("redacted_count", 0)),
                float(item["created_at"]),
            ),
        )
        inserted += 1
    return inserted


def export_timeline_markdown(payload: Dict[str, Any]) -> str:
    """Render a sanitized Markdown report of task model provenance and conversation timeline."""
    task = payload.get("task") or {}
    prov = payload.get("selected_attempt_provenance") or {}
    items = payload.get("timeline") or []

    lines = [
        f"# JJH Builds 执行与交流核验记录 — {task.get('task_id', 'unknown')}",
        "",
        "## 1. 任务与执行尝试摘要",
        f"- **项目 ID**: `{task.get('project_id', 'demo')}`",
        f"- **任务标题**: {task.get('title', '—')}",
        f"- **任务状态**: `{task.get('state', '—')}`",
        f"- **当前尝试 ID**: `{prov.get('attempt_id', '—')}` (Generation `{prov.get('generation', '—')}`)",
        f"- **服务商 / 后端**: `{prov.get('provider', '—')}` / `{prov.get('backend', '—')}`",
        f"- **执行代理**: `{prov.get('agent_id', '—')}`",
        f"- **请求模型**: `{prov.get('requested_model_label', prov.get('requested_model', '默认'))}`",
        f"- **实际模型**: `{prov.get('actual_model_label', '实际模型未确认')}`",
        f"- **模型确认状态**: **{prov.get('model_confirmation_label', '实际模型未确认')}** (`{prov.get('model_confirmation_status', 'unconfirmed')}`)",
        f"- **模型证据来源**: `{prov.get('model_evidence_source', 'none')}`",
        f"- **原始会话 ID**: `{prov.get('provider_conversation_id') or '—'}`",
        f"- **记录完整性**: **{COMPLETENESS_LABELS.get(prov.get('completeness_status', 'complete'), '记录完整')}** (`{prov.get('completeness_status', 'complete')}`)",
        f"- **宿主侧验证状态**: `{prov.get('verifier_status', '—')}` ({prov.get('verifier_reason') or '—'})",
        "",
    ]

    turns = prov.get("turns") or []
    if turns:
        lines.append("## 2. 分轮模型与用量记录")
        lines.append("| 轮次 | 请求模型 | 实际模型 | 确认状态 | 证据来源 | 回退自 | Token 用量 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- |")
        for t in turns:
            usage = t.get("usage") or {}
            tot = usage.get("total_tokens", "—")
            lines.append(
                f"| Turn {t.get('turn_index')} | `{t.get('requested_model', 'default')}` | "
                f"`{t.get('actual_model') or t.get('model_display_name') or '未确认'}` | "
                f"{t.get('confirmation_label', '实际模型未确认')} | `{t.get('evidence_source', 'none')}` | "
                f"`{t.get('fallback_from') or '—'}` | `{tot}` |"
            )
        lines.append("")

    lines.append("## 3. 执行与交流时间线（已脱敏）")
    if not items:
        lines.append("_暂无时间线事件_")
    else:
        for ev in items:
            comp_tag = " [记录不完整]" if ev.get("completeness") == "incomplete" else ""
            red_tag = f" [已脱敏 {ev.get('redacted_count')} 处]" if ev.get("redacted_count") else ""
            lines.append(
                f"### #{ev.get('seq')} [Turn {ev.get('turn_index')}] `{ev.get('event_type')}` · "
                f"{ev.get('sender_name')} ({ev.get('sender_role')}){comp_tag}{red_tag}"
            )
            lines.append(f"**{ev.get('title')}**")
            lines.append("")
            lines.append("```text")
            clean_body, _ = sanitize_text(ev.get("content_text", ""))
            lines.append(clean_body)
            lines.append("```")
            lines.append("")

    return "\n".join(lines)


def load_previous_cli_session_logs(work_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Load the actual 3-turn CLI failure logs from the workspace parent directory
    (conversation ``9f236495-521b-4309-bf03-acefa2800f2e``) for the mandatory M1
    acceptance test and live console demonstration.
    """
    candidates = []
    if work_dir is not None:
        candidates.append(Path(work_dir))
    here = Path(__file__).resolve().parent.parent.parent
    candidates.append(here)

    log_names = (
        ("agy-platform-brief-dispatch.log", "请接手 JJH Builds 平台，在当前施工副本中继续开发（第 1 轮：命令行触发，尝试执行 PowerShell 检查目录）"),
        ("agy-platform-brief-resume.log", "不要使用 run_command / PowerShell 终端命令。请直接用 read_file 读取施工副本并实现 M1（第 2 轮：读取源码后尝试修改 core/v40_evidence.py）"),
        ("agy-platform-model-transcript.log", "继续在当前施工副本实现 M1 的会话与模型核验记录面板（第 3 轮：读取 core/migrate.py 后尝试修改 core/http_api.py）"),
    )

    found_texts: List[str] = []
    prompts: List[str] = []
    files_loaded: List[str] = []

    for base in candidates:
        all_exist = all((base / name).is_file() for name, _ in log_names)
        if all_exist:
            for name, prompt_desc in log_names:
                p = base / name
                raw = p.read_text(encoding="utf-8", errors="replace")
                # Filter out trailing EXIT_CODE=... lines that are harness footers
                filtered = "\n".join(
                    line for line in raw.splitlines()
                    if not line.strip().startswith("EXIT_CODE=")
                )
                found_texts.append(filtered)
                prompts.append(prompt_desc)
                files_loaded.append(str(p))
            break

    if not found_texts:
        # Fallback deterministic replica of the exact 3 turns from 9f236495-521b-4309-bf03-acefa2800f2e
        cid = "9f236495-521b-4309-bf03-acefa2800f2e"
        found_texts = [
            "\n".join([
                "warning: --mode auto is not available because the terminal sandbox is not available on this host; continuing in the default mode",
                json.dumps({"conversation_id": cid, "event": "init", "init": {"cwd": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation", "permission_mode": "request-review", "tools": ["run_command", "read_file", "edit_file", "write_file"]}}),
                json.dumps({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 2, "state": "ERROR", "step_type": "tool", "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "Get-Location"}, "error": {"type": "TOOL_ERROR", "message": "permission check failed for unsandboxed \"${WINDIR}\\System32\\WindowsPowerShell\\v1.0\\powershell.exe\" command"}}}}),
                json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "", "denied_actions": [{"action": "command", "display_name": "Bash"}], "usage": {"input_tokens": 18298, "output_tokens": 225, "thinking_tokens": 114, "cache_read_tokens": 0, "total_tokens": 18637}}}),
            ]),
            "\n".join([
                json.dumps({"conversation_id": cid, "event": "init", "init": {"cwd": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation", "permission_mode": "request-review", "tools": ["read_file", "edit_file"]}}),
                json.dumps({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 6, "state": "DONE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation\\README.md"}}}}),
                json.dumps({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 63, "state": "ERROR", "step_type": "tool", "tool_name": "edit_file", "tool_info": {"name": "edit_file", "parameters": {"Path": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation\\core\\v40_evidence.py"}, "error": {"type": "TOOL_ERROR", "message": "permission check failed for write_file \"${WORKSPACE_ROOT}/2026-11-18/new-chat-3/work/antigravity-platform-implementation/core/v40_evidence.py\""}}}}),
                json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "", "denied_actions": [{"action": "write_file", "display_name": "Edit"}], "usage": {"input_tokens": 89420, "output_tokens": 640, "thinking_tokens": 210, "cache_read_tokens": 12000, "total_tokens": 102270}}}),
            ]),
            "\n".join([
                json.dumps({"conversation_id": cid, "event": "init", "init": {"cwd": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation", "permission_mode": "request-review", "tools": ["read_file", "edit_file"]}}),
                json.dumps({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 68, "state": "DONE", "step_type": "tool", "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation\\core\\migrate.py"}}}}),
                json.dumps({"event": "step_update", "step_update": {"conversation_id": cid, "step_index": 70, "state": "ERROR", "step_type": "tool", "tool_name": "edit_file", "tool_info": {"name": "edit_file", "parameters": {"Path": "${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation\\core\\http_api.py"}, "error": {"type": "TOOL_ERROR", "message": "TOOL_ERROR: user denied permission for write_file(${WORKSPACE_ROOT}\\2026-11-18\\new-chat-3\\work\\antigravity-platform-implementation\\core\\http_api.py)"}}}}),
                json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": "", "denied_actions": [{"action": "write_file", "display_name": "Edit"}], "usage": {"input_tokens": 115241, "output_tokens": 850, "thinking_tokens": 236, "cache_read_tokens": 18207, "total_tokens": 134534}}}),
            ]),
        ]
        prompts = [p for _, p in log_names]
        files_loaded = ["synthetic_fallback:9f236495-521b-4309-bf03-acefa2800f2e"]

    return {
        "conversation_id": "9f236495-521b-4309-bf03-acefa2800f2e",
        "combined_ndjson": "\n".join(found_texts),
        "prompts": prompts,
        "requested_models": ["default", "default", "default"],
        "files_loaded": files_loaded,
    }
