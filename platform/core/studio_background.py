"""Studio's separate local worker for project documents and code changes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
import json
import os
import re
import sqlite3
from threading import BoundedSemaphore, Event, Lock
from time import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .dispatch_phase2 import plain_dir
from .durable_executor import DurableExecutor
from .flight_recorder import decision_span, submit_traced
from .quota_router import checked_quota_path
from .service import APIError
from .state_actor import StateActor
from .studio_ledger import ActionGraph, digest
from .studio_phase2 import CodePlan, code_job, extension_job
from .studio_knowledge import ProjectKnowledge, ProjectScope, project_relative
from .studio_security import contains_sensitive_content, normalize_source_refs
from .studio_shadow import TOOL_ROOT, StudioTools
from .studio_storage import canonical


_REQUEST_ID = re.compile(r"[a-zA-Z0-9_-]{6,64}")
_SYMBOL = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_SKILL = re.compile(r"[a-z][a-z0-9-]{0,47}")
JOB_PATH = re.compile(r"/background/jobs(?:/([a-f0-9]{32})(/interrupt)?)?")
_PHASE2_KINDS = frozenset({"code", "extension"})


class BackgroundJobs:
    def __init__(self, root, provenance, models, *, tools=None, capacity=16):
        self.root = checked_quota_path(root / "background")
        self.legacy_db = checked_quota_path(self.root / "jobs.sqlite3")
        self.actor = StateActor.at(self.root / "phase2.sqlite3")
        self.db = self.actor.path
        self.provenance = provenance
        self.models = models
        self.tools = tools
        self._slots = BoundedSemaphore(capacity)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="studio-background")
        self._stop = Event()
        self._write = Lock()
        self.actor.write(self._initialize)
        self.durable = DurableExecutor(self.actor)
        self.actor.write(lambda db: db.execute(
            "UPDATE jobs SET state='failed', error='STUDIO_BACKGROUND_INTERRUPTED', expires=0"
            " WHERE state IN ('queued','running')"
        ).rowcount)

    def _initialize(self, db):
        db.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, namespace TEXT NOT NULL, request_id TEXT NOT NULL,
            fingerprint TEXT NOT NULL, kind TEXT NOT NULL, state TEXT NOT NULL, expires REAL NOT NULL,
            error TEXT, result TEXT, UNIQUE(namespace, request_id)
        )""")
        db.execute("CREATE TABLE IF NOT EXISTS studio_imports(source TEXT PRIMARY KEY)")
        if self.legacy_db.is_file() and db.execute(
            "INSERT OR IGNORE INTO studio_imports VALUES(?)", (str(self.legacy_db),)
        ).rowcount:
            with closing(sqlite3.connect(self.legacy_db.as_uri() + "?mode=ro", uri=True)) as legacy:
                db.executemany("INSERT OR IGNORE INTO jobs VALUES(?,?,?,?,?,?,?,?,?)",
                               legacy.execute("SELECT * FROM jobs"))

    def _connect(self):
        conn = sqlite3.connect(checked_quota_path(self.db), timeout=3)
        conn.row_factory = sqlite3.Row
        return conn

    def _view(self, row, *, forbidden=(), include_result=True):
        state, error = row["state"], row["error"]
        if state in ("queued", "running") and row["expires"] <= time():
            state, error = "failed", "STUDIO_BACKGROUND_INTERRUPTED"
        result = json.loads(row["result"]) if include_result and row["result"] else None
        if contains_sensitive_content(result, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        return {"id": row["id"], "kind": row["kind"], "state": state, "privacy": "local_only",
                "result": result, "error": error}

    def get(self, scope, job_id, *, forbidden=()):
        if not self.db.exists():
            raise APIError(404, "NOT_FOUND")
        row = self.actor.read(lambda db: db.execute(
            "SELECT * FROM jobs WHERE namespace=? AND id=?", (scope.namespace, job_id)
        ).fetchone())
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return self._verified_view(scope, row, forbidden=forbidden)

    def recent(self, scope):
        if not self.db.exists():
            return []
        rows = self.actor.read(lambda db: db.execute(
            "SELECT * FROM jobs WHERE namespace=? ORDER BY rowid DESC LIMIT 12", (scope.namespace,)
        ).fetchall())
        return [self._view(row, include_result=False) for row in rows]

    def _verified_view(self, scope, row, *, forbidden):
        if row["state"] == "completed":
            record = self.provenance.get("background", row["id"], workspace_id=scope.workspace, account_id=scope.account)
            if (not record or record["privacy"] != "local_only" or not row["result"]
                    or record["content_sha256"] != sha256(row["result"].encode()).hexdigest()):
                raise APIError(403, "FORBIDDEN")
            self.provenance.resolve_and_inherit(scope.workspace, scope.account, [{"kind": "background", "id": row["id"]}])
            result = json.loads(row["result"])
            if "ledger" in result:
                head = result.pop("ledger")
                graph = ActionGraph(self.root, scope.namespace, row["id"], row["fingerprint"], create=False)
                graph.verify_receipt(head, result)
        return self._view(row, forbidden=forbidden)

    def submit(self, scope, data, access, forbidden, *, resume=False):
        fingerprint = sha256(canonical(data)).hexdigest()
        expires = time() + 600
        identifier = uuid4().hex

        def claim(conn):
            existing = conn.execute("SELECT * FROM jobs WHERE namespace=? AND request_id=?",
                                    (scope.namespace, data["request_id"])).fetchone()
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise APIError(409, "STUDIO_BACKGROUND_REQUEST_CHANGED")
                resumable = (
                    existing["error"] == "STUDIO_BACKGROUND_INTERRUPTED" or
                    (existing["state"] in ("queued", "running") and existing["expires"] <= time())
                )
                if not resume or not resumable:
                    return existing, False
            elif resume:
                raise APIError(404, "NOT_FOUND")
            if existing is None:
                conn.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,NULL,NULL)",
                             (identifier, scope.namespace, data["request_id"], fingerprint, data["kind"], "queued", expires))
                return identifier, True
            conn.execute("UPDATE jobs SET expires=?, state='queued', error=NULL, result=NULL WHERE id=?",
                         (expires, existing["id"]))
            return existing["id"], True

        with self._write:
            if self._stop.is_set() or not self._slots.acquire(blocking=False):
                raise APIError(429, "STUDIO_BACKGROUND_BUSY")
            try:
                job_id, claimed = self.actor.write(claim)
                if claimed:
                    submit_traced(self._executor, self._work, scope, data, job_id, expires, access)
            except BaseException:
                self._slots.release()
                raise
            if not claimed:
                self._slots.release()
                return self._verified_view(scope, job_id, forbidden=forbidden)
        return {"id": job_id, "kind": data["kind"], "state": "queued", "privacy": "local_only",
                "result": None, "error": None}

    def _update(self, job, expires, state, *, error=None, result=None):
        return self.actor.write(lambda db: db.execute(
            "UPDATE jobs SET state=?, error=?, result=? WHERE id=? AND expires=?", (state, error, result, job, expires)
        ).rowcount)

    def interrupt(self, scope, job):
        if not self.db.exists():
            raise APIError(404, "NOT_FOUND")
        changed = self.actor.write(lambda db: db.execute("""
            UPDATE jobs SET state='failed', error='STUDIO_BACKGROUND_INTERRUPTED', expires=0
            WHERE namespace=? AND id=? AND kind IN ('code','extension') AND state IN ('queued','running')
        """, (scope.namespace, job)).rowcount)
        if not changed:
            raise APIError(409, "STUDIO_GRAPH_CONFLICT")
        return {"interrupted": True}

    def _work(self, scope, data, job, expires, access):
        def authorize():
            if self._stop.is_set() or time() >= expires:
                raise APIError(409, "STUDIO_BACKGROUND_INTERRUPTED")
            if data["kind"] in _PHASE2_KINDS:
                active = self.actor.read(lambda db: db.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND expires=?", (job, expires)).fetchone())
                if not active:
                    raise APIError(409, "STUDIO_BACKGROUND_INTERRUPTED")
            return access()

        graph = None
        try:
            resolve_project, forbidden = authorize()
            _, refs = self.provenance.resolve_and_inherit(
                scope.workspace, scope.account, data["source_refs"], strict_revision=True)
            self._update(job, expires, "running")
            kind = data["kind"]
            if kind in _PHASE2_KINDS:
                graph = ActionGraph(self.root, scope.namespace, job, digest(data))
            knowledge = ProjectKnowledge(self.root, scope, self.provenance, self.models.embed)
            if kind == "index":
                result = knowledge.index(resolve_project(), data["path"], refs=refs, forbidden=forbidden,
                                         authorize=lambda: authorize()[1])
                refs += result["source_refs"]
            elif kind == "search":
                hits = knowledge.retrieve(data["prompt"], forbidden=forbidden)
                result = {"hits": hits}
                refs += [hit["source"] for hit in hits]
            elif graph.node["state"] == "published":
                result = graph.node["payload"]
            elif kind == "code":
                plan = CodePlan.from_operator(data)
                tools = self.tools or StudioTools(os.environ.get("JJH_PHASE1_TOOLS_ROOT", TOOL_ROOT))
                result = code_job(self.root / ".work", graph, self.models, tools, plan,
                                  resolve_project(), authorize, forbidden, durable=self.durable)
            else:
                result = extension_job(graph, scope, data, authorize, durable=self.durable)
            _, current_forbidden = authorize()
            if contains_sensitive_content(result, forbidden=(*forbidden, *current_forbidden)):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            if graph is not None:
                if graph.node["state"] != "published":
                    graph.transition("publish", "published", result, authorize=authorize)
                result = {**result, "ledger": graph.head}
            self.provenance.register(
                kind="background", record_id=job, workspace_id=scope.workspace, account_id=scope.account,
                privacy="local_only", source_refs=refs, strict_revision=True,
                content_sha256=sha256(canonical(result)).hexdigest(),
            )
            self._update(job, expires, "completed", result=canonical(result).decode("utf-8"))
        except APIError as exc:
            if exc.code == "STUDIO_BACKGROUND_INTERRUPTED" and graph is not None:
                if graph.node["state"] not in ("interrupted", "published"):
                    try:
                        graph.transition("interrupt", "interrupted", {"reason": "paused"})
                    except APIError:
                        pass
            self._update(job, expires, "failed", error=exc.code)
        except Exception:
            self._update(job, expires, "failed", error="STUDIO_BACKGROUND_FAILED")
        finally:
            self._slots.release()

    def close(self):
        with self._write:
            self._stop.set()
        self._executor.shutdown(wait=True)


def background_route(studio, handler, match, token, auth):
    if studio.background is None:
        raise APIError(503, "STUDIO_BACKGROUND_UNAVAILABLE")
    server = handler.server
    method, job_id, interrupt = handler.command, match[1], match[2]
    if method == "GET" and not interrupt:
        query = parse_qs(urlsplit(handler.path).query, keep_blank_values=True)
        if set(query) != {"project"} or len(query["project"]) != 1:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        project = query["project"][0]
    elif method == "POST" and interrupt:
        body = handler._body()
        if set(body) != {"project"}:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        project = body["project"]
    elif method == "POST" and not job_id:
        body = handler._body()
        allowed = {"kind", "project", "request_id", "path", "prompt", "source_refs", "skill", "symbol", "module", "value", "resume"}
        if not {"kind", "project", "request_id"} <= set(body) <= allowed:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        project = body["project"]
    else:
        raise APIError(404, "NOT_FOUND")
    studio._require_project_access(server, token, auth, project)
    workspace, account = studio._authorized_scope(server, token, auth, requested_workspace=project)
    scope = ProjectScope(workspace, account, project)
    forbidden = (token, *studio.models.vault.read().values())
    if interrupt:
        return 200, studio.background.interrupt(scope, job_id)
    if method == "GET":
        if job_id:
            return 200, studio.background.get(scope, job_id, forbidden=forbidden)
        return 200, {"items": studio.background.recent(scope)}
    kind = body["kind"]
    if not isinstance(kind, str) or kind not in ("index", "search", "code", "extension"):
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    common = {"kind", "project", "request_id", "source_refs"}
    required = {"code": {"path", "prompt"}, "index": {"path"}, "search": {"prompt"},
                "extension": {"module", "value"}}[kind]
    optional = {"skill", "symbol", "resume"} if kind == "code" else {"resume"} if kind == "extension" else set()
    if not required <= set(body) <= common | required | optional:
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    resume = body.get("resume", False)
    if type(resume) is not bool:
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    req_id = body["request_id"]
    if not isinstance(req_id, str) or not _REQUEST_ID.fullmatch(req_id):
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    data = {"kind": kind, "request_id": req_id, "source_refs": normalize_source_refs(body.get("source_refs"))}
    if len(data["source_refs"]) > 48:
        raise APIError(400, "STUDIO_INVALID_REQUEST")
    studio.provenance.resolve_and_inherit(workspace, account, data["source_refs"], strict_revision=True)
    if kind == "extension":
        module, value = body["module"], body["value"]
        if not isinstance(module, str) or not _SKILL.fullmatch(module) or type(value) is not int or not -(2**31) <= value < 2**31:
            raise APIError(400, "STUDIO_INVALID_REQUEST")
        data.update(module=module, value=value)
    if kind in ("code", "index"):
        data["path"] = project_relative(body.get("path"))
    if kind in ("code", "search"):
        prompt = body.get("prompt")
        if (not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 1800
                or any(not c.isprintable() and c not in "\n\r\t" for c in prompt)):
            raise APIError(400, "STUDIO_INVALID_TEXT")
        data["prompt"] = prompt
    for key, rule in (("skill", _SKILL), ("symbol", _SYMBOL)):
        if key in body:
            if kind != "code" or not isinstance(body[key], str) or not rule.fullmatch(body[key]):
                raise APIError(400, "STUDIO_INVALID_REQUEST")
            data[key] = body[key]
    if contains_sensitive_content(data, forbidden=forbidden):
        raise APIError(400, "STUDIO_SECRET_DETECTED")

    def access():
        live = server.platform_v24.authenticate(token)
        if live["subject_id"] != "operator":
            raise APIError(403, "FORBIDDEN")
        studio._require_project_access(server, token, live, project)
        if studio._authorized_scope(server, token, live, requested_workspace=project) != (workspace, account):
            raise APIError(403, "FORBIDDEN")
        def resolve_project():
            path = plain_dir(studio._dispatcher(server)._project(project))
            if path.name != project:
                raise APIError(403, "FORBIDDEN")
            return path

        return resolve_project, (token, *studio.models.vault.read().values())

    with decision_span("background.submit", scope=scope.namespace):
        return 202, studio.background.submit(scope, data, access, forbidden, resume=resume)
