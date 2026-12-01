"""Surgical diff engine with server-owned doc IDs, monotonic revisions, sticky provenance, decoded secret screening, and codepoint offsets."""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
import json
import re
from threading import Lock
from uuid import uuid4

from .ai_project_memory import redact_local_paths, redact_secrets
from .service import APIError
from .studio_security import (
    StudioProvenanceStore,
    contains_sensitive_content,
    detect_privacy_text,
    evaluate_privacy,
    is_private_label,
    merge_sticky_privacy,
    normalize_privacy_label,
    normalize_source_refs,
    validate_scope_id,
)
from .studio_storage import now


MAX_DOCUMENT_CHARS = 48_000
MAX_SELECTION_CHARS = 6_000
MAX_INSTRUCTION_CHARS = 500
MAX_PROMPT_CHARS = 7_400
ANCHOR_RADIUS = 240
MAX_HISTORY_DOCS = 64
MAX_VERSIONS_PER_DOC = 32

ACTIONS = frozenset({"explain", "shorten", "refactor", "custom"})
_DOC_ID_RE = re.compile(r"^cdoc_[0-9a-f]{32}$")
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n([\s\S]*?)```", re.IGNORECASE)
_ANY_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n([\s\S]*?)```")

_ACTION_DIRECTIVES = {
    "shorten": "精简压缩选中片段，保留所有核心事实、逻辑与必要语法，删除冗余表达。",
    "refactor": "重构优化选中片段的结构、清晰度与可维护性，保持外部接口、语义和缩进完全兼容。",
    "explain": "用简洁清晰的中文解释这段选中内容的作用、关键逻辑与潜在注意点。",
    "custom": "按用户的局部微调指令精准修改选中片段，保持上下文衔接自然。",
}


@dataclass(frozen=True)
class CanvasSnapshot:
    version: int
    document: str
    doc_sha256: str
    privacy: str
    summary: str
    created_at: str
    reverted_to_version: int | None = None


class _CanvasRecord:
    __slots__ = ("doc_id", "workspace_id", "account_id", "privacy", "source_refs", "versions")

    def __init__(
        self,
        doc_id: str,
        workspace_id: str,
        account_id: str,
        privacy: str,
        initial: CanvasSnapshot,
        source_refs: list[dict] | None = None,
    ):
        self.doc_id = doc_id
        self.workspace_id = workspace_id
        self.account_id = account_id
        self.privacy = privacy
        self.source_refs: list[dict] = list(source_refs or [])
        self.versions: list[CanvasSnapshot] = [initial]


def _doc_digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


def _version_view(snap: CanvasSnapshot) -> dict:
    item = {
        "version": snap.version,
        "summary": snap.summary,
        "privacy": snap.privacy,
        "created_at": snap.created_at,
    }
    if snap.reverted_to_version is not None:
        item["reverted_to_version"] = snap.reverted_to_version
    return item


def build_patch_prompt(
    document: str,
    selection_start: int,
    selection_end: int,
    *,
    action: str,
    instruction: str = "",
    language: str = "",
) -> tuple[str, str]:
    """Construct a code-point-offset surgical prompt strictly bounded within MAX_PROMPT_CHARS."""
    selected = document[selection_start:selection_end]
    directive = _ACTION_DIRECTIVES.get(action, _ACTION_DIRECTIVES["custom"])
    if instruction:
        directive += f"\n补充要求：{instruction[:MAX_INSTRUCTION_CHARS]}"

    overhead = 320 + len(directive) + len(selected)
    anchor_budget = max(40, min(ANCHOR_RADIUS, (MAX_PROMPT_CHARS - overhead) // 2))
    before_anchor = document[max(0, selection_start - anchor_budget):selection_start]
    after_anchor = document[selection_end:min(len(document), selection_end + anchor_budget)]

    lang_hint = f"文档语言/格式：{language}。" if language else ""
    if action == "explain":
        system = (
            "你是画布局部解读助手。请结合前后文锚点，直接给出简洁精准的中文解释（不超过 350 字）。"
            f"{lang_hint}不要改写整篇文档。"
        )
        user = (
            f"[前文锚点]\n{before_anchor}\n\n"
            f"[选中片段]\n{selected}\n\n"
            f"[后文锚点]\n{after_anchor}\n\n"
            f"任务：{directive}"
        )
        return system, user[:MAX_PROMPT_CHARS]

    system = (
        "你是画布局部语义补丁引擎。只修改「选中片段」，严禁输出整篇文档，严禁重复前文锚点或后文锚点。\n"
        f"{lang_hint}请严格输出一个 JSON 对象，格式如下：\n"
        '{"replacement": "替换选中片段后的精确文本", "summary": "不超过24字的一句话变更说明"}\n'
        "保持与前后文一致的缩进、换行与语法闭合。"
    )
    user = (
        f"[前文锚点（只读，不可重复输出）]\n{before_anchor}\n\n"
        f"[待修改的选中片段]\n{selected}\n\n"
        f"[后文锚点（只读，不可重复输出）]\n{after_anchor}\n\n"
        f"局部修改要求：{directive}"
    )
    return system, user[:MAX_PROMPT_CHARS]


def parse_patch_response(raw_text: str, *, forbidden=()) -> tuple[str, str]:
    """Screen raw output and all decoded structured fields while preserving leading indentation on plain patches."""
    preserved = (raw_text or "").strip("\r\n")
    stripped = preserved.strip()
    if not stripped:
        raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
    if contains_sensitive_content(preserved, forbidden=forbidden):
        raise APIError(502, "STUDIO_SECRET_DETECTED")

    candidates = [stripped]
    for match in _JSON_FENCE_RE.finditer(stripped):
        candidates.insert(0, match.group(1).strip())
    brace_start = stripped.find("{")
    brace_end = stripped.rfind("}")
    if 0 <= brace_start < brace_end:
        candidates.append(stripped[brace_start:brace_end + 1])

    for cand in candidates:
        try:
            doc = json.loads(cand)
        except ValueError:
            continue
        if isinstance(doc, dict) and isinstance(doc.get("replacement"), str):
            if contains_sensitive_content(doc, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            summary = redact_local_paths(redact_secrets(str(doc.get("summary") or "已完成局部微调"))).strip()[:60]
            if contains_sensitive_content(summary, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            return doc["replacement"], summary

    fence = _ANY_FENCE_RE.fullmatch(stripped)
    if fence:
        unwrapped = fence.group(1).rstrip("\r\n")
        if contains_sensitive_content(unwrapped, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        return unwrapped, "已完成局部微调"

    # Plain-text replacement: preserve exact leading spaces/tabs!
    return preserved, "已完成局部微调"


def trim_anchor_bleed(replacement: str, before_anchor: str, after_anchor: str) -> str:
    """Safely strip accidental repetition of before/after anchor text from model patch output."""
    result = replacement
    if before_anchor:
        tail = before_anchor[-80:]
        max_len = min(len(tail), len(result))
        for k in range(max_len, 5, -1):
            if tail.endswith(result[:k]):
                result = result[k:]
                break
    if after_anchor:
        head = after_anchor[:80]
        max_len = min(len(head), len(result))
        for k in range(max_len, 5, -1):
            if head.startswith(result[-k:]):
                result = result[:-k]
                break
    return result


def compute_line_diff(before_doc: str, after_doc: str) -> list[dict]:
    """Compute compact line-level diff hunks for silky inline diff highlighting."""
    a_lines = before_doc.splitlines()
    b_lines = after_doc.splitlines()
    matcher = SequenceMatcher(None, a_lines, b_lines, autojunk=False)
    hunks: list[dict] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        hunks.append({
            "op": tag,
            "old_start": i1 + 1,
            "old_end": i2,
            "new_start": j1 + 1,
            "new_end": j2,
            "removed": a_lines[i1:i2][:40],
            "added": b_lines[j1:j2][:40],
        })
    return hunks[:60]


class SurgicalDiffEngine:
    """Server-owned, tenant-isolated, monotonically versioned Canvas surgical diff engine."""

    def __init__(self, *, provenance: StudioProvenanceStore | None = None):
        self._lock = Lock()
        self._provenance = provenance
        self._docs: dict[tuple[str, str, str], _CanvasRecord] = {}
        self._owners: dict[str, tuple[str, str]] = {}
        self._order: list[tuple[str, str, str]] = []

    @staticmethod
    def _validate_doc_id(doc_id: str) -> str:
        if not isinstance(doc_id, str) or not _DOC_ID_RE.fullmatch(doc_id):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        return doc_id

    @staticmethod
    def validate_bounds(
        document: str,
        selection_start: int,
        selection_end: int,
        action: str,
        *,
        expected_selection: str | None = None,
        forbidden=(),
    ) -> tuple[str, str]:
        if action not in ACTIONS:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        if not isinstance(document, str) or not 1 <= len(document) <= MAX_DOCUMENT_CHARS:
            raise APIError(400, "STUDIO_INVALID_TEXT")
        if (type(selection_start) is not int or type(selection_end) is not int
                or selection_start < 0 or selection_end <= selection_start
                or selection_end > len(document)
                or (selection_end - selection_start) > MAX_SELECTION_CHARS):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        selected = document[selection_start:selection_end]
        if expected_selection is not None and selected != expected_selection:
            raise APIError(409, "STUDIO_ANCHOR_MISMATCH")
        if contains_sensitive_content(document, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        return document, selected

    def _lookup_owned_locked(self, workspace_id: str, account_id: str, doc_id: str) -> _CanvasRecord:
        self._validate_doc_id(doc_id)
        owner = self._owners.get(doc_id)
        if owner is None:
            raise APIError(404, "STUDIO_CANVAS_NOT_FOUND")
        if owner != (workspace_id, account_id):
            raise APIError(403, "STUDIO_CANVAS_FORBIDDEN")
        record = self._docs.get((workspace_id, account_id, doc_id))
        if record is None:
            raise APIError(404, "STUDIO_CANVAS_NOT_FOUND")
        return record

    def _sync_provenance(self, record: _CanvasRecord) -> str:
        if self._provenance is None:
            return record.privacy
        latest = record.versions[-1]
        reg = self._provenance.register(
            kind="canvas",
            record_id=record.doc_id,
            workspace_id=record.workspace_id,
            account_id=record.account_id,
            privacy=record.privacy,
            revision=latest.version,
            source_refs=record.source_refs,
            content_sha256=latest.doc_sha256,
        )
        record.privacy = merge_sticky_privacy(record.privacy, reg["privacy"])
        record.source_refs = list(reg["source_refs"])
        return record.privacy

    def _create_record_locked(
        self,
        workspace_id: str,
        account_id: str,
        document: str,
        *,
        privacy: str = "standard",
        source_refs: list[dict] = (),
    ) -> _CanvasRecord:
        doc_id = "cdoc_" + uuid4().hex
        inherited_priv = "standard"
        resolved_refs = normalize_source_refs(source_refs) if source_refs else []
        if self._provenance is not None and resolved_refs:
            inherited_priv, resolved_refs = self._provenance.resolve_and_inherit(
                workspace_id, account_id, resolved_refs,
            )
        eff_privacy = evaluate_privacy(
            document=document,
            explicit_label=merge_sticky_privacy(privacy, inherited_priv),
        )
        snap = CanvasSnapshot(
            version=1,
            document=document,
            doc_sha256=_doc_digest(document),
            privacy=eff_privacy,
            summary="初始版本",
            created_at=now(),
        )
        record = _CanvasRecord(doc_id, workspace_id, account_id, eff_privacy, snap, source_refs=resolved_refs)
        self._sync_provenance(record)
        key = (workspace_id, account_id, doc_id)
        self._docs[key] = record
        self._owners[doc_id] = (workspace_id, account_id)
        self._order.append(key)
        while len(self._order) > MAX_HISTORY_DOCS:
            evict_key = self._order.pop(0)
            self._docs.pop(evict_key, None)
            self._owners.pop(evict_key[2], None)
        return record

    def open_document(
        self,
        workspace_id: str,
        account_id: str,
        document: str,
        *,
        privacy: str = "standard",
        source_refs=(),
        forbidden=(),
    ) -> dict:
        """Mint a server-owned opaque doc_id bound strictly to authorized (workspace_id, account_id) & sticky lineage."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        norm_priv = normalize_privacy_label(privacy)
        norm_refs = normalize_source_refs(source_refs) if source_refs else []
        if not isinstance(document, str) or not 1 <= len(document) <= MAX_DOCUMENT_CHARS:
            raise APIError(400, "STUDIO_INVALID_TEXT")
        if contains_sensitive_content(document, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        with self._lock:
            record = self._create_record_locked(ws, acct, document, privacy=norm_priv, source_refs=norm_refs)
            return {
                "doc_id": record.doc_id,
                "version": 1,
                "privacy": record.privacy,
                "source_refs": list(record.source_refs),
                "versions": [_version_view(s) for s in record.versions],
            }

    def prepare_patch(
        self,
        workspace_id: str,
        account_id: str,
        *,
        doc_id: str | None,
        document: str,
        expected_version: int | None,
        selection_start: int,
        selection_end: int,
        action: str,
        expected_selection: str | None = None,
        instruction: str = "",
        privacy: str = "standard",
        source_refs=(),
        forbidden=(),
    ) -> tuple[str, int, str]:
        """Validate bounds, ownership, sticky provenance, and version atomically BEFORE invoking an upstream model."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        norm_priv = normalize_privacy_label(privacy)
        norm_refs = normalize_source_refs(source_refs) if source_refs else []
        self.validate_bounds(
            document, selection_start, selection_end, action,
            expected_selection=expected_selection, forbidden=forbidden,
        )
        doc_hash = _doc_digest(document)
        inherited_priv = "standard"
        if self._provenance is not None and norm_refs:
            inherited_priv, norm_refs = self._provenance.resolve_and_inherit(ws, acct, norm_refs)

        with self._lock:
            if doc_id:
                record = self._lookup_owned_locked(ws, acct, doc_id)
                current = record.versions[-1]
                if expected_version is None or type(expected_version) is not int or expected_version != current.version:
                    raise APIError(409, "STUDIO_CANVAS_VERSION_CONFLICT")
                if doc_hash != current.doc_sha256:
                    raise APIError(409, "STUDIO_CANVAS_VERSION_CONFLICT")
                # Re-check server provenance lineage on every patch!
                if self._provenance is not None and record.source_refs:
                    parent_priv, _ = self._provenance.resolve_and_inherit(ws, acct, record.source_refs)
                    inherited_priv = merge_sticky_privacy(inherited_priv, parent_priv)
                eff_privacy = evaluate_privacy(
                    document=document,
                    instruction=instruction,
                    explicit_label=merge_sticky_privacy(record.privacy, norm_priv, inherited_priv),
                )
                if norm_refs:
                    record.source_refs = normalize_source_refs([*record.source_refs, *norm_refs])
                if eff_privacy == "local_only" and record.privacy != "local_only":
                    # Privacy taint escalation is recorded in revision history!
                    record.privacy = "local_only"
                    if action == "explain":
                        # Escalate sticky privacy in provenance immediately even without content mutation
                        self._sync_provenance(record)
                else:
                    self._sync_provenance(record)
                return record.doc_id, current.version, record.privacy

            record = self._create_record_locked(ws, acct, document, privacy=merge_sticky_privacy(norm_priv, inherited_priv), source_refs=norm_refs)
            eff_privacy = evaluate_privacy(document=document, instruction=instruction, explicit_label=record.privacy)
            if eff_privacy == "local_only":
                record.privacy = "local_only"
                self._sync_provenance(record)
            return record.doc_id, 1, record.privacy

    def apply_patch(
        self,
        workspace_id: str,
        account_id: str,
        doc_id: str,
        document: str,
        selection_start: int,
        selection_end: int,
        raw_model_output: str,
        *,
        expected_version: int,
        expected_selection: str | None = None,
        privacy: str = "standard",
        forbidden=(),
    ) -> dict:
        """Screen decoded patch fields, verify atomic version & anchors, merge, and commit monotonic snapshot."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        self.validate_bounds(
            document, selection_start, selection_end, "custom",
            expected_selection=expected_selection, forbidden=forbidden,
        )
        if type(expected_version) is not int:
            raise APIError(400, "STUDIO_INVALID_REQUEST")

        before_anchor = document[max(0, selection_start - ANCHOR_RADIUS):selection_start]
        after_anchor = document[selection_end:min(len(document), selection_end + ANCHOR_RADIUS)]
        replacement, summary = parse_patch_response(raw_model_output, forbidden=forbidden)
        replacement = trim_anchor_bleed(replacement, before_anchor, after_anchor)

        if contains_sensitive_content(replacement, forbidden=forbidden) or contains_sensitive_content(summary, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        replacement = redact_local_paths(redact_secrets(replacement))

        updated = document[:selection_start] + replacement + document[selection_end:]
        if len(updated) > MAX_DOCUMENT_CHARS:
            raise APIError(409, "STUDIO_STORAGE_LIMIT")
        if contains_sensitive_content(updated, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")

        hunks = compute_line_diff(document, updated)
        new_end = selection_start + len(replacement)
        expected_hash = _doc_digest(document)
        updated_hash = _doc_digest(updated)

        with self._lock:
            record = self._lookup_owned_locked(ws, acct, doc_id)
            current = record.versions[-1]
            if current.version != expected_version or current.doc_sha256 != expected_hash:
                raise APIError(409, "STUDIO_CANVAS_VERSION_CONFLICT")
            next_privacy = merge_sticky_privacy(
                record.privacy,
                privacy,
                "local_only" if (detect_privacy_text(updated) or detect_privacy_text(summary)) else "standard",
            )
            record.privacy = next_privacy
            version = current.version + 1
            snap = CanvasSnapshot(
                version=version,
                document=updated,
                doc_sha256=updated_hash,
                privacy=next_privacy,
                summary=summary,
                created_at=now(),
            )
            record.versions.append(snap)
            if len(record.versions) > MAX_VERSIONS_PER_DOC:
                del record.versions[:-MAX_VERSIONS_PER_DOC]
            self._sync_provenance(record)
            versions = [_version_view(item) for item in record.versions]
            doc_privacy = record.privacy
            refs = list(record.source_refs)

        return {
            "mode": "patch",
            "doc_id": doc_id,
            "version": version,
            "privacy": doc_privacy,
            "source_refs": refs,
            "document": updated,
            "replacement": replacement,
            "selection_start": selection_start,
            "selection_end": selection_end,
            "new_end": new_end,
            "summary": summary,
            "hunks": hunks,
            "versions": versions,
        }

    def escalate_privacy(
        self,
        workspace_id: str,
        account_id: str,
        doc_id: str,
        *,
        expected_version: int,
        reason: str = "标记为仅本地隐私文档",
    ) -> dict:
        """Record a sticky privacy taint change as a new monotonic revision in history."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        if type(expected_version) is not int:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        with self._lock:
            record = self._lookup_owned_locked(ws, acct, doc_id)
            current = record.versions[-1]
            if current.version != expected_version:
                raise APIError(409, "STUDIO_CANVAS_VERSION_CONFLICT")
            record.privacy = "local_only"
            version = current.version + 1
            snap = CanvasSnapshot(
                version=version,
                document=current.document,
                doc_sha256=current.doc_sha256,
                privacy="local_only",
                summary=reason[:60],
                created_at=now(),
            )
            record.versions.append(snap)
            if len(record.versions) > MAX_VERSIONS_PER_DOC:
                del record.versions[:-MAX_VERSIONS_PER_DOC]
            self._sync_provenance(record)
            return {
                "doc_id": doc_id,
                "version": version,
                "privacy": record.privacy,
                "document": snap.document,
                "summary": snap.summary,
                "versions": [_version_view(item) for item in record.versions],
            }

    def undo(
        self,
        workspace_id: str,
        account_id: str,
        doc_id: str,
        *,
        expected_version: int,
        target_version: int | None = None,
    ) -> dict:
        """Atomically append a NEW monotonic revision (e.g. 1 -> 2 -> 3) restoring target content while preserving sticky privacy."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        if type(expected_version) is not int:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        with self._lock:
            record = self._lookup_owned_locked(ws, acct, doc_id)
            current = record.versions[-1]
            if current.version != expected_version:
                raise APIError(409, "STUDIO_CANVAS_VERSION_CONFLICT")
            if len(record.versions) < 2:
                raise APIError(409, "STUDIO_CANVAS_UNDO_EMPTY")
            if target_version is not None:
                if type(target_version) is not int or target_version >= current.version:
                    raise APIError(400, "STUDIO_INVALID_REQUEST")
                target_snap = next((s for s in record.versions if s.version == target_version), None)
                if target_snap is None:
                    raise APIError(404, "STUDIO_SNAPSHOT_NOT_FOUND")
            else:
                target_snap = record.versions[-2]

            # Monotonic new revision: never shrink or reuse old revision numbers; sticky privacy never downgrades!
            new_version = current.version + 1
            sticky_priv = merge_sticky_privacy(record.privacy, current.privacy, target_snap.privacy)
            record.privacy = sticky_priv
            restored_snap = CanvasSnapshot(
                version=new_version,
                document=target_snap.document,
                doc_sha256=target_snap.doc_sha256,
                privacy=sticky_priv,
                summary=f"回退至 v{target_snap.version} 内容",
                created_at=now(),
                reverted_to_version=target_snap.version,
            )
            record.versions.append(restored_snap)
            if len(record.versions) > MAX_VERSIONS_PER_DOC:
                del record.versions[:-MAX_VERSIONS_PER_DOC]
            self._sync_provenance(record)
            versions = [_version_view(item) for item in record.versions]
            return {
                "doc_id": doc_id,
                "version": new_version,
                "reverted_to_version": target_snap.version,
                "privacy": record.privacy,
                "source_refs": list(record.source_refs),
                "document": restored_snap.document,
                "summary": restored_snap.summary,
                "versions": versions,
            }

    def versions(self, workspace_id: str, account_id: str, doc_id: str) -> list[dict]:
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        with self._lock:
            record = self._lookup_owned_locked(ws, acct, doc_id)
            return [_version_view(item) for item in record.versions]
