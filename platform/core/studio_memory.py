"""End-side bge-m3 hierarchical memory, dynamic context folding, and strictly isolated semantic cache."""

from __future__ import annotations

from array import array
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import monotonic, time
from urllib.request import Request

from .ai_ecosystem import _open_verified
from .ai_project_memory import redact_local_paths, redact_secrets
from .quota_router import checked_quota_path
from .service import APIError
from .studio_security import (
    STRICT_SCOPE_RE,
    contains_sensitive_content,
    detect_privacy_text,
    is_private_label,
    merge_sticky_privacy,
    normalize_privacy_label,
    normalize_source_refs,
    validate_scope_id,
)
from .studio_storage import studio_root


OLLAMA_EMBED_URL = "http://127.0.0.1:11434/api/embed"
OLLAMA_EMBEDDINGS_LEGACY_URL = "http://127.0.0.1:11434/api/embeddings"
BGE_MODEL = "bge-m3"
LOCAL_DIM = 192
SCHEMA_VERSION = 3
MAX_MEMORIES_PER_NAMESPACE = 500
MAX_CACHE_PER_NAMESPACE = 200

_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[A-Za-z0-9_./:-]{2,}")
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\n[\s\S]*?```")
_CODE_STRUCTURE_RE = re.compile(
    r"(```|^\s{2,}\S|\t|\b(?:def|class|function|const|let|var|return|import|from|if|elif|else|for|while|try|except|SELECT|UPDATE|DELETE)\b|[{}();=]{2,})",
    re.MULTILINE,
)
_PREFERENCE_RE = re.compile(
    r"(?:以后|今后|默认|请始终|请统一|我习惯|我偏好|偏好|不要使用|别用|一律用|prefer|always use|never use)",
    re.IGNORECASE,
)
_CONSTRAINT_RE = re.compile(
    r"(?:红线|严禁|禁止|必须|不能破坏|必须保留|约束|限制|规范|要求|不新增|零阉割|must|forbidden|cannot|invariant|constraint)",
    re.IGNORECASE,
)
_DECISION_RE = re.compile(
    r"(?:决定|确定|采用|选型|最终方案|结论|架构|端口|目录|路由|接口|协议|decided|decision|architecture|endpoint)",
    re.IGNORECASE,
)
_ANCHOR_LINE_RE = re.compile(
    r"(?:(?:\/[a-zA-Z0-9_.-]+){2,}|[A-Za-z]:\\[^\s]+|\b(?:def|class|function|interface|CREATE TABLE|POST|GET|PATCH|DELETE)\b|"
    r"\b(?:18767|11434|DPAPI|SQLite|Ollama|Codex|Antigravity|bge-m3)\b|必须|严禁|禁止|结论|决定|端口|路由|路径)",
    re.IGNORECASE,
)


def _pack_vector(vec: list[float]) -> bytes:
    arr = array("f", vec)
    return arr.tobytes()


def _unpack_vector(blob: bytes) -> list[float]:
    if not isinstance(blob, (bytes, bytearray)) or not blob or len(blob) % 4 != 0:
        return []
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def _valid_vector(vec: list[float]) -> bool:
    if not vec or len(vec) < 8:
        return False
    sq_sum = 0.0
    for v in vec:
        if not isinstance(v, (int, float)) or not math.isfinite(v):
            return False
        sq_sum += v * v
    norm = math.sqrt(sq_sum)
    return 0.95 <= norm <= 1.05


def _normalize(vec: list[float]) -> list[float]:
    if not vec or any(not isinstance(v, (int, float)) or not math.isfinite(v) for v in vec):
        return []
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12 or not math.isfinite(norm):
        return []
    return [float(v) / norm for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    if not math.isfinite(dot):
        return 0.0
    return max(-1.0, min(1.0, dot))


def _is_code_query(text: str) -> bool:
    if "```" in text:
        return True
    lines = text.splitlines()
    if any(ln.startswith(("  ", "\t")) and ln.strip() for ln in lines):
        return True
    return len(_CODE_STRUCTURE_RE.findall(text)) >= 2


def _token_jaccard(a: str, b: str) -> float:
    ta = set(_TOKEN_RE.findall(a.lower()))
    tb = set(_TOKEN_RE.findall(b.lower()))
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def local_hash_embed(text: str, dim: int = LOCAL_DIM) -> list[float]:
    """Deterministic lightweight semantic/lexical vector fallback when Ollama bge-m3 is unavailable."""
    vec = [0.0] * dim
    norm_text = text.strip().lower()
    if not norm_text:
        return []
    tokens = _TOKEN_RE.findall(norm_text)
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append(("w:" + tok, 1.0))
    for i in range(len(tokens) - 1):
        features.append(("b:" + tokens[i] + "_" + tokens[i + 1], 0.75))
    compact = re.sub(r"\s+", "", norm_text)
    for i in range(max(0, len(compact) - 2)):
        features.append(("c:" + compact[i:i + 3], 0.45))

    for feat, weight in features[:1500]:
        digest = sha256(feat.encode("utf-8")).digest()
        idx = int.from_bytes(digest[:4], "little") % dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight
    return _normalize(vec)


class BgeM3Embedder:
    """Local Ollama bge-m3 dense embedder with bounded timeout, circuit breaker, and vector validation."""

    def __init__(
        self,
        *,
        model: str = BGE_MODEL,
        open_request=_open_verified,
        embed_fn=None,
        timeout_s: float = 2.0,
        failure_cooldown_s: float = 45.0,
        clock=monotonic,
    ):
        self._model = model
        self._open = open_request
        self._embed_fn = embed_fn
        self._timeout_s = timeout_s
        self._failure_cooldown_s = failure_cooldown_s
        self._clock = clock
        self._lock = Lock()
        self._offline_until = 0.0
        self._bge_hits = 0
        self._fallback_hits = 0

    def embed(self, text: str, *, timeout_s: float | None = None) -> tuple[str, list[float]]:
        cleaned = text.strip("\r\n")[:4000]
        if not cleaned.strip():
            return "local-hash", []

        if self._embed_fn is not None:
            raw_vec = self._embed_fn(cleaned)
            vec = _normalize([float(x) for x in raw_vec]) if isinstance(raw_vec, (list, tuple)) else []
            return self._model, vec

        now = self._clock()
        with self._lock:
            offline = now < self._offline_until
        if not offline:
            try:
                vec = self._request_ollama_embed(cleaned, timeout_s=timeout_s or self._timeout_s)
                normed = _normalize(vec)
                if _valid_vector(normed):
                    with self._lock:
                        self._bge_hits += 1
                    return self._model, normed
            except Exception:
                with self._lock:
                    self._offline_until = self._clock() + self._failure_cooldown_s

        with self._lock:
            self._fallback_hits += 1
        return "local-hash", local_hash_embed(cleaned)

    def _request_ollama_embed(self, text: str, *, timeout_s: float) -> list[float]:
        payload = json.dumps({"model": self._model, "input": [text]}, ensure_ascii=False).encode("utf-8")
        req = Request(OLLAMA_EMBED_URL, data=payload, headers={"Content-Type": "application/json"})
        with self._open(req, timeout=timeout_s) as resp:
            doc = json.loads(resp.read(256 * 1024))
        embeddings = doc.get("embeddings")
        if isinstance(embeddings, list) and embeddings and isinstance(embeddings[0], list):
            return [float(x) for x in embeddings[0]]
        legacy_payload = json.dumps({"model": self._model, "prompt": text}, ensure_ascii=False).encode("utf-8")
        legacy_req = Request(OLLAMA_EMBEDDINGS_LEGACY_URL, data=legacy_payload, headers={"Content-Type": "application/json"})
        with self._open(legacy_req, timeout=timeout_s) as resp:
            legacy_doc = json.loads(resp.read(256 * 1024))
        emb = legacy_doc.get("embedding")
        if isinstance(emb, list) and emb:
            return [float(x) for x in emb]
        raise ValueError("Empty embedding response")

    def stats(self) -> dict:
        with self._lock:
            return {
                "model": self._model,
                "bge_hits": self._bge_hits,
                "fallback_hits": self._fallback_hits,
                "bge_available": self._clock() >= self._offline_until,
            }


@dataclass(frozen=True)
class MemoryItem:
    id: int
    workspace_id: str
    account_id: str
    tier: str
    content: str
    privacy: str
    importance: float
    score: float
    updated_at: float
    source_refs: tuple[dict, ...] = ()


class SemanticMemoryStore:
    """Strictly workspace/account-isolated hierarchical semantic memory & code-safe semantic cache."""

    def __init__(
        self,
        root: Path,
        *,
        embedder: BgeM3Embedder | None = None,
        provenance=None,
        clock=time,
    ):
        self.root = studio_root(root)
        self.memory_dir = checked_quota_path(self.root / "memory")
        self.memory_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = checked_quota_path(self.memory_dir / "memory.sqlite3")
        self.embedder = embedder or BgeM3Embedder()
        self.provenance = provenance
        self._clock = clock
        self._lock = Lock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="studio-mem")
        self._closed = False
        self._init_and_migrate_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _init_and_migrate_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    privacy TEXT NOT NULL DEFAULT 'standard',
                    source_refs_json TEXT NOT NULL DEFAULT '[]',
                    provenance_verified INTEGER NOT NULL DEFAULT 1,
                    embed_backend TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    importance REAL NOT NULL DEFAULT 1.0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    last_used_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS semantic_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    query_hash TEXT NOT NULL,
                    query_text TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    privacy TEXT NOT NULL DEFAULT 'standard',
                    source_refs_json TEXT NOT NULL DEFAULT '[]',
                    provenance_verified INTEGER NOT NULL DEFAULT 1,
                    is_code INTEGER NOT NULL DEFAULT 0,
                    embed_backend TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS semantic_cache_quarantine (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_id INTEGER,
                    workspace_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    quarantined_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS namespace_metrics (
                    workspace_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    cache_hits INTEGER NOT NULL DEFAULT 0,
                    cache_misses INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (workspace_id, account_id)
                )
                """
            )

            # Schema v1/v2 -> v3 online migration: add provenance columns & quarantine unverifiable legacy rows
            mem_cols = {row[1] for row in conn.execute("PRAGMA table_info(memories)").fetchall()}
            if "privacy" not in mem_cols:
                conn.execute("ALTER TABLE memories ADD COLUMN privacy TEXT NOT NULL DEFAULT 'standard'")
            if "source_refs_json" not in mem_cols:
                conn.execute("ALTER TABLE memories ADD COLUMN source_refs_json TEXT NOT NULL DEFAULT '[]'")
            if "provenance_verified" not in mem_cols:
                conn.execute("ALTER TABLE memories ADD COLUMN provenance_verified INTEGER NOT NULL DEFAULT 0")

            cache_cols = {row[1] for row in conn.execute("PRAGMA table_info(semantic_cache)").fetchall()}
            if "query_hash" not in cache_cols:
                conn.execute("ALTER TABLE semantic_cache ADD COLUMN query_hash TEXT NOT NULL DEFAULT ''")
            if "privacy" not in cache_cols:
                conn.execute("ALTER TABLE semantic_cache ADD COLUMN privacy TEXT NOT NULL DEFAULT 'standard'")
            if "is_code" not in cache_cols:
                conn.execute("ALTER TABLE semantic_cache ADD COLUMN is_code INTEGER NOT NULL DEFAULT 0")
            if "source_refs_json" not in cache_cols:
                conn.execute("ALTER TABLE semantic_cache ADD COLUMN source_refs_json TEXT NOT NULL DEFAULT '[]'")
            if "provenance_verified" not in cache_cols:
                conn.execute("ALTER TABLE semantic_cache ADD COLUMN provenance_verified INTEGER NOT NULL DEFAULT 0")

            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version < SCHEMA_VERSION:
                self._clean_invalid_rows_locked(conn, float(self._clock()))
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_memories_ns ON memories(workspace_id, account_id, updated_at DESC)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_cache_ns ON semantic_cache(workspace_id, account_id, scope, expires_at DESC)"
            )

    @staticmethod
    def _clean_invalid_rows_locked(conn: sqlite3.Connection, now_ts: float = 0.0) -> None:
        """Quarantine/remove legacy rows with malformed scopes, secrets, invalid embeddings, or unverifiable provenance."""
        bad_mem_ids = []
        for row_id, ws, acct, content, blob in conn.execute(
            "SELECT id, workspace_id, account_id, content, embedding FROM memories"
        ).fetchall():
            if (not isinstance(ws, str) or not STRICT_SCOPE_RE.fullmatch(ws)
                    or not isinstance(acct, str) or not STRICT_SCOPE_RE.fullmatch(acct)
                    or contains_sensitive_content(content)
                    or not _valid_vector(_unpack_vector(blob))):
                bad_mem_ids.append((row_id,))
            elif detect_privacy_text(content):
                conn.execute("UPDATE memories SET privacy='local_only' WHERE id=?", (row_id,))
        if bad_mem_ids:
            conn.executemany("DELETE FROM memories WHERE id=?", bad_mem_ids)

        bad_cache_ids = []
        quarantine_rows = []
        for row_id, ws, acct, scope, q_text, r_text, blob, prov_ok in conn.execute(
            "SELECT id, workspace_id, account_id, scope, query_text, response_text, embedding, provenance_verified "
            "FROM semantic_cache"
        ).fetchall():
            reason = ""
            if (not isinstance(ws, str) or not STRICT_SCOPE_RE.fullmatch(ws)
                    or not isinstance(acct, str) or not STRICT_SCOPE_RE.fullmatch(acct)
                    or not isinstance(scope, str) or not STRICT_SCOPE_RE.fullmatch(scope)):
                reason = "invalid_scope"
            elif contains_sensitive_content(q_text) or contains_sensitive_content(r_text):
                reason = "sensitive_content"
            elif not _valid_vector(_unpack_vector(blob)):
                reason = "invalid_embedding"
            elif int(prov_ok or 0) != 1:
                reason = "unverified_legacy_provenance"
            if reason:
                bad_cache_ids.append((row_id,))
                quarantine_rows.append((row_id, str(ws or ""), str(acct or ""), str(scope or ""), reason, now_ts))
        if quarantine_rows:
            conn.executemany(
                "INSERT INTO semantic_cache_quarantine (original_id, workspace_id, account_id, scope, reason, quarantined_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                quarantine_rows,
            )
        if bad_cache_ids:
            conn.executemany("DELETE FROM semantic_cache WHERE id=?", bad_cache_ids)

    @staticmethod
    def _bump_metric_locked(conn: sqlite3.Connection, ws: str, acct: str, *, hit: bool) -> None:
        conn.execute(
            """
            INSERT INTO namespace_metrics (workspace_id, account_id, cache_hits, cache_misses)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(workspace_id, account_id) DO UPDATE SET
                cache_hits = cache_hits + excluded.cache_hits,
                cache_misses = cache_misses + excluded.cache_misses
            """,
            (ws, acct, 1 if hit else 0, 0 if hit else 1),
        )

    @staticmethod
    def _sanitize_memory_text(text: str, *, forbidden=()) -> str:
        raw = (text or "").strip()
        if not raw or contains_sensitive_content(raw, forbidden=forbidden):
            return ""
        cleaned = redact_local_paths(redact_secrets(raw)).strip()
        if not cleaned or len(cleaned) < 6 or "[凭据内容已省略]" in cleaned or "[私钥内容已省略]" in cleaned:
            return ""
        return cleaned[:420]

    def add_memory(
        self,
        workspace_id: str,
        account_id: str,
        tier: str,
        content: str,
        *,
        privacy: str = "standard",
        importance: float = 1.0,
        forbidden=(),
        source_refs=(),
    ) -> int | None:
        """Persist a single screened memory strictly inside validated (workspace_id, account_id)."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        eff_privacy = "local_only" if (is_private_label(privacy) or detect_privacy_text(content)) else normalize_privacy_label(privacy)
        norm_refs = normalize_source_refs(source_refs) if source_refs else []
        refs_json = json.dumps(norm_refs, ensure_ascii=False)
        if tier not in ("preference", "constraint", "decision"):
            tier = "decision"
        clean = self._sanitize_memory_text(content, forbidden=forbidden)
        if not clean:
            return None

        backend, vec = self.embedder.embed(clean, timeout_s=4.0)
        if not _valid_vector(vec):
            backend, vec = "local-hash", local_hash_embed(clean)
            if not _valid_vector(vec):
                return None
        blob = _pack_vector(vec)
        now = float(self._clock())
        c_hash = sha256(clean.encode("utf-8")).hexdigest()

        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, privacy, source_refs_json FROM memories WHERE workspace_id=? AND account_id=? AND content_hash=?",
                (ws, acct, c_hash),
            ).fetchone()
            if existing:
                merged_privacy = "local_only" if (eff_privacy == "local_only" or existing[1] == "local_only") else "standard"
                old_refs = json.loads(existing[2]) if existing[2] else []
                merged_refs = normalize_source_refs([*old_refs, *norm_refs])
                conn.execute(
                    "UPDATE memories SET updated_at=?, last_used_at=?, privacy=?, source_refs_json=?, "
                    "provenance_verified=1, importance=MAX(importance, ?) WHERE id=?",
                    (now, now, merged_privacy, json.dumps(merged_refs, ensure_ascii=False), float(importance), existing[0]),
                )
                return int(existing[0])

            rows = conn.execute(
                "SELECT id, privacy, source_refs_json, embedding FROM memories WHERE workspace_id=? AND account_id=? AND tier=? AND embed_backend=? "
                "ORDER BY updated_at DESC LIMIT 80",
                (ws, acct, tier, backend),
            ).fetchall()
            for row_id, row_privacy, row_refs_json, row_blob in rows:
                row_vec = _unpack_vector(row_blob)
                if not _valid_vector(row_vec):
                    continue
                sim = _cosine(vec, row_vec)
                if sim >= 0.92:
                    merged_privacy = "local_only" if (eff_privacy == "local_only" or row_privacy == "local_only") else "standard"
                    old_refs = json.loads(row_refs_json) if row_refs_json else []
                    merged_refs = normalize_source_refs([*old_refs, *norm_refs])
                    conn.execute(
                        "UPDATE memories SET content=?, content_hash=?, privacy=?, source_refs_json=?, "
                        "provenance_verified=1, embedding=?, importance=MAX(importance, ?), "
                        "updated_at=?, last_used_at=? WHERE id=?",
                        (clean, c_hash, merged_privacy, json.dumps(merged_refs, ensure_ascii=False),
                         blob, float(importance), now, now, row_id),
                    )
                    return int(row_id)

            cursor = conn.execute(
                "INSERT INTO memories (workspace_id, account_id, tier, content, content_hash, privacy, "
                "source_refs_json, provenance_verified, embed_backend, embedding, importance, created_at, updated_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
                (ws, acct, tier, clean, c_hash, eff_privacy, refs_json, backend, blob, float(importance), now, now, now),
            )
            conn.execute(
                """
                DELETE FROM memories WHERE id IN (
                    SELECT id FROM memories WHERE workspace_id=? AND account_id=?
                    ORDER BY importance DESC, last_used_at DESC
                    LIMIT -1 OFFSET ?
                )
                """,
                (ws, acct, MAX_MEMORIES_PER_NAMESPACE),
            )
            return int(cursor.lastrowid)

    def retrieve(
        self,
        workspace_id: str,
        account_id: str,
        query: str,
        *,
        top_k: int = 4,
        min_score: float = 0.25,
        include_private: bool = True,
    ) -> list[MemoryItem]:
        """Silently retrieve Top-K relevant memories strictly isolated to (workspace_id, account_id)."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        if not query or not query.strip():
            return []

        backend, q_vec = self.embedder.embed(query)
        q_valid = _valid_vector(q_vec)
        q_local = q_vec if (backend == "local-hash" and q_valid) else local_hash_embed(query)
        now = float(self._clock())

        sql = (
            "SELECT id, tier, content, privacy, source_refs_json, embed_backend, embedding, importance, updated_at "
            "FROM memories WHERE workspace_id=? AND account_id=?"
        )
        params: list = [ws, acct]
        if not include_private:
            sql += " AND privacy='standard'"
        sql += " ORDER BY updated_at DESC LIMIT 250"

        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        tier_boost = {"constraint": 0.14, "preference": 0.10, "decision": 0.06}
        scored: list[MemoryItem] = []
        for row_id, tier, content, privacy, refs_json, row_backend, row_blob, importance, updated_at in rows:
            if contains_sensitive_content(content):
                continue
            eff_priv = "local_only" if (is_private_label(privacy) or detect_privacy_text(content)) else "standard"
            if not include_private and eff_priv == "local_only":
                continue
            row_vec = _unpack_vector(row_blob)
            if row_backend == backend and q_valid and _valid_vector(row_vec) and len(row_vec) == len(q_vec):
                sim = _cosine(q_vec, row_vec)
            else:
                local_row = local_hash_embed(content)
                sim = _cosine(q_local, local_row) if (_valid_vector(q_local) and _valid_vector(local_row)) else 0.0
            age_days = max(0.0, (now - updated_at) / 86400.0)
            recency = 1.0 / (1.0 + age_days * 0.03)
            final_score = sim * 0.80 + tier_boost.get(tier, 0.05) + 0.08 * recency + min(0.10, (importance - 1.0) * 0.05)
            if sim >= min_score or (tier in ("constraint", "preference") and sim >= min_score * 0.72):
                try:
                    parsed_refs = tuple(json.loads(refs_json)) if refs_json else ()
                except ValueError:
                    parsed_refs = ()
                scored.append(
                    MemoryItem(
                        id=int(row_id),
                        workspace_id=ws,
                        account_id=acct,
                        tier=str(tier),
                        content=str(content),
                        privacy=eff_priv,
                        importance=float(importance),
                        score=round(final_score, 4),
                        updated_at=float(updated_at),
                        source_refs=parsed_refs,
                    )
                )

        scored.sort(key=lambda item: (-item.score, -item.updated_at))
        selected = scored[: max(1, top_k)]
        if selected:
            ids = [(now, item.id) for item in selected]
            with self._lock, self._connect() as conn:
                conn.executemany("UPDATE memories SET last_used_at=? WHERE id=?", ids)
        return selected

    @staticmethod
    def format_injection(items: list[MemoryItem]) -> str:
        if not items:
            return ""
        tier_label = {"preference": "偏好", "constraint": "约束", "decision": "决策"}
        lines = ["以下是与当前任务相关的背景记忆（静默参考，无需逐条复述）："]
        for item in items:
            lines.append(f"- [{tier_label.get(item.tier, '记录')}] {item.content}")
        return "\n".join(lines)

    @staticmethod
    def extract_candidates(user_text: str, assistant_text: str) -> list[tuple[str, str, float]]:
        """Extract high-value preferences, constraints, and key decisions from a completed turn."""
        extracted: list[tuple[str, str, float]] = []
        for source, is_user in ((user_text, True), (assistant_text, False)):
            if not source:
                continue
            prose = _FENCE_RE.sub(" ", source)
            chunks = re.split(r"[\n。！？!?；;]+", prose)
            for chunk in chunks:
                line = re.sub(r"^[\s\-*•\d.)]+", "", chunk).strip()
                if not 10 <= len(line) <= 220:
                    continue
                if contains_sensitive_content(line):
                    continue
                if is_user and _CONSTRAINT_RE.search(line):
                    extracted.append(("constraint", line, 1.4))
                elif is_user and _PREFERENCE_RE.search(line):
                    extracted.append(("preference", line, 1.3))
                elif _DECISION_RE.search(line) and (is_user or len(line) <= 160):
                    extracted.append(("decision", line, 1.1 if is_user else 0.95))
                if len(extracted) >= 6:
                    return extracted
        return extracted

    def extract_and_store(
        self,
        workspace_id: str,
        account_id: str,
        user_text: str,
        assistant_text: str,
        *,
        privacy: str = "standard",
        forbidden=(),
        source_refs=(),
    ) -> int:
        turn_privacy = "local_only" if (is_private_label(privacy) or detect_privacy_text(user_text)) else "standard"
        saved = 0
        for tier, content, importance in self.extract_candidates(user_text, assistant_text):
            if self.add_memory(
                workspace_id, account_id, tier, content,
                privacy=turn_privacy, importance=importance, forbidden=forbidden, source_refs=source_refs,
            ):
                saved += 1
        return saved

    def extract_and_store_async(
        self,
        workspace_id: str,
        account_id: str,
        user_text: str,
        assistant_text: str,
        *,
        privacy: str = "standard",
        forbidden=(),
        source_refs=(),
    ) -> None:
        if self._closed:
            return
        try:
            self._executor.submit(
                self.extract_and_store,
                workspace_id,
                account_id,
                user_text,
                assistant_text,
                privacy=privacy,
                forbidden=forbidden,
                source_refs=source_refs,
            )
        except RuntimeError:
            pass

    def _verify_cache_row(
        self,
        *,
        ws: str,
        acct: str,
        req_privacy: str,
        row_q: str,
        resp_text: str,
        provider: str,
        row_privacy: str,
        refs_json: str,
        forbidden=(),
        provenance=None,
    ) -> tuple[bool, str, str, list[dict]]:
        """Re-verify source lineage & sticky privacy before allowing ANY cache hit.

        Returns ``(allowed, effective_row_privacy, quarantine_reason, source_refs)``.
        """
        if contains_sensitive_content(resp_text, forbidden=forbidden) or contains_sensitive_content(row_q, forbidden=forbidden):
            return False, "local_only", "secret_detected_on_read", []
        try:
            parsed_refs = normalize_source_refs(json.loads(refs_json) if refs_json else [])
        except (ValueError, APIError):
            return False, "local_only", "corrupted_source_refs", []

        eff_row_privacy = "local_only" if (
            is_private_label(row_privacy) or detect_privacy_text(row_q) or detect_privacy_text(resp_text)
        ) else "standard"

        prov = provenance if provenance is not None else self.provenance
        if parsed_refs:
            if prov is None:
                return False, "local_only", "unverifiable_source_refs", []
            try:
                inherited_priv, parsed_refs = prov.resolve_and_inherit(ws, acct, parsed_refs)
            except APIError:
                return False, "local_only", "broken_or_unauthorized_lineage", []
            eff_row_privacy = merge_sticky_privacy(eff_row_privacy, inherited_priv)

        # If a cache row's source was later upgraded to local_only, quarantine stale standard/cloud cache!
        if is_private_label(eff_row_privacy) and (not is_private_label(row_privacy) or provider != "ollama"):
            return False, "local_only", "privacy_upgraded_on_lineage", []

        # Private / upgraded requests must NEVER hit standard or cloud-produced cache entries
        if req_privacy == "local_only":
            if provider != "ollama" or not is_private_label(row_privacy) or not is_private_label(eff_row_privacy):
                return False, eff_row_privacy, "", []
        else:
            # Standard requests must NEVER hit private/local_only cache entries
            if is_private_label(eff_row_privacy):
                return False, eff_row_privacy, "", []

        return True, eff_row_privacy, "", parsed_refs

    def cache_lookup(
        self,
        workspace_id: str,
        account_id: str,
        scope: str,
        query: str,
        *,
        privacy: str = "standard",
        min_similarity: float = 0.93,
        forbidden=(),
        provenance=None,
    ) -> dict | None:
        """Code-indentation-preserving, lineage-reverified, privacy-enforced semantic cache lookup."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        sc = validate_scope_id(scope, "scope")
        req_privacy = "local_only" if (is_private_label(privacy) or detect_privacy_text(query)) else normalize_privacy_label(privacy)

        # Preserve internal spaces, tabs, and newlines verbatim so code indentation NEVER collides!
        canonical_query = (query or "").strip("\r\n")
        if not canonical_query.strip():
            return None

        is_code = _is_code_query(canonical_query)
        now = float(self._clock())
        q_hash = sha256(canonical_query.encode("utf-8")).hexdigest()

        with self._lock, self._connect() as conn:
            exact = conn.execute(
                "SELECT id, query_text, response_text, provider, model, privacy, provenance_verified, source_refs_json "
                "FROM semantic_cache "
                "WHERE workspace_id=? AND account_id=? AND scope=? AND query_hash=? AND expires_at > ? "
                "ORDER BY created_at DESC LIMIT 1",
                (ws, acct, sc, q_hash, now),
            ).fetchone()
            if exact:
                row_id, row_q, resp_text, provider, model, row_privacy, prov_ok, refs_json = exact
                if int(prov_ok or 0) != 1:
                    conn.execute(
                        "INSERT INTO semantic_cache_quarantine (original_id, workspace_id, account_id, scope, reason, quarantined_at) "
                        "VALUES (?, ?, ?, ?, 'unverified_provenance_on_read', ?)",
                        (row_id, ws, acct, sc, now),
                    )
                    conn.execute("DELETE FROM semantic_cache WHERE id=?", (row_id,))
                else:
                    ok, eff_row_privacy, q_reason, source_refs = self._verify_cache_row(
                        ws=ws, acct=acct, req_privacy=req_privacy, row_q=row_q, resp_text=resp_text,
                        provider=provider, row_privacy=row_privacy, refs_json=refs_json or "[]",
                        forbidden=forbidden, provenance=provenance,
                    )
                    if q_reason:
                        conn.execute(
                            "INSERT INTO semantic_cache_quarantine (original_id, workspace_id, account_id, scope, reason, quarantined_at) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (row_id, ws, acct, sc, q_reason, now),
                        )
                        conn.execute("DELETE FROM semantic_cache WHERE id=?", (row_id,))
                    elif ok:
                        self._bump_metric_locked(conn, ws, acct, hit=True)
                        return {
                            "content": resp_text, "provider": provider, "model": model,
                            "privacy": eff_row_privacy, "similarity": 1.0, "source_refs": source_refs,
                        }

            if is_code:
                # Code queries require exact whitespace/indentation match — never fuzzy replay!
                self._bump_metric_locked(conn, ws, acct, hit=False)
                return None

            rows = conn.execute(
                "SELECT id, query_text, response_text, provider, model, privacy, provenance_verified, "
                "source_refs_json, is_code, embed_backend, embedding "
                "FROM semantic_cache "
                "WHERE workspace_id=? AND account_id=? AND scope=? AND is_code=0 AND expires_at > ? "
                "ORDER BY created_at DESC LIMIT 60",
                (ws, acct, sc, now),
            ).fetchall()

        if not rows:
            with self._lock, self._connect() as conn:
                self._bump_metric_locked(conn, ws, acct, hit=False)
            return None

        backend, q_vec = self.embedder.embed(canonical_query)
        if not _valid_vector(q_vec):
            with self._lock, self._connect() as conn:
                self._bump_metric_locked(conn, ws, acct, hit=False)
            return None

        best = None
        best_sim = 0.0
        quarantine_rows: list[tuple[int, str]] = []
        for (
            row_id, row_q, resp_text, provider, model, row_privacy, prov_ok,
            refs_json, row_is_code, row_backend, row_blob,
        ) in rows:
            if int(prov_ok or 0) != 1:
                quarantine_rows.append((row_id, "unverified_provenance_on_read"))
                continue
            if row_is_code or row_backend != backend:
                continue
            ok, eff_row_privacy, q_reason, source_refs = self._verify_cache_row(
                ws=ws, acct=acct, req_privacy=req_privacy, row_q=row_q, resp_text=resp_text,
                provider=provider, row_privacy=row_privacy, refs_json=refs_json or "[]",
                forbidden=forbidden, provenance=provenance,
            )
            if q_reason:
                quarantine_rows.append((row_id, q_reason))
                continue
            if not ok:
                continue
            row_vec = _unpack_vector(row_blob)
            if not _valid_vector(row_vec) or len(row_vec) != len(q_vec):
                continue
            sim = _cosine(q_vec, row_vec)
            if sim >= min_similarity and sim > best_sim:
                if _token_jaccard(canonical_query, row_q) < 0.55:
                    continue
                best_sim = sim
                best = {
                    "content": resp_text, "provider": provider, "model": model,
                    "privacy": eff_row_privacy, "similarity": round(sim, 4), "source_refs": source_refs,
                }

        with self._lock, self._connect() as conn:
            for uid, reason in quarantine_rows:
                conn.execute(
                    "INSERT INTO semantic_cache_quarantine (original_id, workspace_id, account_id, scope, reason, quarantined_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (uid, ws, acct, sc, reason, now),
                )
                conn.execute("DELETE FROM semantic_cache WHERE id=?", (uid,))
            self._bump_metric_locked(conn, ws, acct, hit=(best is not None))
        return best

    def cache_store(
        self,
        workspace_id: str,
        account_id: str,
        scope: str,
        query: str,
        response_text: str,
        *,
        provider: str,
        model: str,
        privacy: str = "standard",
        ttl_s: float = 600.0,
        forbidden=(),
        source_refs=(),
    ) -> bool:
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        sc = validate_scope_id(scope, "scope")
        canonical_query = (query or "").strip("\r\n")
        if (not canonical_query.strip() or not (response_text or "").strip()
                or contains_sensitive_content(canonical_query, forbidden=forbidden)
                or contains_sensitive_content(response_text, forbidden=forbidden)):
            return False

        eff_privacy = "local_only" if (
            is_private_label(privacy) or detect_privacy_text(canonical_query) or detect_privacy_text(response_text)
        ) else normalize_privacy_label(privacy)
        if eff_privacy == "local_only" and provider != "ollama":
            return False

        clean_resp = redact_local_paths(redact_secrets(response_text)).strip("\r\n")
        if not clean_resp.strip() or contains_sensitive_content(clean_resp, forbidden=forbidden):
            return False

        norm_refs = normalize_source_refs(source_refs) if source_refs else []
        refs_json = json.dumps(norm_refs, ensure_ascii=False)
        is_code = 1 if _is_code_query(canonical_query) else 0
        backend, vec = self.embedder.embed(canonical_query)
        if not _valid_vector(vec):
            backend, vec = "local-hash", local_hash_embed(canonical_query)
            if not _valid_vector(vec):
                return False

        now = float(self._clock())
        q_hash = sha256(canonical_query.encode("utf-8")).hexdigest()

        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM semantic_cache WHERE expires_at <= ?", (now,))
            conn.execute(
                "INSERT INTO semantic_cache (workspace_id, account_id, scope, query_hash, query_text, "
                "response_text, provider, model, privacy, source_refs_json, provenance_verified, is_code, "
                "embed_backend, embedding, expires_at, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?)",
                (ws, acct, sc, q_hash, canonical_query[:2000], clean_resp[:6500], provider, model,
                 eff_privacy, refs_json, is_code, backend, _pack_vector(vec), now + max(10.0, float(ttl_s)), now),
            )
            conn.execute(
                """
                DELETE FROM semantic_cache WHERE id IN (
                    SELECT id FROM semantic_cache WHERE workspace_id=? AND account_id=?
                    ORDER BY created_at DESC LIMIT -1 OFFSET ?
                )
                """,
                (ws, acct, MAX_CACHE_PER_NAMESPACE),
            )
        return True

    def quarantined_cache_count(self) -> int:
        with self._lock, self._connect() as conn:
            return int(conn.execute("SELECT COUNT(*) FROM semantic_cache_quarantine").fetchone()[0])

    def tenant_stats(self, workspace_id: str, account_id: str) -> dict:
        """Strictly tenant-isolated stats — empty or separate tenant NEVER sees another tenant's metrics."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        now = float(self._clock())
        with self._lock, self._connect() as conn:
            mem_count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE workspace_id=? AND account_id=?", (ws, acct)
            ).fetchone()[0]
            priv_count = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE workspace_id=? AND account_id=? AND privacy='local_only'",
                (ws, acct),
            ).fetchone()[0]
            cache_count = conn.execute(
                "SELECT COUNT(*) FROM semantic_cache WHERE workspace_id=? AND account_id=? AND provenance_verified=1 AND expires_at > ?",
                (ws, acct, now),
            ).fetchone()[0]
            row = conn.execute(
                "SELECT cache_hits, cache_misses FROM namespace_metrics WHERE workspace_id=? AND account_id=?",
                (ws, acct),
            ).fetchone()
            hits, misses = (int(row[0]), int(row[1])) if row else (0, 0)
            return {
                "workspace_id": ws,
                "account_id": acct,
                "memory_entries": int(mem_count),
                "private_memory_entries": int(priv_count),
                "active_cache_entries": int(cache_count),
                "cache_hits": hits,
                "cache_misses": misses,
            }

    def stats(self, workspace_id: str = "default", account_id: str = "operator") -> dict:
        return {
            **self.tenant_stats(workspace_id, account_id),
            "embedder": self.embedder.stats(),
        }

    def close(self) -> None:
        self._closed = True
        self._executor.shutdown(wait=True)


class ContextFolder:
    """Dynamic structured context folder that preserves BOTH early & late constraint anchors across long chats."""

    def __init__(self, *, char_threshold: int = 7500, turn_threshold: int = 10, keep_recent: int = 4):
        self.char_threshold = max(800, char_threshold)
        self.turn_threshold = max(4, turn_threshold)
        self.keep_recent = max(2, keep_recent)

    def should_fold(self, messages: list[dict]) -> bool:
        if len(messages) <= self.keep_recent + 1:
            return False
        total_chars = sum(len(m.get("content", "")) for m in messages)
        return len(messages) > self.turn_threshold or total_chars > self.char_threshold

    @staticmethod
    def _select_head_tail(items: list[str], limit: int) -> list[str]:
        """Keep both foundational early anchors and late constraint updates without dropping the tail."""
        if len(items) <= limit:
            return items
        head_n = limit // 2
        tail_n = limit - head_n
        return items[:head_n] + items[-tail_n:]

    def fold(self, messages: list[dict]) -> tuple[list[dict], str, dict]:
        """Return (folded_messages, summary_instruction, metadata) preserving early + late anchors verbatim."""
        if not self.should_fold(messages):
            return list(messages), "", {"folded": False, "original_chars": sum(len(m["content"]) for m in messages)}

        original_chars = sum(len(m["content"]) for m in messages)
        keep_count = min(len(messages), self.keep_recent + (1 if messages[-1]["role"] == "user" else 0))
        older = messages[:-keep_count]
        recent = messages[-keep_count:]

        code_anchors: list[str] = []
        constraint_anchors: list[str] = []
        decision_anchors: list[str] = []
        topics: list[str] = []
        seen_code: set[str] = set()
        seen_constraints: set[str] = set()
        seen_decisions: set[str] = set()

        for msg in older:
            content = msg.get("content", "")
            role_tag = "用户" if msg.get("role") == "user" else "助手"

            for block in _FENCE_RE.findall(content):
                compact_block = block.strip("\r\n")
                if len(compact_block) > 700:
                    lines = compact_block.splitlines()
                    compact_block = "\n".join(lines[:12] + ["# ... (folded middle) ..."] + lines[-6:])
                sig = sha256(compact_block.encode("utf-8")).hexdigest()[:12]
                if sig not in seen_code:
                    seen_code.add(sig)
                    code_anchors.append(compact_block)

            prose = _FENCE_RE.sub("", content)
            for raw_line in prose.splitlines():
                line = raw_line.strip()
                if len(line) < 6:
                    continue
                key = line[:100].lower()
                if _CONSTRAINT_RE.search(line):
                    if key not in seen_constraints:
                        seen_constraints.add(key)
                        constraint_anchors.append(f"[{role_tag}] {line[:220]}")
                elif _ANCHOR_LINE_RE.search(line) or _DECISION_RE.search(line):
                    if key not in seen_decisions and key not in seen_constraints:
                        seen_decisions.add(key)
                        decision_anchors.append(f"[{role_tag}] {line[:220]}")

            first_line = next((ln.strip() for ln in prose.splitlines() if ln.strip()), "")
            if first_line:
                topics.append(f"{role_tag}: {first_line[:90]}")

        kept_constraints = self._select_head_tail(constraint_anchors, 12)
        kept_decisions = self._select_head_tail(decision_anchors, 8)
        kept_code = self._select_head_tail(code_anchors, 4)
        kept_topics = self._select_head_tail(topics, 6)

        parts = ["[历史对话状态摘要（已自动折叠早期探索轮次，结构化保留前后部关键约束锚点）]"]
        if kept_constraints:
            parts.append("关键约束与红线锚点（前后完整保留）：\n" + "\n".join(f"- {a}" for a in kept_constraints))
        if kept_decisions:
            parts.append("核心结论、路径与接口锚点：\n" + "\n".join(f"- {a}" for a in kept_decisions))
        if kept_code:
            parts.append("保留的关键代码/配置片段：\n" + "\n\n".join(kept_code))
        if kept_topics:
            parts.append("早期讨论脉络：" + " -> ".join(kept_topics))

        summary = "\n\n".join(parts)[:4200]
        folded_chars = len(summary) + sum(len(m["content"]) for m in recent)
        meta = {
            "folded": True,
            "older_messages": len(older),
            "kept_messages": len(recent),
            "code_anchors": len(kept_code),
            "constraint_anchors": len(kept_constraints),
            "decision_anchors": len(kept_constraints) + len(kept_decisions),
            "original_chars": original_chars,
            "folded_chars": folded_chars,
        }
        return list(recent), summary, meta
