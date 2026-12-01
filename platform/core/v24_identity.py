"""Synthetic V2.4 subject registry (mock-only, standard library, no network).

Every principal in the V2.4 GrokBot mock is resolved **server-side** from a
mock service credential.  A request may never assert its own role, subject id
or project grant: the credential is exchanged for a frozen ``Subject`` record
by :class:`IdentityRegistry.authenticate`, and every gateway operation checks
that resolved record.

This module is deliberately independent from the V2.3 code.  It is synthetic
test infrastructure and performs no network or filesystem access.

Subjects seeded by :func:`default_registry`:

============================  ======  ================================= =============
subject                       kind    scopes                            projects
============================  ======  ================================= =============
``service:grokbot``           service submit, read, notification         demo, demo-grok
                                      send/receive/ack, workflow.trigger
``agent:codex``               agent   execute, result.write, read        demo
``agent:deepseek``            agent   execute, result.write, read        demo-grok
``agent:mockagent``           agent   execute, result.write, read,       demo, demo-grok
                                      scheduler.run
``reviewer:chatgpt``          reviewer read, review.accept,              demo, demo-grok
                                      approval.decide
``user:alice`` (QQ 10001)     user    read, cancel                       demo
``user:bob`` (B站 uid-20002)  user    read, cancel                       demo-grok
============================  ======  ================================= =============

No default subject holds ``admin``, ``shell`` or ``filesystem`` capabilities.
``GrokBot`` intentionally has no ``task.cancel``, ``task.execute``,
``task.result.write``, ``approval.decide``, ``review.accept`` or
``scheduler.run`` scope.
"""
from dataclasses import dataclass, replace
from hashlib import sha256
from secrets import token_hex
import re


# ---------------------------------------------------------------------------
# Scope vocabulary
# ---------------------------------------------------------------------------

#: Read/submit/cancel task lifecycle.
SCOPE_TASK_SUBMIT = "task.submit"
SCOPE_TASK_READ = "task.read"
SCOPE_TASK_CANCEL = "task.cancel"

#: Internal execution plane (executors only; never exposed to GrokBot).
SCOPE_TASK_EXECUTE = "task.execute"
SCOPE_TASK_RESULT_WRITE = "task.result.write"
SCOPE_SCHEDULER_RUN = "scheduler.run"

#: Approved workflow trigger (GrokBot default).
SCOPE_WORKFLOW_TRIGGER = "workflow.trigger"

#: Notification outbox.
SCOPE_NOTIFICATION_SEND = "notification.send"
SCOPE_NOTIFICATION_RECEIVE = "notification.receive"
SCOPE_NOTIFICATION_ACK = "notification.ack"

#: Independent review / approval decisions.
SCOPE_REVIEW_ACCEPT = "review.accept"
SCOPE_APPROVAL_DECIDE = "approval.decide"

#: Platform administration.  No V2.4 default subject holds this scope.
SCOPE_ADMIN = "admin"

ALL_SCOPES = frozenset({
    SCOPE_TASK_SUBMIT, SCOPE_TASK_READ, SCOPE_TASK_CANCEL,
    SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE, SCOPE_SCHEDULER_RUN,
    SCOPE_WORKFLOW_TRIGGER,
    SCOPE_NOTIFICATION_SEND, SCOPE_NOTIFICATION_RECEIVE, SCOPE_NOTIFICATION_ACK,
    SCOPE_REVIEW_ACCEPT, SCOPE_APPROVAL_DECIDE, SCOPE_ADMIN,
})

#: Capabilities are advisory task-type tags, not permissions.
CAPABILITY_PYTHON_BUILD = "python.build"
CAPABILITY_PYTHON_REVIEW = "python.review"
ALL_CAPABILITIES = frozenset({CAPABILITY_PYTHON_BUILD, CAPABILITY_PYTHON_REVIEW})

#: Task types accepted by the mock gateway.
ALL_TASK_TYPES = frozenset({CAPABILITY_PYTHON_BUILD, CAPABILITY_PYTHON_REVIEW})

#: Known projects in the synthetic environment.  Grants are still per subject.
ALL_PROJECTS = frozenset({"demo", "demo-grok"})

KIND_SERVICE = "service"
KIND_AGENT = "agent"
KIND_REVIEWER = "reviewer"
KIND_USER = "user"
ALL_KINDS = frozenset({KIND_SERVICE, KIND_AGENT, KIND_REVIEWER, KIND_USER})

CHANNELS = frozenset({"qq", "bilibili"})

_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")


class V24Error(Exception):
    """Structured platform error shared by the V2.4 mock modules."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status = int(status)
        self.code = str(code)

    def as_dict(self):
        return {"status": self.status, "code": self.code}

    def __repr__(self):  # pragma: no cover - debugging aid
        return "V24Error(%d, %r)" % (self.status, self.code)


def mask_ref(value):
    """Return an opaque, stable reference for a synthetic external id."""
    return "ref_" + sha256(str(value).encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class Subject:
    """An immutable, server-resolved principal."""

    subject_id: str
    kind: str
    scopes: frozenset
    projects: frozenset
    capabilities: frozenset = frozenset()
    enabled: bool = True
    display_name: str = ""
    channel_bindings: tuple = ()

    def may(self, scope):
        return self.enabled and scope in self.scopes

    def may_any(self, scopes):
        return self.enabled and bool(self.scopes.intersection(scopes))


def _as_frozenset(values, allowed, what):
    if isinstance(values, (str, bytes)):
        raise ValueError("%s must be an iterable of strings" % what)
    result = frozenset(values)
    if not result:
        return result
    for value in result:
        if not isinstance(value, str) or value not in allowed:
            raise ValueError("unknown %s: %r" % (what, value))
    return result


class IdentityRegistry:
    """Server-side credential -> subject mapping for the V2.4 mock."""

    def __init__(self, subjects=()):
        self._subjects = {}
        self._tokens = {}
        self._token_by_subject = {}
        self._bindings = {}
        for subject in subjects:
            self.register(subject)

    # -- provisioning (host side, never reachable from an adapter) ---------
    def register(self, subject, token=None):
        if not isinstance(subject, Subject):
            raise ValueError("subject must be a Subject")
        if not _ID_RE.fullmatch(subject.subject_id):
            raise ValueError("invalid subject_id: %r" % (subject.subject_id,))
        if subject.subject_id in self._subjects:
            raise ValueError("duplicate subject: %s" % subject.subject_id)
        if subject.kind not in ALL_KINDS:
            raise ValueError("unknown kind: %r" % (subject.kind,))
        scopes = _as_frozenset(subject.scopes, ALL_SCOPES, "scope")
        projects = _as_frozenset(subject.projects, ALL_PROJECTS, "project")
        capabilities = _as_frozenset(subject.capabilities, ALL_CAPABILITIES,
                                     "capability")
        bindings = []
        for binding in subject.channel_bindings:
            if (not isinstance(binding, tuple) or len(binding) != 2
                    or binding[0] not in CHANNELS
                    or not isinstance(binding[1], str)
                    or not 1 <= len(binding[1]) <= 64):
                raise ValueError("invalid channel binding: %r" % (binding,))
            if (binding[0], binding[1]) in self._bindings:
                raise ValueError("duplicate channel binding: %r" % (binding,))
            bindings.append(binding)
        frozen = replace(subject, scopes=scopes, projects=projects,
                         capabilities=capabilities,
                         channel_bindings=tuple(bindings))
        self._subjects[frozen.subject_id] = frozen
        credential = token or ("mock-v24-" + frozen.kind + "-" + token_hex(18))
        if credential in self._tokens:
            raise ValueError("duplicate credential token")
        self._tokens[credential] = frozen.subject_id
        self._token_by_subject[frozen.subject_id] = credential
        for binding in bindings:
            self._bindings[binding] = frozen.subject_id
        return credential

    def credential_for(self, subject_id):
        """Return the synthetic credential for a subject (mock host helper).

        A real deployment would load this from a secret store; the adapter
        never has an API to fetch credentials.
        """
        try:
            return self._token_by_subject[subject_id]
        except KeyError:
            raise KeyError(subject_id)

    def __contains__(self, subject_id):
        return subject_id in self._subjects

    def get(self, subject_id):
        try:
            return self._subjects[subject_id]
        except KeyError:
            raise V24Error(404, "SUBJECT_NOT_FOUND")

    def subjects(self):
        return tuple(self._subjects[key] for key in sorted(self._subjects))

    # -- authentication ----------------------------------------------------
    def authenticate(self, credential):
        if not isinstance(credential, str) or not credential:
            raise V24Error(401, "UNAUTHENTICATED")
        subject_id = self._tokens.get(credential)
        if subject_id is None:
            raise V24Error(401, "UNAUTHENTICATED")
        subject = self._subjects.get(subject_id)
        if subject is None or not subject.enabled:
            raise V24Error(403, "SUBJECT_DISABLED")
        return subject

    def resolve_channel(self, channel, external_id):
        """Map a QQ/B站 sender to its bound user subject (server-side)."""
        if channel not in CHANNELS:
            raise V24Error(400, "UNKNOWN_CHANNEL")
        subject_id = self._bindings.get((channel, external_id))
        if subject_id is None:
            raise V24Error(403, "UNKNOWN_CHANNEL_USER")
        subject = self._subjects[subject_id]
        if not subject.enabled:
            raise V24Error(403, "SUBJECT_DISABLED")
        return subject

    def has_channel_binding(self, channel, external_id):
        return (channel, external_id) in self._bindings

    # -- server-side mutations (host / operator only in the mock) ----------
    def disable(self, subject_id):
        return self._replace(subject_id, enabled=False)

    def enable(self, subject_id):
        return self._replace(subject_id, enabled=True)

    def revoke_project(self, subject_id, project):
        subject = self.get(subject_id)
        if project not in subject.projects:
            raise V24Error(404, "PROJECT_UNAVAILABLE")
        return self._replace(subject_id, projects=subject.projects - {project})

    def grant_project(self, subject_id, project):
        subject = self.get(subject_id)
        if project not in ALL_PROJECTS:
            raise ValueError("unknown project: %r" % (project,))
        return self._replace(subject_id, projects=subject.projects | {project})

    def grant_scope(self, subject_id, scope):
        subject = self.get(subject_id)
        if scope not in ALL_SCOPES:
            raise ValueError("unknown scope: %r" % (scope,))
        return self._replace(subject_id, scopes=subject.scopes | {scope})

    def _replace(self, subject_id, **changes):
        current = self.get(subject_id)
        updated = replace(current, **changes)
        self._subjects[subject_id] = updated
        return updated

    # -- contract view -----------------------------------------------------
    def matrix(self):
        """Deterministic permission matrix used by the generated contract."""
        return {
            subject.subject_id: {
                "kind": subject.kind,
                "enabled": subject.enabled,
                "scopes": sorted(subject.scopes),
                "projects": sorted(subject.projects),
                "capabilities": sorted(subject.capabilities),
                "channel_bindings": [
                    {"channel": channel, "external_ref": mask_ref(external_id)}
                    for channel, external_id in subject.channel_bindings
                ],
            }
            for subject in self.subjects()
        }


def default_registry():
    """Build the deterministic V2.4 synthetic subject registry."""
    return IdentityRegistry([
        Subject(
            subject_id="service:grokbot",
            kind=KIND_SERVICE,
            scopes=frozenset({
                SCOPE_TASK_SUBMIT, SCOPE_TASK_READ,
                SCOPE_WORKFLOW_TRIGGER,
                SCOPE_NOTIFICATION_SEND, SCOPE_NOTIFICATION_RECEIVE,
                SCOPE_NOTIFICATION_ACK,
            }),
            projects=frozenset({"demo", "demo-grok"}),
            capabilities=frozenset(),
            display_name="GrokBot ingress service (synthetic)",
        ),
        Subject(
            subject_id="agent:codex",
            kind=KIND_AGENT,
            scopes=frozenset({SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE,
                              SCOPE_TASK_READ}),
            projects=frozenset({"demo"}),
            capabilities=frozenset({CAPABILITY_PYTHON_BUILD}),
            display_name="Codex executor (synthetic)",
        ),
        Subject(
            subject_id="agent:deepseek",
            kind=KIND_AGENT,
            scopes=frozenset({SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE,
                              SCOPE_TASK_READ}),
            projects=frozenset({"demo-grok"}),
            capabilities=frozenset({CAPABILITY_PYTHON_BUILD}),
            display_name="DeepSeek executor (synthetic)",
        ),
        Subject(
            subject_id="agent:mockagent",
            kind=KIND_AGENT,
            scopes=frozenset({SCOPE_TASK_EXECUTE, SCOPE_TASK_RESULT_WRITE,
                              SCOPE_TASK_READ, SCOPE_SCHEDULER_RUN}),
            projects=frozenset({"demo", "demo-grok"}),
            capabilities=frozenset({CAPABILITY_PYTHON_BUILD,
                                    CAPABILITY_PYTHON_REVIEW}),
            display_name="Mock executor / mock scheduler (synthetic)",
        ),
        Subject(
            subject_id="reviewer:chatgpt",
            kind=KIND_REVIEWER,
            scopes=frozenset({SCOPE_TASK_READ, SCOPE_REVIEW_ACCEPT,
                              SCOPE_APPROVAL_DECIDE}),
            projects=frozenset({"demo", "demo-grok"}),
            capabilities=frozenset({CAPABILITY_PYTHON_REVIEW}),
            display_name="ChatGPT independent reviewer (synthetic)",
        ),
        Subject(
            subject_id="user:alice",
            kind=KIND_USER,
            scopes=frozenset({SCOPE_TASK_READ, SCOPE_TASK_CANCEL}),
            projects=frozenset({"demo"}),
            display_name="Bound QQ user (synthetic)",
            channel_bindings=(("qq", "10001"),),
        ),
        Subject(
            subject_id="user:bob",
            kind=KIND_USER,
            scopes=frozenset({SCOPE_TASK_READ, SCOPE_TASK_CANCEL}),
            projects=frozenset({"demo-grok"}),
            display_name="Bound Bilibili user (synthetic)",
            channel_bindings=(("bilibili", "uid-20002"),),
        ),
    ])