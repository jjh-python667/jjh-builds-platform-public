"""Shared Studio security primitives: privacy gates, budgeted compositional secret screening, strict scopes, provenance, and non-blocking cancel tokens."""

from __future__ import annotations

from base64 import b64decode
from collections import deque
from contextlib import closing, suppress
from hashlib import sha256
import html
import json
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic
import unicodedata
from urllib.parse import unquote

from .ai_project_memory import contains_secret
from .quota_router import checked_quota_path
from .service import APIError
from .studio_storage import now as iso_now, studio_root


PRIVACY_LABELS = frozenset({"standard", "local_only", "private"})
STRICT_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
GLOBAL_OPS_SCOPE = "studio.global_ops.read"
PROVENANCE_KINDS = frozenset({"turn", "canvas", "memory", "handoff", "document", "background"})
PROVENANCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}$")

PRIVACY_TEXT_RE = re.compile(
    r"(隐私|私密|仅本地|不要上传|别上传|严禁上传|禁止上传|本地处理|内部草稿|保密|绝密|脱敏草稿|离线处理|"
    r"local[_\s-]*only|private[_\s-]*draft|do\s+not\s+upload|confidential|\[local_only\]|\[private\])",
    re.IGNORECASE,
)

_UNICODE_ESCAPE_RE = re.compile(r"\\U([0-9a-fA-F]{8})|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")
_PERCENT_ESCAPE_RE = re.compile(r"%[0-9a-fA-F]{2}")
_HTML_ENTITY_RE = re.compile(r"&(?:#[0-9]{2,7}|#x[0-9a-fA-F]{2,6}|[A-Za-z]{2,12});")
_BASE64_CANDIDATE_RE = re.compile(r"(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{16,}={0,2}(?![A-Za-z0-9+/_-])")
_HEX_CANDIDATE_RE = re.compile(r"(?<![0-9a-fA-F])(?:[0-9a-fA-F]{2}){12,}(?![0-9a-fA-F])")
_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200f\u2060\ufeff\u00ad]")

DEFAULT_MAX_DEPTH = 16
DEFAULT_MAX_NODES = 4096
DEFAULT_MAX_DECODE_LAYERS = 4
DEFAULT_MAX_VARIANTS = 48
DEFAULT_MAX_DECODE_CHARS = 256_000
MAX_ENCODED_TOKEN_CHARS = 32_768
MAX_PROVENANCE_ANCESTORS = 256


def is_private_label(label: str | None) -> bool:
    return isinstance(label, str) and label.strip().lower() in ("local_only", "private")


def normalize_privacy_label(label: str | None) -> str:
    if label is None or label == "":
        return "standard"
    if not isinstance(label, str):
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    cleaned = label.strip().lower()
    if cleaned not in PRIVACY_LABELS:
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    return "local_only" if cleaned in ("local_only", "private") else "standard"


def merge_sticky_privacy(*labels: str | None) -> str:
    """Sticky merge: once any source/label is local_only/private, it can never downgrade."""
    for label in labels:
        if is_private_label(label):
            return "local_only"
    return "standard"


def detect_privacy_text(text: str | None) -> bool:
    if not text or not isinstance(text, str):
        return False
    return bool(PRIVACY_TEXT_RE.search(text))


def evaluate_privacy(
    *,
    messages=(),
    memories=(),
    document: str = "",
    instruction: str = "",
    explicit_label: str | None = None,
    source_privacies=(),
) -> str:
    """Compute canonical sticky privacy classification across full history, memories, provenance, document, and explicit tags."""
    if is_private_label(explicit_label):
        return "local_only"
    for sp in source_privacies or ():
        if is_private_label(sp):
            return "local_only"
    if detect_privacy_text(document) or detect_privacy_text(instruction):
        return "local_only"
    for msg in messages or ():
        if isinstance(msg, dict):
            if is_private_label(msg.get("privacy")) or detect_privacy_text(str(msg.get("content", ""))):
                return "local_only"
        elif detect_privacy_text(str(msg)):
            return "local_only"
    for item in memories or ():
        if hasattr(item, "privacy") and is_private_label(getattr(item, "privacy")):
            return "local_only"
        if hasattr(item, "content") and detect_privacy_text(getattr(item, "content")):
            return "local_only"
        if isinstance(item, dict):
            if is_private_label(item.get("privacy")) or detect_privacy_text(str(item.get("content", ""))):
                return "local_only"
    return "standard"


def enforce_cloud_privacy_gate(provider: str, payload: dict | None = None, *, privacy: str = "standard") -> None:
    """Hard outbound gate executed right before any payload leaves for a non-local provider."""
    if provider == "ollama":
        return
    if is_private_label(privacy):
        raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
    if isinstance(payload, dict):
        for msg in payload.get("messages") or ():
            if isinstance(msg, dict) and detect_privacy_text(str(msg.get("content", ""))):
                raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
        if detect_privacy_text(str(payload.get("prompt", ""))):
            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")


def validate_scope_id(value: str, label: str = "scope") -> str:
    """Strict lossless scope identifier validator — rejects colliding/unsafe characters without rewriting."""
    if not isinstance(value, str) or not STRICT_SCOPE_RE.fullmatch(value):
        raise APIError(400, "STUDIO_INVALID_SCOPE")
    return value


def has_global_ops_access(auth: dict | None) -> bool:
    """Global cross-tenant ops diagnostics require explicit studio.global_ops.read scope."""
    if not isinstance(auth, dict):
        return False
    scopes = auth.get("scopes") or ()
    return GLOBAL_OPS_SCOPE in scopes


def authorized_workspaces_for(server, token: str, auth: dict) -> tuple[str, set[str]]:
    """Return (account_id, allowed_workspaces) derived strictly from principal & explicit grants.

    Host project directories (e.g. Dispatch filesystem folders) are NEVER auto-granted.
    """
    subject_id = str(auth.get("subject_id") or "")
    if not subject_id:
        raise APIError(403, "FORBIDDEN")

    explicit_acct = auth.get("account_id")
    if isinstance(explicit_acct, str) and explicit_acct:
        account_id = validate_scope_id(explicit_acct, "account_id")
    else:
        account_id = validate_scope_id(
            f"{subject_id}:{sha256(token.encode('utf-8')).hexdigest()[:12]}",
            "account_id",
        )

    allowed: set[str] = {"default"}
    for pid in auth.get("project_grants") or ():
        if isinstance(pid, str) and STRICT_SCOPE_RE.fullmatch(pid):
            allowed.add(pid)
    for wid in auth.get("workspace_grants") or ():
        if isinstance(wid, str) and STRICT_SCOPE_RE.fullmatch(wid):
            allowed.add(wid)
    explicit_cfg = getattr(server, "studio_workspace_grants", None)
    if isinstance(explicit_cfg, dict):
        for key in (account_id, subject_id):
            grants = explicit_cfg.get(key)
            if isinstance(grants, (list, tuple, set, frozenset)):
                for wid in grants:
                    if isinstance(wid, str) and STRICT_SCOPE_RE.fullmatch(wid):
                        allowed.add(wid)
    return account_id, allowed


def authorize_tenant_scope(
    server,
    token: str,
    auth: dict,
    *,
    requested_workspace: str | None = None,
    body: dict | None = None,
) -> tuple[str, str]:
    """Derive server-authorized (workspace_id, account_id) solely from principal & explicit grants.

    Host project directories (e.g. Dispatch filesystem folders) are NEVER auto-granted.
    """
    if isinstance(body, dict) and "account_id" in body:
        raise APIError(403, "FORBIDDEN")

    account_id, allowed = authorized_workspaces_for(server, token, auth)
    if requested_workspace is None or requested_workspace == "":
        return "default", account_id

    workspace_id = validate_scope_id(requested_workspace, "workspace_id")
    if workspace_id not in allowed:
        raise APIError(403, "FORBIDDEN")
    return workspace_id, account_id


def normalize_source_refs(raw_refs) -> list[dict]:
    """Validate and canonicalize provenance source references."""
    if raw_refs is None:
        return []
    if not isinstance(raw_refs, (list, tuple)) or len(raw_refs) > 64:
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    normalized: list[dict] = []
    seen: set[tuple[str, str, int | None]] = set()
    for item in raw_refs:
        if not isinstance(item, dict):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        allowed_keys = {"kind", "id", "revision"}
        if not {"kind", "id"} <= set(item) or not set(item) <= allowed_keys:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        kind = item["kind"]
        rec_id = item["id"]
        rev = item.get("revision")
        if kind not in PROVENANCE_KINDS or not isinstance(rec_id, str) or not PROVENANCE_ID_RE.fullmatch(rec_id):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        if rev is not None and (type(rev) is not int or rev < 1):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        key = (kind, rec_id, rev)
        if key not in seen:
            seen.add(key)
            entry = {"kind": kind, "id": rec_id}
            if rev is not None:
                entry["revision"] = rev
            normalized.append(entry)
    return normalized


class StudioProvenanceStore:
    """Server-persisted sticky privacy & lineage registry for turns, canvas docs, memories, and handoffs."""

    def __init__(self, root: Path):
        self.root = studio_root(root)
        self.db_path = checked_quota_path(self.root / "provenance.sqlite3")
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS provenance_records (
                    kind TEXT NOT NULL,
                    record_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    privacy TEXT NOT NULL DEFAULT 'standard',
                    revision INTEGER NOT NULL DEFAULT 1,
                    source_refs_json TEXT NOT NULL DEFAULT '[]',
                    content_sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kind, record_id)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_prov_tenant ON provenance_records(workspace_id, account_id, updated_at DESC)"
            )

    def resolve_and_inherit(
        self,
        workspace_id: str,
        account_id: str,
        source_refs: list[dict],
        *,
        strict_revision: bool = False,
        allow_missing_kinds: frozenset[str] = frozenset(),
    ) -> tuple[str, list[dict]]:
        """Verify tenant ownership & revision of direct refs AND traverse ALL transitive ancestors for sticky privacy."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        refs = normalize_source_refs(source_refs)
        if not refs:
            return "standard", []

        eff_privacy = "standard"
        resolved: list[dict] = []
        visited: set[tuple[str, str]] = set()
        ancestor_queue: deque[tuple[str, str]] = deque()

        with self._lock, closing(self._connect()) as conn:
            for ref in refs:
                row = conn.execute(
                    "SELECT workspace_id, account_id, privacy, revision, source_refs_json FROM provenance_records "
                    "WHERE kind=? AND record_id=?",
                    (ref["kind"], ref["id"]),
                ).fetchone()
                if row is None:
                    if ref["kind"] in allow_missing_kinds:
                        continue
                    raise APIError(404, "STUDIO_PROVENANCE_NOT_FOUND")
                r_ws, r_acct, r_priv, r_rev, r_refs_json = row
                if (r_ws, r_acct) != (ws, acct):
                    raise APIError(403, "FORBIDDEN")
                if strict_revision and "revision" in ref and int(ref["revision"]) != int(r_rev):
                    raise APIError(409, "STUDIO_REVISION_CHANGED")
                if is_private_label(r_priv):
                    eff_privacy = "local_only"
                resolved.append({"kind": ref["kind"], "id": ref["id"], "revision": int(r_rev)})
                visited.add((ref["kind"], ref["id"]))
                try:
                    parent_refs = json.loads(r_refs_json) if r_refs_json else []
                except ValueError:
                    # Corrupted lineage metadata -> fail-closed privacy
                    eff_privacy = "local_only"
                    parent_refs = []
                for p_ref in parent_refs:
                    if isinstance(p_ref, dict) and p_ref.get("kind") and p_ref.get("id"):
                        key = (str(p_ref["kind"]), str(p_ref["id"]))
                        if key not in visited:
                            ancestor_queue.append(key)

            # Full transitive ancestor closure (cycle-safe, strictly fail-closed on missing/overflowing lineage)
            ancestors_checked = 0
            while ancestor_queue:
                if ancestors_checked >= MAX_PROVENANCE_ANCESTORS:
                    # Ancestor graph exceeds verification bound -> fail-closed reject!
                    raise APIError(403, "FORBIDDEN")
                a_kind, a_id = ancestor_queue.popleft()
                if (a_kind, a_id) in visited:
                    continue
                visited.add((a_kind, a_id))
                ancestors_checked += 1
                a_row = conn.execute(
                    "SELECT workspace_id, account_id, privacy, source_refs_json FROM provenance_records "
                    "WHERE kind=? AND record_id=?",
                    (a_kind, a_id),
                ).fetchone()
                if a_row is None:
                    if a_kind not in allow_missing_kinds:
                        # Unverifiable missing ancestor -> fail-closed sticky privacy!
                        eff_privacy = "local_only"
                    continue
                a_ws, a_acct, a_priv, a_refs_json = a_row
                if (a_ws, a_acct) != (ws, acct):
                    raise APIError(403, "FORBIDDEN")
                if is_private_label(a_priv):
                    eff_privacy = "local_only"
                try:
                    gp_refs = json.loads(a_refs_json) if a_refs_json else []
                except ValueError:
                    eff_privacy = "local_only"
                    gp_refs = []
                for gp in gp_refs:
                    if isinstance(gp, dict) and gp.get("kind") and gp.get("id"):
                        gp_key = (str(gp["kind"]), str(gp["id"]))
                        if gp_key not in visited:
                            ancestor_queue.append(gp_key)
        return eff_privacy, resolved

    def register(
        self,
        *,
        kind: str,
        record_id: str,
        workspace_id: str,
        account_id: str,
        privacy: str = "standard",
        revision: int = 1,
        source_refs: list[dict] = (),
        content_sha256: str = "",
        strict_revision: bool = False,
    ) -> dict:
        """Persist or update a record with sticky (never-downgrading) privacy and verified ownership."""
        if kind not in PROVENANCE_KINDS or not isinstance(record_id, str) or not PROVENANCE_ID_RE.fullmatch(record_id):
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        norm_priv = normalize_privacy_label(privacy)
        inherited_priv, resolved_refs = self.resolve_and_inherit(
            ws, acct, list(source_refs or ()), strict_revision=strict_revision,
        )
        ts = iso_now()
        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                "SELECT workspace_id, account_id, privacy, revision, source_refs_json FROM provenance_records "
                "WHERE kind=? AND record_id=?",
                (kind, record_id),
            ).fetchone()
            if existing is not None:
                e_ws, e_acct, e_priv, e_rev, e_refs_json = existing
                if (e_ws, e_acct) != (ws, acct):
                    raise APIError(403, "FORBIDDEN")
                merged_priv = merge_sticky_privacy(e_priv, norm_priv, inherited_priv)
                old_refs = json.loads(e_refs_json) if e_refs_json else []
                merged_refs = normalize_source_refs([*old_refs, *resolved_refs])
                next_rev = max(int(e_rev), int(revision))
                conn.execute(
                    "UPDATE provenance_records SET privacy=?, revision=?, source_refs_json=?, "
                    "content_sha256=CASE WHEN ?!='' THEN ? ELSE content_sha256 END, updated_at=? "
                    "WHERE kind=? AND record_id=?",
                    (merged_priv, next_rev, json.dumps(merged_refs, ensure_ascii=False),
                     content_sha256, content_sha256, ts, kind, record_id),
                )
                return {
                    "kind": kind, "id": record_id, "workspace_id": ws, "account_id": acct,
                    "privacy": merged_priv, "revision": next_rev, "source_refs": merged_refs,
                }
            eff_priv = merge_sticky_privacy(norm_priv, inherited_priv)
            rev_int = max(1, int(revision))
            conn.execute(
                "INSERT INTO provenance_records (kind, record_id, workspace_id, account_id, privacy, "
                "revision, source_refs_json, content_sha256, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (kind, record_id, ws, acct, eff_priv, rev_int,
                 json.dumps(resolved_refs, ensure_ascii=False), content_sha256, ts, ts),
            )
            return {
                "kind": kind, "id": record_id, "workspace_id": ws, "account_id": acct,
                "privacy": eff_priv, "revision": rev_int, "source_refs": resolved_refs,
            }

    def get(self, kind: str, record_id: str, *, workspace_id: str | None = None, account_id: str | None = None) -> dict | None:
        if kind not in PROVENANCE_KINDS or not isinstance(record_id, str) or not PROVENANCE_ID_RE.fullmatch(record_id):
            return None
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT workspace_id, account_id, privacy, revision, source_refs_json, content_sha256 "
                "FROM provenance_records WHERE kind=? AND record_id=?",
                (kind, record_id),
            ).fetchone()
        if row is None:
            return None
        r_ws, r_acct, r_priv, r_rev, r_refs_json, r_sha = row
        if workspace_id is not None and account_id is not None and (r_ws, r_acct) != (workspace_id, account_id):
            raise APIError(403, "FORBIDDEN")
        return {
            "kind": kind,
            "id": record_id,
            "workspace_id": r_ws,
            "account_id": r_acct,
            "privacy": r_priv,
            "revision": int(r_rev),
            "source_refs": json.loads(r_refs_json) if r_refs_json else [],
            "content_sha256": r_sha,
        }


def _decode_unicode_escapes(text: str) -> str:
    if "\\u" not in text and "\\x" not in text and "\\U" not in text:
        return text

    def _sub(match):
        hex_val = match.group(1) or match.group(2) or match.group(3)
        try:
            code = int(hex_val, 16)
            return chr(code) if 0x09 <= code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else match.group(0)
        except ValueError:
            return match.group(0)

    return _UNICODE_ESCAPE_RE.sub(_sub, text)


def _has_expandable_encoding(text: str) -> bool:
    if _PERCENT_ESCAPE_RE.search(text):
        return True
    if _UNICODE_ESCAPE_RE.search(text):
        return True
    if _HTML_ENTITY_RE.search(text):
        return True
    for match in _BASE64_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        if len(token) > MAX_ENCODED_TOKEN_CHARS:
            # Exceeds single-token decode budget -> fail-closed (no sampling bypass!)
            return True
        if _try_decode_base64_printable(token) is not None:
            return True
    for match in _HEX_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        if len(token) > MAX_ENCODED_TOKEN_CHARS:
            # Exceeds single-token decode budget -> fail-closed (no sampling bypass!)
            return True
        if _try_decode_hex_printable(token) is not None:
            return True
    return False


def _try_decode_base64_printable(token: str) -> str | None:
    if len(token) < 16:
        return None
    # Skip pure hex strings here (handled by hex decoder if printable ASCII)
    if re.fullmatch(r"[0-9a-fA-F]+", token):
        return None
    padded = token.replace("-", "+").replace("_", "/")
    rem = len(padded) % 4
    if rem == 1:
        return None
    if rem:
        padded += "=" * (4 - rem)
    try:
        raw_bytes = b64decode(padded, validate=True)
        decoded = raw_bytes.decode("utf-8")
        if decoded and decoded != token and all(ch.isprintable() or ch in "\r\n\t" for ch in decoded):
            return decoded
    except Exception:
        return None
    return None


def _try_decode_hex_printable(token: str) -> str | None:
    if len(token) < 24 or len(token) % 2 != 0:
        return None
    try:
        raw_bytes = bytes.fromhex(token)
        # Require printable ASCII bytes so SHA-256 hashes never trigger false positives
        if not raw_bytes or any(b < 0x20 and b not in (0x09, 0x0A, 0x0D) or b > 0x7E for b in raw_bytes):
            return None
        decoded = raw_bytes.decode("ascii")
        if decoded != token:
            return decoded
    except Exception:
        return None
    return None


def _normalize_surface(text: str) -> str:
    return unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", text))


def _expand_one_layer(text: str) -> tuple[list[str], bool]:
    """Produce single-step decoded derivatives; returns (candidates, hit_token_cap)."""
    derived: list[str] = []
    hit_cap = False

    if "\\" in text:
        u = _decode_unicode_escapes(text)
        if u != text:
            derived.append(u)

    if "%" in text and _PERCENT_ESCAPE_RE.search(text):
        q = unquote(text)
        if q != text:
            derived.append(q)

    if "&" in text and _HTML_ENTITY_RE.search(text):
        h = html.unescape(text)
        if h != text:
            derived.append(h)

    b64_matches = list(_BASE64_CANDIDATE_RE.finditer(text))
    decoded_b64_count = 0
    for match in b64_matches:
        tok = match.group(0)
        if len(tok) > MAX_ENCODED_TOKEN_CHARS:
            # Exceeds decode budget -> unconditionally fail-closed (zero sampling bypass!)
            hit_cap = True
            break
        decoded = _try_decode_base64_printable(tok)
        if decoded is not None:
            decoded_b64_count += 1
            if decoded_b64_count > 24:
                hit_cap = True
                break
            derived.append(decoded)

    hex_matches = list(_HEX_CANDIDATE_RE.finditer(text))
    decoded_hex_count = 0
    for match in hex_matches:
        tok = match.group(0)
        if len(tok) > MAX_ENCODED_TOKEN_CHARS:
            # Exceeds decode budget -> unconditionally fail-closed (zero sampling bypass!)
            hit_cap = True
            break
        decoded = _try_decode_hex_printable(tok)
        if decoded is not None:
            decoded_hex_count += 1
            if decoded_hex_count > 16:
                hit_cap = True
                break
            derived.append(decoded)

    return derived, hit_cap


class _ScanBudget:
    __slots__ = ("max_depth", "max_nodes", "max_layers", "max_variants", "max_chars", "nodes", "variants", "chars")

    def __init__(
        self,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        max_nodes: int = DEFAULT_MAX_NODES,
        max_layers: int = DEFAULT_MAX_DECODE_LAYERS,
        max_variants: int = DEFAULT_MAX_VARIANTS,
        max_chars: int = DEFAULT_MAX_DECODE_CHARS,
    ):
        self.max_depth = max(1, int(max_depth))
        self.max_nodes = max(1, int(max_nodes))
        self.max_layers = max(1, int(max_layers))
        self.max_variants = max(2, int(max_variants))
        self.max_chars = max(1024, int(max_chars))
        self.nodes = 0
        self.variants = 0
        self.chars = 0


def _match_sensitive_plain(text: str, forbidden: tuple[str, ...]) -> bool:
    if contains_secret(text):
        return True
    for secret in forbidden:
        if secret and secret in text:
            return True
    return False


def _string_has_sensitive(text: str, forbidden: tuple[str, ...], budget: _ScanBudget) -> bool:
    """Compositional BFS decoder with strict budget; FAILS CLOSED (returns True) on budget exhaustion."""
    if not text:
        return False

    seen: set[str] = set()
    queue: deque[tuple[str, int]] = deque()

    def _enqueue(candidate: str, layer: int, *, is_derived: bool = False) -> bool:
        """Returns True if sensitive OR budget exhausted (fail-closed)."""
        if not candidate or candidate in seen:
            return False
        seen.add(candidate)
        if is_derived:
            budget.variants += 1
        budget.chars += len(candidate)
        if _match_sensitive_plain(candidate, forbidden):
            return True
        if budget.variants > budget.max_variants or budget.chars > budget.max_chars:
            return True
        queue.append((candidate, layer))
        return False

    # Layer 0: raw + zero-width stripped + NFKC normalized
    if _enqueue(text, 0, is_derived=False):
        return True
    norm0 = _normalize_surface(text)
    if norm0 != text and _enqueue(norm0, 0, is_derived=True):
        return True

    while queue:
        current, layer = queue.popleft()
        derived, hit_cap = _expand_one_layer(current)
        if hit_cap:
            # Too many decodable encoded tokens -> fail-closed!
            return True
        if not derived:
            continue
        if layer >= budget.max_layers:
            # Still has active unexpanded encoding layers after max_layers -> fail-closed!
            return True
        for raw_next in derived:
            if _enqueue(raw_next, layer + 1, is_derived=True):
                return True
            norm_next = _normalize_surface(raw_next)
            if norm_next != raw_next and _enqueue(norm_next, layer + 1, is_derived=True):
                return True
            # If we just reached max_layers and the newly decoded string STILL has expandable layers, fail-closed!
            if layer + 1 >= budget.max_layers and _has_expandable_encoding(norm_next):
                return True

    return False


def contains_sensitive_content(
    value,
    *,
    forbidden=(),
    _depth: int = 0,
    max_depth: int = DEFAULT_MAX_DEPTH,
    max_nodes: int = DEFAULT_MAX_NODES,
    max_decode_layers: int = DEFAULT_MAX_DECODE_LAYERS,
    max_variants: int = DEFAULT_MAX_VARIANTS,
    max_decode_chars: int = DEFAULT_MAX_DECODE_CHARS,
    _budget: _ScanBudget | None = None,
) -> bool:
    """Recursively screen strings, dicts, and lists using compositional budgeted decoding.

    FAIL-CLOSED invariant: exhausting recursion depth, node budget, decode layers,
    variant budget, or decoded-char budget returns ``True`` (rejected as unsafe).
    """
    budget = _budget or _ScanBudget(
        max_depth=max_depth,
        max_nodes=max_nodes,
        max_layers=max_decode_layers,
        max_variants=max_variants,
        max_chars=max_decode_chars,
    )
    if _depth > budget.max_depth:
        # Fail-closed on excessive nesting depth (never fail-open!)
        return True
    if value is None:
        return False

    budget.nodes += 1
    if budget.nodes > budget.max_nodes:
        # Fail-closed on excessive node graph size
        return True

    # Normalize forbidden list once at top-level
    if _budget is None:
        norm_forb: list[str] = []
        for s in (forbidden or ()):
            if isinstance(s, str) and s:
                norm_forb.append(s)
                ns = _normalize_surface(s)
                if ns and ns != s:
                    norm_forb.append(ns)
        forb = tuple(dict.fromkeys(norm_forb))
    else:
        forb = forbidden

    if isinstance(value, str):
        return _string_has_sensitive(value, forb, budget)
    if isinstance(value, (bytes, bytearray)):
        try:
            decoded = bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            # Binary bytes cannot be safely verified as secret-free if unexpectedly passed here -> fail-closed
            return True
        return _string_has_sensitive(decoded, forb, budget)
    if isinstance(value, dict):
        for k, v in value.items():
            if contains_sensitive_content(k, forbidden=forb, _depth=_depth + 1, _budget=budget):
                return True
            if contains_sensitive_content(v, forbidden=forb, _depth=_depth + 1, _budget=budget):
                return True
        return False
    if isinstance(value, (list, tuple, set, frozenset)):
        for item in value:
            if contains_sensitive_content(item, forbidden=forb, _depth=_depth + 1, _budget=budget):
                return True
        return False
    if isinstance(value, (bool, int, float)):
        return False
    # Unknown object type -> fail-closed if its repr is sensitive
    return _string_has_sensitive(str(value), forb, budget)


def screen_and_whitelist_dict(
    raw_obj: dict,
    *,
    allowed_fields: set[str] | frozenset[str],
    forbidden=(),
    error_status: int = 502,
    error_code: str = "STUDIO_SECRET_DETECTED",
) -> dict:
    """Screen ALL fields of raw_obj first, then return ONLY explicitly whitelisted keys."""
    if not isinstance(raw_obj, dict):
        raise APIError(error_status, "AI_CHANNEL_BAD_RESPONSE")
    if contains_sensitive_content(raw_obj, forbidden=forbidden):
        raise APIError(error_status, error_code)
    whitelisted = {k: v for k, v in raw_obj.items() if k in allowed_fields}
    if contains_sensitive_content(whitelisted, forbidden=forbidden):
        raise APIError(error_status, error_code)
    return whitelisted


class CancelToken:
    """Non-blocking cancellation token compatible with threading.Event with hard-deadline IO close."""

    def __init__(self, parent: Event | CancelToken | None = None):
        self._event = Event()
        self._parent = parent
        self._lock = Lock()
        self._closers: list = []
        self._children: list[CancelToken] = []
        if isinstance(parent, CancelToken):
            parent._attach_child(self)

    def _attach_child(self, child: CancelToken) -> None:
        with self._lock:
            if self._event.is_set():
                propagate = True
            else:
                self._children.append(child)
                propagate = False
        if propagate:
            child.set()

    def is_set(self) -> bool:
        return self._event.is_set() or (self._parent is not None and self._parent.is_set())

    def register(self, closer) -> None:
        """Register an IO close callback; invoked non-blockingly if already cancelled."""
        if closer is None:
            return
        with self._lock:
            if self.is_set():
                run_now = True
            else:
                self._closers.append(closer)
                run_now = False
        if run_now:
            self._invoke_closers_bounded([closer], deadline_s=0.02)

    def unregister(self, closer) -> None:
        with self._lock:
            with suppress(ValueError):
                self._closers.remove(closer)

    @staticmethod
    def _invoke_closers_bounded(closers: list, *, deadline_s: float = 0.035) -> None:
        """Run IO closer callbacks in daemon threads with a strict hard deadline so cancel never blocks."""
        if not closers:
            return
        done_events: list[Event] = []
        for fn in closers:
            ev = Event()
            done_events.append(ev)

            def _run(callback=fn, signal=ev):
                try:
                    callback()
                except Exception:
                    pass
                finally:
                    signal.set()

            Thread(target=_run, name="studio-cancel-close", daemon=True).start()

        deadline = monotonic() + max(0.005, float(deadline_s))
        for ev in done_events:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            ev.wait(timeout=remaining)

    def set(self, *, deadline_s: float = 0.035) -> None:
        self._event.set()
        with self._lock:
            closers = list(self._closers)
            self._closers.clear()
            children = list(self._children)
            self._children.clear()
        for child in children:
            child.set(deadline_s=max(0.005, deadline_s / max(1, len(children) + 1)))
        self._invoke_closers_bounded(closers, deadline_s=deadline_s)

    def wait(self, timeout: float | None = None) -> bool:
        if self.is_set():
            return True
        if self._parent is None or isinstance(self._parent, CancelToken):
            return self._event.wait(timeout)
        # Poll plain threading.Event parent with tiny slice
        deadline = None if timeout is None else monotonic() + max(0.0, timeout)
        while not self.is_set():
            if deadline is not None:
                rem = deadline - monotonic()
                if rem <= 0:
                    return self.is_set()
                self._event.wait(min(0.01, rem))
            else:
                self._event.wait(0.01)
        return True
