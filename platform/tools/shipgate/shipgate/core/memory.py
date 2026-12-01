import hashlib
import json
import math
import re
import sqlite3
from collections import Counter
from contextlib import closing, contextmanager
from pathlib import Path

WORDS = re.compile(r"[\u3400-\u9fff]+|(?:(?![\u3400-\u9fff])[^\W_])+", re.UNICODE)
MANAGED = {"KEY.md", "MEMORY.md"}
HAN = re.compile(r"[\u3400-\u9fff]+")


def tokens(text):
    for match in WORDS.findall(text.casefold()):
        if HAN.fullmatch(match):
            yield from match
            yield from (match[i:i + 2] for i in range(len(match) - 1))
        else:
            yield match


def features(text):
    counts = Counter(f"word:{word}" for word in tokens(text))
    for word in WORDS.findall(text.casefold()):
        for size in (2, 3):
            counts.update(f"char:{word[i:i + size]}" for i in range(len(word) - size + 1))
    return counts


@contextmanager
def database(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=10)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        with conn:
            initialize(conn)
            yield conn


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS memory_chunks (
        id INTEGER PRIMARY KEY, source_path TEXT NOT NULL,
        chunk_hash TEXT UNIQUE NOT NULL, content TEXT NOT NULL,
        tags TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
    )""")
    conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(terms)")


def chunks(path):
    if path.parent.name == "memories" and path.name in {
        "AGENTS-archive.md", "KEY-archive.md", "USER-archive.md", "MEMORY-archive.md",
    }:
        raise ValueError("Archived memory is excluded from the search index")
    content = path.read_text(encoding="utf-8")
    if path.parent.name == "memories" and path.name in {"AGENTS.md", "USER.md"}:
        raise ValueError("This governed memory layer is excluded from search")
    if path.parent.name == "memories" and path.name in MANAGED:
        from orchestrator.memory.hierarchical_store import parse_memory_text

        yield from governed_chunks(parse_memory_text(content))
    elif path.suffix.lower() == ".jsonl":
        for line in content.splitlines():
            if line.strip():
                item = json.loads(line)
                tags = item.get("tags", []) if isinstance(item, dict) else []
                yield json.dumps(item, ensure_ascii=False, sort_keys=True), tags
    elif path.suffix.lower() in {".md", ".markdown"}:
        fence = None
        block = []
        for line in content.splitlines(keepends=True):
            marker = re.match(r"^ {0,3}(\x60{3,}|~{3,})(.*)$", line)
            if fence:
                if marker and marker[1].startswith(fence) and not marker[2].strip():
                    fence = None
            elif marker:
                fence = marker[1]
            elif re.match(r"^ {0,3}(?:#{1,6}\s|§)", line) and "".join(block).strip():
                yield "".join(block).strip(), []
                block = []
            block.append(line)
        if "".join(block).strip():
            yield "".join(block).strip(), []
    else:
        raise ValueError("Expected a Markdown or JSONL file")


def add(path: Path, db: Path):
    inserted = duplicates = 0
    with database(db) as conn:
        if path.parent.name == "memories" and path.name in MANAGED:
            items = list(chunks(path))
            source = governed_source(path)
            old = {row[0] for row in conn.execute(
                "SELECT content FROM memory_chunks WHERE source_path=?", (source,),
            )}
            replace_chunks(conn, str(path.resolve()), [])
            replace_chunks(conn, source, items)
            duplicates = sum(content in old for content, _ in items)
            return {"inserted": len(items) - duplicates, "duplicates": duplicates}
        for content, tags in chunks(path):
            if insert_chunk(conn, str(path.resolve()), content, tags):
                inserted += 1
            else:
                duplicates += 1
    return {"inserted": inserted, "duplicates": duplicates}


def governed_source(path):
    return f"managed:{path.resolve()}"


def governed_chunks(entries):
    for entry in entries:
        if entry["scope"] == "global":
            yield json.dumps({"id": entry["id"], "content": entry["content"]}, ensure_ascii=False), entry["tags"]


def insert_chunk(conn, source, content, tags):
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    row = conn.execute(
        """INSERT INTO memory_chunks(source_path, chunk_hash, content, tags)
           VALUES (?, ?, ?, ?) ON CONFLICT(chunk_hash) DO NOTHING RETURNING id""",
        (source, digest, content, json.dumps(tags, ensure_ascii=False)),
    ).fetchone()
    if row is None:
        return False
    conn.execute("INSERT INTO memory_fts(rowid, terms) VALUES (?, ?)",
                 (row[0], " ".join(tokens(content))))
    return True


def replace_chunks(conn, source, items):
    conn.execute("DELETE FROM memory_fts WHERE rowid IN (SELECT id FROM memory_chunks WHERE source_path=?)",
                 (source,))
    conn.execute("DELETE FROM memory_chunks WHERE source_path=?", (source,))
    for content, tags in items:
        insert_chunk(conn, source, content, tags)


def vector_ranking(query, rows):
    query_counts = features(query)
    corpus = {row[0]: features(row[2]) for row in rows}
    frequencies = Counter(term for counts in corpus.values() for term in counts)
    weights = {term: 1 + math.log((1 + len(rows)) / (1 + count))
               for term, count in frequencies.items()}

    def vector(counts):
        return {term: (1 + math.log(count)) * weights.get(term, 1 + math.log(1 + len(rows)))
                for term, count in counts.items()}

    query_vector = vector(query_counts)
    query_norm = math.hypot(*query_vector.values())
    matches = []
    for record_id, counts in corpus.items():
        doc = vector(counts)
        dot = math.fsum(query_vector[term] * doc[term] for term in query_vector.keys() & doc.keys())
        if dot:
            matches.append((record_id, dot / (query_norm * math.hypot(*doc.values()))))
    return [record_id for record_id, _ in sorted(matches, key=lambda item: (-item[1], item[0]))]


def recall(query: str, top_k: int, db: Path):
    with database(db) as conn:
        conn.execute("BEGIN")
        return recall_from(conn, query, top_k)


def recall_from(conn, query, top_k, sources=None):
    terms = sorted(set(tokens(query)))
    if not terms:
        return {"results": []}
    expression = " OR ".join(f'"{term}"' for term in terms)
    rows = conn.execute("SELECT id, source_path, content, tags, created_at FROM memory_chunks").fetchall()
    if sources is not None:
        rows = [row for row in rows if row[1] in sources]
    included = {row[0] for row in rows}
    keyword_ids = [row[0] for row in conn.execute(
        "SELECT rowid FROM memory_fts WHERE memory_fts MATCH ? ORDER BY bm25(memory_fts), rowid",
        (expression,),
    ) if row[0] in included]
    scores = Counter()
    for ranking in (keyword_ids, vector_ranking(query, rows)):
        for rank, record_id in enumerate(ranking, 1):
            scores[record_id] += 1 / (60 + rank)
    records = {row[0]: row for row in rows}
    results = []
    for record_id, score in sorted(scores.items(), key=lambda item: (-item[1], item[0]))[:top_k]:
        _, source, content, tags, created_at = records[record_id]
        results.append(dict(source_path=source, content=content, tags=json.loads(tags),
                            created_at=created_at, score=score))
    return {"results": results}
