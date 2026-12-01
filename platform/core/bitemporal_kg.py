"""Canonical tenant entities and transaction-time versioned interval facts."""

from collections import defaultdict
from contextlib import closing
from hashlib import sha256
from heapq import heappop, heappush
import json
from math import isfinite, sqrt
import sqlite3
from time import time_ns
import unicodedata

from .flight_recorder import decision_span
from .quota_router import checked_quota_path
from .service import APIError
from .state_actor import StateActor, initialize
from .studio_security import merge_sticky_privacy
from .studio_storage import canonical


_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS facts (
        id INTEGER PRIMARY KEY, scope TEXT NOT NULL, subject TEXT NOT NULL,
        predicate TEXT NOT NULL, value TEXT NOT NULL, privacy TEXT NOT NULL,
        refs TEXT NOT NULL, valid_from INTEGER NOT NULL, valid_to INTEGER,
        tx_from INTEGER NOT NULL, tx_to INTEGER, superseded_by INTEGER
    )""",
    "CREATE INDEX IF NOT EXISTS temporal_scope ON facts(scope,subject,predicate,tx_to,valid_from)",
    """CREATE TABLE IF NOT EXISTS schedules (
        scope TEXT PRIMARY KEY, tenant TEXT NOT NULL, spec TEXT NOT NULL, run_after_hour INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS nights (
        scope TEXT NOT NULL, night TEXT NOT NULL, state TEXT NOT NULL, receipt TEXT, PRIMARY KEY(scope,night)
    )""",
    """CREATE TABLE IF NOT EXISTS canonical_alias (
        scope TEXT NOT NULL, alias_hash TEXT NOT NULL, alias TEXT NOT NULL, subject TEXT NOT NULL,
        PRIMARY KEY(scope,alias_hash)
    )""",
    """CREATE TABLE IF NOT EXISTS entity_embeddings (
        scope TEXT NOT NULL, subject TEXT NOT NULL, vector TEXT NOT NULL, PRIMARY KEY(scope,subject)
    )""",
)
_OVERLAP = """f.scope=NEW.scope AND f.subject=NEW.subject AND f.predicate=NEW.predicate
    AND f.tx_to IS NULL AND f.id<>NEW.id
    AND (f.valid_to IS NULL OR NEW.valid_from<f.valid_to)
    AND (NEW.valid_to IS NULL OR f.valid_from<NEW.valid_to)"""


def _alias(subject):
    normalized = unicodedata.normalize("NFKC", subject).casefold()
    return "".join(c for c in normalized if c.isalnum() or unicodedata.category(c).startswith("M")) or normalized.strip()


def _normalize(vector):
    if not 1 <= len(vector) <= 2048 or not all(type(v) in (float, int) and isfinite(v) for v in vector):
        raise ValueError("Invalid embedding")
    norm = sqrt(sum(v * v for v in vector))
    if not norm or not isfinite(norm):
        raise ValueError("Invalid embedding norm")
    return tuple(v / norm for v in vector)


class EntityHNSW:
    """Small in-process HNSW. SQLite owns vectors; the graph is disposable."""

    def __init__(self, *, neighbors=8, search=32):
        self.vectors, self.layers = {}, []
        self.entry = None
        self.neighbors, self.search = neighbors, search

    def _distance(self, vector, name):
        return 1 - sum(a * b for a, b in zip(vector, self.vectors[name]))

    def _layer(self, vector, seeds, level, width):
        graph = self.layers[level]
        pending = [(self._distance(vector, name), name) for name in seeds]
        pending.sort()
        near = list(pending)
        visited = set(seeds)
        while pending:
            distance, current = heappop(pending)
            if len(near) >= width and distance > near[-1][0]:
                break
            for name in graph[current] - visited:
                visited.add(name)
                result = self._distance(vector, name), name
                if len(near) < width or result < near[-1]:
                    heappush(pending, result)
                    near.append(result)
                    near.sort()
                    del near[width:]
        return near

    def add(self, name, vector):
        if name in self.vectors:
            return
        if self.entry is not None and len(vector) != len(self.vectors[self.entry]):
            raise ValueError("Embedding model changed")
        level = 0
        token = int.from_bytes(sha256(name.encode()).digest()[:8])
        while token & 3 == 0 and level < 5:
            level += 1
            token >>= 2
        current = [self.entry] if self.entry is not None else []
        self.vectors[name] = vector
        for index in reversed(range(len(self.layers))):
            if not current:
                break
            nearest = self._layer(vector, current, index, self.search if index <= level else 1)
            current = [entry for _, entry in nearest[:self.neighbors]]
            if index <= level:
                graph = self.layers[index]
                graph[name] = set(current)
                for other in current:
                    graph[other].add(name)
                    if len(graph[other]) > self.neighbors * 2:
                        graph[other] = set(sorted(graph[other], key=lambda key: self._distance(self.vectors[other], key))
                                           [:self.neighbors * 2])
        if level >= len(self.layers):
            self.layers.extend({name: set()} for _ in range(level + 1 - len(self.layers)))
            self.entry = name

    def find(self, vector):
        if self.entry is None or len(vector) != len(self.vectors[self.entry]):
            return []
        current = [self.entry]
        for level in reversed(range(1, len(self.layers))):
            current = [self._layer(vector, current, level, 1)[0][1]]
        return self._layer(vector, current, 0, self.search)[:2]


class BitemporalFacts:
    def __init__(self, root, *, actor=None, embed=None):
        self.root = checked_quota_path(root)
        self.legacy = checked_quota_path(self.root / "temporal.sqlite3")
        self.actor = actor or StateActor.at(self.legacy)
        self.path = self.actor.path
        self.embed = embed
        self._index = {}
        self.actor.write(self._initialize)

    def _initialize(self, db):
        initialize(db, _SCHEMA)
        db.execute("CREATE TABLE IF NOT EXISTS studio_imports(source TEXT PRIMARY KEY)")
        if self.legacy != self.path and self.legacy.is_file() and db.execute(
            "INSERT OR IGNORE INTO studio_imports VALUES(?)", (str(self.legacy),)
        ).rowcount:
            with closing(sqlite3.connect(self.legacy.as_uri() + "?mode=ro", uri=True)) as legacy:
                for table, columns in (("facts", 12), ("schedules", 4), ("nights", 4)):
                    rows = legacy.execute("SELECT * FROM " + table)
                    db.executemany(f"INSERT INTO {table} VALUES({','.join('?' * columns)})", rows)
        for event in ("INSERT", "UPDATE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS no_temporal_overlap_{event.lower()}
                BEFORE {event} ON facts WHEN NEW.tx_to IS NULL
                BEGIN
                    SELECT CASE WHEN NEW.valid_from<0 OR (NEW.valid_to IS NOT NULL AND NEW.valid_to<=NEW.valid_from)
                        OR EXISTS (SELECT 1 FROM facts f WHERE {_OVERLAP})
                        THEN RAISE(ABORT,'invalid valid-time interval') END;
                END""")
        # Previous files used display strings as identity. Register them without rewriting past versions.
        for row in db.execute("SELECT scope,subject FROM facts GROUP BY scope,subject ORDER BY MIN(id)"):
            alias = _alias(row["subject"])
            db.execute("INSERT OR IGNORE INTO canonical_alias VALUES(?,?,?,?)",
                       (row["scope"], sha256(alias.encode()).hexdigest(), alias, row["subject"]))
        if db.execute("INSERT OR IGNORE INTO studio_imports VALUES('canonical-facts-v1')").rowcount:
            self._canonicalize_legacy(db)

    def _canonicalize_legacy(self, db):
        groups = defaultdict(list)
        clocks = {}
        for row in db.execute("SELECT * FROM facts WHERE tx_to IS NULL ORDER BY scope,tx_from,id"):
            scope = row["scope"]
            hashed = sha256(_alias(row["subject"]).encode()).hexdigest()
            target = self._exact(db, scope, hashed)["subject"]
            groups[scope, target, row["predicate"]].append(row)
        for info, rows in groups.items():
            scope, subject, _ = info
            if all(row["subject"] == subject for row in rows):
                continue
            if scope not in clocks:
                last = db.execute("SELECT MAX(tx_from) FROM facts WHERE scope=?", (scope,)).fetchone()[0]
                clocks[scope] = max(time_ns(), last + 1)
            self._merge_current(db, info, rows, clocks[scope])

    def _merge_current(self, db, info, rows, tx):
        # A migration is itself a fact correction. Preserve every previous transaction snapshot.
        bounds = sorted({bound for row in rows for bound in (row["valid_from"], row["valid_to"])
                         if bound is not None})
        db.executemany("UPDATE facts SET tx_to=? WHERE id=?", ((tx, row["id"]) for row in rows))
        successors = {}
        for start, end in zip(bounds, [*bounds[1:], None]):
            active = [row for row in rows if row["valid_from"] <= start
                      and (row["valid_to"] is None or start < row["valid_to"])]
            if not active:
                continue
            winner = max(active, key=lambda row: (row["tx_from"], row["id"]))
            privacy = merge_sticky_privacy(*(row["privacy"] for row in active))
            identifier = self._insert(db, info, winner["value"], privacy, winner["refs"], start, end, tx)
            for row in active:
                successors.setdefault(row["id"], identifier)
        db.executemany("UPDATE facts SET superseded_by=? WHERE id=?",
                       ((successor, identifier) for identifier, successor in successors.items()))

    @staticmethod
    def _insert(db, info, value, privacy, refs, start, end, tx):
        return db.execute(
            "INSERT INTO facts(scope,subject,predicate,value,privacy,refs,valid_from,valid_to,tx_from)"
            " VALUES(?,?,?,?,?,?,?,?,?)", (*info, value, privacy, refs, start, end, tx),
        ).lastrowid

    @staticmethod
    def _exact(db, scope, hashed):
        return db.execute("SELECT subject FROM canonical_alias WHERE scope=? AND alias_hash=?",
                          (scope, hashed)).fetchone()

    def _index_for(self, db, scope):
        count, latest = db.execute("SELECT COUNT(*),COALESCE(MAX(rowid),0) "
                                   "FROM entity_embeddings WHERE scope=?", (scope,)).fetchone()
        position, index = self._index.get(scope, (0, None))
        if index is None or count < len(index.vectors) or latest < position:
            position, index = 0, EntityHNSW()
        if count != len(index.vectors):
            rows = db.execute("SELECT subject,vector FROM entity_embeddings WHERE scope=? AND rowid>? ORDER BY rowid",
                              (scope, position))
            for row in rows:
                index.add(row["subject"], json.loads(row["vector"]))
        if scope not in self._index and len(self._index) >= 32:
            del self._index[next(iter(self._index))]
        self._index[scope] = latest, index
        return index

    def record(self, scope, fact):
        namespace = scope.namespace
        subject, predicate = fact["subject"], fact["predicate"]
        start, end = fact["valid_from"], fact["valid_to"]
        if (type(start) is not int or not 0 <= start < 2**63
                or end is not None and (type(end) is not int or not start < end < 2**63)):
            raise APIError(400, "STUDIO_INVALID_FACT_INTERVAL")
        alias = _alias(subject)
        hashed = sha256(alias.encode()).hexdigest()
        vector = None
        legacy_vectors = []
        if self.embed is not None:
            def unembedded(db):
                if self._exact(db, namespace, hashed):
                    return None
                return [row["subject"] for row in db.execute(
                    "SELECT DISTINCT a.subject FROM canonical_alias a WHERE a.scope=? "
                    "AND NOT EXISTS(SELECT 1 FROM entity_embeddings e WHERE e.scope=a.scope AND e.subject=a.subject) "
                    "ORDER BY a.subject LIMIT 23", (namespace,)
                )]

            legacy = self.actor.read(unembedded)
            if legacy is not None:
                try:
                    vectors = self.embed([subject, *legacy])
                    if len(vectors) != len(legacy) + 1:
                        raise ValueError("Incomplete embedding response")
                    vector, *prior_vectors = [_normalize(item) for item in vectors]
                    if any(len(item) != len(vector) for item in prior_vectors):
                        raise ValueError("Inconsistent embedding dimensions")
                    legacy_vectors = list(zip(legacy, prior_vectors))
                except (APIError, OSError, ValueError, TypeError, IndexError):
                    vector = None

        def write(db):
            match = self._exact(db, namespace, hashed)
            canonical_subject = match[0] if match else subject
            if match is None:
                if vector is not None:
                    index = self._index_for(db, namespace)
                    if index.entry is not None and len(vector) != len(index.vectors[index.entry]):
                        raise APIError(409, "STUDIO_ENTITY_EMBEDDING_CHANGED")
                    if legacy_vectors:
                        db.executemany("INSERT OR IGNORE INTO entity_embeddings VALUES(?,?,?)",
                                       ((namespace, name, canonical(item).decode()) for name, item in legacy_vectors))
                        index = self._index_for(db, namespace)
                    near = index.find(vector)
                    if near and near[0][0] <= .07:
                        if len(near) > 1 and near[1][0] - near[0][0] < .025:
                            raise APIError(409, "STUDIO_ENTITY_AMBIGUOUS")
                        canonical_subject = near[0][1]
                    else:
                        db.execute("INSERT OR IGNORE INTO entity_embeddings VALUES(?,?,?)",
                                   (namespace, canonical_subject, canonical(vector).decode()))
                db.execute("INSERT INTO canonical_alias VALUES(?,?,?,?)", (namespace, hashed, alias, canonical_subject))
            info = namespace, canonical_subject, predicate
            count, last = db.execute("SELECT COUNT(*),MAX(tx_from) FROM facts WHERE scope=?", (namespace,)).fetchone()
            tx = max(time_ns(), (last or 0) + 1)
            prior = db.execute(
                "SELECT * FROM facts WHERE scope=? AND subject=? AND predicate=? AND tx_to IS NULL"
                " AND (valid_to IS NULL OR valid_to>?) AND (? IS NULL OR valid_from<?)", (*info, start, end, end),
            ).fetchall()
            remainders = []
            for old in prior:
                if old["valid_from"] < start:
                    remainders.append((old, old["valid_from"], start))
                if end is not None and (old["valid_to"] is None or end < old["valid_to"]):
                    remainders.append((old, end, old["valid_to"]))
            if count + len(remainders) + 1 > 4096:
                raise APIError(409, "STUDIO_FACT_LIMIT")
            db.executemany("UPDATE facts SET tx_to=? WHERE id=?", ((tx, old["id"]) for old in prior))
            privacy = merge_sticky_privacy(fact["privacy"], *(row["privacy"] for row in prior))
            identifier = self._insert(db, info, fact["value"], privacy, canonical(fact["source_refs"]).decode(),
                                      start, end, tx)
            db.executemany("UPDATE facts SET superseded_by=? WHERE id=?", ((identifier, old["id"]) for old in prior))
            for old, first, last in remainders:
                self._insert(db, info, old["value"], old["privacy"], old["refs"], first, last, tx)
            return {"id": identifier, "transaction_time": str(tx), "privacy": privacy}

        with decision_span("knowledge.write"):
            return self.actor.write(write)

    def select(self, scope, valid_at, tx_at, *, history=False):
        rows = self.actor.read(lambda db: db.execute(
            "SELECT * FROM facts WHERE scope=? AND valid_from<=? AND (valid_to IS NULL OR valid_to>?)"
            " AND tx_from<=? AND (? OR tx_to IS NULL OR tx_to>?)"
            " ORDER BY subject,predicate,tx_from DESC,id DESC LIMIT 512",
            (scope.namespace, valid_at, valid_at, tx_at, history, tx_at),
        ).fetchall())
        results = []
        for row in rows:
            superseded = row["tx_to"] is not None and row["tx_to"] <= tx_at
            results.append({
                "id": row["id"], "subject": row["subject"], "predicate": row["predicate"], "value": row["value"],
                "valid_from": row["valid_from"], "valid_to": row["valid_to"], "privacy": row["privacy"],
                "source_refs": json.loads(row["refs"]), "transaction_from": str(row["tx_from"]),
                "transaction_to": str(row["tx_to"]) if superseded else None,
                "superseded_by": row["superseded_by"] if superseded else None,
                "status": "superseded" if superseded else "current",
            })
        return results
