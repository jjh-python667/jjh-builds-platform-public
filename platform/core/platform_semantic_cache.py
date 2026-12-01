"""Small offline cache for screened text requests in the platform WAL."""
from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
from time import time

SCHEMA = """CREATE TABLE IF NOT EXISTS v2_semantic_cache (
    request_hash TEXT PRIMARY KEY, response TEXT NOT NULL, expires_at REAL NOT NULL
)"""
VOLATILE = re.compile(r"\b(now|today|latest|current|price|time|weather|tomorrow|deadline)\b|现在|今天|当前|最新|实时|价格|日期", re.I)


def cache_key(actor, payload):
    messages = payload["messages"]
    if payload.get("temperature", 0) != 0 or any(VOLATILE.search(row["content"]) for row in messages):
        return None
    content = messages[0]["content"] if len(messages) == 1 else ""
    # Canonicalize courtesy and spacing in prose. Preserve code, case, punctuation and order.
    if (len(messages) == 1 and messages[0]["role"] == "user" and "\n" not in content
            and re.fullmatch(r"[\w ,.!?，。！？；：-]+", content)):
        canonical = re.sub(r"^(?:Please\s+|请帮我|请你|请)", "", content).strip()
        messages = [{**messages[0], "content": " ".join(canonical.split())}]
    data = {key: value for key, value in payload.items() if key != "stream"}
    data["messages"] = messages
    return sha256(json.dumps([actor, data], sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def cacheable(document):
    try:
        choice = document["choices"][0]
        text, finish = choice["message"]["content"], choice["finish_reason"]
    except (KeyError, IndexError, TypeError):
        return False
    return (isinstance(text, str) and bool(text.strip()) and isinstance(finish, str)
            and bool(finish.strip()) and finish.strip().lower() not in {"length", "content_filter", "error"})


class Cache:
    def __init__(self, gateway):
        self.gateway = gateway
        self.uri = gateway.store.db_path.resolve().as_uri() + "?mode=ro"

    @staticmethod
    def purge_invalid(db):
        invalid = []
        for key, raw in db.execute("SELECT request_hash,response FROM v2_semantic_cache"):
            try:
                if cacheable(json.loads(raw)):
                    continue
            except ValueError:
                pass
            invalid.append((key,))
        db.executemany("DELETE FROM v2_semantic_cache WHERE request_hash=?", invalid)

    def get(self, key):
        if key is None:
            return None
        try:
            with closing(sqlite3.connect(self.uri, uri=True, timeout=.005)) as db:
                row = db.execute("SELECT response FROM v2_semantic_cache WHERE request_hash=? AND expires_at>?",
                                 (key, time())).fetchone()
            document = json.loads(row[0]) if row else None
            return document if cacheable(document) else None
        except (sqlite3.OperationalError, ValueError):
            return None

    def put(self, key, document, *, status):
        if key is None or status != 200 or not cacheable(document):
            return
        content = json.dumps(document, ensure_ascii=False)
        if len(content) > 65536:
            return
        now = time()
        with self.gateway.transaction() as db:
            db.execute("DELETE FROM v2_semantic_cache WHERE expires_at<=?", (now,))
            db.execute("INSERT OR REPLACE INTO v2_semantic_cache VALUES(?,?,?)", (key, content, now + 21600))
            db.execute("""DELETE FROM v2_semantic_cache WHERE request_hash IN (
                         SELECT request_hash FROM v2_semantic_cache ORDER BY expires_at DESC LIMIT -1 OFFSET 500)""")
