"""Local append-only NDJSON segments and a disposable WAL/FTS5 read index."""
from collections import deque
from contextlib import closing
from hashlib import sha256
import json
import math
from pathlib import Path
from queue import Empty, Full, Queue
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic, time
from uuid import uuid4
from .ai_project_memory import redact_local_paths, redact_secrets

GENESIS = "0" * 64
CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:socks[45]h?|https?)://[^\s/@]+@|\bbearer\s+[^\s,;\"']+|"
    r"\b(?:sk|ghp|github_pat)[-_][\w.-]+|"
    r"(?:api[-_ ]?key|(?:access[-_ ]?|refresh[-_ ]?)?token|password|passwd|secret|authorization|"
    r"proxy[-_ ]?(?:user|pass)|dpapi(?:[-_ ]?(?:ciphertext|blob))?)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;}]+)|"
    r"AQAAANCMnd8BFdERjHoAwE/Cl\+s[A-Za-z0-9+/=]*|"
    r"01000000d08c9ddf0115d1118c7a00c04fc297eb[0-9a-f]+)"
)


def scrub(value, limit=8192):
    clean = CREDENTIAL.sub("[已脱敏]", str(value))
    return redact_local_paths(redact_secrets(clean))[:limit]


def encoded(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode() + b"\n"


def stamp():
    return int(time() * 1000)


def digest(previous, chunk):
    return sha256(previous.encode("ascii") + chunk).hexdigest()


def project(row):
    """Only machine-generated identifiers, numeric measurements and scrubbed event summaries cross the boundary."""
    item = {"ts": int(row.get("ts", stamp())), "message": scrub(row.get("message", "")),
            "level": row.get("level") if row.get("level") in ("DEBUG", "INFO", "ERROR") else "INFO"}
    for key, pattern in (("trace_id", "[0-9a-f]{32}"), ("span_id", "[0-9a-f]{16}"),
                         ("parent_span_id", "[0-9a-f]{16}"), ("component", "[a-z][a-z0-9_.-]{0,63}"),
                         ("scope", "[0-9a-f]{64}")):
        val = row.get(key)
        if isinstance(val, str) and re.fullmatch(pattern, val) and scrub(val) == val:
            item[key] = val
    for key in ("duration_ms", "status", "tokens", "temperature_c", "vram_pct", "queue_depth", "wal_seq"):
        val = row.get(key)
        if type(val) in (float, int) and math.isfinite(val):
            item[key] = val
    if isinstance(row.get("stack"), list):
        item["stack"] = [scrub(line) for line in row["stack"][-12:] if isinstance(line,str)
                         and re.fullmatch(r"[\w.-]{1,90}\.py:\d{1,8}:[\w<>]{1,80}",line)]
    return item


class Archive:
    def __init__(self, root, sample=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.boxes = self.root / "incidents"
        self.boxes.mkdir(exist_ok=True)
        self.db = self.root / "search.sqlite"
        self.ledger = self.root / "chain.ndjson"
        self.sample = sample
        self.ring = deque(maxlen=65536)
        self.samples = deque(maxlen=3600)
        self.guard = Lock()
        self.writer = Lock()
        self.queue = Queue(65536)
        self.end = Event()
        self.closed = False
        self.started = stamp()
        self.last_fault = self.started
        self.dropped = 0
        self.failure = None
        self.blocks = 0
        self.previous = GENESIS
        self.tail = []
        self.ready = Event()
        self.thread = Thread(target=self._run, daemon=True, name="studio-log-writer")
        self.thread.start()
        self.sampler = None
        if sample:
            self.sampler = Thread(target=self._sample, daemon=True, name="studio-nvml-sampler")
            self.sampler.start()

    def _sample(self):
        tick = monotonic()
        while not self.end.is_set():
            try:
                values = self.sample()
            except (OSError, ValueError, RuntimeError):
                values = {}
            sample = self.memory({"component":"nvml", "level":"DEBUG", **values})
            with self.guard:
                self.samples.append(sample)
            tick = max(tick + 1, monotonic())
            self.end.wait(max(0, tick - monotonic()))

    def path(self, n):
        return self.root / f"block-{n:012}.ndjson"

    def verify(self):
        with self.writer:
            return self._verify()

    def _verify(self, startup=False):
        previous, block = GENESIS, 0
        try:
            if self.ledger.exists():
                with self.ledger.open("rb") as ledger:
                    for line in ledger:
                        block += 1
                        entry = json.loads(line)
                        data = self.path(block).read_bytes()
                        calculated = digest(previous, data)
                        if entry != {"block": block, "count": len(data.splitlines()), "hash": calculated,
                                     "previous": previous} or not 1 <= entry["count"] <= 100:
                            raise ValueError()
                        previous = calculated
            block += 1
            if startup:
                self.tail = self.path(block).read_bytes().splitlines(keepends=True) if self.path(block).exists() else []
                if len(self.tail) > 100 or any(encoded(json.loads(x)) != x for x in self.tail):
                    raise ValueError()
                self.previous, self.blocks = previous, block - 1
            elif self.blocks != block - 1 or previous != self.previous or (
                    self.path(block).read_bytes() if self.path(block).exists() else b"") != b"".join(self.tail):
                raise ValueError()
            if self.path(block + 1).exists():
                raise ValueError()
            return {"status": "VALID", "blocks": block - 1, "pending": len(self.tail), "head": previous}
        except (ValueError, OSError, KeyError, TypeError):
            return {"status": "INVALID", "block": max(1, block)}

    def _seal(self):
        if not self.tail:
            return
        number = self.blocks + 1
        h = digest(self.previous, b"".join(self.tail))
        with self.ledger.open("ab") as ledger:
            ledger.write(encoded({"block": number, "hash": h, "previous": self.previous, "count": len(self.tail)}))
        self.previous, self.blocks, self.tail = h, number, []

    @staticmethod
    def index(db, rows):
        for row in rows:
            cursor = db.execute("INSERT INTO events(ts,level,trace,payload) VALUES(?,?,?,?)",
                                (row["ts"], row["level"], row.get("trace_id", ""), encoded(row).decode().strip()))
            db.execute("INSERT INTO terms(rowid,text) VALUES(?,?)", (cursor.lastrowid, " ".join(
                str(row.get(k, "")) for k in ("component", "message", "trace_id", "span_id", "level", "status"))))

    def _open(self, db):
        db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts INTEGER,level TEXT,trace TEXT,payload TEXT);
        CREATE INDEX IF NOT EXISTS event_time ON events(ts DESC,id DESC);
        CREATE INDEX IF NOT EXISTS event_trace ON events(trace);
        CREATE INDEX IF NOT EXISTS event_span ON events(json_extract(payload,'$.span_id'));
        CREATE INDEX IF NOT EXISTS event_scope ON events(json_extract(payload,'$.scope'),ts DESC);
        CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(text, tokenize='unicode61');
        """)
        if self._verify(startup=True)["status"] != "VALID":
            raise ValueError("Archive integrity check failed")
        count = db.execute("SELECT count(*) FROM events").fetchone()[0]
        # Reconcile a crash between append and SQLite commit, including short shutdown blocks.
        with db:
            for n in range(1, self.blocks + 2):
                path = self.path(n)
                if path.exists():
                    lines = path.read_bytes().splitlines()
                    self.index(db, (json.loads(line) for line in lines[count:]))
                    count = max(0, count - len(lines))
            if count:
                raise ValueError("Archive truncated")
        if len(self.tail) == 100:
            self._seal()

    def _save(self, db, batch):
        with self.writer, db:
            rows = []
            while batch:
                space = 100 - len(self.tail)
                group, batch = batch[:space], batch[space:]
                chunks = [encoded(item) for item, _ in group]
                with self.path(self.blocks + 1).open("ab") as file:
                    file.writelines(chunks)
                self.tail.extend(chunks)
                if len(self.tail) == 100:
                    self._seal()
                for item, snapshot in group:
                    rows.append(item)
                    if not snapshot:
                        continue
                    target = self.boxes / (snapshot["id"] + ".json")
                    temp = target.with_suffix(".tmp")
                    temp.write_bytes(encoded(snapshot))
                    temp.replace(target)
            self.index(db, rows)

    def _backfill(self, db):
        source = self.root.parent / "background" / "phase2.sqlite3"
        if not source.is_file():
            return
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as prior:
            rows = prior.execute("SELECT trace_id,span_id,parent_span_id,name,timestamp_ns,fields,scope "
                                 "FROM decision_spans WHERE timestamp_ns < ? ORDER BY seq",
                                 (self.started*1000000,))
            for batch in iter(lambda: rows.fetchmany(100), []):
                items = []
                for trace, span, parent, name, ts, fields, scope in batch:
                    if db.execute("SELECT 1 FROM events WHERE json_extract(payload,'$.span_id')=? LIMIT 1",
                                  (span,)).fetchone():
                        continue
                    f = json.loads(fields)
                    items.append((project({"ts":ts//1000000, "trace_id":trace, "span_id":span,
                                           "parent_span_id":parent, "message":name, "component":name,
                                           "level":"ERROR" if f.get("status")=="error" else "INFO",
                                           "duration_ms":f.get("duration_ms"), "scope":scope}), None))
                self._save(db, items)

    def memory(self, row):
        item = project(row)
        with self.guard:
            self._remember(item)
        return item

    def _remember(self, row):
        cutoff = stamp() - 60000
        while self.ring and self.ring[0]["ts"] < cutoff:
            self.ring.popleft()
        self.ring.append(row)

    def emit(self, row):
        item = project(row)
        snapshot = None
        with self.guard:
            if self.closed:
                return
            self._remember(item)
            if item["level"] == "ERROR" or item.get("status") == 409:
                end = item["ts"]
                self.last_fault = stamp()
                snapshot = {"id": uuid4().hex, "start": end - 60000, "end": end, "trigger": item,
                            "items": [x for x in self.ring if end - 60000 <= x["ts"] <= end]}
            try:
                self.queue.put_nowait((item, snapshot))
            except Full:
                self.dropped += 1

    def _run(self):
        try:
            with closing(sqlite3.connect(self.db)) as db:
                with self.writer:
                    self._open(db)
                self._backfill(db)
                self.ready.set()
                while not self.end.is_set() or not self.queue.empty():
                    batch = []
                    deadline = monotonic() + .25
                    while len(batch) < 100 and monotonic() < deadline:
                        try:
                            batch.append(self.queue.get(timeout=max(0, deadline - monotonic())))
                        except Empty:
                            break
                    if batch:
                        self._save(db, batch)
                with self.writer:
                    self._seal()
        except Exception as exc:
            self.failure = type(exc).__name__
        finally:
            self.ready.set()

    def close(self):
        with self.guard:
            self.closed = True
            self.end.set()
        self.thread.join()
        if self.sampler:
            self.sampler.join()

    def reader(self):
        if not self.ready.wait(5) or self.failure:
            raise RuntimeError("Telemetry storage unavailable")
        return sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)

    def search(self, q="", start=0, end=2**63-1, level="", offset=0, limit=100, trace="", scope=None):
        where = ["ts BETWEEN ? AND ?"]
        args = [start, end]
        if level:
            where.append("level=?")
            args.append(level)
        if trace:
            where.append("trace=?")
            args.append(trace)
        if scope is not None:
            where.append("json_extract(payload,'$.scope')=?")
            args.append(scope)
        tokens = re.findall(r"\w+", scrub(q))[:16]
        if tokens:
            where.append("id IN (SELECT rowid FROM terms WHERE terms MATCH ?)")
            args.append(" OR ".join('"' + t + '"*' for t in tokens))
        clause = " FROM events WHERE " + " AND ".join(where)
        with closing(self.reader()) as db:
            db.execute("BEGIN")
            count = db.execute("SELECT count(*)" + clause, args).fetchone()[0]
            data = db.execute("SELECT payload" + clause + " ORDER BY ts DESC,id DESC LIMIT ? OFFSET ?",
                              [*args, limit, offset])
            return {"total": count, "items": [project(json.loads(row[0])) for row in data]}

    def buckets(self, start, end, width, scope=None):
        with closing(self.reader()) as db:
            rows = db.execute("""WITH ranked AS (
                SELECT ts/? AS b, level, json_extract(payload,'$.duration_ms') AS ms,
                cume_dist() OVER(PARTITION BY ts/? ORDER BY json_extract(payload,'$.duration_ms')) AS frac
                FROM events WHERE ts BETWEEN ? AND ? AND json_extract(payload,'$.component')='studio.request'
                AND (? IS NULL OR json_extract(payload,'$.scope')=?))
                SELECT b*?,count(*),sum(level='ERROR'),min(CASE WHEN frac>=.95 THEN ms END) FROM ranked
                GROUP BY b ORDER BY b""", (width, width, start, end, scope, scope, width))
            return [dict(zip(("ts","requests","errors","p95"), x)) for x in rows]

