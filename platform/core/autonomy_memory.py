"""Account-isolated local memory and silent audit archive backed by Ollama bge-m3.

Every record is strictly partitioned by ``(workspace_id, account_id)`` inside the
Studio E-drive data root (``${STUDIO_ROOT}\\data\\studio-v3\\autonomy``). Credentials,
cookies, tokens, and personal host paths are screened and redacted prior to persistence.
"""

from __future__ import annotations

from array import array
from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from threading import Lock
from time import time
from typing import Any, Iterable

from .ai_project_memory import redact_local_paths, redact_secrets
from .quota_router import checked_quota_path
from .service import APIError
from .studio_memory import BgeM3Embedder
from .studio_security import STRICT_SCOPE_RE, contains_sensitive_content, validate_scope_id
from .studio_storage import studio_root


SCHEMA_VERSION = 2


def strict_scope(value: str, label: str = "scope") -> str:
    """Lossless strict scope validator (delegates to shared Studio validator)."""
    return validate_scope_id(value, label)


def clean_scope(value: str, fallback: str | None = None) -> str:
    """Strict non-rewriting scope validator.

    Lossy character substitution is permanently disabled: invalid characters raise
    ``APIError(400, "STUDIO_INVALID_SCOPE")`` instead of colliding into another scope.
    """
    if (value is None or value == "") and fallback is not None and fallback != "":
        return validate_scope_id(fallback, "scope")
    return validate_scope_id(value, "scope")


def _pack_vector(vec: list[float]) -> bytes:
    arr = array("f", vec)
    return arr.tobytes()


def _unpack_vector(blob: bytes) -> list[float]:
    if not isinstance(blob, (bytes, bytearray)) or not blob or len(blob) % 4 != 0:
        return []
    arr = array("f")
    arr.frombytes(blob)
    return list(arr)


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    return max(-1.0, min(1.0, dot))


VALID_CATEGORIES = frozenset({
    "warming_lesson",
    "risk_lesson",
    "entitlement_history",
    "dispatch_audit",
})
VALID_SEVERITIES = frozenset({"info", "warn", "critical"})
MAX_ENTRIES_PER_ACCOUNT = 600


@dataclass(frozen=True)
class AccountMemoryRecord:
    id: int
    workspace_id: str
    account_id: str
    category: str
    severity: str
    content: str
    tags: tuple[str, ...]
    metadata: dict[str, Any]
    importance: float
    score: float
    created_at: float
    updated_at: float
    owner_account_id: str = "default"


def _sanitize_text(text: str, *, forbidden: Iterable[str] = (), max_len: int = 480) -> str:
    raw = (text or "").strip()
    if not raw or contains_sensitive_content(raw, forbidden=forbidden):
        return ""
    cleaned = redact_local_paths(redact_secrets(raw)).strip()
    if (
        not cleaned
        or "[凭据内容已省略]" in cleaned
        or "[私钥内容已省略]" in cleaned
        or contains_sensitive_content(cleaned, forbidden=forbidden)
    ):
        return ""
    return cleaned[:max_len]


def _sanitize_metadata(metadata: dict[str, Any] | None, *, forbidden: Iterable[str] = ()) -> dict[str, Any]:
    if not isinstance(metadata, dict):
        return {}
    if contains_sensitive_content(metadata, forbidden=forbidden):
        return {}
    safe: dict[str, Any] = {}
    for key, value in list(metadata.items())[:24]:
        k = str(key)[:48]
        if any(bad in k.lower() for bad in ("token", "secret", "password", "cookie", "auth", "key")):
            continue
        if isinstance(value, (bool, int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                continue
            safe[k] = value
        elif isinstance(value, str):
            clean_val = _sanitize_text(value, forbidden=forbidden, max_len=160)
            if clean_val:
                safe[k] = clean_val
        elif value is None:
            safe[k] = None
    return safe


class AccountMemoryStore:
    """Strictly ``(workspace_id, owner_account_id, account_id)``-isolated local vector memory & silent audit store."""

    def __init__(
        self,
        root: Path,
        *,
        embedder: BgeM3Embedder | None = None,
        clock=time,
    ):
        self.root = studio_root(root)
        self.autonomy_dir = checked_quota_path(self.root / "autonomy")
        self.autonomy_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = checked_quota_path(self.autonomy_dir / "account_memory.sqlite3")
        self.embedder = embedder or BgeM3Embedder()
        self._clock = clock
        self._lock = Lock()
        self._closed = False
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        if self._closed:
            raise APIError(503, "AUTONOMY_STORE_CLOSED")
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def _init_db(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    workspace_id TEXT NOT NULL,
                    owner_account_id TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'info',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    embed_backend TEXT NOT NULL,
                    embedding BLOB NOT NULL,
                    importance REAL NOT NULL DEFAULT 1.0,
                    ownership_verified INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS account_memories_quarantine (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_id INTEGER,
                    workspace_id TEXT NOT NULL,
                    owner_account_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    content TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    quarantined_at REAL NOT NULL
                )
                """
            )
            cols = {
                row[1]
                for row in conn.execute("PRAGMA table_info(account_memories)").fetchall()
            }
            if "owner_account_id" not in cols:
                conn.execute(
                    "ALTER TABLE account_memories ADD COLUMN owner_account_id TEXT NOT NULL DEFAULT ''"
                )
            if "ownership_verified" not in cols:
                conn.execute(
                    "ALTER TABLE account_memories ADD COLUMN ownership_verified INTEGER NOT NULL DEFAULT 0"
                )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_acct_mem_ns
                ON account_memories(workspace_id, owner_account_id, account_id, category, updated_at DESC)
                """
            )
            self._quarantine_unverified_rows(conn)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _quarantine_unverified_rows(self, conn: sqlite3.Connection) -> int:
        """Quarantine legacy rows whose scope/ownership cannot be proven or that contain secrets."""
        rows = conn.execute(
            """
            SELECT id, workspace_id, owner_account_id, account_id, category, severity, content, ownership_verified
            FROM account_memories
            """
        ).fetchall()
        now_ts = float(self._clock())
        moved = 0
        for row_id, ws, owner_acct, acct, cat, sev, content, verified in rows:
            reason = ""
            if int(verified or 0) != 1 or not owner_acct:
                reason = "unprovable_legacy_ownership"
            elif (
                not STRICT_SCOPE_RE.fullmatch(str(ws or ""))
                or not STRICT_SCOPE_RE.fullmatch(str(owner_acct or ""))
                or not STRICT_SCOPE_RE.fullmatch(str(acct or ""))
            ):
                reason = "invalid_scope_id"
            elif contains_sensitive_content(str(content or "")):
                reason = "sensitive_content_detected"
            if reason:
                conn.execute(
                    """
                    INSERT INTO account_memories_quarantine (
                        original_id, workspace_id, owner_account_id, account_id,
                        category, severity, content, reason, quarantined_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        int(row_id),
                        str(ws or ""),
                        str(owner_acct or ""),
                        str(acct or ""),
                        str(cat or ""),
                        str(sev or "info"),
                        "" if reason == "sensitive_content_detected" else str(content or "")[:480],
                        reason,
                        now_ts,
                    ),
                )
                conn.execute("DELETE FROM account_memories WHERE id=?", (int(row_id),))
                moved += 1
        return moved

    def quarantine_unverified(self) -> int:
        """Explicitly scan and quarantine any rows with unprovable ownership or invalid scope."""
        with self._lock, closing(self._connect()) as conn, conn:
            return self._quarantine_unverified_rows(conn)

    def quarantine_count(self) -> int:
        with self._lock, closing(self._connect()) as conn, conn:
            return int(conn.execute("SELECT COUNT(*) FROM account_memories_quarantine").fetchone()[0])

    def record(
        self,
        workspace_id: str,
        account_id: str,
        category: str,
        content: str,
        *,
        owner_account_id: str = "default",
        severity: str = "info",
        tags: Iterable[str] = (),
        metadata: dict[str, Any] | None = None,
        importance: float = 1.0,
        forbidden: Iterable[str] = (),
    ) -> int | None:
        """Persist a screened memory entry strictly inside ``(workspace_id, owner_account_id, account_id)``."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        acct = validate_scope_id(account_id, "account_id")
        cat = category if category in VALID_CATEGORIES else "dispatch_audit"
        sev = severity if severity in VALID_SEVERITIES else "info"
        cleaned = _sanitize_text(content, forbidden=forbidden)
        if not cleaned:
            return None

        clean_tags: list[str] = []
        for tag in list(tags)[:10]:
            if isinstance(tag, str) and tag.strip():
                t = tag.strip()
                if STRICT_SCOPE_RE.fullmatch(t):
                    clean_tags.append(t)
        safe_meta = _sanitize_metadata(metadata, forbidden=forbidden)
        digest = sha256(f"{ws}|{owner}|{acct}|{cat}|{cleaned}".encode("utf-8")).hexdigest()
        embed_text = f"[{cat}] {cleaned} {' '.join(clean_tags)}".strip()
        backend, vec = self.embedder.embed(embed_text)
        blob = _pack_vector(vec)
        ts = float(self._clock())
        imp = max(0.2, min(3.0, float(importance)))

        with self._lock, closing(self._connect()) as conn, conn:
            existing = conn.execute(
                """
                SELECT id FROM account_memories
                WHERE workspace_id=? AND owner_account_id=? AND account_id=?
                  AND category=? AND content_hash=? AND ownership_verified=1
                """,
                (ws, owner, acct, cat, digest),
            ).fetchone()
            if existing is not None:
                row_id = int(existing[0])
                conn.execute(
                    """
                    UPDATE account_memories
                    SET severity=?, tags_json=?, metadata_json=?, embed_backend=?,
                        embedding=?, importance=MAX(importance, ?), updated_at=?
                    WHERE id=? AND workspace_id=? AND owner_account_id=? AND account_id=?
                    """,
                    (
                        sev,
                        json.dumps(clean_tags, ensure_ascii=False),
                        json.dumps(safe_meta, ensure_ascii=False),
                        backend,
                        blob,
                        imp,
                        ts,
                        row_id,
                        ws,
                        owner,
                        acct,
                    ),
                )
                return row_id

            cur = conn.execute(
                """
                INSERT INTO account_memories (
                    workspace_id, owner_account_id, account_id, category, severity, content, content_hash,
                    tags_json, metadata_json, embed_backend, embedding, importance, ownership_verified,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    ws,
                    owner,
                    acct,
                    cat,
                    sev,
                    cleaned,
                    digest,
                    json.dumps(clean_tags, ensure_ascii=False),
                    json.dumps(safe_meta, ensure_ascii=False),
                    backend,
                    blob,
                    imp,
                    ts,
                    ts,
                ),
            )
            row_id = int(cur.lastrowid)
            # Enforce bounded per-account memory window (oldest low-importance records pruned first)
            conn.execute(
                """
                DELETE FROM account_memories
                WHERE workspace_id=? AND owner_account_id=? AND account_id=? AND id NOT IN (
                    SELECT id FROM account_memories
                    WHERE workspace_id=? AND owner_account_id=? AND account_id=?
                    ORDER BY importance DESC, updated_at DESC
                    LIMIT ?
                )
                """,
                (ws, owner, acct, ws, owner, acct, MAX_ENTRIES_PER_ACCOUNT),
            )
            return row_id

    def retrieve(
        self,
        workspace_id: str,
        account_id: str,
        query: str,
        *,
        owner_account_id: str = "default",
        category: str | None = None,
        top_k: int = 5,
        min_score: float = 0.12,
    ) -> list[AccountMemoryRecord]:
        """Semantic retrieval strictly isolated to ``(workspace_id, owner_account_id, account_id)``."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        acct = validate_scope_id(account_id, "account_id")
        cleaned_query = (query or "").strip()
        if not cleaned_query:
            return []

        q_backend, q_vec = self.embedder.embed(cleaned_query)
        now_ts = float(self._clock())

        sql = (
            "SELECT id, category, severity, content, tags_json, metadata_json, "
            "embed_backend, embedding, importance, created_at, updated_at "
            "FROM account_memories WHERE workspace_id=? AND owner_account_id=? AND account_id=? AND ownership_verified=1"
        )
        params: list[Any] = [ws, owner, acct]
        if category in VALID_CATEGORIES:
            sql += " AND category=?"
            params.append(category)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        params.append(MAX_ENTRIES_PER_ACCOUNT)

        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, tuple(params)).fetchall()

        scored: list[AccountMemoryRecord] = []
        q_tokens = set(cleaned_query.lower().split())
        for row in rows:
            (
                row_id, cat, sev, content, tags_json, meta_json,
                row_backend, blob, imp, created_at, updated_at,
            ) = row
            if contains_sensitive_content(str(content or "")):
                continue
            vec = _unpack_vector(blob)
            if row_backend == q_backend and len(vec) == len(q_vec):
                sim = _cosine(q_vec, vec)
            else:
                # Dimension/backend mismatch fallback: lightweight lexical overlap inside same namespace
                c_lower = content.lower()
                hits = sum(1 for tok in q_tokens if tok and tok in c_lower)
                sim = min(0.75, hits / max(1, len(q_tokens)) * 0.6)

            age_days = max(0.0, (now_ts - float(updated_at)) / 86400.0)
            recency_boost = math.exp(-age_days / 21.0) * 0.14
            importance_boost = min(0.18, float(imp) * 0.06)
            score = sim + recency_boost + importance_boost
            if sim < min_score and score < min_score + 0.12:
                continue
            try:
                parsed_tags = tuple(json.loads(tags_json))
            except ValueError:
                parsed_tags = ()
            try:
                parsed_meta = json.loads(meta_json)
            except ValueError:
                parsed_meta = {}
            scored.append(
                AccountMemoryRecord(
                    id=int(row_id),
                    workspace_id=ws,
                    account_id=acct,
                    category=str(cat),
                    severity=str(sev),
                    content=str(content),
                    tags=parsed_tags,
                    metadata=parsed_meta if isinstance(parsed_meta, dict) else {},
                    importance=float(imp),
                    score=round(score, 4),
                    created_at=float(created_at),
                    updated_at=float(updated_at),
                    owner_account_id=owner,
                )
            )
        scored.sort(key=lambda item: (item.score, item.updated_at), reverse=True)
        return scored[: max(1, min(top_k, 25))]

    def recent_audit(
        self,
        workspace_id: str,
        account_id: str,
        *,
        owner_account_id: str = "default",
        category: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent audit/memory items strictly scoped to ``(workspace_id, owner_account_id, account_id)``."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        acct = validate_scope_id(account_id, "account_id")
        sql = (
            "SELECT id, category, severity, content, tags_json, metadata_json, created_at, updated_at "
            "FROM account_memories WHERE workspace_id=? AND owner_account_id=? AND account_id=? AND ownership_verified=1"
        )
        params: list[Any] = [ws, owner, acct]
        if category in VALID_CATEGORIES:
            sql += " AND category=?"
            params.append(category)
        sql += " ORDER BY updated_at DESC, id DESC LIMIT ?"
        params.append(max(1, min(int(limit), 100)))

        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, tuple(params)).fetchall()

        items = []
        for row_id, cat, sev, content, tags_json, meta_json, created_at, updated_at in rows:
            if contains_sensitive_content(str(content or "")):
                continue
            items.append({
                "id": int(row_id),
                "workspace_id": ws,
                "owner_account_id": owner,
                "account_id": acct,
                "category": str(cat),
                "severity": str(sev),
                "content": str(content),
                "tags": json.loads(tags_json) if tags_json else [],
                "metadata": json.loads(meta_json) if meta_json else {},
                "created_at": float(created_at),
                "updated_at": float(updated_at),
            })
        return items

    def account_counts(
        self,
        workspace_id: str,
        account_id: str,
        *,
        owner_account_id: str = "default",
    ) -> dict[str, int]:
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        acct = validate_scope_id(account_id, "account_id")
        counts = {cat: 0 for cat in VALID_CATEGORIES}
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT category, COUNT(*) FROM account_memories
                WHERE workspace_id=? AND owner_account_id=? AND account_id=? AND ownership_verified=1
                GROUP BY category
                """,
                (ws, owner, acct),
            ).fetchall()
        total = 0
        for cat, cnt in rows:
            c = int(cnt)
            total += c
            if cat in counts:
                counts[cat] = c
        return {"total": total, **counts}

    def tenant_stats(self, workspace_id: str, owner_account_id: str = "default") -> dict[str, Any]:
        """Tenant-scoped memory stats strictly limited to ``(workspace_id, owner_account_id)``."""
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        with self._lock, closing(self._connect()) as conn, conn:
            total = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM account_memories
                    WHERE workspace_id=? AND owner_account_id=? AND ownership_verified=1
                    """,
                    (ws, owner),
                ).fetchone()[0]
            )
            namespaces = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT account_id) FROM account_memories
                    WHERE workspace_id=? AND owner_account_id=? AND ownership_verified=1
                    """,
                    (ws, owner),
                ).fetchone()[0]
            )
        return {
            "workspace_id": ws,
            "owner_account_id": owner,
            "total_entries": total,
            "isolated_accounts": namespaces,
        }

    def stats(self) -> dict[str, Any]:
        with self._lock, closing(self._connect()) as conn, conn:
            total = int(
                conn.execute("SELECT COUNT(*) FROM account_memories WHERE ownership_verified=1").fetchone()[0]
            )
            namespaces = int(
                conn.execute(
                    "SELECT COUNT(*) FROM (SELECT DISTINCT workspace_id, owner_account_id, account_id FROM account_memories WHERE ownership_verified=1)"
                ).fetchone()[0]
            )
            quarantined = int(
                conn.execute("SELECT COUNT(*) FROM account_memories_quarantine").fetchone()[0]
            )
        return {
            "total_entries": total,
            "isolated_accounts": namespaces,
            "quarantined_entries": quarantined,
            "embedder": self.embedder.stats(),
        }
