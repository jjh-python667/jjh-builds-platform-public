"""Read-only goals and protected requests using the workflow ledger."""

from contextlib import nullcontext, suppress
import json

from .approval_identity import canonical_identity, independently_reviewed
from .intelligence.safety_conformal import PROTECTED_FLEET
from .service import APIError
from .workflow_ledger import WORKFLOW_APPROVAL, WorkflowLedger


class Goals:
    def __init__(self, evolution):
        self.evolution = evolution
        self.ledger = WorkflowLedger(evolution.gw)
        self.ledger.interrupted_on_restart("inspect")

    def create(self, actor, body, key):
        if body == {"kind": "inspect"}:
            return self.ledger.create(actor, "inspect", body, key)
        if (set(body) == {"kind", "vm_id"} and body["kind"] == "protected_vm"
                and isinstance(body["vm_id"], str) and body["vm_id"] in PROTECTED_FLEET):
            job = self.ledger.create(actor, "protected_vm", body, key, requires_approval=True)
            if job["status"] == "awaiting_approval":
                with suppress(APIError, OSError):
                    self.evolution.push.goal_review(body["vm_id"], job["approval_id"])
            return job
        raise APIError(400, "INVALID_GOAL")

    def decide(self, approval_id, actor, approved):
        if not WORKFLOW_APPROVAL.fullmatch(approval_id):
            raise APIError(404, "NOT_FOUND")
        engine = self.evolution
        with engine.gw.transaction() as db:
            job = self._pending_review(db, approval_id, actor, approved)
        if job["status"] != "awaiting_approval":
            return job
        warmup = engine.warmup
        if approved:
            if warmup is None or warmup.entitlements is None:
                raise APIError(503, "VM_GUEST_AGENT_REQUIRED")
            warmup.entitlements.require_live_review(job["request"]["vm_id"])
        with engine.gw.transaction() as db:
            job = self._pending_review(db, approval_id, actor, approved)
            if job["status"] != "awaiting_approval":
                return job
            ident = job["job_id"]
            result = None
            now = engine.gw.clock()
            if approved:
                if not 0 <= now - job["created_at"] < 900:
                    raise APIError(409, "WARMUP_APPROVAL_EXPIRED")
                child = warmup.request_manual(job["requested_by"], job["request"]["vm_id"], "live",
                                              db=db, workflow_job_id=ident)
                linked = engine._job(db, child["job_id"])
                engine._apply_review(db, linked, actor, approved, now)
                result = {"warmup_job_id": linked["job_id"]}
            job = self.ledger.change(ident, "approve" if approved else "reject", "review:" + approval_id,
                                     job["version"], actor, result=result, resume_payload=result, connection=db)
        engine._wake.set()
        return job

    def _pending_review(self, db, approval_id, actor, approved):
        row = db.execute("SELECT * FROM workflow_jobs WHERE kind='protected_vm' AND approval_id=?",
                         (approval_id,)).fetchone()
        if row is None:
            raise APIError(404, "NOT_FOUND")
        if not independently_reviewed(row["requested_by"], actor):
            raise APIError(403, "EVOLUTION_SELF_APPROVAL")
        if row["status"] != "awaiting_approval":
            previous = db.execute("""SELECT event,actor FROM workflow_transitions WHERE job_id=? AND idempotency_key=?""",
                                  (row["job_id"], "review:" + approval_id)).fetchone()
            if not previous or tuple(previous) != ("approve" if approved else "reject", canonical_identity(actor)):
                raise APIError(409, "EVOLUTION_APPROVAL_DECIDED")
        return self.ledger._view(row)

    def follow_warmup(self, db, spec, child_id, code=None):
        ident = spec.get("workflow_job_id")
        if not ident:
            return
        row = self.ledger._load(db, ident)
        link = json.loads(row["result"] or "{}")
        if link.get("warmup_job_id") != child_id:
            raise APIError(409, "WORKFLOW_WARMUP_LINK_INVALID")
        if row["status"] in {"cancelled", "succeeded", "failed", "interrupted"}:
            return
        event = {None: "start", "PROBE_PASSED": "succeed", "RISK_PAUSED": "pause",
                 "INTERRUPTED": "interrupt", "DISPATCH_CANCELLED": "cancel"}.get(code, "fail")
        result = {**link, "code": code} if code is not None else link
        self.ledger.change(ident, event, f"warmup:{child_id}:{event}", row["version"], "service",
                           result=result, resume_payload=result, connection=db)

    def cancel_protected(self, actor, job, key, version):
        warmup = self.evolution.warmup
        with (warmup.lock if warmup else nullcontext()), self.evolution.gw.transaction() as db:
            cancelled = self.ledger.change(job["job_id"], "cancel", key, version, actor,
                                           owner_only=True, connection=db)
            child_id = (cancelled["result"] or {}).get("warmup_job_id")
            if child_id and warmup:
                warmup.cancel_locked(db, child_id)
            return cancelled

    def tick(self):
        job = self.ledger.oldest_queued("inspect")
        if job is None:
            return
        job_id, version = job["job_id"], job["version"]
        try:
            running = self.ledger.change(job_id, "start", f"worker:start:{version}", version, "service",
                                         resume_payload={"step": "inspect_host"})
        except APIError as exc:
            if exc.code == "WORKFLOW_VERSION_CONFLICT":
                return
            raise
        version = running["version"]
        try:
            observed = self.evolution.host.observe(self.evolution.gw.clock())
            safety = self.evolution.safety
            result = {"checks": {name: value[0] for name, value in observed.items()},
                      "cbf": safety.state().barrier if safety is not None else None}
            event = "succeed"
        except (APIError, OSError, ValueError, RuntimeError):
            result = {"code": "INSPECTION_FAILED"}
            event = "fail"
        try:
            self.ledger.change(job_id, event, f"worker:finish:{version}", version, "service",
                               result=result, resume_payload={"step": "record_inspection"})
        except APIError as exc:
            if exc.code != "WORKFLOW_VERSION_CONFLICT":
                raise

    def route(self, handler, actor, match):
        job_id, action = match.groups()
        if handler.command == "GET" and not action:
            return (200, self.ledger.get(actor, job_id)) if job_id else (200, {"items": self.ledger.list(actor)})
        if handler.command != "POST" or (job_id and action is None):
            raise APIError(404, "NOT_FOUND")
        keys = handler.headers.get_all("Idempotency-Key", [])
        if len(keys) != 1:
            raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
        body = handler._body()
        if job_id is None:
            job = self.create(actor, body, keys[0])
            if job["status"] == "awaiting_approval":
                return 403, {"error": "EVOLUTION_APPROVAL_REQUIRED", "approval_id": job["approval_id"], "goal": job}
            self.evolution._wake.set()
            return 202, {"goal": job}
        if set(body) != {"version"}:
            raise APIError(400, "INVALID_GOAL")
        job = self.ledger.get(actor, job_id)
        if job["kind"] != "inspect":
            if action != "cancel":
                raise APIError(403, "EVOLUTION_APPROVAL_REQUIRED")
            return 200, {"goal": self.cancel_protected(actor, job, keys[0], body["version"])}
        updated = self.ledger.change(job_id, action, keys[0], body["version"], actor, owner_only=True,
                                     resume_payload={"step": "inspect_host"} if action == "pause" else None)
        self.evolution._wake.set()
        return 200, {"goal": updated}
