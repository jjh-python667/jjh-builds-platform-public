"""FTS5 schema for the shared 18767 WAL ledger."""
MEMORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS v2_shared_memory (
    id INTEGER PRIMARY KEY,
    scope TEXT NOT NULL,
    scope_ref TEXT NOT NULL DEFAULT '',
    tag TEXT NOT NULL,
    key TEXT NOT NULL,
    content TEXT NOT NULL,
    weight REAL NOT NULL DEFAULT 1.0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    expires_at REAL,
    UNIQUE(scope, scope_ref, key)
);
CREATE INDEX IF NOT EXISTS idx_v2_shared_memory_scope ON v2_shared_memory(scope, scope_ref);
CREATE INDEX IF NOT EXISTS idx_v2_shared_memory_tag ON v2_shared_memory(tag);
CREATE INDEX IF NOT EXISTS idx_v2_shared_memory_exp ON v2_shared_memory(expires_at);

CREATE VIRTUAL TABLE IF NOT EXISTS v2_shared_memory_fts USING fts5(
    key, content, tag, scope, scope_ref,
    content='v2_shared_memory',
    content_rowid='id', tokenize='trigram'
);

CREATE TRIGGER IF NOT EXISTS v2_shared_memory_ai AFTER INSERT ON v2_shared_memory BEGIN
    INSERT INTO v2_shared_memory_fts(rowid, key, content, tag, scope, scope_ref)
    VALUES (new.id, new.key, new.content, new.tag, new.scope, new.scope_ref);
END;
CREATE TRIGGER IF NOT EXISTS v2_shared_memory_ad AFTER DELETE ON v2_shared_memory BEGIN
    INSERT INTO v2_shared_memory_fts(v2_shared_memory_fts, rowid, key, content, tag, scope, scope_ref)
    VALUES ('delete', old.id, old.key, old.content, old.tag, old.scope, old.scope_ref);
END;
CREATE TRIGGER IF NOT EXISTS v2_shared_memory_au AFTER UPDATE ON v2_shared_memory BEGIN
    INSERT INTO v2_shared_memory_fts(v2_shared_memory_fts, rowid, key, content, tag, scope, scope_ref)
    VALUES ('delete', old.id, old.key, old.content, old.tag, old.scope, old.scope_ref);
    INSERT INTO v2_shared_memory_fts(rowid, key, content, tag, scope, scope_ref)
    VALUES (new.id, new.key, new.content, new.tag, new.scope, new.scope_ref);
END;
"""

import json
import re
import sqlite3
from time import time

from .ai_ecosystem import SECRET_SHAPE
from .semantic_cache_pruner import prune_log
from .studio_security import contains_sensitive_content

MCP_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
PUBLIC_TOOLS = ("get_platform_quota",)

TOOLS = {
    "get_platform_quota": {},
    "read_chronicle_tail": {"limit": {"type": "integer"}},
    "memory_search": {"query": {"type": "string"}, "scope": {"type": "string"}, "scope_ref": {"type": "string"}},
    "memory_upsert": {"key": {"type": "string"}, "content": {"type": "string"}, "scope": {"type": "string"},
                      "scope_ref": {"type": "string"}, "tag": {"type": "string"}},
    "prune_log": {"text": {"type": "string"}},
}


def initialize(db):
    # Execute atomic DDL inside the platform transaction, including FTS triggers.
    pending = ""
    for line in MEMORY_SCHEMA.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            db.execute(pending)
            pending = ""


def scope_pair(args):
    scope, ref = args.get("scope", "global"), args.get("scope_ref", "")
    if (scope not in ("project", "slot", "global") or not isinstance(ref, str)
            or (scope == "global" and ref) or (scope != "global" and not re.fullmatch(r"[a-z0-9_-]{1,64}", ref))):
        raise ValueError("invalid scope")
    return scope, ref


def upsert(db, args, *, seed=False):
    scope, ref = scope_pair(args)
    key, content = args.get("key"), args.get("content")
    tag = args.get("tag", "架构决定")
    if (tag not in ("红线", "踩坑", "架构决定", "用户偏好")
            or not isinstance(key, str) or not 1 <= len(key.strip()) <= 128
            or not isinstance(content, str) or not 1 <= len(content.strip()) <= 8000
            or any(SECRET_SHAPE.search(value) or contains_sensitive_content(value) for value in (key, content))):
        raise ValueError("invalid or sensitive memory")
    stamp = time()
    conflict = "DO NOTHING" if seed else "DO UPDATE SET content=excluded.content,tag=excluded.tag,updated_at=excluded.updated_at"
    db.execute("""INSERT INTO v2_shared_memory(scope,scope_ref,key,content,tag,created_at,updated_at)
                  VALUES(?,?,?,?,?,?,?) ON CONFLICT(scope,scope_ref,key) """ + conflict,
               (scope, ref, key.strip(), content, tag, stamp, stamp))
    return {"scope": scope, "scope_ref": ref, "key": key.strip()}


def search(db, args):
    scope, ref = scope_pair(args)
    query = args.get("query", "")
    if not isinstance(query, str) or len(query) > 128:
        raise ValueError("invalid query")
    tokens = re.findall(r"[^\W_]+", query, flags=re.UNICODE)
    fields = "m.scope,m.scope_ref,m.key,m.tag,m.content,m.updated_at"
    if tokens and all(len(token) >= 3 for token in tokens):
        phrase = " AND ".join('"' + token + '"' for token in tokens[:8])
        rows = db.execute(f"""SELECT {fields} FROM v2_shared_memory_fts
                JOIN v2_shared_memory m ON m.id=v2_shared_memory_fts.rowid
                WHERE v2_shared_memory_fts MATCH ? AND m.scope=? AND m.scope_ref=?
                AND (m.expires_at IS NULL OR m.expires_at>?)
                ORDER BY bm25(v2_shared_memory_fts)*m.weight LIMIT 20""", (phrase, scope, ref, time()))
    else:
        rows = db.execute(f"""SELECT {fields} FROM v2_shared_memory m WHERE scope=? AND scope_ref=?
                AND (expires_at IS NULL OR expires_at>?) AND (instr(key,?)>0 OR instr(content,?)>0 OR ?='')
                ORDER BY updated_at DESC LIMIT 20""", (scope, ref, time(), query, query, query))
    return [dict(row) for row in rows]


def rpc(service, message, subject):
    ident = message.get("id")
    method = message.get("method")
    if message.get("jsonrpc") != "2.0" or type(ident) not in (int, str, type(None)):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if ident is None:
        return None
    if method == "initialize":
        params = message.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = requested if requested in MCP_VERSIONS else MCP_VERSIONS[0]
        result = {"protocolVersion": version, "serverInfo": {"name": "18767-memory", "version": "2.0"},
                  "capabilities": {"tools": {}}}
    elif method == "tools/list":
        result = {"tools": [{"name": name, "inputSchema": {"type": "object", "additionalProperties": False,
                           "properties": TOOLS[name]}} for name in (TOOLS if subject else PUBLIC_TOOLS)]}
    elif method == "ping":
        result = {}
    elif method == "tools/call":
        params = message.get("params")
        try:
            name, args = params["name"], params.get("arguments", {})
            if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict) or set(args) - TOOLS[name].keys():
                raise ValueError
            if subject is None and name not in PUBLIC_TOOLS:
                return {"jsonrpc": "2.0", "id": ident, "result": {"isError": True,
                        "content": [{"type": "text", "text": "TOOL_REQUIRES_AUTHORIZATION"}]}}
            if name == "read_chronicle_tail" and not {"admin.read", "approval.decide"}.intersection(subject["scopes"]):
                raise ValueError
            if name in ("memory_search", "memory_upsert") and subject["subject_id"] != "operator":
                scope, ref = scope_pair(args)
                if ((scope == "project" and ref not in subject["project_grants"])
                        or (scope == "slot" and ref != "grokbot")
                        or (name == "memory_upsert" and scope == "global" and args.get("key", "").strip() == "platform-2.0")):
                    raise ValueError
            if name == "get_platform_quota":
                value = service.aggregation.overview()
            elif name == "prune_log":
                raw = args.get("text")
                if not isinstance(raw, str) or len(raw) > 50000 or service.sensitive(raw):
                    raise ValueError
                output, stats = prune_log(raw)
                value = {"log": output, "stats": stats.as_dict()}
            else:
                with service.gateway.transaction() as db:
                    if name == "read_chronicle_tail":
                        count = args.get("limit", 10)
                        if type(count) is not int or not 1 <= count <= 30:
                            raise ValueError
                        value = service.evolution._entries(db, count=count)
                    elif name == "memory_upsert":
                        if service.sensitive(args):
                            raise ValueError
                        value = upsert(db, args)
                    else:
                        value = search(db, args)
            result = {"content": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}], "isError": False}
        except (KeyError, ValueError, TypeError):
            result = {"content": [{"type": "text", "text": "INVALID_TOOL_ARGUMENTS"}], "isError": True}
    else:
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}
