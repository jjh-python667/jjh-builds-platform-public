"""V2.4 persistent AI auto-relay on top of the SQLite task gateway.

This is the **real** (SQLite-persisted) relay stage. It does not keep any state
in memory: every handoff lives in ``v24_handoffs``, every workspace claim is
arbitrated by ``v24_workspace_locks`` and every transition is appended to
``v24_events`` (the table is append-only by trigger). The earlier
``core/v24_handoff.py`` in-memory mock is kept unchanged for the mock protocol
suite; this module wires the same handoff contract to the V2.4 gateway.

Responsibilities
----------------
* ``detect_candidates``: find tasks that need a relay and say why (writer
  unavailable, exhausted failure, unknown external effect, stalled lease).
* ``build_package``: assemble the 13-field handoff record from persisted state.
* ``offer``: persist an offer through ``PlatformV24.create_handoff`` so the
  single-writer workspace lock is enforced by the gateway, not duplicated here.
* ``accept``: the *target* subject decides; a ``failed`` task continues in a
  new linked task, an ``awaiting_reassignment`` task is reassigned, and a
  ``needs_reconciliation`` task is **blocked for a human** (never auto-run).
* ``reject`` / ``fallback``: try the next eligible executor in priority order
  and leave the task visibly blocked when no one is available.
* ``history`` / ``pending``: read-only views over the append-only trail.

Boundaries
----------
No network, no git commands, no production access and no real workspace: the
relay only reads/writes the synthetic demo database. ``modified_files`` is
therefore explicitly empty ("synthetic workspace") and package evidence comes
from persisted executions/events rather than from a real build.
"""
import json
import os
import re
from uuid import uuid4

from .service import APIError
from .v23_agents import json_text


PROJECT = "demo"
COMMIT = re.compile(r"[0-9a-f]{7,40}")

DEFAULT_SOURCE_SUBJECT = "grokbot"       # task.submit + task.read
DEFAULT_RELAY_SUBJECT = "codex"          # handoff.write

#: Terminal errors for which a linked continuation task is legitimate.
CONTINUATION_ERRORS = frozenset({
    "REVIEW_REJECTED",
    "SUBSTITUTE_FAILED",
    "MOCK_FAILURE",
    "ADAPTER_ERROR",
    "EXECUTION_TIMEOUT",
    "EXECUTION_INTERRUPTED",
})

#: Relay reason codes derived from the persisted task state.
STATE_REASONS = {
    "awaiting_reassignment": "agent_unavailable",
    "failed": "failure_continuation",
    "needs_reconciliation": "reconciliation_required",
    "running": "stalled_lease",
}
FALLBACK_REASON = "manual_relay"

#: The documented 13-field handoff record (see V2.4-AI-Handoff-Protocol.md).
PACKAGE_FIELDS = (
    "task_id",
    "project_id",
    "source_agent",
    "target_agent",
    "handoff_reason",
    "current_commit",
    "current_attempt_id",
    "completed_work",
    "pending_work",
    "modified_files",
    "test_results",
    "restrictions",
    "created_at",
)

RESTRICTIONS = (
    "no network access",
    "no git commit, push, merge, reset or clean",
    "no production access",
    "single workspace writer enforced by v24_workspace_locks",
    "append-only v24_events history; never delete evidence",
    "receiver must be a different, authorized subject",
)

TERMINAL_NON_RELAYABLE = frozenset({"succeeded", "cancelled"})
RELAYABLE_STATES = frozenset({"awaiting_reassignment", "needs_reconciliation",
                              "failed", "running"})


class RelayService:
    """Persistent relay/detection service; one instance may serve many tasks."""

    def __init__(self, platform, tokens=None, source_subject=DEFAULT_SOURCE_SUBJECT,
                 relay_subject=DEFAULT_RELAY_SUBJECT, clock=None, project=PROJECT):
        self.gw = platform
        self.project = project
        self.source_subject = source_subject
        self.relay_subject = relay_subject
        self._clock = clock if clock is not None else platform.clock
        self.tokens = {}
        self.tokens.update(getattr(platform, "credentials", {}) or {})
        self.tokens.update(tokens or {})

    # ------------------------------------------------------------- internals
    def _now(self):
        return float(self._clock())

    def _token(self, subject):
        token = self.tokens.get(subject)
        if not isinstance(token, str) or not token:
            raise RuntimeError("RELAY_TOKEN_MISSING:" + str(subject))
        return token

    def _event(self, type_, *, task_id=None, subject_id=None, payload=None):
        """Append one relay event (v24_events is append-only via trigger)."""
        event_id = "evt_" + uuid4().hex
        with self.gw.transaction() as conn:
            conn.execute(
                """INSERT INTO v24_events(event_id,project,task_id,subject_id,type,payload,
                   created_at) VALUES(?,?,?,?,?,?,?)""",
                (event_id, self.project, task_id, subject_id, type_,
                 json_text(payload or {}), self._now()))
        return event_id

    def _task_events(self, task_id):
        with self.gw.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM v24_events WHERE task_id=? ORDER BY id", (task_id,)).fetchall()
        return [{"event_id": row["event_id"], "type": row["type"],
                 "subject_id": row["subject_id"], "payload": json.loads(row["payload"]),
                 "created_at": row["created_at"]} for row in rows]

    def _handoff(self, handoff_id):
        with self.gw.transaction() as conn:
            return self.gw.handoff_view(conn, handoff_id)

    def _set_state(self, handoff_id, state):
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v24_handoffs SET state=? WHERE handoff_id=?",
                         (state, handoff_id))

    def _merge_detail(self, handoff_id, extra):
        handoff = self._handoff(handoff_id)
        detail = dict(handoff["detail"] or {})
        current = detail.get("relay")
        relay = dict(current) if isinstance(current, dict) else {}
        relay.update(extra)
        detail["relay"] = relay
        with self.gw.transaction() as conn:
            conn.execute("UPDATE v24_handoffs SET detail=? WHERE handoff_id=?",
                         (json_text(detail), handoff_id))
        return detail

    def _workflow_row(self, task_id):
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v23_workflows WHERE task_id=?",
                               (task_id,)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        return dict(row)

    def _lease(self, task_id):
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v231_leases WHERE task_id=? "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1", (task_id,)).fetchone()
        return None if row is None else dict(row)

    def _subject_for_agent(self, agent_id):
        if not agent_id:
            return None
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT subject_id FROM v24_agent_profiles WHERE agent_id=?",
                               (agent_id,)).fetchone()
        return row["subject_id"] if row is not None else agent_id

    def _agent_for_subject(self, subject_id):
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v24_agent_profiles WHERE subject_id=?",
                               (subject_id,)).fetchone()
        if row is None:
            raise APIError(403, "NOT_AN_EXECUTOR")
        return row

    def _subject_row(self, subject_id):
        if not isinstance(subject_id, str) or not subject_id:
            raise APIError(400, "INVALID_HANDOFF")
        with self.gw.transaction() as conn:
            return conn.execute("SELECT * FROM v24_subjects WHERE subject_id=?",
                                (subject_id,)).fetchone()

    def _validate_target(self, subject_id):
        row = self._subject_row(subject_id)
        if row is None:
            raise APIError(404, "NOT_FOUND")
        if row["status"] != "active":
            raise APIError(403, "TARGET_UNAVAILABLE")
        if self.project not in json.loads(row["project_grants"]):
            raise APIError(403, "TARGET_NOT_ELIGIBLE")
        candidates = self.gw.executor_candidates(self.project, "python.write")
        if subject_id not in {item["subject_id"] for item in candidates}:
            raise APIError(403, "TARGET_NOT_ELIGIBLE")
        return subject_id

    # ------------------------------------------------------------- detection
    def detect_candidates(self, project=PROJECT):
        """Return structured relay candidates ordered by task creation time."""
        project = project or self.project
        if project != self.project:
            raise APIError(404, "NOT_FOUND")
        token = self._token(self.source_subject)
        candidates = []
        for task in self.gw.list_tasks(token, limit=100):
            candidate = self._candidate(task, token)
            if candidate is not None:
                candidates.append(candidate)
        candidates.sort(key=lambda item: (item["created_at"], item["task_id"]))
        return candidates

    def _candidate(self, task, token):
        state = task["state"]
        if state not in RELAYABLE_STATES:
            return None
        task_id = task["task_id"]
        lease = self._lease(task_id)
        workflow = self._workflow_row(task_id)
        now = self._now()
        error = None
        reason = STATE_REASONS[state]
        action = "reassign"
        requires_approval = False
        eligible = True
        blocked_for = None
        if state == "failed":
            detail = self.gw.get_task(token, task_id)
            error = detail["error"]
            if error not in CONTINUATION_ERRORS:
                return None
            action = "continue"
        elif state == "needs_reconciliation":
            action = "blocked"
            requires_approval = True
            eligible = False
        elif state == "running":
            if lease is None:
                return None
            stalled = (lease["state"] in ("timed_out", "interrupted")
                       or (lease["state"] == "leased" and lease["deadline"] <= now))
            if not stalled:
                return None
            action = "recover"
            requires_approval = True
            eligible = False
            blocked_for = int(max(0.0, now - lease["deadline"]))
        return {
            "task_id": task_id,
            "project": self.project,
            "state": state,
            "reason": reason,
            "action": action,
            "requires_approval": requires_approval,
            "eligible": eligible,
            "error": error,
            "writer_agent_id": workflow["writer_id"],
            "source_subject": self._subject_for_agent(workflow["writer_id"]),
            "latest_attempt_id": lease["attempt_id"] if lease is not None else None,
            "lease_state": lease["state"] if lease is not None else None,
            "lease_deadline": lease["deadline"] if lease is not None else None,
            "blocked_for_seconds": blocked_for,
            "created_at": task["created_at"],
        }

    # --------------------------------------------------------------- package
    def build_package(self, task_id, to_subject=None, reason=None):
        """Assemble the deterministic 13-field handoff record from persisted state."""
        token = self._token(self.source_subject)
        detail = self.gw.get_task(token, task_id)
        workflow = self._workflow_row(task_id)
        lease = self._lease(task_id)
        state = detail["state"]
        source_agent = self._subject_for_agent(workflow["writer_id"]) or "unassigned"
        target = None
        if to_subject is not None:
            row = self._subject_row(to_subject)
            if row is None:
                raise APIError(404, "NOT_FOUND")
            target = to_subject
        package = {
            "task_id": task_id,
            "project_id": self.project,
            "source_agent": source_agent,
            "target_agent": target,
            "handoff_reason": str(reason or STATE_REASONS.get(state, FALLBACK_REASON)),
            "current_commit": self._commit(),
            "current_attempt_id": lease["attempt_id"] if lease is not None else None,
            "completed_work": self._completed_work(detail),
            "pending_work": self._pending_work(state, lease),
            "modified_files": [],
            "test_results": self._test_results(task_id, detail, lease),
            "restrictions": list(RESTRICTIONS),
            "created_at": int(self._now()),
        }
        return {key: package[key] for key in PACKAGE_FIELDS}

    def _commit(self):
        value = os.environ.get("JJH_V24_COMMIT")
        if isinstance(value, str) and COMMIT.fullmatch(value):
            return value
        return None

    @staticmethod
    def _completed_work(detail):
        completed = []
        for execution in detail["executions"]:
            if execution["state"] == "succeeded":
                completed.append("phase %s cycle %s attempt %s succeeded"
                                 % (execution["phase"], execution["cycle"],
                                    execution["attempt"]))
            elif execution["state"] == "changes_requested":
                completed.append("phase %s cycle %s attempt %s completed with changes requested"
                                 % (execution["phase"], execution["cycle"],
                                    execution["attempt"]))
        return completed

    @staticmethod
    def _pending_work(state, lease):
        attempt = lease["attempt_id"] if lease is not None else "none"
        phase = lease["phase"] if lease is not None else "write"
        if state == "awaiting_reassignment":
            return ["resume the blocked %s phase with an eligible online writer" % phase,
                    "finish the task and hand it back for independent review"]
        if state == "failed":
            return ["open the linked continuation task and complete the remaining work",
                    "verify the continuation result against the original acceptance"]
        if state == "needs_reconciliation":
            return ["human reconciliation of the unconfirmed external effect",
                    "resume only after the reconciliation decision is recorded"]
        if state == "running":
            return ["recover the expired lease of attempt %s" % attempt,
                    "resume the %s phase after recovery" % phase]
        return ["manual triage of task state %s" % state]

    @staticmethod
    def _test_results(task_id, detail, lease):
        passed = sum(1 for item in detail["executions"] if item["state"] == "succeeded")
        evidence = ["task:" + task_id]
        if lease is not None:
            evidence.append("attempt:" + lease["attempt_id"])
        evidence.append("events:%s" % len(detail["audit"]))
        return {"command": "mock:v24-task-evidence (synthetic, no real workspace commands)",
                "passed": passed, "failed": 0, "evidence_ids": evidence}

    def _platform_package(self, package, to_subject, reason):
        return {
            "task_id": package["task_id"],
            "to_subject": to_subject,
            "reason": str(reason or package["handoff_reason"])[:200],
            "current_commit": package["current_commit"],
            "current_attempt_id": package["current_attempt_id"],
            "completed_work": package["completed_work"],
            "pending_work": package["pending_work"],
            "modified_files": package["modified_files"],
            "test_results": package["test_results"],
            "restrictions": package["restrictions"],
            "detail": {"relay": True, "synthetic_workspace": True,
                       "handoff_reason": package["handoff_reason"],
                       "package_fields": list(PACKAGE_FIELDS)},
        }

    # ----------------------------------------------------------------- offer
    def offer(self, task_id, to_subject, reason=None):
        """Persist a relay offer; the gateway enforces the workspace write lock."""
        with self.gw.transaction():
            token = self._token(self.source_subject)
            detail = self.gw.get_task(token, task_id)
            if detail["state"] in TERMINAL_NON_RELAYABLE:
                raise APIError(409, "TASK_NOT_RELAYABLE")
            to_subject = self._validate_target(to_subject)
            if to_subject == self.relay_subject:
                raise APIError(409, "SELF_HANDOFF_DENIED")
            workflow = self._workflow_row(task_id)
            source_subject = self._subject_for_agent(workflow["writer_id"])
            if source_subject and source_subject == to_subject:
                raise APIError(409, "SELF_HANDOFF_DENIED")
            existing = [item for item in self.gw.list_handoffs(token, task_id)
                        if item["state"] == "offered"]
            for item in existing:
                if item["to_subject"] == to_subject:
                    return item
            if existing:
                raise APIError(409, "HANDOFF_ALREADY_OFFERED")
            package = self.build_package(task_id, to_subject=to_subject, reason=reason)
            handoff = self.gw.create_handoff(
                self._token(self.relay_subject),
                self._platform_package(package, to_subject, reason))
            self._event("relay.offered", task_id=task_id, subject_id=self.relay_subject,
                        payload={"handoff_id": handoff["handoff_id"],
                                 "to_subject": to_subject,
                                 "handoff_reason": package["handoff_reason"]})
            return handoff

    def _offer_next(self, task_id, exclude, reason, supersede=None):
        """Try eligible executors in priority order; return (handoff_or_None, tried)."""
        excluded = set(exclude) | {self.relay_subject}
        workflow = self._workflow_row(task_id)
        source_subject = self._subject_for_agent(workflow["writer_id"])
        if source_subject:
            excluded.add(source_subject)
        if supersede is not None:
            self._set_state(supersede, "superseded")
            self._event("relay.superseded", task_id=task_id,
                        subject_id=self.relay_subject,
                        payload={"handoff_id": supersede,
                                 "reason": "RELAY_FALLBACK"})
        tried = []
        candidates = self.gw.executor_candidates(
            self.project, "python.write", exclude=tuple(sorted(excluded)))
        for candidate in candidates:
            subject_id = candidate["subject_id"]
            try:
                return self.offer(task_id, subject_id, reason=reason), tried
            except APIError as error:
                tried.append(subject_id + ":" + error.code)
                if error.status == 409 and error.code == "WORKSPACE_LOCKED":
                    return None, tried
        return None, tried

    # ---------------------------------------------------------------- accept
    def accept(self, handoff_id, token):
        """Resolve an offer and its task atomically, with a stable retry receipt."""
        try:
            with self.gw.transaction():
                subject = self.gw.authenticate(token)
                self.gw._require(subject, "handoff.write", self.project)
                handoff = self._handoff(handoff_id)
                if handoff["project"] != self.project:
                    raise APIError(404, "NOT_FOUND")
                if handoff["to_subject"] != subject["subject_id"]:
                    raise APIError(403, "FORBIDDEN")
                detail = self.gw.get_task(token, handoff["task_id"])
                if handoff["state"] == "accepted":
                    receipt = handoff["detail"].get("relay")
                    if not isinstance(receipt, dict) or receipt.get("action") not in ("reassigned", "continued"):
                        raise APIError(409, "RELAY_RECEIPT_MISSING")
                    action = receipt["action"]
                    continuation_id = receipt.get("continuation_task_id")
                    return {"handoff": handoff, "action": action, "task": detail,
                            "continuation_task_id": continuation_id,
                            "continuation_task": self.gw.get_task(token, continuation_id) if continuation_id else None,
                            "continuation_created": False, "replayed": True}
                if handoff["state"] != "offered":
                    raise APIError(409, "HANDOFF_NOT_OFFERED")
                if detail["state"] == "awaiting_reassignment":
                    return self._accept_reassignment(handoff, token, detail)
                if detail["state"] == "failed":
                    try:
                        self._validate_target(subject["subject_id"])
                    except APIError:
                        raise APIError(409, "TARGET_AGENT_INELIGIBLE") from None
                    return self._accept_continuation(handoff, token, detail)
                if detail["state"] in ("needs_reconciliation", "running"):
                    reason = ("NEEDS_RECONCILIATION" if detail["state"] == "needs_reconciliation"
                              else "LEASE_RECOVERY_REQUIRED")
                    self._block_accept(handoff, subject, reason, detail)
                else:
                    raise APIError(409, "TASK_NOT_RELAYABLE")
        except APIError as error:
            if error.code == "TARGET_AGENT_INELIGIBLE":
                with self.gw.transaction():
                    current = self._handoff(handoff_id)
                    if current["state"] == "offered":
                        self._merge_detail(handoff_id, {"blocked_reason": "TARGET_AGENT_INELIGIBLE"})
                        self._event("relay.accept_failed", task_id=current["task_id"],
                                    subject_id=current["to_subject"],
                                    payload={"handoff_id": handoff_id, "error": error.code})
            raise
        raise APIError(409, "RELAY_REQUIRES_HUMAN")

    def _block_accept(self, handoff, subject, reason_code, detail):
        """A state that must be resolved by a human before any relay continues."""
        handoff_id = handoff["handoff_id"]
        self._merge_detail(handoff_id, {"blocked_reason": reason_code,
                                        "requires_human": True})
        self._event("relay.blocked", task_id=handoff["task_id"],
                    subject_id=subject["subject_id"],
                    payload={"handoff_id": handoff_id, "reason": reason_code,
                             "requires_human": True, "task_state": detail["state"]})

    def _accept_reassignment(self, handoff, token, detail):
        task_id = handoff["task_id"]
        agent = self._agent_for_subject(handoff["to_subject"])
        task = self.gw.reassign_task(token, task_id, agent["agent_id"], "RELAY")
        decided = self.gw.decide_handoff(token, handoff["handoff_id"], True, "RELAY", relay=True)
        self._merge_detail(handoff["handoff_id"],
                           {"action": "reassigned", "target_agent": agent["agent_id"],
                            "resume_state": task["state"], "accepted_at": self._now()})
        self._event("relay.accepted", task_id=task_id,
                    subject_id=handoff["to_subject"],
                    payload={"handoff_id": handoff["handoff_id"],
                             "action": "reassigned", "target_agent": agent["agent_id"],
                             "resume_state": task["state"]})
        return {"handoff": decided, "action": "reassigned", "task": task,
                "continuation_task_id": None, "continuation_task": None,
                "continuation_created": False}

    def _accept_continuation(self, handoff, token, detail):
        task_id = handoff["task_id"]
        continuation, created = self._continue_task(handoff, detail)
        # ``submit_task`` returns (task, replay): replay is True when the derived
        # idempotency key already existed, i.e. the continuation was reused.
        decided = self.gw.decide_handoff(token, handoff["handoff_id"], True,
                                         "RELAY_CONTINUATION", relay=True)
        self._merge_detail(handoff["handoff_id"],
                           {"action": "continued",
                            "continuation_task_id": continuation["task_id"],
                            "source_error": detail["error"],
                            "accepted_at": self._now()})
        self._event("relay.continued", task_id=task_id,
                    subject_id=handoff["to_subject"],
                    payload={"handoff_id": handoff["handoff_id"],
                             "continuation_task_id": continuation["task_id"],
                             "continuation_reused": not created,
                             "source_error": detail["error"]})
        return {"handoff": decided, "action": "continued", "task": detail,
                "continuation_task_id": continuation["task_id"],
                "continuation_task": continuation,
                "continuation_created": created}

    def _continue_task(self, handoff, detail):
        """Create a linked continuation task; idempotent per handoff_id."""
        token = self._token(self.source_subject)
        handoff_id = handoff["handoff_id"]
        title = ("Relay continuation: " + str(detail["title"]))[:120].strip()
        if not title:
            title = "Relay continuation"
        envelope = {
            "project": self.project,
            "title": title,
            "task_type": "python",
            "approval_required": False,
            "scenario": "standard",
            "priority": int(detail.get("priority", 50)),
            "channel": "api",
            "goal": ("Continuation of task %s after handoff %s (source error %s)."
                     % (detail["task_id"], handoff_id, detail["error"]))[:500],
        }
        continuation, replayed = self.gw.submit_relay_task(
            token, envelope, "relay-" + handoff_id)
        return continuation, not replayed

    # ---------------------------------------------------------------- reject
    def reject(self, handoff_id, token, reason="RELAY_REJECTED"):
        """Target rejects an offer; relay immediately tries the next candidate."""
        with self.gw.transaction():
            subject = self.gw.authenticate(token)
            handoff = self._handoff(handoff_id)
            if handoff["state"] != "offered":
                raise APIError(409, "HANDOFF_NOT_OFFERED")
            if handoff["to_subject"] != subject["subject_id"]:
                raise APIError(403, "FORBIDDEN")
            decided = self.gw.decide_handoff(token, handoff_id, False, str(reason)[:200], relay=True)
            self._event("relay.rejected", task_id=handoff["task_id"],
                        subject_id=subject["subject_id"],
                        payload={"handoff_id": handoff_id, "reason": str(reason)[:200]})
            next_handoff, tried = self._offer_next(
                handoff["task_id"], {handoff["to_subject"]}, "RELAY_FALLBACK")
            tried = [handoff["to_subject"] + ":REJECTED"] + tried
            if next_handoff is None:
                self._block(handoff_id, "NO_RELAY_TARGET", tried)
                return {"handoff": self._handoff(handoff_id), "next_handoff": None,
                        "blocked": True, "candidates_tried": tried}
            self._event("relay.fallback_offered", task_id=handoff["task_id"],
                        subject_id=self.relay_subject,
                        payload={"rejected_handoff_id": handoff_id,
                                 "next_handoff_id": next_handoff["handoff_id"],
                                 "next_subject": next_handoff["to_subject"],
                                 "candidates_tried": tried})
            return {"handoff": decided, "next_handoff": next_handoff,
                    "blocked": False, "candidates_tried": tried}

    def _block(self, handoff_id, reason, tried=None):
        handoff = self._handoff(handoff_id)
        previous = handoff["state"]
        self._merge_detail(handoff_id, {"blocked_reason": reason,
                                        "blocked_from_state": previous,
                                        "candidates_tried": list(tried or [])})
        self._set_state(handoff_id, "blocked")
        self._event("relay.blocked", task_id=handoff["task_id"],
                    subject_id=self.relay_subject,
                    payload={"handoff_id": handoff_id, "reason": reason,
                             "previous_state": previous,
                             "candidates_tried": list(tried or [])})
        return self._handoff(handoff_id)

    # -------------------------------------------------------------- fallback
    def fallback(self, handoff_id, exclude=()):
        """Re-offer to the next ordered candidate without deleting history."""
        with self.gw.transaction():
            handoff = self._handoff(handoff_id)
            if handoff["state"] == "accepted":
                raise APIError(409, "HANDOFF_ALREADY_ACCEPTED")
            if handoff["state"] == "superseded":
                raise APIError(409, "HANDOFF_SUPERSEDED")
            detail = self.gw.get_task(self._token(self.source_subject), handoff["task_id"])
            if detail["state"] in TERMINAL_NON_RELAYABLE:
                raise APIError(409, "TASK_NOT_RELAYABLE")
            excluded = set(exclude) | {handoff["to_subject"]}
            supersede = handoff_id if handoff["state"] == "offered" else None
            next_handoff, tried = self._offer_next(
                handoff["task_id"], excluded, "RELAY_FALLBACK", supersede=supersede)
            if next_handoff is None:
                self._block(handoff_id, "NO_RELAY_TARGET", tried)
                return {"handoff": self._handoff(handoff_id), "next_handoff": None,
                        "blocked": True, "candidates_tried": tried}
            self._event("relay.fallback_offered", task_id=handoff["task_id"],
                        subject_id=self.relay_subject,
                        payload={"source_handoff_id": handoff_id,
                                 "next_handoff_id": next_handoff["handoff_id"],
                                 "next_subject": next_handoff["to_subject"],
                                 "candidates_tried": tried})
            return {"handoff": self._handoff(handoff_id), "next_handoff": next_handoff,
                    "blocked": False, "candidates_tried": tried}

    # ----------------------------------------------------------------- views
    def history(self, task_id):
        """Chronological, append-only view of relay/handoff/task events."""
        token = self._token(self.source_subject)
        detail = self.gw.get_task(token, task_id)
        return {"task_id": task_id, "project": self.project, "state": detail["state"],
                "error": detail["error"],
                "events": self._task_events(task_id),
                "handoffs": self.gw.list_handoffs(token, task_id),
                "append_only": True}

    def pending(self):
        """Relay work that is not covered by an open offer yet."""
        token = self._token(self.source_subject)
        offered = [item for item in self.gw.list_handoffs(token)
                   if item["state"] == "offered"]
        offered_tasks = {item["task_id"] for item in offered}
        candidates = self.detect_candidates()
        return {"project": self.project,
                "candidates": candidates,
                "offered": offered,
                "needs_offer": [item for item in candidates
                                if item["task_id"] not in offered_tasks],
                "requires_human": [item for item in candidates
                                   if item["requires_approval"]]}