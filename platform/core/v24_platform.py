"""V2.4 unified task gateway on top of the V2.3.1 SQLite orchestrator.

This is the real (SQLite-persisted) V2.4 stage implementation. The earlier
``core/v24_gateway.py`` in-memory mock is kept unchanged for the V2.3.1-era
regression suite; this module is the integrated gateway used by the V2.4 HTTP
API, dashboard, relay and execution adapters.

Boundaries
----------
* Adapters/clients only receive a credential and HTTP-level operations; they
  never get the database connection or the in-process Orchestrator object.
* Every submit/query/approval/cancel/claim/finish is authorized per subject
  scope and project grant, and written to the append-only ``v24_events`` trail.
* Execution is leased through the V2.3.1 fencing protocol: a claim returns an
  ``attempt_id`` + ``generation`` and only that exact attempt may finish.
* Notifications are persisted in ``v24_outbox``; real QQ/Bilibili sending is
  BLOCKED (no credentials), so delivery is explicitly a MOCK transport.
"""
from contextlib import closing, contextmanager
import base64
from hashlib import sha256
import json
import re
import secrets
import shutil
import sqlite3
import time as _time_module
from time import time
from types import SimpleNamespace
from uuid import uuid4

from .service import ACTOR, APIError
from .v23_adapter import Outcome
from .v23_agents import json_text
from .v23_orchestrator import Orchestrator, STATES
from . import v24_schema, v25_schema, v26_1_schema, v40_schema


PROJECT = "demo"
TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
OPERATOR_PASSPHRASE = re.compile(r"[A-Za-z0-9_-]+")
IDEMPOTENCY = re.compile(r"[A-Za-z0-9_.-]{8,128}")
SUBJECT_ID = re.compile(r"[a-z0-9][a-z0-9-]{1,63}")
CHANNELS = ("qq", "bilibili")
NOTIFY_STATES = {"awaiting_approval", "awaiting_reassignment", "needs_reconciliation",
                 "succeeded", "failed", "cancelled"}
SCOPES = {
    "grokbot": {"task.submit", "task.read", "task.trigger", "task.cancel",
                "task.notify", "handoff.read"},
    "codex": {"task.read", "execution.write", "task.notify", "handoff.read", "handoff.write"},
    "deepseek": {"task.read", "execution.write", "task.notify", "handoff.read", "handoff.write"},
    "claude-cage": {"task.read", "execution.write", "task.notify", "handoff.read", "handoff.write"},
    "mock-agent": {"task.read", "execution.write", "task.notify", "handoff.read", "handoff.write"},
    "chatgpt-review": {"task.read", "execution.write", "approval.decide", "admin.read",
                       "task.notify", "handoff.read"},
    "operator": {"task.read", "task.submit", "task.trigger", "task.cancel",
                 "admin.read", "admin.write", "handoff.read"},
}
KINDS = {"grokbot": "gateway", "codex": "executor", "deepseek": "executor",
         "claude-cage": "executor", "mock-agent": "executor", "chatgpt-review": "reviewer",
         "operator": "admin"}
AGENTS = {
    "codex": ("agent-codex", "Codex", "python.write"),
    "deepseek": ("agent-deepseek", "DeepSeek", "python.write"),
    "claude-cage": ("agent-claude-cage", "Claude Cage", "python.write"),
    "mock-agent": ("agent-mock", "MockAgent", "python.write"),
    "chatgpt-review": ("agent-chatgpt-review", "ChatGPTReview", "python.review"),
}
NAMES = {"grokbot": "GrokBot", "codex": "Codex", "deepseek": "DeepSeek",
         "claude-cage": "Claude Cage", "mock-agent": "MockAgent",
         "chatgpt-review": "ChatGPTReview", "operator": "Platform Operator"}
DEFAULT_MODELS = (
    ("mock-deterministic", "internal", "mock-executor", "mock", ["python.write"],
     "available", "mock", 10, 0),
    ("codex-cli", "openai-codex", "codex", "real", ["python.write"],
     "unavailable", "not_configured", 100, None),
    ("deepseek-harness", "deepseek", "v4.1", "real", ["python.write"],
     "unavailable", "not_configured", 90, None),
    ("claude-cage", "anthropic", "claude", "real", ["python.write"],
     "unavailable", "not_configured", 80, None),
    ("grok-review", "xai", "grok", "real", ["python.review"],
     "unavailable", "not_configured", 70, None),
    ("chatgpt-review", "openai", "chatgpt", "real", ["python.review"],
     "unavailable", "not_configured", 60, None),
)
AUDIT_PAGE_SIZE = 200
AUDIT_EXPORT_MAX = 1000
# Older administrative events kept the target project in their payload.
AUDIT_PROJECT = """CASE WHEN type IN ('project.created','project.updated','project.member_set',
    'project.member_removed','budget.updated') AND json_type(payload,'$.project_id')='text'
    THEN json_extract(payload,'$.project_id') ELSE project END"""
COMPLETION_STATES = {"succeeded", "failed", "cancelled"}


class PlatformV24:
    """Persistent unified gateway + execution control plane for one demo project."""

    def __init__(self, platform, tokens=None, clock=time, timeout=15, bootstrap=True,
                 lock_ttl=300, enable_v40=False):
        self.platform = platform
        self.store = platform.engine.store
        self.clock = clock
        self.started_at = _time_module.time()
        self.timeout = timeout
        self.lock_ttl = lock_ttl
        self.api = Orchestrator(platform, clock=clock, timeout=timeout)
        if getattr(self.api, "write_blocked", False):
            raise RuntimeError("V24_DATABASE_READ_ONLY:" + str(getattr(self.api, "health", "")))
        v24_schema.ensure(self.store, self.clock())
        v25_schema.ensure(self.store, self.clock())
        v26_1_schema.ensure(self.store, self.clock())
        self.accepting = True
        self.credentials = {}
        if bootstrap:
            self.bootstrap(tokens or {})
        self.recover()
        from .v26_messages import MessagePipeline
        from .v26_supervisor import Supervisor

        self.pipeline = MessagePipeline(self)
        self.supervisor = Supervisor(self)
        self.pipeline.recover()
        self.supervisor.recover()
        self.v40 = None
        has_v40 = bool(v40_schema.schema_objects(self.store._conn))
        if enable_v40 or has_v40:
            from .v40_control_plane import V40ControlPlane
            self.v40 = V40ControlPlane(
                self,
                auto_register=bool(enable_v40),
                candidate_token=(tokens or {}).get('antigravity-candidate'),
                reviewer_token=(tokens or {}).get('codex-reviewer'),
            )
            self.v40.recover()

    # ------------------------------------------------------------- helpers
    @contextmanager
    def transaction(self):
        with self.store.transaction():
            yield self.store._conn

    def set_accepting(self, accepting):
        """V2.6.1 P1-8: stop accepting new claims/processing before shutdown."""
        self.accepting = bool(accepting)
        return {"accepting": self.accepting}

    @staticmethod
    def _strict_generation(value):
        """P1-3: reject bool/float/str/None/out-of-range before any lease lookup."""
        if type(value) is not int or not 1 <= value <= 2 ** 63 - 1:
            raise APIError(400, "INVALID_GENERATION")
        return value

    def _subject_view(self, conn, row):
        members = {item[0] for item in conn.execute(
            "SELECT project_id FROM v25_project_members WHERE subject_id=?",
            (row["subject_id"],))}
        grants = members.intersection(json.loads(row["project_grants"]))
        return {"subject_id": row["subject_id"], "kind": row["kind"], "name": row["name"],
                "scopes": json.loads(row["scopes"]), "project_grants": sorted(grants),
                "channels": json.loads(row["channels"]), "status": row["status"]}

    def authenticate(self, token, *, read_snapshot=False):
        if not isinstance(token, str) or not OPERATOR_PASSPHRASE.fullmatch(token):
            raise APIError(401, "AUTH_REQUIRED")
        digest = sha256(token.encode("ascii")).hexdigest()
        if read_snapshot:
            uri = self.store.db_path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("BEGIN")
                return self._authenticated_subject(conn, token, digest)
        with self.transaction() as conn:
            return self._authenticated_subject(conn, token, digest)

    def _authenticated_subject(self, conn, token, digest):
        row = conn.execute("SELECT * FROM v24_subjects WHERE token_sha256=?", (digest,)).fetchone()
        if (row is None or row["status"] != "active"
                or (row["subject_id"] != "operator" and not TOKEN.fullmatch(token))):
            raise APIError(401, "AUTH_REQUIRED")
        return self._subject_view(conn, row)

    def _require(self, subject, scope, project=None):
        if scope not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        if project is not None and project not in subject["project_grants"]:
            raise APIError(404, "NOT_FOUND")

    def _require_project_access(self, subject, project_id, *, write=False, required_scope=None):
        if required_scope is not None and required_scope not in subject["scopes"]:
            raise APIError(403, "FORBIDDEN")
        with self.transaction() as conn:
            proj = conn.execute(
                "SELECT mode FROM v25_projects WHERE project_id=?", (project_id,)
            ).fetchone()
            if proj is None or project_id not in subject["project_grants"]:
                raise APIError(404, "NOT_FOUND")
            member = conn.execute(
                "SELECT role FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (project_id, subject["subject_id"]),
            ).fetchone()
            if member is None:
                raise APIError(404, "NOT_FOUND")
            if write:
                if proj["mode"] == "archived":
                    raise APIError(409, "PROJECT_ARCHIVED")
                if member["role"] == "viewer":
                    raise APIError(403, "FORBIDDEN")

    def _event(self, conn, type_, *, project=PROJECT, task_id=None, subject_id=None,
               payload=None):
        event_id = "evt_" + uuid4().hex
        conn.execute(
            """INSERT INTO v24_events(event_id,project,task_id,subject_id,type,payload,created_at)
               VALUES(?,?,?,?,?,?,?)""",
            (event_id, project, task_id, subject_id, type_,
             json_text(payload or {}), self.clock()))
        return event_id

    def _outbox(self, conn, channel, target, payload):
        event_id = "ntf_" + uuid4().hex
        now = self.clock()
        conn.execute(
            """INSERT INTO v24_outbox(event_id,channel,target,payload,state,attempts,
               last_error,next_attempt_at,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
            (event_id, channel, target, json_text(payload), "pending", 0, None, now, now))
        return event_id

    def _link(self, conn, task_id):
        return conn.execute("SELECT * FROM v24_task_links WHERE task_id=?",
                            (task_id,)).fetchone()

    def _owned_link(self, conn, task_id, project=None):
        link = self._link(conn, task_id)
        if link is None:
            raise APIError(404, "NOT_FOUND")
        if project is not None and link["project"] != project:
            raise APIError(404, "NOT_FOUND")
        if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?", (link["project"],)).fetchone() is None:
            raise APIError(404, "NOT_FOUND")
        return link

    def _task_view(self, conn, link):
        task = self.api._view(self.api._owned(conn, link["task_id"]))
        task.update(project=link["project"], source_subject=link["source_subject"],
                    channel=link["channel"], priority=link["priority"],
                    last_notified_state=link["last_state"])
        return task

    # ------------------------------------------------------------ bootstrap
    def bootstrap(self, tokens):
        """Idempotently seed subjects, agent profiles and the model registry."""
        created = False
        with self.transaction() as conn:
            for subject_id in SCOPES:
                row = conn.execute("SELECT 1 FROM v24_subjects WHERE subject_id=?",
                                   (subject_id,)).fetchone()
                token = tokens.get(subject_id) or secrets.token_urlsafe(32)
                if row is None:
                    created = True
                    now = self.clock()
                    conn.execute(
                        """INSERT INTO v24_subjects(subject_id,kind,name,token_sha256,scopes,
                           project_grants,channels,status,created_at,updated_at)
                           VALUES(?,?,?,?,?,?,?,?,?,?)""",
                        (subject_id, KINDS[subject_id], NAMES[subject_id],
                         sha256(token.encode("ascii")).hexdigest(),
                         json_text(sorted(SCOPES[subject_id])), json_text([PROJECT]),
                         json_text(["qq", "bilibili"] if subject_id == "grokbot" else []),
                         "active", now, now))
                    self.credentials[subject_id] = token
            for subject_id, (agent_id, name, capability) in AGENTS.items():
                row = conn.execute("SELECT * FROM v23_agents WHERE agent_id=?",
                                   (agent_id,)).fetchone()
                if row is None:
                    created = True
                    self.api.agents.create(conn, {"name": name, "capabilities": [capability]},
                                           internal_id=agent_id)
                profile = conn.execute(
                    "SELECT 1 FROM v24_agent_profiles WHERE agent_id=?", (agent_id,)).fetchone()
                if profile is None:
                    created = True
                    now = self.clock()
                    model_id = {"codex": "codex-cli", "deepseek": "deepseek-harness",
                                "claude-cage": "claude-cage", "mock-agent": "mock-deterministic",
                                "chatgpt-review": "chatgpt-review"}[subject_id]
                    conn.execute(
                        """INSERT INTO v24_agent_profiles(agent_id,subject_id,kind,provider,
                           model_id,capabilities,supported_task_types,project_grants,status,
                           created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (agent_id, subject_id, "mock" if subject_id == "mock-agent" else "real",
                         "internal" if subject_id == "mock-agent" else subject_id, model_id,
                         json_text([capability]), json_text(["python"]), json_text([PROJECT]),
                         "online", now, now))
            for model_id, provider, model, kind, caps, status, quota, priority, cost in DEFAULT_MODELS:
                if conn.execute("SELECT 1 FROM v24_models WHERE model_id=?",
                                (model_id,)).fetchone() is None:
                    created = True
                    now = self.clock()
                    conn.execute(
                        """INSERT INTO v24_models(model_id,provider,model,kind,capabilities,
                           status,quota_source,remaining_calls,priority,cost_per_1k_micros,
                           created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (model_id, provider, model, kind, json_text(caps), status, quota,
                         None, priority, cost, now, now))
            # The built-in V2.3 mock agents stay registered for history only; the
            # V2.4 stage uses the explicit agent profile set above.
            conn.execute("UPDATE v23_agents SET mode='offline' WHERE agent_id IN "
                         "('mock-v23-writer','mock-v23-reviewer') AND mode='online'")
            # V2.5 project registry: default single execution project + members/budget.
            now = self.clock()
            if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?",
                            (PROJECT,)).fetchone() is None:
                created = True
                conn.execute(
                    """INSERT INTO v25_projects(project_id,name,mode,description,
                       created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                    (PROJECT, "JJH Builds Demo", "active",
                     "Single synthetic execution project for V2.4/V2.5", now, now))
                for subject_id in SCOPES:
                    role = ("owner" if subject_id == "operator" else
                            "operator" if subject_id == "chatgpt-review" else "member")
                    conn.execute(
                        """INSERT INTO v25_project_members(project_id,subject_id,role,
                           created_at) VALUES(?,?,?,?)""",
                        (PROJECT, subject_id, role, now))
                conn.execute(
                    """INSERT INTO v25_budgets(project_id,monthly_micros,per_task_micros,
                       spent_micros,updated_at) VALUES(?,?,?,?,?)""",
                    (PROJECT, 0, 0, 0, now))
            if created:
                self._event(conn, "system.bootstrap",
                            payload={"subjects": sorted(SCOPES), "agents": sorted(AGENTS)})

    # ------------------------------------------------------------- recovery
    def recover(self):
        """Recover stale locks/outbox after a restart; leases are handled by V2.3.1."""
        self.api.recover()
        with self.transaction() as conn:
            now = self.clock()
            expired = conn.execute(
                "SELECT lock_key FROM v24_workspace_locks WHERE state='held' AND expires_at<=?",
                (now,)).fetchall()
            for row in expired:
                conn.execute("UPDATE v24_workspace_locks SET state='expired' WHERE lock_key=?",
                             (row["lock_key"],))
                self._event(conn, "workspace.lock_expired", payload={"lock_key": row["lock_key"]})
            orphans = conn.execute(
                """SELECT l.lock_key,l.attempt_id FROM v24_workspace_locks l WHERE state='held'
                   AND l.attempt_id IS NOT NULL AND NOT EXISTS(
                     SELECT 1 FROM v231_leases e WHERE e.attempt_id=l.attempt_id
                     AND e.state='leased')""").fetchall()
            for row in orphans:
                conn.execute("UPDATE v24_workspace_locks SET state='released' WHERE lock_key=?",
                             (row["lock_key"],))
                self._event(conn, "workspace.lock_released_orphan",
                            payload={"lock_key": row["lock_key"],
                                     "attempt_id": row["attempt_id"]})
            self._sweep(conn)
            self._event(conn, "system.recovered",
                        payload={"expired_locks": len(expired), "orphan_locks": len(orphans)})

    # -------------------------------------------------------------- submit
    def submit_task(self, token, envelope, idempotency_key):
        with self.transaction():
            return self._submit_as(self.authenticate(token), envelope, idempotency_key)

    def _subject_by_id(self, subject_id):
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM v24_subjects WHERE subject_id=?",
                               (subject_id,)).fetchone()
            if row is None or row["status"] != "active":
                raise APIError(401, "AUTH_REQUIRED")
            return self._subject_view(conn, row)

    def _submit_as(self, subject, envelope, idempotency_key, *, relay=False):
        self._require(subject, "task.submit")
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY.fullmatch(idempotency_key):
            raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
        if not isinstance(envelope, dict):
            raise APIError(400, "INVALID_TASK")
        allowed = {"project", "title", "task_type", "approval_required", "scenario",
                   "priority", "channel", "goal", "sender"}
        if set(envelope) - allowed:
            raise APIError(400, "INVALID_TASK")
        project = envelope.get("project", PROJECT)
        if not isinstance(project, str):
            raise APIError(400, "INVALID_TASK")
        self._require_project_access(subject, project, write=True, required_scope="task.submit")
        title = envelope.get("title")
        approval = envelope.get("approval_required", False)
        scenario = envelope.get("scenario", "standard")
        task_type = envelope.get("task_type", "python")
        priority = envelope.get("priority", 50)
        channel = envelope.get("channel", "api")
        goal = envelope.get("goal", "")
        sender = envelope.get("sender", "")
        if (not isinstance(title, str) or not 1 <= len(title.strip()) <= 120
                or type(approval) is not bool or scenario not in ("standard", "failure_once")
                or task_type != "python" or type(priority) is not int or not 0 <= priority <= 100
                or channel not in ("api", "qq", "bilibili")
                or not isinstance(goal, str) or len(goal) > 500
                or not isinstance(sender, str) or len(sender) > 64):
            raise APIError(400, "INVALID_TASK")
        for value in (title, goal, sender):
            if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise APIError(400, "INVALID_TASK")
        request_key = "v24:%s:%s:%s" % (project, subject["subject_id"], idempotency_key)
        base_fingerprint = hashlib_fingerprint(title.strip(), approval, scenario, task_type)
        # Internal relay recovery is bound to the handoff key and execution inputs.
        # Its generated goal describes the crash/retry and may be worded differently.
        fingerprint = sha256(json_text([base_fingerprint, priority, channel,
                                        None if relay else goal, sender]).encode()).hexdigest()
        with self.transaction() as conn:
            link = conn.execute(
                "SELECT * FROM v24_task_links WHERE project=? AND request_key=?",
                (project, request_key)).fetchone()
            if link is not None:
                task = self._task_view(conn, link)
                if link["fingerprint"] != fingerprint:
                    # Older rows hashed only the four orchestration fields. Compare
                    # the remaining known inputs against the original submission event.
                    event = conn.execute(
                        "SELECT payload FROM v24_events WHERE project=? AND task_id=? "
                        "AND type='task.submitted' ORDER BY id LIMIT 1",
                        (project, link["task_id"])).fetchone()
                    original = json.loads(event["payload"]) if event is not None else {}
                    if (link["fingerprint"] != base_fingerprint or sender
                            or (original.get("priority"), original.get("channel")) != (priority, channel)
                            or (not relay and original.get("goal") != goal)):
                        raise APIError(409, "IDEMPOTENCY_CONFLICT")
                return task, True
            task, _ = self.api.create(request_key, {
                "title": title.strip(), "approval_required": approval,
                "scenario": scenario, "task_type": task_type})
            now = self.clock()
            conn.execute(
                """INSERT INTO v24_task_links(task_id,project,request_key,fingerprint,
                   source_subject,channel,last_state,priority,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (task["task_id"], project, request_key,
                 fingerprint, subject["subject_id"], channel, task["state"], priority, now, now))
            self._event(conn, "task.submitted", project=project, task_id=task["task_id"],
                        subject_id=subject["subject_id"],
                        payload={"state": task["state"], "channel": channel,
                                 "priority": priority, "goal": goal})
            self._sweep(conn)
            return self._task_view(conn, self._owned_link(conn, task["task_id"])), False

    # --------------------------------------------------------------- read
    def get_task(self, token, task_id):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.read")
            link = self._owned_link(conn, task_id)
            self._require(subject, "task.read", link["project"])
            return {**self.api.detail(task_id), "project": link["project"],
                    "source_subject": link["source_subject"],
                    "channel": link["channel"], "priority": link["priority"]}

    def list_tasks(self, token, state=None, limit=50, project=None):
        if state is not None and state not in STATES:
            raise APIError(400, "INVALID_STATE")
        limit = max(1, min(int(limit or 50), 100))
        target_project = project or PROJECT
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.read", target_project)
            sql = """SELECT l.* FROM v24_task_links l JOIN v23_workflows w
                     ON w.task_id=l.task_id WHERE l.project=?"""
            args = [target_project]
            if state:
                sql += " AND w.state=?"
                args.append(state)
            sql += " ORDER BY l.created_at DESC, l.task_id LIMIT ?"
            args.append(limit)
            return [self._task_view(conn, row) for row in conn.execute(sql, args)]

    def get_result(self, token, task_id):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            link = self._owned_link(conn, task_id)
            self._require(subject, "task.read", link["project"])
            task = self.api._view(self.api._owned(conn, task_id))
            if task["state"] != "succeeded":
                raise APIError(409, "RESULT_UNAVAILABLE")
            return {"task_id": task_id, "project": link["project"], "state": task["state"], "result": task["result"]}

    # ------------------------------------------------------------- control
    def cancel_task(self, token, task_id, reason="TASK_CANCELLED"):
        if not isinstance(reason, str) or not 1 <= len(reason) <= 64:
            raise APIError(400, "INVALID_CANCEL_REASON")
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.cancel")
            link = self._owned_link(conn, task_id)
            self._require_project_access(subject, link["project"], write=True, required_scope="task.cancel")
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                detail = self.api.cancel(task_id, reason)
            finally:
                ACTOR.reset(marker)
            self._event(conn, "task.cancelled", project=link["project"], task_id=task_id,
                        subject_id=subject["subject_id"], payload={"reason": reason})
            self._sweep(conn)
            return {**detail, "project": link["project"], "source_subject": link["source_subject"],
                    "channel": link["channel"], "priority": link["priority"]}

    def decide_approval(self, token, task_id, approved, revision):
        if type(approved) is not bool or type(revision) is not int or not 1 <= revision <= 2**31 - 1:
            raise APIError(400, "INVALID_APPROVAL")
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "approval.decide")
            link = self._owned_link(conn, task_id)
            self._require_project_access(subject, link["project"], write=True, required_scope="approval.decide")
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                task = self.api.approve(task_id, approved, revision)
            finally:
                ACTOR.reset(marker)
            self._event(conn, "approval.decided", project=link["project"], task_id=task_id,
                        subject_id=subject["subject_id"],
                        payload={"approved": approved, "revision": revision})
            self._sweep(conn)
            return {**task, "project": link["project"], "source_subject": link["source_subject"],
                    "channel": link["channel"], "priority": link["priority"]}

    def trigger_workflow(self, token, task_id=None):
        """Run one MOCK scheduler step (MOCK adapter; real executors use claim_step)."""
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.trigger", PROJECT)
            if task_id is not None:
                link = self._owned_link(conn, task_id)
                self._require(subject, "task.trigger", link["project"])
                task = self.api._owned(conn, task_id)
                if task["state"] in COMPLETION_STATES:
                    raise APIError(409, "TASK_TERMINAL")
            self._sweep(conn)
        marker = ACTOR.set("subject:" + subject["subject_id"])
        try:
            detail = self.api.step(task_id=task_id, gateway_only=True)
        finally:
            ACTOR.reset(marker)
        with self.transaction() as conn:
            self._sweep(conn)
        return detail

    # ----------------------------------------------------------- execution
    def _agent_for_subject(self, conn, subject_id):
        row = conn.execute("SELECT * FROM v24_agent_profiles WHERE subject_id=?",
                           (subject_id,)).fetchone()
        if row is None:
            raise APIError(403, "NOT_AN_EXECUTOR")
        return row

    def _acquire_lock(self, conn, lock_key, subject_id, project):
        now = self.clock()
        row = conn.execute("SELECT * FROM v24_workspace_locks WHERE lock_key=?",
                           (lock_key,)).fetchone()
        if row is not None and row["state"] == "held" and row["expires_at"] > now:
            raise APIError(409, "WORKSPACE_LOCKED")
        if row is None:
            conn.execute(
                """INSERT INTO v24_workspace_locks(lock_key,project,subject_id,attempt_id,
                   acquired_at,heartbeat_at,expires_at,state) VALUES(?,?,?,?,?,?,?,?)""",
                (lock_key, project, subject_id, None, now, now, now + self.lock_ttl, "held"))
        else:
            conn.execute(
                """UPDATE v24_workspace_locks SET project=?,subject_id=?,attempt_id=NULL,
                   acquired_at=?,heartbeat_at=?,expires_at=?,state='held' WHERE lock_key=?""",
                (project, subject_id, now, now, now + self.lock_ttl, lock_key))
        self._event(conn, "workspace.lock_acquired",
                    subject_id=subject_id, payload={"lock_key": lock_key})

    def claim_step(self, token, workspace=None, task_id=None):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            target_project = PROJECT
            if task_id is not None:
                link_row = self._owned_link(conn, task_id)
                target_project = link_row["project"]
            self._require(subject, "execution.write", target_project)
            lock_key = "workspace:%s:%s" % (target_project, workspace or "default")
            if not self.accepting:
                raise APIError(503, "RUNTIME_STOPPING")
            profile = self._agent_for_subject(conn, subject["subject_id"])
            if profile["status"] != "online":
                raise APIError(403, "AGENT_OFFLINE")
            self._acquire_lock(conn, lock_key, subject["subject_id"], target_project)
            self._sweep(conn)
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                work = self.api._claim(agent_id=profile["agent_id"], task_id=task_id, gateway_only=True)
            finally:
                ACTOR.reset(marker)
            if work is None:
                conn.execute("UPDATE v24_workspace_locks SET state='released' WHERE lock_key=?",
                             (lock_key,))
                return None
            claimed_link = self._owned_link(conn, work.task_id)
            conn.execute("UPDATE v24_workspace_locks SET attempt_id=?, heartbeat_at=?, "
                         "expires_at=MAX(expires_at,?) WHERE lock_key=?",
                         (work.id, self.clock(), work.deadline, lock_key))
            self._event(conn, "execution.claimed", project=claimed_link["project"], task_id=work.task_id,
                        subject_id=subject["subject_id"],
                        payload={"attempt_id": work.id, "generation": work.generation,
                                 "workspace": lock_key})
            return {"attempt_id": work.id, "generation": work.generation,
                    "task_id": work.task_id, "project": claimed_link["project"],
                    "agent_id": work.agent_id, "phase": work.phase, "cycle": work.cycle,
                    "attempt": work.attempt, "deadline": work.deadline,
                    "scenario": work.scenario, "code": work.code,
                    "workspace_lock": lock_key}

    def _verify_attempt(self, conn, subject_id, attempt_id, generation):
        profile = self._agent_for_subject(conn, subject_id)
        evidence = conn.execute("SELECT * FROM v231_leases WHERE attempt_id=?",
                                (attempt_id,)).fetchone()
        if evidence is None:
            raise APIError(404, "LEASE_NOT_FOUND")
        self._owned_link(conn, evidence["task_id"])
        if evidence["agent_id"] != profile["agent_id"]:
            raise APIError(403, "LEASE_OWNER_MISMATCH")
        if type(generation) is not int or not 1 <= generation <= 2**63 - 1:
            raise APIError(400, "INVALID_GENERATION")
        latest = conn.execute("SELECT MAX(generation) FROM v231_leases WHERE task_id=?",
                              (evidence["task_id"],)).fetchone()[0]
        if generation != evidence["generation"] or generation != latest:
            raise APIError(409, "LEASE_FENCED")
        if evidence["state"] == "leased":
            self.api._checked_lease(conn, attempt_id, generation, profile["agent_id"], self.clock())
        return evidence

    def renew_step(self, token, attempt_id, generation, extend=None):
        generation = self._strict_generation(generation)
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "execution.write")
            evidence = self._verify_attempt(conn, subject["subject_id"], attempt_id, generation)
            link = self._owned_link(conn, evidence["task_id"])
            self._require(subject, "execution.write", link["project"])
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                view = self.api.renew_lease(attempt_id, generation, evidence["agent_id"],
                                            extend=extend)
            finally:
                ACTOR.reset(marker)
            conn.execute("UPDATE v24_workspace_locks SET heartbeat_at=?, expires_at=? "
                         "WHERE attempt_id=? AND state='held'",
                         (self.clock(), max(view["deadline"], self.clock() + self.lock_ttl), attempt_id))
            return view

    def finish_step(self, token, attempt_id, generation, output="", accepted=False, error=""):
        generation = self._strict_generation(generation)
        if not isinstance(output, str) or not isinstance(accepted, bool):
            raise APIError(400, "INVALID_RESULT")
        if error and error not in ("EXECUTION_TIMEOUT", "EXECUTION_INTERRUPTED",
                                   "ADAPTER_ERROR", "MOCK_FAILURE", "REVIEW_REJECTED"):
            raise APIError(400, "INVALID_ERROR")
        if len(output) > 20000:
            raise APIError(413, "RESULT_TOO_LARGE")
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "execution.write")
            evidence = self._verify_attempt(conn, subject["subject_id"], attempt_id, generation)
            task_id = evidence["task_id"]
            link = self._owned_link(conn, task_id)
            self._require(subject, "execution.write", link["project"])
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                self.api._finish(SimpleNamespace(id=attempt_id,
                                                 generation=int(evidence["generation"])),
                                 Outcome(output=output, accepted=accepted, error=error))
            finally:
                ACTOR.reset(marker)
            result = conn.execute(
                "SELECT state,error FROM v23_executions WHERE id=?", (attempt_id,)).fetchone()
            if result is not None and result["state"] != "running":
                # A late acknowledgement may release its own cancelled lock, but it
                # cannot release a new owner's lock or write a second completion event.
                conn.execute("UPDATE v24_workspace_locks SET state='released', heartbeat_at=? "
                             "WHERE attempt_id=? AND state='held'", (self.clock(), attempt_id))
                if evidence["state"] == "leased":
                    self._event(conn, "execution.finished", project=link["project"], task_id=task_id,
                                subject_id=subject["subject_id"],
                                payload={"attempt_id": attempt_id, "generation": evidence["generation"],
                                         "state": result["state"], "error": result["error"],
                                         "accepted": accepted and result["state"] == "succeeded"})
            self._sweep(conn)
            task = self.api.detail(task_id)
            return {**task, "project": link["project"], "source_subject": link["source_subject"],
                    "channel": link["channel"], "priority": link["priority"]}

    def record_effect(self, token, attempt_id, generation, effect_key, kind,
                      idempotent=True, detail=""):
        generation = self._strict_generation(generation)
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "execution.write")
            evidence = self._verify_attempt(conn, subject["subject_id"], attempt_id, generation)
            link = self._owned_link(conn, evidence["task_id"])
            self._require(subject, "execution.write", link["project"])
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                return self.api.record_effect(attempt_id, generation, effect_key, kind,
                                              idempotent=idempotent, detail=detail)
            finally:
                ACTOR.reset(marker)

    # ------------------------------------------------------- notifications
    def _sweep(self, conn):
        rows = conn.execute(
            """SELECT l.*, w.state AS workflow_state FROM v24_task_links l JOIN v23_workflows w
               ON w.task_id=l.task_id WHERE l.last_state != w.state""").fetchall()
        for row in rows:
            state = row["workflow_state"]
            conn.execute("UPDATE v24_task_links SET last_state=?, updated_at=? WHERE task_id=?",
                         (state, self.clock(), row["task_id"]))
            if state not in NOTIFY_STATES:
                continue
            subject = conn.execute("SELECT * FROM v24_subjects WHERE subject_id=?",
                                   (row["source_subject"],)).fetchone()
            channels = json.loads(subject["channels"]) if subject is not None else []
            title = self.api._owned(conn, row["task_id"])["title"]
            for channel in channels:
                self._outbox(conn, channel, channel, {
                    "task_id": row["task_id"], "state": state, "title": title,
                    "source": "jjh-builds-v24", "mock": True})
            self._event(conn, "task.state_changed", task_id=row["task_id"],
                        payload={"from": row["last_state"], "to": state,
                                 "channels": channels})

    def notifications(self, token, limit=50):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.notify", PROJECT)
            channels = subject["channels"]
            if not channels:
                return []
            placeholders = ",".join("?" for _ in channels)
            rows = conn.execute(
                f"""SELECT * FROM v24_outbox WHERE target IN ({placeholders})
                    ORDER BY id DESC LIMIT ?""", (*channels, max(1, min(int(limit), 100)))).fetchall()
            return [{"notification_id": row["event_id"], "channel": row["channel"],
                     "target": row["target"], "state": row["state"],
                     "attempts": row["attempts"],
                     "payload": json.loads(row["payload"]),
                     "created_at": row["created_at"],
                     "delivered_at": row["delivered_at"]} for row in rows]

    def ack_notification(self, token, notification_id):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.notify", PROJECT)
            row = conn.execute("SELECT * FROM v24_outbox WHERE event_id=?",
                               (notification_id,)).fetchone()
            if row is None or row["target"] not in subject["channels"]:
                raise APIError(404, "NOT_FOUND")
            if row["state"] == "dead":
                raise APIError(409, "NOTIFICATION_DEAD")
            if row["state"] != "delivered":
                conn.execute("UPDATE v24_outbox SET state='delivered', delivered_at=? "
                             "WHERE event_id=?", (self.clock(), notification_id))
                self._event(conn, "notification.acked", subject_id=subject["subject_id"],
                            payload={"notification_id": notification_id})
            return {"notification_id": notification_id, "state": "delivered"}

    def dispatch_outbox(self, max_attempts=3):
        """MOCK delivery path; real QQ/Bilibili sending is BLOCKED without credentials."""
        with self.transaction() as conn:
            now = self.clock()
            rows = conn.execute(
                "SELECT * FROM v24_outbox WHERE state='pending' AND next_attempt_at<=? "
                "ORDER BY id", (now,)).fetchall()
            delivered = dead = 0
            for row in rows:
                attempts = row["attempts"] + 1
                if attempts >= max_attempts:
                    conn.execute("UPDATE v24_outbox SET state='dead', attempts=?, "
                                 "last_error=? WHERE id=?",
                                 (attempts, "MOCK_MAX_ATTEMPTS", row["id"]))
                    dead += 1
                else:
                    conn.execute("UPDATE v24_outbox SET state='delivered', attempts=?, "
                                 "delivered_at=?, last_error=NULL WHERE id=?",
                                 (attempts, now, row["id"]))
                    delivered += 1
            self._event(conn, "notification.dispatched",
                        payload={"delivered": delivered, "dead": dead, "transport": "MOCK"})
            return {"delivered": delivered, "dead": dead, "transport": "MOCK"}

    def fail_notification(self, notification_id, error="MOCK_DELIVERY_FAILED"):
        """Test/ops hook to simulate a channel failure and exercise retry/dead-letter."""
        with self.transaction() as conn:
            row = conn.execute("SELECT * FROM v24_outbox WHERE event_id=?",
                               (notification_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            attempts = row["attempts"] + 1
            state = "dead" if attempts >= 3 else "pending"
            conn.execute("UPDATE v24_outbox SET attempts=?, last_error=?, state=?, "
                         "next_attempt_at=? WHERE event_id=?",
                         (attempts, str(error)[:200], state,
                          self.clock() + 30 * attempts, notification_id))
            return {"notification_id": notification_id, "state": state, "attempts": attempts}

    def resolve_reconciliation(self, token, task_id, resolution):
        """Operator decision for an attempt whose external side effect is unknown."""
        self._admin(token, "admin.write")
        if resolution not in ("applied", "not_applied"):
            raise APIError(400, "INVALID_RECONCILIATION")
        with self.transaction() as conn:
            link = self._owned_link(conn, task_id)
            marker = ACTOR.set("subject:" + self.authenticate(token)["subject_id"])
            try:
                detail = self.api.resolve_reconciliation(task_id, resolution)
            finally:
                ACTOR.reset(marker)
            self._event(conn, "task.reconciliation_resolved", task_id=task_id,
                        payload={"resolution": resolution})
            self._sweep(conn)
            return {**detail, "source_subject": link["source_subject"],
                    "channel": link["channel"], "priority": link["priority"]}

    # ------------------------------------------------------------ handoffs
    def create_handoff(self, token, package):
        required = {"task_id", "to_subject", "reason", "completed_work", "pending_work",
                    "modified_files", "test_results", "restrictions"}
        if not isinstance(package, dict) or set(package) - (required | {"current_commit",
                                                                       "current_attempt_id",
                                                                       "detail"}):
            raise APIError(400, "INVALID_HANDOFF")
        if not required <= set(package):
            raise APIError(400, "INVALID_HANDOFF")
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "handoff.write", PROJECT)
            link = self._owned_link(conn, package["task_id"])
            target = conn.execute("SELECT * FROM v24_subjects WHERE subject_id=?",
                                  (package["to_subject"],)).fetchone()
            if target is None or target["status"] != "active":
                raise APIError(404, "NOT_FOUND")
            self._require(self._subject_view(conn, target), "handoff.write", PROJECT)
            existing = conn.execute(
                """SELECT handoff_id FROM v24_handoffs WHERE project=? AND task_id=?
                    AND from_subject=? AND to_subject=? AND state='offered'""",
                (PROJECT, package["task_id"], subject["subject_id"], package["to_subject"])).fetchone()
            if existing is not None:
                return self.handoff_view(conn, existing["handoff_id"])
            lock_key = "workspace:%s:default" % PROJECT
            lock = conn.execute("SELECT * FROM v24_workspace_locks WHERE lock_key=?",
                                (lock_key,)).fetchone()
            if lock is not None and lock["state"] == "held" and lock["expires_at"] > self.clock():
                raise APIError(409, "WORKSPACE_LOCKED")
            handoff_id = "hnd_" + uuid4().hex
            now = self.clock()
            conn.execute(
                """INSERT INTO v24_handoffs(handoff_id,task_id,project,from_subject,to_subject,
                   reason,current_commit,current_attempt_id,completed_work,pending_work,
                   modified_files,test_results,restrictions,state,created_at,detail)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (handoff_id, package["task_id"], PROJECT, subject["subject_id"],
                 package["to_subject"], str(package["reason"])[:200],
                 package.get("current_commit"), package.get("current_attempt_id"),
                 json_text(package["completed_work"]), json_text(package["pending_work"]),
                 json_text(package["modified_files"]), json_text(package["test_results"]),
                 json_text(package["restrictions"]), "offered", now,
                 json_text(package.get("detail") or {})))
            self._event(conn, "handoff.offered", task_id=package["task_id"],
                        subject_id=subject["subject_id"],
                        payload={"handoff_id": handoff_id, "to": package["to_subject"],
                                 "reason": package["reason"]})
            return self.handoff_view(conn, handoff_id)

    def handoff_view(self, conn, handoff_id):
        row = conn.execute("SELECT * FROM v24_handoffs WHERE handoff_id=?",
                           (handoff_id,)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return {"handoff_id": row["handoff_id"], "task_id": row["task_id"],
                "project": row["project"], "from_subject": row["from_subject"],
                "to_subject": row["to_subject"], "reason": row["reason"],
                "current_commit": row["current_commit"],
                "current_attempt_id": row["current_attempt_id"],
                "completed_work": json.loads(row["completed_work"]),
                "pending_work": json.loads(row["pending_work"]),
                "modified_files": json.loads(row["modified_files"]),
                "test_results": json.loads(row["test_results"]),
                "restrictions": json.loads(row["restrictions"]),
                "state": row["state"], "created_at": row["created_at"],
                "accepted_at": row["accepted_at"], "detail": json.loads(row["detail"])}

    def list_handoffs(self, token, task_id=None):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "handoff.read", PROJECT)
            if task_id is not None:
                self._owned_link(conn, task_id)
                rows = conn.execute("SELECT * FROM v24_handoffs WHERE project=? AND task_id=? "
                                    "ORDER BY created_at, rowid", (PROJECT, task_id)).fetchall()
            else:
                rows = conn.execute("SELECT * FROM v24_handoffs WHERE project=? ORDER BY created_at DESC "
                                    "LIMIT 100", (PROJECT,)).fetchall()
            return [self.handoff_view(conn, row["handoff_id"]) for row in rows]

    def decide_handoff(self, token, handoff_id, accepted, reason=None, *, relay=False):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "handoff.write", PROJECT)
            row = conn.execute("SELECT * FROM v24_handoffs WHERE handoff_id=?",
                               (handoff_id,)).fetchone()
            if row is None or row["project"] != PROJECT:
                raise APIError(404, "NOT_FOUND")
            self._owned_link(conn, row["task_id"])
            if row["state"] != "offered":
                raise APIError(409, "HANDOFF_NOT_OFFERED")
            if row["to_subject"] != subject["subject_id"]:
                raise APIError(403, "FORBIDDEN")
            if not relay and json.loads(row["detail"]).get("relay"):
                raise APIError(409, "RELAY_ACCEPT_REQUIRED")
            state = "accepted" if accepted else "rejected"
            conn.execute("UPDATE v24_handoffs SET state=?, accepted_at=?, detail=? "
                         "WHERE handoff_id=?",
                         (state, self.clock() if accepted else None,
                          row["detail"], handoff_id))
            self._event(conn, "handoff." + state, task_id=row["task_id"],
                        subject_id=subject["subject_id"],
                        payload={"handoff_id": handoff_id, "reason": reason})
            return self.handoff_view(conn, handoff_id)

    # ------------------------------------------------------------- agents
    def list_agents(self, token):
        subject = self.authenticate(token)
        self._require(subject, "admin.read")
        with self.transaction() as conn:
            rows = conn.execute(
                """SELECT p.*, a.mode, a.name FROM v24_agent_profiles p
                   JOIN v23_agents a ON a.agent_id=p.agent_id ORDER BY p.agent_id""").fetchall()
            return [{"agent_id": row["agent_id"], "subject_id": row["subject_id"],
                     "name": row["name"], "kind": row["kind"], "provider": row["provider"],
                     "model_id": row["model_id"],
                     "capabilities": json.loads(row["capabilities"]),
                     "project_grants": json.loads(row["project_grants"]),
                     "status": row["mode"]} for row in rows]

    def set_agent_status(self, token, agent_id, status):
        self._admin(token, "admin.write")
        if status not in ("online", "offline", "disabled"):
            raise APIError(400, "INVALID_AGENT_STATUS")
        with self.transaction() as conn:
            profile = conn.execute("SELECT * FROM v24_agent_profiles WHERE agent_id=?",
                                   (agent_id,)).fetchone()
            if profile is None:
                raise APIError(404, "NOT_FOUND")
            marker = ACTOR.set("subject:" + self.authenticate(token)["subject_id"])
            try:
                self.api.agents.update(conn, agent_id, {"status": status})
            finally:
                ACTOR.reset(marker)
            conn.execute("UPDATE v24_agent_profiles SET status=?, updated_at=? WHERE agent_id=?",
                         (status, self.clock(), agent_id))
            self._event(conn, "agent.status_changed", subject_id=None,
                        payload={"agent_id": agent_id, "status": status})
            return {"agent_id": agent_id, "status": status}

    def executor_candidates(self, project=PROJECT, capability="python.write", exclude=()):
        """Online executor subjects sorted by model priority (lower number first)."""
        excluded = set(exclude)
        with self.transaction() as conn:
            rows = conn.execute(
                """SELECT p.subject_id,p.agent_id,p.model_id,p.capabilities,
                   a.mode,m.priority,m.status AS model_status,m.kind AS model_kind
                   FROM v24_agent_profiles p JOIN v23_agents a ON a.agent_id=p.agent_id
                   LEFT JOIN v24_models m ON m.model_id=p.model_id
                   WHERE a.mode='online' AND p.subject_id != 'chatgpt-review'
                   ORDER BY COALESCE(m.priority,999), p.subject_id""").fetchall()
            result = []
            for row in rows:
                if row["subject_id"] in excluded:
                    continue
                if capability not in json.loads(row["capabilities"]):
                    continue
                if project not in json.loads(conn.execute(
                        "SELECT project_grants FROM v24_agent_profiles WHERE agent_id=?",
                        (row["agent_id"],)).fetchone()["project_grants"]):
                    continue
                result.append({"subject_id": row["subject_id"], "agent_id": row["agent_id"],
                               "model_id": row["model_id"],
                               "model_status": row["model_status"],
                               "model_kind": row["model_kind"]})
            return result

    # ------------------------------------------------------------ admin
    def _admin(self, token, scope="admin.read"):
        subject = self.authenticate(token)
        self._require(subject, scope)
        return subject

    def overview(self, token):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            counts = {state: 0 for state in STATES}
            counts.update(dict(conn.execute(
                """SELECT w.state,COUNT(*) FROM v23_workflows w JOIN v24_task_links l
                   ON l.task_id=w.task_id WHERE l.project=? GROUP BY w.state""", (PROJECT,))))
            agents = conn.execute(
                """SELECT COUNT(*) FROM v23_agents a JOIN v24_agent_profiles p
                   ON p.agent_id=a.agent_id WHERE a.mode='online'""").fetchone()[0]
            running = conn.execute(
                
                """SELECT COUNT(*) FROM v23_executions e JOIN v24_task_links l ON l.task_id=e.task_id
                    WHERE l.project=? AND e.state='running'""", (PROJECT,)).fetchone()[0]
            outbox = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v24_outbox GROUP BY state").fetchall())
            locks = conn.execute(
                "SELECT COUNT(*) FROM v24_workspace_locks WHERE project=? AND state='held'",
                (PROJECT,)).fetchone()[0]
            handoffs = conn.execute(
                "SELECT COUNT(*) FROM v24_handoffs WHERE project=? AND state='offered'",
                (PROJECT,)).fetchone()[0]
            models = conn.execute("SELECT COUNT(*) FROM v24_models").fetchone()[0]
            return {"project": PROJECT, "tasks": counts, "agents_online": agents,
                    "executions_running": running, "outbox": outbox,
                    "workspace_locks_held": locks, "handoffs_offered": handoffs,
                    "models": models, "health": self.health(token)["status"],
                    "real_integrations": "BLOCKED", "mock_label": "V2.4 stage uses MOCK execution"}

    def admin_tasks(self, token, limit=100):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute(
                """SELECT l.*, w.state FROM v24_task_links l JOIN v23_workflows w
                   ON w.task_id=l.task_id WHERE l.project=? ORDER BY l.created_at DESC LIMIT ?""",
                (PROJECT, max(1, min(int(limit), 200)))).fetchall()
            return [self._task_view(conn, row) for row in rows]

    def admin_executions(self, token, limit=100):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute(
                """SELECT e.*, l.project FROM v23_executions e JOIN v24_task_links l
                   ON l.task_id=e.task_id WHERE l.project=? ORDER BY e.rowid DESC LIMIT ?""",
                (PROJECT, max(1, min(int(limit), 200)))).fetchall()
            return [{"attempt_id": row["id"], "task_id": row["task_id"],
                     "agent_id": row["agent_id"], "phase": row["phase"],
                     "cycle": row["cycle"], "attempt": row["attempt"],
                     "state": row["state"], "started_at": row["started_at"],
                     "deadline": row["deadline"], "finished_at": row["finished_at"],
                     "error": row["error"]} for row in rows]

    def admin_approvals(self, token):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute(
                """SELECT w.task_id,w.title,l.project,w.state FROM v23_workflows w
                   JOIN v24_task_links l ON l.task_id=w.task_id
                   WHERE l.project=? AND w.state='awaiting_approval' ORDER BY w.created_at""", (PROJECT,)).fetchall()
            return [{"task_id": row["task_id"], "title": row["title"],
                     "project": row["project"], "state": row["state"],
                     "revision": self.api.engine.get(row["task_id"])["revision"]}
                    for row in rows]

    def admin_models(self, token):
        self._admin(token)
        with self.transaction() as conn:
            return [{"model_id": row["model_id"], "provider": row["provider"],
                     "model": row["model"], "kind": row["kind"],
                     "capabilities": json.loads(row["capabilities"]),
                     "status": row["status"], "quota_source": row["quota_source"],
                     "remaining_calls": row["remaining_calls"],
                     "priority": row["priority"],
                     "cost_per_1k_micros": row["cost_per_1k_micros"],
                     "label": "MOCK" if row["kind"] == "mock" else "REAL(not configured)"}
                    for row in conn.execute("SELECT * FROM v24_models ORDER BY priority DESC")]

    def admin_handoffs(self, token):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute("SELECT handoff_id FROM v24_handoffs WHERE project=? ORDER BY created_at DESC "
                                "LIMIT 100", (PROJECT,)).fetchall()
            return [self.handoff_view(conn, row["handoff_id"]) for row in rows]

    def admin_audit(self, token, limit=100, *, project=PROJECT):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", project)
            size = self._audit_limit(limit, default=100, maximum=AUDIT_PAGE_SIZE)
            rows = self._audit_rows(conn, project, size=size)
            return [self._event_view(row) for row in rows]

    def admin_locks(self, token):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            return [dict(row) for row in conn.execute(
                "SELECT * FROM v24_workspace_locks WHERE project=? ORDER BY acquired_at DESC LIMIT 100",
                (PROJECT,))]

    def admin_outbox(self, token, limit=100):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            return [{"notification_id": row["event_id"], "channel": row["channel"],
                     "target": row["target"], "state": row["state"],
                     "attempts": row["attempts"], "last_error": row["last_error"],
                     "created_at": row["created_at"], "delivered_at": row["delivered_at"],
                     "payload": json.loads(row["payload"])} for row in conn.execute(
                "SELECT * FROM v24_outbox ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 200)),))]

    # ------------------------------------------------------ V2.5 pagination
    @staticmethod
    def _page_args(page, page_size):
        page = 1 if not page else max(1, int(page))
        size = 20 if not page_size else max(1, min(int(page_size), 100))
        return page, size

    @staticmethod
    def _encode_cursor(task_id=None, created_at=None, last_id=None):
        payload = {"task_id": task_id, "created_at": created_at, "last_id": last_id}
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    @staticmethod
    def _decode_cursor(cursor):
        if cursor in (None, "", "null"):
            return {}
        try:
            raw = base64.urlsafe_b64decode(cursor.encode("ascii"))
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            raise APIError(400, "INVALID_CURSOR") from None
        if not isinstance(payload, dict):
            raise APIError(400, "INVALID_CURSOR")
        return payload

    def cursor_tasks(self, token, cursor=None, limit=20, state=None, *, scope="task.read"):
        """Stable keyset pagination for tasks (P2-02): order (created_at, task_id) DESC."""
        size = max(1, min(int(limit or 20), 100))
        position = self._decode_cursor(cursor)
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, scope, PROJECT)
            sql = """SELECT l.* FROM v24_task_links l JOIN v23_workflows w
                     ON w.task_id=l.task_id WHERE l.project=?"""
            args = [PROJECT]
            if state:
                if state not in STATES:
                    raise APIError(400, "INVALID_STATE")
                sql += " AND w.state=?"
                args.append(state)
            if position.get("created_at") is not None and position.get("task_id"):
                sql += " AND (l.created_at < ? OR (l.created_at = ? AND l.task_id < ?))"
                args.extend([position["created_at"], position["created_at"],
                             position["task_id"]])
            sql += " ORDER BY l.created_at DESC, l.task_id DESC LIMIT ?"
            args.append(size + 1)
            rows = conn.execute(sql, args).fetchall()
            has_more = len(rows) > size
            rows = rows[:size]
            next_cursor = None
            if has_more and rows:
                last = rows[-1]
                next_cursor = self._encode_cursor(task_id=last["task_id"],
                                                  created_at=last["created_at"])
            return {"items": [self._task_view(conn, row) for row in rows],
                    "next_cursor": next_cursor, "has_more": has_more, "page_size": size}

    @staticmethod
    def _audit_limit(value, default, maximum, *, strict=False):
        if value in (None, ""):
            return default
        if not (type(value) is int or isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value)):
            raise APIError(400, "INVALID_AUDIT_LIMIT")
        number = int(value)
        if strict and not 1 <= number <= maximum:
            raise APIError(400, "INVALID_AUDIT_LIMIT")
        return max(1, min(number, maximum))

    @staticmethod
    def _audit_rows(conn, project, *, size, before=None, event_type=None,
                    task_id=None, subject_id=None, q=None):
        conditions = [AUDIT_PROJECT + "=?"]
        values = [project]
        if before is not None:
            conditions.append("id < ?")
            values.append(before)
        if event_type:
            conditions.append("type LIKE ?")
            values.append("%" + event_type + "%")
        if task_id:
            conditions.append("task_id=?")
            values.append(task_id)
        if subject_id:
            conditions.append("subject_id=?")
            values.append(subject_id)
        if q:
            conditions.append("(payload LIKE ? OR type LIKE ? OR subject_id LIKE ?)")
            values.extend(["%" + q + "%"] * 3)
        sql = ("SELECT * FROM v24_events WHERE " + " AND ".join(conditions)
               + " ORDER BY id DESC LIMIT ?")
        return conn.execute(sql, (*values, size)).fetchall()

    def cursor_audit(self, token, cursor=None, limit=50, event_type=None,
                     task_id=None, subject_id=None, q=None, *, project=PROJECT):
        """Stable keyset pagination of events visible in the selected project."""
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", project)
            size = self._audit_limit(limit, default=50, maximum=AUDIT_PAGE_SIZE)
            position = self._decode_cursor(cursor)
            before = position.get("last_id")
            if position and (type(before) is not int or not 1 <= before <= 2**63 - 1):
                raise APIError(400, "INVALID_CURSOR")
            rows = self._audit_rows(conn, project, size=size + 1, before=before,
                                    event_type=event_type, task_id=task_id,
                                    subject_id=subject_id, q=q)
            has_more = len(rows) > size
            rows = rows[:size]
            return {"items": [self._event_view(row) for row in rows],
                    "next_cursor": self._encode_cursor(last_id=rows[-1]["id"]) if has_more else None,
                    "has_more": has_more, "page_size": size}

    def admin_agent_detail(self, token, agent_id):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            profile = conn.execute(
                """SELECT p.*, a.name, a.mode FROM v24_agent_profiles p
                   JOIN v23_agents a ON a.agent_id=p.agent_id WHERE p.agent_id=?""",
                (agent_id,)).fetchone()
            if profile is None:
                raise APIError(404, "NOT_FOUND")
            counts = dict(conn.execute(
                """SELECT state,COUNT(*) FROM v23_executions WHERE agent_id=?
                   GROUP BY state""", (agent_id,)).fetchall())
            total = sum(counts.values())
            failed = counts.get("failed", 0) + counts.get("timed_out", 0)
            written = conn.execute(
                "SELECT COUNT(*) FROM v23_workflows WHERE writer_id=?",
                (agent_id,)).fetchone()[0]
            last = conn.execute(
                """SELECT MAX(COALESCE(finished_at,started_at)) FROM v23_executions
                   WHERE agent_id=?""", (agent_id,)).fetchone()[0]
            return {"agent_id": profile["agent_id"], "subject_id": profile["subject_id"],
                    "name": profile["name"], "kind": profile["kind"],
                    "provider": profile["provider"], "model_id": profile["model_id"],
                    "capabilities": json.loads(profile["capabilities"]),
                    "project_grants": json.loads(profile["project_grants"]),
                    "status": profile["mode"],
                    "executions_total": total, "executions_by_state": counts,
                    "failures": failed,
                    "success_rate": round(counts.get("succeeded", 0) / total, 3)
                    if total else None,
                    "tasks_written": written,
                    "last_activity_at": last}

    def project_stats(self, token, project_id):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", project_id)
            project = conn.execute("SELECT * FROM v25_projects WHERE project_id=?",
                                   (project_id,)).fetchone()
            if project is None:
                raise APIError(404, "NOT_FOUND")
            members = conn.execute(
                "SELECT COUNT(*) FROM v25_project_members WHERE project_id=?",
                (project_id,)).fetchone()[0]
            states = dict(conn.execute(
                """SELECT w.state,COUNT(*) FROM v23_workflows w JOIN v24_task_links l
                   ON l.task_id=w.task_id WHERE l.project=? GROUP BY w.state""",
                (project_id,)).fetchall())
            executions = conn.execute(
                """SELECT COUNT(*) FROM v23_executions e JOIN v24_task_links l
                   ON l.task_id=e.task_id WHERE l.project=?""", (project_id,)).fetchone()[0]
            failed = conn.execute(
                """SELECT COUNT(*) FROM v23_executions e JOIN v24_task_links l
                   ON l.task_id=e.task_id WHERE l.project=? AND e.state IN
                   ('failed','timed_out')""", (project_id,)).fetchone()[0]
            budget = conn.execute("SELECT * FROM v25_budgets WHERE project_id=?",
                                  (project_id,)).fetchone()
            spent = conn.execute("SELECT COALESCE(SUM(cost_micros),0) FROM v24_usage WHERE currency='CNY'"
                                 ).fetchone()[0] if project_id == PROJECT else 0
            return {"project_id": project_id, "name": project["name"],
                    "mode": project["mode"], "members": members,
                    "tasks_by_state": states,
                    "tasks_total": sum(states.values()),
                    "executions_total": executions,
                    "executions_failed": failed,
                    "budget": None if budget is None else {
                        "monthly_micros": budget["monthly_micros"],
                        "per_task_micros": budget["per_task_micros"],
                        "spent_micros": spent},
                    "attribution": "single-project execution: usage attributed to demo"}

    def cost_report(self, token, group="subject"):
        if group not in ("subject", "model", "source", "day", "month"):
            raise APIError(400, "INVALID_COST_GROUP")
        column = {"subject": "subject_id", "model": "model_id", "source": "source",
                  "day": "date(created_at,'unixepoch')",
                  "month": "strftime('%Y-%m',created_at,'unixepoch')"}[group]
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute(
                """SELECT %s AS bucket,currency,COUNT(*) AS calls,
                   SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                   SUM(cost_micros) AS cost_micros FROM v24_usage
                   GROUP BY bucket,currency ORDER BY bucket,currency""" % column).fetchall()
            currencies = {row["currency"] for row in rows}
            return {"group": group, "currency": next(iter(currencies), "CNY") if len(currencies) <= 1 else "MULTI",
                    "cost_source": "synthetic ledger (MOCK/estimated); never a bill",
                    "items": [dict(row) for row in rows]}

    def audit_export_csv(self, token, event_type=None, task_id=None, limit=AUDIT_EXPORT_MAX,
                         *, project=PROJECT, subject_id=None, q=None):
        """Export all matching records within the requested cap, from one snapshot."""
        import csv
        import io

        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", project)
            maximum = self._audit_limit(limit, default=AUDIT_EXPORT_MAX,
                                        maximum=AUDIT_EXPORT_MAX, strict=True)
            rows = []
            before = None
            while True:
                # One extra row distinguishes a full export from over-limit input.
                size = min(AUDIT_PAGE_SIZE, maximum + 1 - len(rows))
                page = self._audit_rows(conn, project, size=size, before=before,
                                        event_type=event_type, task_id=task_id,
                                        subject_id=subject_id, q=q)
                rows.extend(page)
                if len(rows) > maximum:
                    raise APIError(409, "AUDIT_EXPORT_LIMIT_EXCEEDED")
                if len(page) < size:
                    break
                before = page[-1]["id"]

        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(["event_id", "type", "task_id", "subject_id", "created_at", "payload"])
        for row in rows:
            writer.writerow([row["event_id"], row["type"], row["task_id"], row["subject_id"],
                             row["created_at"], json.dumps(json.loads(row["payload"]), sort_keys=True)])
        return buffer.getvalue().encode("utf-8"), "text/csv; charset=utf-8"

    def page_tasks(self, token, page=1, page_size=20, state=None):
        page, size = self._page_args(page, page_size)
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.read", PROJECT)
            sql = """SELECT l.* FROM v24_task_links l JOIN v23_workflows w
                     ON w.task_id=l.task_id WHERE l.project=?"""
            args = [PROJECT]
            if state:
                if state not in STATES:
                    raise APIError(400, "INVALID_STATE")
                sql += " AND w.state=?"
                args.append(state)
            total = conn.execute("SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = conn.execute(sql + " ORDER BY l.created_at DESC, l.task_id LIMIT ? OFFSET ?",
                                (*args, size, (page - 1) * size)).fetchall()
            return {"items": [self._task_view(conn, row) for row in rows], "page": page,
                    "page_size": size, "total": total}

    def _admin_page(self, token, sql, args, page, page_size, mapper, *, project=PROJECT):
        page, size = self._page_args(page, page_size)
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", project)
            total = conn.execute("SELECT COUNT(*) FROM (" + sql + ")", args).fetchone()[0]
            rows = conn.execute(sql + " LIMIT ? OFFSET ?",
                                (*args, size, (page - 1) * size)).fetchall()
            return {"items": [mapper(conn, row) for row in rows], "page": page,
                    "page_size": size, "total": total}

    def page_admin_tasks(self, token, page=1, page_size=20):
        return self._admin_page(
            token,
            """SELECT l.*, w.state AS workflow_state FROM v24_task_links l
               JOIN v23_workflows w ON w.task_id=l.task_id WHERE l.project=?
               ORDER BY l.created_at DESC, l.task_id""", [PROJECT], page, page_size,
            lambda conn, row: self._task_view(conn, row))

    def page_admin_executions(self, token, page=1, page_size=20):
        return self._admin_page(
            token,
            """SELECT e.*, l.project FROM v23_executions e
               JOIN v24_task_links l ON l.task_id=e.task_id WHERE l.project=? ORDER BY e.rowid DESC""",
            [PROJECT], page, page_size, lambda conn, row: self._execution_view(row))

    def page_admin_audit(self, token, page=1, page_size=20, *, project=PROJECT):
        with self.transaction():
            self._require(self._admin(token), "admin.read", project)
            return self._admin_page(token, "SELECT * FROM v24_events WHERE "
                                    + AUDIT_PROJECT + "=? ORDER BY id DESC", [project], page, page_size,
                                    lambda conn, row: self._event_view(row), project=project)

    def page_admin_outbox(self, token, page=1, page_size=20):
        return self._admin_page(
            token, "SELECT * FROM v24_outbox ORDER BY id DESC", [], page, page_size,
            lambda conn, row: self._outbox_view(row))

    @staticmethod
    def _execution_view(row):
        return {"attempt_id": row["id"], "task_id": row["task_id"],
                "agent_id": row["agent_id"], "phase": row["phase"],
                "cycle": row["cycle"], "attempt": row["attempt"],
                "state": row["state"], "started_at": row["started_at"],
                "deadline": row["deadline"], "finished_at": row["finished_at"],
                "error": row["error"]}

    @staticmethod
    def _event_view(row):
        return {"event_id": row["event_id"], "type": row["type"],
                "task_id": row["task_id"], "subject_id": row["subject_id"],
                "payload": json.loads(row["payload"]), "created_at": row["created_at"]}

    @staticmethod
    def _outbox_view(row):
        return {"notification_id": row["event_id"], "channel": row["channel"],
                "target": row["target"], "state": row["state"],
                "attempts": row["attempts"], "last_error": row["last_error"],
                "created_at": row["created_at"], "delivered_at": row["delivered_at"],
                "payload": json.loads(row["payload"])}

    # ------------------------------------------------- V2.5 projects/budgets
    def list_projects(self, token):
        with self.transaction() as conn:
            grants = self._admin(token)["project_grants"]
            projects = conn.execute("SELECT * FROM v25_projects ORDER BY created_at").fetchall()
            result = []
            for row in projects:
                if row["project_id"] not in grants:
                    continue
                members = [{"subject_id": m["subject_id"], "role": m["role"]}
                           for m in conn.execute(
                               "SELECT subject_id,role FROM v25_project_members "
                               "WHERE project_id=? ORDER BY role,subject_id",
                               (row["project_id"],))]
                result.append({"project_id": row["project_id"], "name": row["name"],
                               "mode": row["mode"], "description": row["description"],
                               "created_at": row["created_at"],
                               "updated_at": row["updated_at"], "members": members})
            return result

    def create_project(self, token, data):
        with self.transaction() as conn:
            subject = self._admin(token, "admin.write")
            if not isinstance(data, dict) or set(data) - {"project_id", "name", "description"}:
                raise APIError(400, "INVALID_PROJECT")
            project_id = data.get("project_id")
            name = data.get("name")
            description = data.get("description", "")
            pattern = re.compile(r"[a-z0-9][a-z0-9-]{1,31}")
            if (not isinstance(project_id, str) or not pattern.fullmatch(project_id)
                    or project_id == PROJECT
                    or not isinstance(name, str) or not 1 <= len(name.strip()) <= 80
                    or not isinstance(description, str) or len(description) > 300):
                raise APIError(400, "INVALID_PROJECT")
            for value in (name, description):
                if any(0xD800 <= ord(char) <= 0xDFFF for char in value):
                    raise APIError(400, "INVALID_PROJECT")
            if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?",
                            (project_id,)).fetchone() is not None:
                raise APIError(409, "PROJECT_EXISTS")
            now = self.clock()
            conn.execute("""INSERT INTO v25_projects(project_id,name,mode,description,
                         created_at,updated_at) VALUES(?,?,?,?,?,?)""",
                         (project_id, name.strip(), "active", description.strip(), now, now))
            conn.execute("""INSERT INTO v25_project_members(project_id,subject_id,role,
                         created_at) VALUES(?,?,?,?)""",
                         (project_id, subject["subject_id"], "owner", now))
            conn.execute("""INSERT INTO v25_budgets(project_id,monthly_micros,per_task_micros,
                         spent_micros,updated_at) VALUES(?,?,?,?,?)""",
                         (project_id, 0, 0, 0, now))
            self._set_project_grant(conn, subject["subject_id"], project_id, present=True)
            self._event(conn, "project.created", project=project_id, payload={"project_id": project_id})
        return self._project_view(token, project_id)

    def _project_view(self, token, project_id):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            if "admin.read" not in subject["scopes"] and "task.read" not in subject["scopes"]:
                raise APIError(403, "FORBIDDEN")
            if project_id not in subject["project_grants"]:
                raise APIError(404, "NOT_FOUND")
            row = conn.execute("SELECT * FROM v25_projects WHERE project_id=?",
                               (project_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            members = [{"subject_id": m["subject_id"], "role": m["role"]}
                       for m in conn.execute(
                           "SELECT subject_id,role FROM v25_project_members "
                           "WHERE project_id=? ORDER BY role,subject_id", (project_id,))]
        return {"project_id": row["project_id"], "name": row["name"],
                "mode": row["mode"], "description": row["description"],
                "created_at": row["created_at"], "updated_at": row["updated_at"],
                "members": members}

    def update_project(self, token, project_id, data):
        if not isinstance(data, dict) or not data or set(data) - {"name", "description", "mode"}:
            raise APIError(400, "INVALID_PROJECT")
        with self.transaction() as conn:
            subject = self._admin(token, "admin.write")
            self._require(subject, "admin.write", project_id)
            member = conn.execute(
                "SELECT role FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (project_id, subject["subject_id"]),
            ).fetchone()
            if member is None or member["role"] not in ("owner", "operator"):
                raise APIError(403, "FORBIDDEN")
            row = conn.execute("SELECT * FROM v25_projects WHERE project_id=?", (project_id,)).fetchone()
            if row is None:
                raise APIError(404, "NOT_FOUND")
            name = data.get("name", row["name"])
            description = data.get("description", row["description"])
            mode = data.get("mode", row["mode"])
            if (
                not isinstance(name, str)
                or not 1 <= len(name.strip()) <= 80
                or not isinstance(description, str)
                or len(description) > 300
                or mode not in ("active", "archived")
            ):
                raise APIError(400, "INVALID_PROJECT")
            now = self.clock()
            conn.execute(
                "UPDATE v25_projects SET name=?, description=?, mode=?, updated_at=? WHERE project_id=?",
                (name.strip(), description.strip(), mode, now, project_id),
            )
            self._event(
                conn,
                "project.updated",
                project=project_id,
                subject_id=subject["subject_id"],
                payload={"project_id": project_id, "name": name.strip(), "mode": mode},
            )
        return self._project_view(token, project_id)

    def _set_project_grant(self, conn, subject_id, project_id, *, present):
        row = conn.execute("SELECT project_grants FROM v24_subjects WHERE subject_id=?",
                           (subject_id,)).fetchone()
        grants = set(json.loads(row["project_grants"]))
        if present:
            grants.add(project_id)
        else:
            grants.discard(project_id)
        conn.execute("UPDATE v24_subjects SET project_grants=?,updated_at=? WHERE subject_id=?",
                     (json_text(sorted(grants)), self.clock(), subject_id))
        conn.execute("UPDATE v24_agent_profiles SET project_grants=?,updated_at=? WHERE subject_id=?",
                     (json_text(sorted(grants)), self.clock(), subject_id))

    def add_project_member(self, token, project_id, data):
        if not isinstance(data, dict) or set(data) != {"subject_id", "role"}:
            raise APIError(400, "INVALID_MEMBER")
        subject_id, role = data["subject_id"], data["role"]
        if (not isinstance(subject_id, str) or role not in
                ("owner", "operator", "member", "viewer")):
            raise APIError(400, "INVALID_MEMBER")
        with self.transaction() as conn:
            self._require(self._admin(token, "admin.write"), "admin.write", project_id)
            if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?",
                            (project_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            if conn.execute("SELECT 1 FROM v24_subjects WHERE subject_id=?",
                            (subject_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            last_owner = conn.execute(
                """SELECT COUNT(*)=1 AND MAX(subject_id)=? FROM v25_project_members
                    WHERE project_id=? AND role='owner'""", (subject_id, project_id)).fetchone()[0]
            if role != "owner" and last_owner:
                raise APIError(409, "LAST_OWNER")
            conn.execute("""INSERT INTO v25_project_members(project_id,subject_id,role,
                         created_at) VALUES(?,?,?,?) ON CONFLICT(project_id,subject_id)
                         DO UPDATE SET role=excluded.role""",
                         (project_id, subject_id, role, self.clock()))
            self._set_project_grant(conn, subject_id, project_id, present=True)
            self._event(conn, "project.member_set", project=project_id,
                        payload={"project_id": project_id, "subject_id": subject_id,
                                 "role": role})
        return self._project_view(token, project_id)

    def remove_project_member(self, token, project_id, subject_id):
        with self.transaction() as conn:
            self._require(self._admin(token, "admin.write"), "admin.write", project_id)
            if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?",
                            (project_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            owners = conn.execute(
                "SELECT COUNT(*) FROM v25_project_members WHERE project_id=? AND role='owner'",
                (project_id,)).fetchone()[0]
            target = conn.execute(
                "SELECT role FROM v25_project_members WHERE project_id=? AND subject_id=?",
                (project_id, subject_id)).fetchone()
            if target is None:
                raise APIError(404, "NOT_FOUND")
            if target["role"] == "owner" and owners <= 1:
                raise APIError(409, "LAST_OWNER")
            conn.execute("DELETE FROM v25_project_members WHERE project_id=? AND subject_id=?",
                         (project_id, subject_id))
            self._set_project_grant(conn, subject_id, project_id, present=False)
            self._event(conn, "project.member_removed", project=project_id,
                        payload={"project_id": project_id, "subject_id": subject_id})
        return self._project_view(token, project_id)

    def list_budgets(self, token):
        with self.transaction() as conn:
            grants = self._admin(token)["project_grants"]
            spent = conn.execute("SELECT COALESCE(SUM(cost_micros),0) FROM v24_usage WHERE currency='CNY'"
                                 ).fetchone()[0]
            rows = conn.execute(
                """SELECT b.*, p.name FROM v25_budgets b JOIN v25_projects p
                   ON p.project_id=b.project_id ORDER BY b.project_id""").fetchall()
            return [{"project_id": row["project_id"], "name": row["name"],
                     "monthly_micros": row["monthly_micros"],
                     "per_task_micros": row["per_task_micros"],
                     "spent_micros": spent if row["project_id"] == PROJECT else 0,
                     "monthly_remaining_micros": max(
                         0, row["monthly_micros"] - (spent if row["project_id"] == PROJECT else 0)),
                     "updated_at": row["updated_at"],
                     "attribution": "single-project execution: usage attributed to demo"}
                    for row in rows if row["project_id"] in grants]

    def set_budget(self, token, data):
        if not isinstance(data, dict) or set(data) - {"project_id", "monthly_micros",
                                                      "per_task_micros"}:
            raise APIError(400, "INVALID_BUDGET")
        project_id = data.get("project_id")
        monthly = data.get("monthly_micros", 0)
        per_task = data.get("per_task_micros", 0)
        if (not isinstance(project_id, str)
                or type(monthly) is not int or not 0 <= monthly <= 10 ** 12
                or type(per_task) is not int or not 0 <= per_task <= 10 ** 12):
            raise APIError(400, "INVALID_BUDGET")
        with self.transaction() as conn:
            self._require(self._admin(token, "admin.write"), "admin.write", project_id)
            if conn.execute("SELECT 1 FROM v25_projects WHERE project_id=?",
                            (project_id,)).fetchone() is None:
                raise APIError(404, "NOT_FOUND")
            conn.execute("""INSERT INTO v25_budgets(project_id,monthly_micros,
                         per_task_micros,spent_micros,updated_at) VALUES(?,?,?,?,?)
                         ON CONFLICT(project_id) DO UPDATE SET
                         monthly_micros=excluded.monthly_micros,
                         per_task_micros=excluded.per_task_micros,
                         updated_at=excluded.updated_at""",
                         (project_id, monthly, per_task, 0, self.clock()))
            self._event(conn, "budget.updated", project=project_id, payload={"project_id": project_id,
                                                          "monthly_micros": monthly,
                                                          "per_task_micros": per_task})
        return self.list_budgets(token)

    # ------------------------------------------------- V2.5 admin actions
    def admin_agent_status(self, token, agent_id, status):
        return self.set_agent_status(token, agent_id, status)

    def _manager(self):
        from .v24_models import ModelManager

        return ModelManager(self)

    def admin_model_status(self, token, model_id, status):
        return self._manager().set_model_status(token, model_id, status)

    def admin_model_priority(self, token, model_id, priority):
        return self._manager().set_model_priority(token, model_id, priority)

    def admin_cost(self, token):
        with self.transaction() as conn:
            self._require(self._admin(token), "admin.read", PROJECT)
            rows = conn.execute(
                """SELECT subject_id,model_id,source,currency,COUNT(*) AS calls,
                   SUM(input_tokens) AS input_tokens,SUM(output_tokens) AS output_tokens,
                   SUM(cost_micros) AS cost_micros FROM v24_usage
                   GROUP BY subject_id,model_id,source,currency ORDER BY cost_micros DESC""").fetchall()
            currencies = {row["currency"] for row in rows}
            return {"currency": next(iter(currencies), "CNY") if len(currencies) <= 1 else "MULTI", "cost_source": "MOCK/estimated only",
                    "items": [dict(row) for row in rows]}

    def admin_config(self, token):
        self._admin(token)
        return {"project": PROJECT, "state_root": str(self.store.root),
                "database": str(self.store.db_path),
                "limits": {"max_body_bytes": 4096, "page_limit": 100,
                           "lock_ttl_seconds": self.lock_ttl,
                           "lease_timeout_seconds": self.timeout,
                           "outbox_max_attempts": 3},
                "scopes": {key: sorted(value) for key, value in SCOPES.items()},
                "channels": {"qq": "MOCK", "bilibili": "MOCK"},
                "real_integrations": "BLOCKED (no credentials/authorization)",
                "models": "mock execution available; real providers not configured"}

    def health(self, token=None):
        with self.transaction() as conn:
            if token is not None:
                self._require(self._admin(token), "admin.read", PROJECT)
            checks = []
            try:
                integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            except Exception:
                integrity = "error"
            checks.append({"name": "sqlite_integrity", "ok": integrity == "ok",
                           "detail": integrity})
            schema = conn.execute("SELECT step,checksum FROM v24_migration").fetchall()
            checks.append({"name": "schema_0005", "ok": len(schema) == 1,
                           "detail": dict(schema[0]) if schema else None})
            backup_ok = True
            if schema:
                backup = conn.execute("SELECT backup_name,backup_sha256 FROM v24_migration"
                                      ).fetchone()
                backup_ok = (self.store.root / backup["backup_name"]).exists()
            checks.append({"name": "migration_backup", "ok": backup_ok})
            stale = conn.execute(
                "SELECT COUNT(*) FROM v231_leases WHERE state='leased' AND deadline<=?",
                (self.clock(),)).fetchone()[0]
            checks.append({"name": "expired_leases", "ok": stale == 0,
                           "detail": {"stale": stale}})
            dead = conn.execute("SELECT COUNT(*) FROM v24_outbox WHERE state='dead'"
                                ).fetchone()[0]
            checks.append({"name": "outbox_dead_letters", "ok": dead == 0,
                           "detail": {"dead": dead}})
            held = conn.execute("SELECT COUNT(*) FROM v24_workspace_locks WHERE state='held'"
                                ).fetchone()[0]
            checks.append({"name": "workspace_locks", "ok": True,
                           "detail": {"held": held}})
            status = "HEALTHY" if all(item["ok"] for item in checks) else "DEGRADED"
            self._health_metrics_cache = self.health_metrics()
            return {"status": status, "checks": checks, "mock_execution": True,
                    "real_channels": "BLOCKED",
                    "metrics": self._health_metrics_cache}

    # ------------------------------------------------------------ V2.5 metrics
    def health_metrics(self, token=None):
        with self.transaction() as conn:
            if token is not None:
                self._require(self._admin(token), "admin.read", PROJECT)
            failed_tasks = conn.execute(
                """SELECT COUNT(*) FROM v23_workflows w JOIN v24_task_links l ON l.task_id=w.task_id
                   WHERE l.project=? AND w.state='failed'""", (PROJECT,)).fetchone()[0]
            queued = conn.execute(
                """SELECT COUNT(*) FROM v23_workflows w JOIN v24_task_links l ON l.task_id=w.task_id
                   WHERE l.project=? AND w.state IN ('queued','rework','awaiting_review','awaiting_reassignment')""",
                (PROJECT,)).fetchone()[0]
            outbox = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v24_outbox GROUP BY state").fetchall())
            services = dict(conn.execute(
                "SELECT status,COUNT(*) FROM v26_services GROUP BY status").fetchall())
            alerts = conn.execute(
                "SELECT COUNT(*) FROM v26_alerts WHERE state='open'").fetchone()[0]
            messages = dict(conn.execute(
                "SELECT state,COUNT(*) FROM v26_messages GROUP BY state").fetchall())
        disk = None
        try:
            usage = shutil.disk_usage(str(self.store.root))
            disk = {"free_bytes": usage.free, "total_bytes": usage.total}
        except OSError:
            pass
        return {"uptime_seconds": round(_time_module.time() - getattr(
                    self, "started_at", _time_module.time()), 3),
                "failed_tasks": failed_tasks, "queue_backlog": queued,
                "outbox": outbox, "services": services, "open_alerts": alerts,
                "messages": messages, "disk": disk}

    # -------------------------------------------------------- relay support
    def admin_antigravity_dashboard(self, token, project_id=None):
        self._require(self._admin(token), "admin.read", project_id or PROJECT)
        if getattr(self, 'v40', None) is not None:
            return {'enabled': True, **self.v40.dashboard_snapshot(token, project_id=project_id)}
        return {
            'enabled': False,
            'agent': None,
            'v40_tasks': [],
            'pending_approvals': self.admin_approvals(token),
            'pending_reconciliations': [],
            'awaiting_review': [],
        }

    def admin_browser_dashboard(self, token, project_id=None):
        self._require(self._admin(token), "admin.read", project_id or PROJECT)
        if getattr(self, 'v40', None) is not None:
            return {'enabled': True, **self.v40.browser.overview_snapshot(token, project_id=project_id)}
        from .v40_browser import ClaudeCageAdapter, detect_installed_browsers
        return {
            'enabled': False,
            'browsers': detect_installed_browsers(),
            'profiles': [],
            'templates': [],
            'groups': [],
            'tags': [],
            'counts': {'total': 0, 'active': 0, 'archived': 0, 'running': 0, 'templates': 0},
            'claude_cage': ClaudeCageAdapter(self).detect(),
        }

    def admin_cage_dashboard(self, token, project_id=None):
        self._require(self._admin(token), "admin.read", project_id or PROJECT)
        if getattr(self, 'v40', None) is not None:
            return {
                'enabled': True,
                **self.v40.cage.capabilities(),
                'workspaces': self.v40.cage.list_workspaces(token, project_id=project_id),
            }
        from .v40_browser import ClaudeCageAdapter
        return {
            'enabled': False,
            **ClaudeCageAdapter(self).capabilities(),
            'workspaces': [],
        }

    def latest_attempt(self, token, task_id):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            self._require(subject, "task.read", PROJECT)
            self._owned_link(conn, task_id)
            row = conn.execute(
                "SELECT * FROM v231_leases WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (task_id,)).fetchone()
            return None if row is None else {"attempt_id": row["attempt_id"],
                                             "generation": row["generation"],
                                             "agent_id": row["agent_id"],
                                             "state": row["state"], "phase": row["phase"],
                                             "cycle": row["cycle"], "attempt": row["attempt"]}

    def reassign_task(self, token, task_id, target_agent, reason="RELAY"):
        with self.transaction() as conn:
            subject = self.authenticate(token)
            if subject["kind"] != "reviewer" and "handoff.write" not in subject["scopes"]:
                raise APIError(403, "FORBIDDEN")
            if PROJECT not in subject["project_grants"]:
                raise APIError(404, "NOT_FOUND")
            link = self._owned_link(conn, task_id)
            marker = ACTOR.set("subject:" + subject["subject_id"])
            try:
                return {**self.api.reassign(task_id, target_agent, reason),
                        "source_subject": link["source_subject"],
                        "channel": link["channel"], "priority": link["priority"]}
            finally:
                ACTOR.reset(marker)

    def submit_relay_task(self, token, envelope, idempotency_key):
        """Create a linked continuation task for a failed attempt (relay)."""
        with self.transaction():
            return self._submit_as(self.authenticate(token), {**envelope, "channel": "api"},
                                   idempotency_key, relay=True)


def hashlib_fingerprint(title, approval, scenario, task_type):
    from hashlib import sha256 as _sha256
    return _sha256(json_text([title, approval, scenario, task_type]).encode()).hexdigest()
