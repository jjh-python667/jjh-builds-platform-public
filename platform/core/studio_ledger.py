"""SQLite-backed, content-addressed action graph for Studio Phase 2."""

from contextvars import copy_context
from hashlib import sha256
import json
from collections import deque
import re
import sqlite3

from .flight_recorder import record_in_transaction
from .quota_router import checked_quota_path
from .service import APIError
from .state_actor import StateActor
from .studio_policy import EDGES, MAX_WORK, Claim, require
from .studio_storage import canonical


_DIGEST = re.compile(r"[a-f0-9]{64}")
_COST = {"generate": 3, "tool": 1, "wasm": 1}


def digest(value):
    return sha256(canonical(value)).hexdigest()


class ActionGraph:
    def __init__(self, folder, scope, job, request, *, create=True):
        self.path = checked_quota_path(folder / "phase2.sqlite3")
        self.actor = StateActor.at(self.path)
        self.scope, self.job = scope, job
        self.request = request
        if not create:
            try:
                def load(db):
                    found = db.execute("SELECT head FROM heads WHERE scope=? AND job=?", (scope, job)).fetchone()
                    if found is None:
                        raise APIError(409, "STUDIO_GRAPH_INVALID")
                    return found[0], self._read(db, found[0])

                self.head, self.node = self.actor.read(load)
                return
            except sqlite3.Error:
                raise APIError(409, "STUDIO_GRAPH_INVALID") from None
        def create_root(db):
            db.execute("CREATE TABLE IF NOT EXISTS nodes(hash TEXT PRIMARY KEY, content TEXT NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS heads(
                scope TEXT NOT NULL, job TEXT NOT NULL, head TEXT NOT NULL, PRIMARY KEY(scope, job)
            )""")
            found = db.execute("SELECT head FROM heads WHERE scope=? AND job=?", (scope, job)).fetchone()
            if found is None:
                root = self._document("root", "queued", 0, 0, [], {"request": request})
                head = self._put(db, root)
                db.execute("INSERT INTO heads VALUES(?,?,?)", (scope, job, head))
            else:
                head = found[0]
                self._verify(db, head)
            return head, self._read(db, head)

        self.head, self.node = self.actor.write(create_root)

    def _document(self, action, state, sequence, spend, parents, payload):
        return {"schema": 1, "scope": self.scope, "job": self.job, "action": action, "state": state,
                "sequence": sequence, "spent": spend, "parents": parents, "payload": payload}

    @staticmethod
    def _put(db, doc):
        raw = canonical(doc)
        if len(raw) > 32 * 1024:
            raise APIError(409, "STUDIO_GRAPH_INVALID")
        key = sha256(raw).hexdigest()
        db.execute("INSERT OR IGNORE INTO nodes VALUES(?,?)", (key, raw.decode()))
        return key

    def _read(self, db, key):
        if not isinstance(key, str) or not _DIGEST.fullmatch(key):
            raise APIError(409, "STUDIO_GRAPH_INVALID")
        row = db.execute("SELECT content FROM nodes WHERE hash=?", (key,)).fetchone()
        if not row or len(row[0]) > 32 * 1024 or sha256(row[0].encode()).hexdigest() != key:
            raise APIError(409, "STUDIO_GRAPH_INVALID")
        try:
            doc = json.loads(row[0])
            if (doc["schema"] != 1 or doc["scope"] != self.scope or doc["job"] != self.job
                    or not 0 <= doc["spent"] <= MAX_WORK or not 0 <= doc["sequence"] <= 64
                    or not isinstance(doc["parents"], list) or len(doc["parents"]) > 2):
                raise ValueError
            return doc
        except (KeyError, TypeError, ValueError):
            raise APIError(409, "STUDIO_GRAPH_INVALID") from None

    def workflow(self, plan, *, authorize=None):
        """Replay the verified transition prefix after a process interruption."""
        def prefix(db):
            docs = self._verify(db, self.head)
            key = self.head
            history = deque()
            while docs[key]["parents"]:
                node = docs[key]
                history.appendleft((key, node))
                if node["action"] == "plan":
                    return history if node["payload"] == plan else deque()
                key = node["parents"][0]
            return deque()

        replay = self.actor.read(prefix) if self.node["state"] not in ("queued", "interrupted", "published") else deque()
        if not replay and self.node["state"] not in ("queued", "interrupted", "published"):
            self.transition("interrupt", "interrupted", {"reason": "resume"}, authorize=authorize)

        def advance(action, destination, payload, *, authorize, evidence=None, declared=True):
            if not replay:
                return self.transition(action, destination, payload, authorize=authorize, evidence=evidence, declared=declared)
            authorize()
            key, expected = replay.popleft()
            if ((expected["action"], expected["state"], expected["payload"]) != (action, destination, payload)
                    or expected["parents"][1:] != ([evidence] if evidence else []) or not declared):
                raise APIError(409, "STUDIO_GRAPH_REPLAY_CHANGED")
            return key

        return advance

    def transition(self, action, destination, payload, *, evidence=None, authorize=None, declared=True):
        if authorize is not None:
            authorize()
        cost = _COST.get(action, 0)
        require(Claim(action, self.node["state"], destination, spend=self.node["spent"], cost=cost, declared=declared,
                      reviewed=self.node["payload"].get("decision") == "accept"))
        doc = self._document(action, destination, self.node["sequence"] + 1, self.node["spent"] + cost,
                             [self.head] + ([evidence] if evidence else []), payload)
        context = copy_context()

        def advance(db):
            if evidence:
                support = self._read(db, evidence)
                if support["sequence"] >= self.node["sequence"]:
                    raise APIError(409, "STUDIO_GRAPH_INVALID")
            key = self._put(db, doc)
            changed = db.execute("UPDATE heads SET head=? WHERE scope=? AND job=? AND head=?",
                                 (key, self.scope, self.job, self.head)).rowcount
            if changed != 1:
                raise APIError(409, "STUDIO_GRAPH_CONFLICT")
            context.run(record_in_transaction, db, "merkle.transition", merkle_hash=key)
            return key

        key = self.actor.write(advance)
        self.head, self.node = key, doc
        return key

    def _verify(self, db, head):
        visited = {}
        stack = [head]
        while stack:
            key = stack.pop()
            if key in visited:
                continue
            doc = self._read(db, key)
            visited[key] = doc
            if len(visited) > 65:
                raise APIError(409, "STUDIO_GRAPH_INVALID")
            if not doc["parents"]:
                if doc != self._document("root", "queued", 0, 0, [], {"request": self.request}):
                    raise APIError(409, "STUDIO_GRAPH_INVALID")
                continue
            parent = self._read(db, doc["parents"][0])
            action = doc["action"]
            if ((parent["state"], doc["state"]) not in EDGES.get(action, ())
                    or doc["sequence"] != parent["sequence"] + 1
                    or doc["spent"] != parent["spent"] + _COST.get(action, 0)
                    or (action == "publish" and parent["state"] == "reviewed"
                        and parent["payload"].get("decision") != "accept")):
                raise APIError(409, "STUDIO_GRAPH_INVALID")
            for edge in doc["parents"]:
                if self._read(db, edge)["sequence"] >= doc["sequence"]:
                    raise APIError(409, "STUDIO_GRAPH_INVALID")
            stack.extend(doc["parents"])
        return visited

    def verify_receipt(self, head, payload):
        def verify(db):
            row = db.execute("SELECT head FROM heads WHERE scope=? AND job=?", (self.scope, self.job)).fetchone()
            if not row or row[0] != head:
                raise APIError(409, "STUDIO_GRAPH_INVALID")
            docs = self._verify(db, head)
            if docs[head]["state"] != "published" or docs[head]["payload"] != payload:
                raise APIError(409, "STUDIO_GRAPH_INVALID")
            return len(docs)

        return self.actor.read(verify)
