"""V2.4 AI engineering handoff protocol (offline mock, synthetic data only).

This is the isolated mock of the engineering relay described in the V2.4
takeover brief: Codex runs out of quota, DeepSeek takes over the same task,
and ChatGPT performs the independent review.  Every rule stays local and
pure: no network access, no subprocess and no git command is executed, and
the only state kept is the in-memory mock state returned by `snapshot()`.

Public surface:
    HandoffRecord        the 13-field handoff record with strict validation
    HandoffError         machine-readable failure carrying reason codes
    MockWorkspaceLock    one writer per (workspace, module)
    HandoffAuditLog      append-only audit trail with evidence ids
    HandoffService       checks, saved state, verification, reassignment
    MockAgentRegistry    synthetic registry used by the demo
    build_demo/main      ``py -3 -m core.v24_handoff --demo``
"""

import argparse
import copy
import dataclasses
import hashlib
import json
import re
import sys
import threading
import time as _time
import uuid
from typing import Mapping, Optional, Tuple


RECORD_FIELDS = (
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

HANDOFF_REASONS = (
    "quota_exhausted",
    "agent_unavailable",
    "capability_gap",
    "planned_rotation",
    "review_takeover",
)

AGENT_STATES = ("online", "offline", "quota_exhausted", "busy")

ATTEMPT_STATES = (
    "pending_acceptance",
    "accepted",
    "completed",
    "rejected",
    "failed",
)

HANDOFF_STATES = (
    "pending_acceptance",
    "accepted",
    "completed",
    "failed_retryable",
    "blocked_waiting",
    "closed",
)

CHECK_NAMES = (
    "record",
    "source",
    "test_evidence",
    "target",
    "workspace_ownership",
    "duplicate_development",
    "baseline",
    "attempt_chain",
)

WAITING_REASONS = ("TARGET_OFFLINE", "TARGET_QUOTA_EXHAUSTED", "TARGET_BUSY")

WAITING_TARGET_STATES = {
    "offline": "TARGET_OFFLINE",
    "quota_exhausted": "TARGET_QUOTA_EXHAUSTED",
    "busy": "TARGET_BUSY",
}

RECEIVER_REJECT_REASONS = (
    "TARGET_UNKNOWN",
    "TARGET_DISABLED",
    "RECEIVER_UNAVAILABLE",
    "PROJECT_GRANT_MISSING",
    "CAPABILITY_MISMATCH",
    "BASELINE_MISSING",
    "BASELINE_MISMATCH",
    "OVERLAPPING_MODIFIED_FILES",
    "WORKSPACE_LOCK_DENIED",
    "EVIDENCE_INSUFFICIENT",
)

RETRYABLE_REJECT_REASONS = (
    "RECEIVER_UNAVAILABLE",
    "WORKSPACE_LOCK_DENIED",
    "BASELINE_MISSING",
)

TAKEOVER_FAILURE_REASONS = (
    "EXECUTION_TIMEOUT",
    "TEST_FAILURE",
    "AGENT_CRASH",
    "CAPABILITY_GAP",
    "WORKSPACE_CONFLICT",
)

AUDIT_EVENTS = (
    "handoff.requested",
    "handoff.blocked",
    "handoff.check_failed",
    "handoff.accepted",
    "handoff.rejected",
    "handoff.completed",
    "handoff.takeover_failed",
    "handoff.reassigned",
    "handoff.closed",
)

COMMIT_PATTERN = re.compile(r"^[0-9a-f]{7,40}$")
ATTEMPT_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
FILE_PATTERN = re.compile(r"^[A-Za-z0-9._\-/]+$")

_TEXT_FIELDS = (
    "task_id",
    "project_id",
    "source_agent",
    "target_agent",
    "handoff_reason",
    "current_commit",
    "current_attempt_id",
)


class HandoffError(Exception):
    """Machine-readable handoff failure; `reasons` carries stable codes."""

    def __init__(self, code, reasons=(), detail=None):
        self.code = code
        self.reasons = tuple(reasons)
        self.detail = detail
        message = code if detail is None else code + ": " + detail
        super().__init__(message)


def _is_sequence(value):
    return isinstance(value, (list, tuple))


def _nonempty_strings(value):
    return (_is_sequence(value)
            and all(isinstance(item, str) and item and item == item.strip()
                    for item in value))


def _is_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_relative_file(value):
    if not isinstance(value, str) or not value or value != value.strip():
        return False
    if not FILE_PATTERN.fullmatch(value):
        return False
    if value.startswith("/") or "\\" in value or ":" in value:
        return False
    return ".." not in value.split("/")


@dataclasses.dataclass(frozen=True)
class HandoffRecord:
    """Exactly the takeover-brief section 6 handoff record fields."""

    task_id: str
    project_id: str
    source_agent: str
    target_agent: str
    handoff_reason: str
    current_commit: str
    current_attempt_id: str
    completed_work: Tuple[str, ...]
    pending_work: Tuple[str, ...]
    modified_files: Tuple[str, ...]
    test_results: Mapping
    restrictions: Tuple[str, ...]
    created_at: int

    def __post_init__(self):
        errors = []
        for name in _TEXT_FIELDS:
            value = getattr(self, name)
            if not isinstance(value, str) or not value or value != value.strip():
                errors.append(name + " must be a non-empty stripped string")
        if isinstance(self.handoff_reason, str) and self.handoff_reason not in HANDOFF_REASONS:
            errors.append("handoff_reason must be one of " + ", ".join(HANDOFF_REASONS))
        if isinstance(self.current_commit, str) and not COMMIT_PATTERN.fullmatch(self.current_commit):
            errors.append("current_commit must be a 7-40 character lowercase hex commit id")
        if isinstance(self.current_attempt_id, str) and not ATTEMPT_PATTERN.fullmatch(
                self.current_attempt_id):
            errors.append("current_attempt_id must match " + ATTEMPT_PATTERN.pattern)
        if (isinstance(self.source_agent, str) and isinstance(self.target_agent, str)
                and self.source_agent == self.target_agent):
            errors.append("target_agent must differ from source_agent")
        if not _is_int(self.created_at) or self.created_at < 0:
            errors.append("created_at must be a non-negative integer epoch second")

        for name in ("completed_work", "pending_work", "restrictions"):
            if not _nonempty_strings(getattr(self, name)):
                errors.append(name + " must be a sequence of non-empty stripped strings")
        if _nonempty_strings(self.pending_work) and not self.pending_work:
            errors.append("pending_work must not be empty")

        if not _nonempty_strings(self.modified_files):
            errors.append("modified_files must be a sequence of non-empty stripped strings")
        else:
            for path in self.modified_files:
                if not _valid_relative_file(path):
                    errors.append("modified_files entry is not a clean relative path: " + repr(path))

        normalized_results = None
        results = self.test_results
        if not isinstance(results, Mapping):
            errors.append("test_results must be a mapping")
        else:
            expected = {"command", "passed", "failed", "evidence_ids"}
            if set(results) != expected:
                errors.append("test_results must contain exactly command, passed, failed, evidence_ids")
            else:
                command = results["command"]
                if not isinstance(command, str) or not command or command != command.strip():
                    errors.append("test_results.command must be a non-empty stripped string")
                for name in ("passed", "failed"):
                    if not _is_int(results[name]) or results[name] < 0:
                        errors.append("test_results." + name + " must be a non-negative integer")
                if not _nonempty_strings(results["evidence_ids"]):
                    errors.append("test_results.evidence_ids must be a sequence of non-empty strings")
                normalized_results = {
                    "command": command,
                    "passed": results["passed"],
                    "failed": results["failed"],
                    "evidence_ids": tuple(results["evidence_ids"])
                    if _is_sequence(results["evidence_ids"]) else results["evidence_ids"],
                }

        if errors:
            raise HandoffError("INVALID_HANDOFF_RECORD", tuple(errors),
                               detail="; ".join(errors))

        for name in ("completed_work", "pending_work", "modified_files", "restrictions"):
            object.__setattr__(self, name, tuple(getattr(self, name)))
        object.__setattr__(self, "test_results", dict(normalized_results))

    @classmethod
    def from_mapping(cls, data):
        """Build a record from exactly the 13 contract fields."""
        if not isinstance(data, Mapping):
            raise HandoffError("INVALID_HANDOFF_RECORD", ("record must be a mapping",),
                               detail="record must be a mapping")
        unknown = sorted(set(data) - set(RECORD_FIELDS))
        missing = [name for name in RECORD_FIELDS if name not in data]
        if unknown or missing:
            details = []
            if unknown:
                details.append("unknown fields: " + ", ".join(unknown))
            if missing:
                details.append("missing fields: " + ", ".join(missing))
            raise HandoffError("INVALID_HANDOFF_RECORD", tuple(details),
                               detail="; ".join(details))
        return cls(**{name: data[name] for name in RECORD_FIELDS})

    def to_dict(self):
        """Return the record as a plain JSON-ready dict in contract order."""
        results = self.test_results
        return {
            "task_id": self.task_id,
            "project_id": self.project_id,
            "source_agent": self.source_agent,
            "target_agent": self.target_agent,
            "handoff_reason": self.handoff_reason,
            "current_commit": self.current_commit,
            "current_attempt_id": self.current_attempt_id,
            "completed_work": list(self.completed_work),
            "pending_work": list(self.pending_work),
            "modified_files": list(self.modified_files),
            "test_results": {
                "command": results["command"],
                "passed": results["passed"],
                "failed": results["failed"],
                "evidence_ids": list(results["evidence_ids"]),
            },
            "restrictions": list(self.restrictions),
            "created_at": self.created_at,
        }

    def digest(self):
        payload = json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=True,
                             separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@dataclasses.dataclass(frozen=True)
class WorkspaceLockToken:
    workspace: str
    module: str
    owner: str
    task_id: str
    token_id: str

    def to_dict(self):
        return dataclasses.asdict(self)


class MockWorkspaceLock:
    """In-memory mock of the one-writer-per-(workspace, module) rule."""

    def __init__(self):
        self._guard = threading.Lock()
        self._held = {}

    def acquire(self, workspace, module, owner, task_id):
        for name, value in (("workspace", workspace), ("module", module),
                            ("owner", owner), ("task_id", task_id)):
            if not isinstance(value, str) or not value or value != value.strip():
                raise HandoffError("INVALID_WORKSPACE_LOCK", (name,),
                                   detail=name + " must be a non-empty stripped string")
        key = (workspace, module)
        with self._guard:
            current = self._held.get(key)
            if current is not None:
                if current.owner == owner and current.task_id == task_id:
                    return current
                raise HandoffError(
                    "WORKSPACE_LOCK_DENIED", ("WORKSPACE_OWNED_BY_OTHER",),
                    detail="%s/%s is already locked by %s" % (workspace, module, current.owner))
            token = WorkspaceLockToken(workspace, module, owner, task_id, uuid.uuid4().hex)
            self._held[key] = token
            return token

    def release(self, token):
        if not isinstance(token, WorkspaceLockToken):
            raise HandoffError("INVALID_WORKSPACE_LOCK", ("token",),
                               detail="token must be a WorkspaceLockToken")
        key = (token.workspace, token.module)
        with self._guard:
            current = self._held.get(key)
            if current is None or current.token_id != token.token_id:
                raise HandoffError("WORKSPACE_LOCK_NOT_HELD", (key[0] + "/" + key[1],),
                                   detail="no matching lock held")
            del self._held[key]
            return True

    def owner(self, workspace, module):
        with self._guard:
            return self._held.get((workspace, module))

    def is_free(self, workspace, module):
        return self.owner(workspace, module) is None

    def holders(self):
        with self._guard:
            return tuple(self._held[key] for key in sorted(self._held))


class HandoffAuditLog:
    """Append-only audit trail; there is deliberately no update or delete."""

    def __init__(self):
        self._guard = threading.Lock()
        self._entries = []

    def append(self, handoff_id, event, *, actor, at, evidence_ids,
               reasons=(), detail=None):
        if not isinstance(handoff_id, str) or not handoff_id or handoff_id != handoff_id.strip():
            raise HandoffError("INVALID_AUDIT_ENTRY", ("handoff_id",),
                               detail="handoff_id must be a non-empty stripped string")
        if event not in AUDIT_EVENTS:
            raise HandoffError("INVALID_AUDIT_ENTRY", ("event",),
                               detail="unknown audit event " + repr(event))
        if not _nonempty_strings(evidence_ids) or not evidence_ids:
            raise HandoffError("INVALID_AUDIT_ENTRY", ("evidence_ids",),
                               detail="every audit entry needs at least one evidence id")
        if not isinstance(actor, str) or not actor or actor != actor.strip():
            raise HandoffError("INVALID_AUDIT_ENTRY", ("actor",),
                               detail="actor must be a non-empty stripped string")
        if not _is_int(at) or at < 0:
            raise HandoffError("INVALID_AUDIT_ENTRY", ("at",),
                               detail="at must be a non-negative integer epoch second")
        if not _nonempty_strings(reasons):
            raise HandoffError("INVALID_AUDIT_ENTRY", ("reasons",),
                               detail="reasons must be a sequence of non-empty strings")
        with self._guard:
            entry = {
                "seq": len(self._entries) + 1,
                "handoff_id": handoff_id,
                "event": event,
                "actor": actor,
                "at": at,
                "reasons": list(reasons),
                "detail": detail,
                "evidence_ids": list(evidence_ids),
            }
            self._entries.append(entry)
            return copy.deepcopy(entry)

    def entries(self, handoff_id=None):
        with self._guard:
            rows = (self._entries if handoff_id is None
                    else [row for row in self._entries if row["handoff_id"] == handoff_id])
            return tuple(copy.deepcopy(row) for row in rows)

    def count(self, handoff_id=None):
        return len(self.entries(handoff_id))

    def __len__(self):
        return self.count()


@dataclasses.dataclass(frozen=True)
class AgentState:
    name: str
    enabled: bool
    state: str
    capabilities: Tuple[str, ...]
    project_grants: Tuple[str, ...]
    active_task: Optional[str]
    modified_files: Tuple[str, ...]

    def to_dict(self):
        return {
            "name": self.name,
            "enabled": self.enabled,
            "state": self.state,
            "capabilities": list(self.capabilities),
            "project_grants": list(self.project_grants),
            "active_task": self.active_task,
            "modified_files": list(self.modified_files),
        }


def _agent_state(name, spec):
    if not isinstance(spec, Mapping):
        raise HandoffError("INVALID_REGISTRY", (name,),
                           detail="agent %r entry must be a mapping" % name)
    enabled = spec.get("enabled", True)
    state = spec.get("state", "online")
    if not isinstance(enabled, bool):
        raise HandoffError("INVALID_REGISTRY", (name, "enabled"),
                           detail="agent %r enabled must be a boolean" % name)
    if state not in AGENT_STATES:
        raise HandoffError("INVALID_REGISTRY", (name, "state"),
                           detail="agent %r state must be one of %s"
                                  % (name, ", ".join(AGENT_STATES)))
    values = {}
    for field, default in (("capabilities", ()), ("project_grants", ()),
                            ("modified_files", ())):
        value = spec.get(field, default)
        if not _nonempty_strings(value):
            raise HandoffError("INVALID_REGISTRY", (name, field),
                               detail="agent %r %s must be a sequence of non-empty strings"
                                      % (name, field))
        values[field] = tuple(value)
    active_task = spec.get("active_task")
    if active_task is not None and (not isinstance(active_task, str) or not active_task):
        raise HandoffError("INVALID_REGISTRY", (name, "active_task"),
                           detail="agent %r active_task must be null or a non-empty string"
                                  % name)
    return AgentState(name=name, enabled=enabled, state=state,
                      capabilities=values["capabilities"],
                      project_grants=values["project_grants"],
                      active_task=active_task,
                      modified_files=values["modified_files"])


class MockAgentRegistry:
    """Synthetic registry used by the demo and by hand tests."""

    def __init__(self, agents=None, baselines=None):
        self._agents = {}
        self._baselines = dict(baselines or {})
        for name, spec in (agents or {}).items():
            self.register(name, **spec)

    def register(self, name, **spec):
        if not isinstance(name, str) or not name or name != name.strip():
            raise HandoffError("INVALID_REGISTRY", ("name",),
                               detail="agent name must be a non-empty stripped string")
        normalized = {
            "enabled": spec.get("enabled", True),
            "state": spec.get("state", "online"),
            "capabilities": list(spec.get("capabilities", ())),
            "project_grants": list(spec.get("project_grants", ())),
            "active_task": spec.get("active_task"),
            "modified_files": list(spec.get("modified_files", ())),
        }
        _agent_state(name, normalized)
        self._agents[name] = normalized
        return normalized

    def update(self, name, **changes):
        if name not in self._agents:
            raise HandoffError("INVALID_REGISTRY", (name,),
                               detail="unknown agent " + repr(name))
        merged = dict(self._agents[name])
        merged.update(changes)
        _agent_state(name, merged)
        self._agents[name] = merged
        return merged

    def agents(self):
        return {name: dict(spec) for name, spec in self._agents.items()}

    def baseline_commit(self, workspace):
        return self._baselines.get(workspace)

    def set_baseline(self, workspace, commit):
        if not isinstance(commit, str) or not COMMIT_PATTERN.fullmatch(commit):
            raise HandoffError("INVALID_REGISTRY", ("baseline",),
                               detail="baseline commit must be a 7-40 character hex id")
        self._baselines[workspace] = commit


@dataclasses.dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    reasons: Tuple[str, ...] = ()
    detail: Optional[str] = None

    def to_dict(self):
        return {"name": self.name, "ok": self.ok, "reasons": list(self.reasons),
                "detail": self.detail}


@dataclasses.dataclass(frozen=True)
class PreHandoffResult:
    ok: bool
    waiting: bool
    reasons: Tuple[str, ...]
    checks: Tuple[Check, ...]

    def to_dict(self):
        return {"ok": self.ok, "waiting": self.waiting,
                "reasons": list(self.reasons),
                "checks": [check.to_dict() for check in self.checks]}

    @property
    def failed_checks(self):
        return tuple(check for check in self.checks if not check.ok)


@dataclasses.dataclass
class _Attempt:
    number: int
    record: HandoffRecord
    state: str = "pending_acceptance"
    verification: dict = dataclasses.field(default_factory=dict)
    reject_reasons: Tuple[str, ...] = ()
    failure_reason: Optional[str] = None


@dataclasses.dataclass
class _Handoff:
    handoff_id: str
    workspace: str
    module: str
    required_capabilities: Tuple[str, ...]
    state: str
    created_at: int
    updated_at: int
    attempts: list = dataclasses.field(default_factory=list)
    lock_token: Optional[WorkspaceLockToken] = None


def _merge_evidence(*groups):
    merged = []
    for group in groups:
        if group is None:
            continue
        for item in group:
            if item not in merged:
                merged.append(item)
    return tuple(merged)


class HandoffService:
    """Offline handoff coordinator over a duck-typed agent registry.

    The registry only needs two methods:
        agents() -> mapping of agent name to {enabled, state, capabilities,
                    project_grants, active_task, modified_files}
        baseline_commit(workspace) -> commit id or None
    """

    def __init__(self, registry, *, lock=None, audit=None, clock=None):
        self.registry = registry
        self.workspace_lock = lock if lock is not None else MockWorkspaceLock()
        self.audit = audit if audit is not None else HandoffAuditLog()
        self._clock = clock if clock is not None else (lambda: int(_time.time()))
        self._handoffs = {}
        self._task_owner = {}
        self._attempt_ids = set()

    # -- registry helpers -------------------------------------------------
    def _now(self):
        value = self._clock()
        if not _is_int(value) or value < 0:
            raise HandoffError("INVALID_CLOCK", ("clock",),
                               detail="clock must return a non-negative integer epoch second")
        return value

    def _agents(self):
        raw = self.registry.agents()
        if not isinstance(raw, Mapping):
            raise HandoffError("INVALID_REGISTRY", ("agents",),
                               detail="registry.agents() must return a mapping")
        return {name: _agent_state(name, spec) for name, spec in raw.items()}

    def _baseline(self, workspace):
        getter = getattr(self.registry, "baseline_commit", None)
        if getter is None:
            raise HandoffError("INVALID_REGISTRY", ("baseline_commit",),
                               detail="registry must implement baseline_commit(workspace)")
        value = getter(workspace)
        if value is None:
            return None
        if not isinstance(value, str) or not COMMIT_PATTERN.fullmatch(value):
            raise HandoffError("INVALID_REGISTRY", ("baseline_commit",),
                               detail="baseline_commit must be a 7-40 character hex id")
        return value

    @staticmethod
    def _context(workspace, module, required_capabilities):
        for name, value in (("workspace", workspace), ("module", module)):
            if not isinstance(value, str) or not value or value != value.strip():
                raise HandoffError("INVALID_HANDOFF_CONTEXT", (name,),
                                   detail=name + " must be a non-empty stripped string")
        if not _nonempty_strings(required_capabilities):
            raise HandoffError("INVALID_HANDOFF_CONTEXT", ("required_capabilities",),
                               detail="required_capabilities must be a sequence of "
                                      "non-empty strings")
        return tuple(required_capabilities)

    def _record_evidence(self, record):
        return _merge_evidence(record.test_results["evidence_ids"],
                               ("record:v24-handoff:" + record.digest()[:16],))

    def _requirement_evidence(self, handoff_id, record):
        return _merge_evidence(self._record_evidence(record),
                               ("handoff:" + handoff_id,))

    # -- pre-handoff checks ----------------------------------------------
    def check_pre_handoff(self, record, *, workspace, module,
                          required_capabilities=(), allow_chain=None):
        """Return a machine-readable pre-handoff check result (no mutation)."""
        if not isinstance(record, HandoffRecord):
            raise HandoffError("INVALID_HANDOFF_RECORD", ("record",),
                               detail="record must be a HandoffRecord")
        capabilities = self._context(workspace, module, required_capabilities)
        issues = []

        def issue(check, reason, detail=None):
            issues.append((check, reason, detail))

        agents = self._agents()
        source = agents.get(record.source_agent)
        target = agents.get(record.target_agent)

        if source is None:
            issue("source", "SOURCE_UNKNOWN",
                  "source agent %r is not registered" % record.source_agent)
        else:
            if not source.enabled:
                issue("source", "SOURCE_DISABLED", "source agent is disabled")
            if record.handoff_reason == "quota_exhausted" and source.state != "quota_exhausted":
                issue("source", "SOURCE_STATE_MISMATCH",
                      "handoff_reason quota_exhausted requires source state quota_exhausted")
            elif (record.handoff_reason == "agent_unavailable"
                  and source.state not in ("offline", "quota_exhausted")):
                issue("source", "SOURCE_STATE_MISMATCH",
                      "handoff_reason agent_unavailable requires an unavailable source")
            if (record.handoff_reason in ("quota_exhausted", "agent_unavailable")
                    and source.active_task):
                issue("source", "SOURCE_STILL_RUNNING",
                      "source still owns active task %r" % source.active_task)

        if not record.test_results["evidence_ids"]:
            issue("test_evidence", "TEST_EVIDENCE_MISSING",
                  "no test evidence id recorded for the handoff")
        if record.test_results["failed"] > 0:
            issue("test_evidence", "TEST_EVIDENCE_FAILING",
                  "%s test(s) still failing" % record.test_results["failed"])

        if target is None:
            issue("target", "TARGET_UNKNOWN",
                  "target agent %r is not registered" % record.target_agent)
        else:
            if not target.enabled:
                issue("target", "TARGET_DISABLED", "target agent is disabled")
            else:
                waiting_reason = WAITING_TARGET_STATES.get(target.state)
                if waiting_reason is not None:
                    issue("target", waiting_reason,
                          "target state %r cannot accept work now" % target.state)
                if target.active_task and target.active_task != record.task_id:
                    issue("target", "TARGET_BUSY",
                          "target is busy with %r" % target.active_task)
            if record.project_id not in target.project_grants:
                issue("target", "TARGET_NOT_GRANTED",
                      "target has no grant for project %r" % record.project_id)
            missing = [name for name in capabilities if name not in target.capabilities]
            if missing:
                issue("target", "TARGET_CAPABILITY_MISSING",
                      "target lacks " + ", ".join(sorted(missing)))

        holder = self.workspace_lock.owner(workspace, module)
        if holder is not None and (holder.owner, holder.task_id) != (
                record.source_agent, record.task_id):
            issue("workspace_ownership", "WORKSPACE_OWNED_BY_OTHER",
                  "%s/%s is locked by %s" % (workspace, module, holder.owner))
        if holder is not None and holder.owner == record.target_agent \
                and holder.task_id != record.task_id:
            issue("workspace_ownership", "WORKSPACE_OWNED_BY_OTHER",
                  "target holds a different task in the same workspace")

        claim = self._task_owner.get(record.task_id)
        if claim is not None and claim != allow_chain:
            issue("duplicate_development", "DUPLICATE_DEVELOPMENT",
                  "task %r is already owned by handoff %s"
                  % (record.task_id, claim))
        for name, agent in sorted(agents.items()):
            if agent.active_task == record.task_id and name != record.source_agent:
                issue("duplicate_development", "DUPLICATE_DEVELOPMENT",
                      "agent %r is already developing task %r" % (name, record.task_id))

        if record.current_attempt_id in self._attempt_ids:
            issue("attempt_chain", "DUPLICATE_ATTEMPT",
                  "attempt id %r already used in a handoff chain"
                  % record.current_attempt_id)

        baseline = self._baseline(workspace)
        if baseline is None:
            issue("baseline", "BASELINE_MISSING",
                  "no baseline commit registered for workspace %r" % workspace)
        elif baseline != record.current_commit:
            issue("baseline", "BASELINE_MISMATCH",
                  "record commit %s does not match workspace baseline %s"
                  % (record.current_commit, baseline))

        checks = []
        for name in CHECK_NAMES:
            reasons = [reason for check, reason, _ in issues if check == name]
            details = [detail for check, reason, detail in issues if check == name]
            checks.append(Check(name=name, ok=not reasons,
                                reasons=tuple(reasons),
                                detail="; ".join(details) or None))
        reasons = tuple(reason for _, reason, _ in issues)
        deduped = []
        for reason in reasons:
            if reason not in deduped:
                deduped.append(reason)
        seen = tuple(deduped)
        ok = not seen
        waiting = bool(seen) and all(reason in WAITING_REASONS for reason in seen)
        return PreHandoffResult(ok=ok, waiting=waiting, reasons=seen, checks=tuple(checks))

    # -- lifecycle --------------------------------------------------------
    def request(self, record, *, workspace, module, required_capabilities=()):
        """Validate and save a new handoff chain; return its view."""
        capabilities = self._context(workspace, module, required_capabilities)
        handoff_id = "hof_" + uuid.uuid4().hex
        result = self.check_pre_handoff(
            record, workspace=workspace, module=module,
            required_capabilities=capabilities)
        evidence = self._record_evidence(record)
        if not result.ok and not result.waiting:
            self.audit.append(
                handoff_id, "handoff.check_failed", actor="system:handoff",
                at=self._now(), evidence_ids=evidence, reasons=result.reasons,
                detail="; ".join(check.detail for check in result.failed_checks if check.detail))
            raise HandoffError("PRE_HANDOFF_BLOCKED", result.reasons,
                               detail="handoff %s refused" % handoff_id)
        now = self._now()
        attempt = _Attempt(number=1, record=record)
        handoff = _Handoff(handoff_id=handoff_id, workspace=workspace, module=module,
                           required_capabilities=capabilities,
                           state="blocked_waiting" if result.waiting else "pending_acceptance",
                           created_at=now, updated_at=now, attempts=[attempt])
        self._handoffs[handoff_id] = handoff
        self._attempt_ids.add(record.current_attempt_id)
        self._task_owner[record.task_id] = handoff_id
        self.audit.append(
            handoff_id,
            "handoff.blocked" if result.waiting else "handoff.requested",
            actor="agent:" + record.source_agent, at=now,
            evidence_ids=self._requirement_evidence(handoff_id, record),
            reasons=result.reasons,
            detail=None if result.waiting else "relay request saved")
        return self.view(handoff_id)

    def view(self, handoff_id):
        handoff = self._handoff(handoff_id)
        return {
            "handoff_id": handoff.handoff_id,
            "workspace": handoff.workspace,
            "module": handoff.module,
            "required_capabilities": list(handoff.required_capabilities),
            "state": handoff.state,
            "created_at": handoff.created_at,
            "updated_at": handoff.updated_at,
            "attempts": [
                {
                    "attempt": attempt.number,
                    "state": attempt.state,
                    "record": attempt.record.to_dict(),
                    "verification": copy.deepcopy(attempt.verification),
                    "reject_reasons": list(attempt.reject_reasons),
                    "failure_reason": attempt.failure_reason,
                }
                for attempt in handoff.attempts
            ],
        }

    def accept(self, handoff_id, *, verifier_evidence=()):
        """Receiver verification; accept only when every check passes."""
        handoff = self._handoff(handoff_id)
        attempt = self._current(handoff)
        if attempt.state != "pending_acceptance":
            raise HandoffError("INVALID_TRANSITION", ("accept", attempt.state),
                               detail="attempt is %r, not pending_acceptance" % attempt.state)
        if verifier_evidence and not _nonempty_strings(verifier_evidence):
            raise HandoffError("INVALID_VERIFICATION_EVIDENCE", ("verifier_evidence",),
                               detail="verifier evidence ids must be non-empty strings")
        reasons, details = self._receiver_verification(attempt.record, handoff)
        evidence = _merge_evidence(
            self._requirement_evidence(handoff_id, attempt.record), verifier_evidence)
        if reasons:
            self._reject_attempt(handoff, attempt, reasons, details, evidence)
            raise HandoffError("RECEIVER_VERIFICATION_FAILED", reasons,
                               detail="; ".join(details))
        now = self._now()
        try:
            token = self.workspace_lock.acquire(
                handoff.workspace, handoff.module, attempt.record.target_agent,
                attempt.record.task_id)
        except HandoffError as error:
            self._reject_attempt(handoff, attempt, ("WORKSPACE_LOCK_DENIED",),
                                 (str(error),), evidence)
            raise HandoffError("RECEIVER_VERIFICATION_FAILED",
                               ("WORKSPACE_LOCK_DENIED",), detail=str(error))
        attempt.state = "accepted"
        attempt.verification = {"ok": True, "reasons": [], "details": []}
        handoff.state = "accepted"
        handoff.lock_token = token
        handoff.updated_at = now
        self.audit.append(handoff_id, "handoff.accepted",
                          actor="agent:" + attempt.record.target_agent, at=now,
                          evidence_ids=evidence,
                          detail="workspace lock acquired for " + attempt.record.task_id)
        return self.view(handoff_id)

    def reject(self, handoff_id, reason_code, *, detail=None, evidence_ids=()):
        handoff = self._handoff(handoff_id)
        attempt = self._current(handoff)
        if attempt.state != "pending_acceptance":
            raise HandoffError("INVALID_TRANSITION", ("reject", attempt.state),
                               detail="attempt is %r, not pending_acceptance" % attempt.state)
        if reason_code not in RECEIVER_REJECT_REASONS:
            raise HandoffError("INVALID_REJECTION_REASON", (str(reason_code),),
                               detail="unknown receiver rejection reason")
        if evidence_ids and not _nonempty_strings(evidence_ids):
            raise HandoffError("INVALID_VERIFICATION_EVIDENCE", ("evidence_ids",),
                               detail="evidence ids must be non-empty strings")
        evidence = _merge_evidence(
            self._requirement_evidence(handoff_id, attempt.record), evidence_ids)
        self._reject_attempt(handoff, attempt, (reason_code,),
                             (detail or "receiver rejected the handoff",), evidence)
        return self.view(handoff_id)

    def complete(self, handoff_id, *, evidence_ids=()):
        handoff = self._handoff(handoff_id)
        attempt = self._current(handoff)
        if attempt.state != "accepted":
            raise HandoffError("INVALID_TRANSITION", ("complete", attempt.state),
                               detail="attempt is %r, not accepted" % attempt.state)
        if evidence_ids and not _nonempty_strings(evidence_ids):
            raise HandoffError("INVALID_VERIFICATION_EVIDENCE", ("evidence_ids",),
                               detail="evidence ids must be non-empty strings")
        if handoff.lock_token is not None:
            self.workspace_lock.release(handoff.lock_token)
            handoff.lock_token = None
        self._release_task_claim(handoff)
        now = self._now()
        attempt.state = "completed"
        handoff.state = "completed"
        handoff.updated_at = now
        self.audit.append(handoff_id, "handoff.completed",
                          actor="agent:" + attempt.record.target_agent, at=now,
                          evidence_ids=_merge_evidence(
                              self._requirement_evidence(handoff_id, attempt.record),
                              evidence_ids),
                          detail="handoff chain completed")
        return self.view(handoff_id)

    def fail_takeover(self, handoff_id, reason_code, *, retryable=True,
                      evidence_ids=()):
        handoff = self._handoff(handoff_id)
        attempt = self._current(handoff)
        if attempt.state not in ("accepted", "pending_acceptance"):
            raise HandoffError("INVALID_TRANSITION", ("fail_takeover", attempt.state),
                               detail="attempt is %r" % attempt.state)
        if reason_code not in TAKEOVER_FAILURE_REASONS:
            raise HandoffError("INVALID_TAKEOVER_FAILURE", (str(reason_code),),
                               detail="unknown takeover failure reason")
        if not isinstance(retryable, bool):
            raise HandoffError("INVALID_TAKEOVER_FAILURE", ("retryable",),
                               detail="retryable must be a boolean")
        if handoff.lock_token is not None:
            self.workspace_lock.release(handoff.lock_token)
            handoff.lock_token = None
        attempt.state = "failed"
        attempt.failure_reason = reason_code
        handoff.state = "failed_retryable" if retryable else "closed"
        if not retryable:
            self._release_task_claim(handoff)
        handoff.updated_at = self._now()
        self.audit.append(handoff_id, "handoff.takeover_failed",
                          actor="agent:" + attempt.record.target_agent,
                          at=handoff.updated_at,
                          evidence_ids=_merge_evidence(
                              self._requirement_evidence(handoff_id, attempt.record),
                              evidence_ids),
                          reasons=(reason_code,), detail="takeover failed for task "
                                                          + attempt.record.task_id)
        return self.view(handoff_id)

    def reassign(self, handoff_id, record, *, required_capabilities=None):
        """Append a new attempt to the same handoff id chain."""
        handoff = self._handoff(handoff_id)
        if handoff.state not in ("failed_retryable", "blocked_waiting"):
            raise HandoffError("INVALID_TRANSITION", ("reassign", handoff.state),
                               detail="state %r cannot be reassigned" % handoff.state)
        if not isinstance(record, HandoffRecord):
            raise HandoffError("INVALID_HANDOFF_RECORD", ("record",),
                               detail="record must be a HandoffRecord")
        last = handoff.attempts[-1]
        if (record.task_id != last.record.task_id
                or record.project_id != last.record.project_id):
            raise HandoffError("CHAIN_MISMATCH", ("TASK_OR_PROJECT_CHANGED",),
                               detail="reassignment must keep task and project")
        expected_source = (last.record.source_agent
                           if last.state in ("pending_acceptance", "rejected")
                           else last.record.target_agent)
        if record.source_agent != expected_source:
            raise HandoffError("CHAIN_MISMATCH", ("SOURCE_AGENT_MISMATCH",),
                               detail="expected source %r to hand off the chain"
                                      % expected_source)
        capabilities = (handoff.required_capabilities
                        if required_capabilities is None
                        else self._context(handoff.workspace, handoff.module,
                                           required_capabilities))
        result = self.check_pre_handoff(record, workspace=handoff.workspace,
                                        module=handoff.module,
                                        required_capabilities=capabilities,
                                        allow_chain=handoff_id)
        evidence = _merge_evidence(self._record_evidence(record),
                                   ("chain:" + handoff_id,))
        if not result.ok and not result.waiting:
            self.audit.append(handoff_id, "handoff.check_failed",
                              actor="system:handoff", at=self._now(),
                              evidence_ids=evidence, reasons=result.reasons,
                              detail="; ".join(check.detail
                                               for check in result.failed_checks
                                               if check.detail))
            raise HandoffError("PRE_HANDOFF_BLOCKED", result.reasons,
                               detail="reassignment of %s refused" % handoff_id)
        attempt = _Attempt(number=len(handoff.attempts) + 1, record=record)
        handoff.attempts.append(attempt)
        handoff.required_capabilities = capabilities
        self._attempt_ids.add(record.current_attempt_id)
        handoff.state = "blocked_waiting" if result.waiting else "pending_acceptance"
        handoff.updated_at = self._now()
        self.audit.append(
            handoff_id,
            "handoff.blocked" if result.waiting else "handoff.reassigned",
            actor="agent:" + record.source_agent, at=handoff.updated_at,
            evidence_ids=evidence, reasons=result.reasons,
            detail="new attempt saved on the same handoff id chain")
        return self.view(handoff_id)

    def close(self, handoff_id, *, reason, evidence_ids=()):
        handoff = self._handoff(handoff_id)
        if handoff.state in ("completed", "closed"):
            raise HandoffError("INVALID_TRANSITION", ("close", handoff.state),
                               detail="handoff is already %r" % handoff.state)
        if not isinstance(reason, str) or not reason or reason != reason.strip():
            raise HandoffError("INVALID_HANDOFF_CONTEXT", ("reason",),
                               detail="reason must be a non-empty stripped string")
        if evidence_ids and not _nonempty_strings(evidence_ids):
            raise HandoffError("INVALID_VERIFICATION_EVIDENCE", ("evidence_ids",),
                               detail="evidence ids must be non-empty strings")
        if handoff.lock_token is not None:
            self.workspace_lock.release(handoff.lock_token)
            handoff.lock_token = None
        self._release_task_claim(handoff)
        attempt = self._current(handoff)
        if attempt.state in ("pending_acceptance", "accepted"):
            attempt.state = "failed"
            attempt.failure_reason = reason
        handoff.state = "closed"
        handoff.updated_at = self._now()
        self.audit.append(handoff_id, "handoff.closed",
                          actor="system:handoff", at=handoff.updated_at,
                          evidence_ids=_merge_evidence(
                              self._requirement_evidence(handoff_id, attempt.record),
                              evidence_ids),
                          reasons=(reason,), detail="handoff chain closed")
        return self.view(handoff_id)

    # -- queries ----------------------------------------------------------
    def handoff_state(self, handoff_id):
        return self._handoff(handoff_id).state

    def task_owner(self, task_id):
        return self._task_owner.get(task_id)

    def handoffs(self):
        return tuple(self.view(handoff_id) for handoff_id in self._handoffs)

    def snapshot(self):
        """Saved mock state for inspection: handoffs, audit, locks, claims."""
        return {
            "handoffs": [self.view(handoff_id) for handoff_id in self._handoffs],
            "audit": list(self.audit.entries()),
            "workspace_locks": [token.to_dict() for token in self.workspace_lock.holders()],
            "task_owners": dict(self._task_owner),
        }

    # -- internals --------------------------------------------------------
    def _handoff(self, handoff_id):
        if not isinstance(handoff_id, str) or handoff_id not in self._handoffs:
            raise HandoffError("HANDOFF_NOT_FOUND", (str(handoff_id),),
                               detail="unknown handoff id")
        return self._handoffs[handoff_id]

    @staticmethod
    def _current(handoff):
        return handoff.attempts[-1]

    def _release_task_claim(self, handoff):
        task_id = handoff.attempts[-1].record.task_id
        if self._task_owner.get(task_id) == handoff.handoff_id:
            del self._task_owner[task_id]

    def _receiver_verification(self, record, handoff):
        reasons = []
        details = []
        agents = self._agents()
        target = agents.get(record.target_agent)
        if target is None:
            reasons.append("TARGET_UNKNOWN")
            details.append("target agent %r is not registered" % record.target_agent)
        else:
            if not target.enabled:
                reasons.append("TARGET_DISABLED")
                details.append("target agent is disabled")
            elif target.state != "online":
                reasons.append("RECEIVER_UNAVAILABLE")
                details.append("target state is %r" % target.state)
            if record.project_id not in target.project_grants:
                reasons.append("PROJECT_GRANT_MISSING")
                details.append("target has no grant for project %r" % record.project_id)
            missing = [name for name in handoff.required_capabilities
                       if name not in target.capabilities]
            if missing:
                reasons.append("CAPABILITY_MISMATCH")
                details.append("target lacks " + ", ".join(sorted(missing)))
        baseline = self._baseline(handoff.workspace)
        if baseline is None:
            reasons.append("BASELINE_MISSING")
            details.append("no baseline commit registered for the workspace")
        elif baseline != record.current_commit:
            reasons.append("BASELINE_MISMATCH")
            details.append("record commit %s does not match workspace baseline %s"
                           % (record.current_commit, baseline))
        if target is not None:
            overlap = sorted(set(record.modified_files) & set(target.modified_files))
            if overlap:
                reasons.append("OVERLAPPING_MODIFIED_FILES")
                details.append("target already modifies " + ", ".join(overlap))
        return tuple(reasons), details

    def _reject_attempt(self, handoff, attempt, reasons, details, evidence):
        attempt.state = "rejected"
        attempt.reject_reasons = tuple(reasons)
        attempt.verification = {"ok": False, "reasons": list(reasons),
                                "details": list(details)}
        handoff.state = "failed_retryable"
        handoff.updated_at = self._now()
        self.audit.append(handoff.handoff_id, "handoff.rejected",
                          actor="agent:" + attempt.record.target_agent,
                          at=handoff.updated_at, evidence_ids=evidence,
                          reasons=tuple(reasons), detail="; ".join(details))


# ---------------------------------------------------------------------------
# Synthetic demo: Codex -> DeepSeek -> ChatGPTReview relay
# ---------------------------------------------------------------------------

DEMO_SCHEMA = "v2.4-handoff-demo/1"
DEMO_WORKSPACE = "jjh-builds-platform-v231"
DEMO_MODULE = "core"
DEMO_PROJECT = "jjh-builds"
# Synthetic commit ids: not the real repository history.
DEMO_BASELINE = "0123456789abcdef0123456789abcdef01234567"


def _demo_record(clock, *, source, target, reason, attempt, completed, pending,
                 modified, command, passed, evidence, restrictions):
    return HandoffRecord.from_mapping({
        "task_id": "tsk_v24_handoff_demo_001",
        "project_id": DEMO_PROJECT,
        "source_agent": source,
        "target_agent": target,
        "handoff_reason": reason,
        "current_commit": DEMO_BASELINE,
        "current_attempt_id": attempt,
        "completed_work": completed,
        "pending_work": pending,
        "modified_files": modified,
        "test_results": {
            "command": command,
            "passed": passed,
            "failed": 0,
            "evidence_ids": evidence,
        },
        "restrictions": restrictions,
        "created_at": clock,
    })


def build_demo(clock=None):
    """Run the synthetic relay and return a JSON-ready payload."""
    ticker = [1000]

    def read_clock():
        ticker[0] += 1
        return ticker[0]

    now = clock if clock is not None else read_clock
    registry = MockAgentRegistry(baselines={DEMO_WORKSPACE: DEMO_BASELINE})
    registry.register(
        "codex", state="quota_exhausted",
        capabilities=("python.write", "python.review"),
        project_grants=(DEMO_PROJECT,),
        modified_files=("core/v24_gateway.py",))
    registry.register(
        "deepseek", state="online",
        capabilities=("python.write", "python.review", "docs.write"),
        project_grants=(DEMO_PROJECT,),
        modified_files=("tests/test_v24_handoff.py",))
    registry.register(
        "chatgpt-review", state="online",
        capabilities=("architecture.review", "acceptance.review"),
        project_grants=(DEMO_PROJECT,),
        modified_files=())

    service = HandoffService(registry, clock=now)

    codex_to_deepseek = _demo_record(
        now(), source="codex", target="deepseek", reason="quota_exhausted",
        attempt="att-demo-codex-1",
        completed=["V2.4 gateway mock implemented",
                   "GrokBot contract tests passing (mock only)"],
        pending=["AI handoff protocol mock", "independent acceptance evidence"],
        modified=["core/v24_gateway.py", "tests/test_v24_gateway.py",
                  "docs/architecture/V2.4-GrokBot-Integration.md"],
        command="py -3 -X utf8 -B -m unittest discover -s tests "
                "-p \"test_v24_gateway.py\" -v",
        passed=24, evidence=("grokbot-v24:test-run-1",),
        restrictions=["no push, merge or deploy", "mock backend only; no real Grok API"])

    first = service.request(codex_to_deepseek, workspace=DEMO_WORKSPACE,
                            module=DEMO_MODULE,
                            required_capabilities=("python.write",))
    first_id = first["handoff_id"]
    service.accept(first_id, verifier_evidence=("deepseek-v24:receiver-check",))
    service.complete(first_id, evidence_ids=("deepseek-v24:work-complete",))

    deeper_to_review = _demo_record(
        now(), source="deepseek", target="chatgpt-review",
        reason="review_takeover", attempt="att-demo-deepseek-1",
        completed=["AI handoff protocol mock implemented",
                   "handoff tests passing (mock only)",
                   "control-center plan drafted"],
        pending=["independent acceptance by ChatGPTReview"],
        modified=["core/v24_handoff.py", "tests/test_v24_handoff.py",
                  "docs/architecture/V2.4-AI-Handoff-Protocol.md",
                  "docs/architecture/V2.4-Control-Center-Plan.md"],
        command="py -3 -X utf8 -B -m unittest discover -s tests "
                "-p \"test_v24_handoff.py\" -v",
        passed=28, evidence=("handoff-v24:test-run-1",),
        restrictions=["no push, merge or deploy",
                      "review scope is read-only for the reviewing agent"])

    second = service.request(deeper_to_review, workspace=DEMO_WORKSPACE,
                             module=DEMO_MODULE,
                             required_capabilities=("architecture.review",))
    second_id = second["handoff_id"]
    service.accept(second_id, verifier_evidence=("chatgpt-review-v24:receiver-check",))
    service.complete(second_id, evidence_ids=("chatgpt-review-v24:accepted",))

    snapshot = service.snapshot()
    events = [entry["event"] for entry in snapshot["audit"]]
    return {
        "schema": DEMO_SCHEMA,
        "mode": "synthetic-mock",
        "data_note": "agent identities, commit ids and test counts are synthetic "
                     "sample data; no real agent, model, network call or git "
                     "command was used.",
        "generated_at": now(),
        "baseline_commit": DEMO_BASELINE,
        "relay": snapshot["handoffs"],
        "audit": snapshot["audit"],
        "summary": {
            "handoffs": len(snapshot["handoffs"]),
            "attempts": sum(len(item["attempts"]) for item in snapshot["handoffs"]),
            "audit_entries": len(snapshot["audit"]),
            "events": events,
            "states": [item["state"] for item in snapshot["handoffs"]],
            "paid_calls": 0,
            "network_calls": 0,
            "git_commands": 0,
            "files_written": 0,
        },
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="V2.4 AI handoff protocol mock (offline, synthetic data only).")
    parser.add_argument("--demo", action="store_true",
                        help="print one synthetic Codex->DeepSeek->ChatGPTReview relay")
    args = parser.parse_args(argv)
    if not args.demo:
        parser.print_usage(sys.stderr)
        sys.stderr.write("error: --demo is the only supported mode\n")
        return 2
    payload = build_demo()
    print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())