"""Platform policy and coordination around the existing Worker."""

from contextvars import ContextVar
import json
import logging
from pathlib import Path

from worker.worker import pai_worker as worker

from .agents import AgentAdapter, MockAgent, Work
from .storage import DemoStore

PROJECT = "demo"
SCENARIOS = ("noop", "review", "fail")
ACTOR = ContextVar("actor", default="worker:local")


class APIError(Exception):
    def __init__(self, status, code, detail=None):
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail


class MockEngine(worker.Engine):
    """Reuse the Worker run pipeline with one explicitly injected executor."""

    def __init__(self, root, store, adapter: AgentAdapter):
        super().__init__(root, store=store)
        self.adapter = adapter

    def _record(self, task_id, type_, from_state, to_state, task,
                payload=None, actor="worker:local"):
        return super()._record(task_id, type_, from_state, to_state, task,
                               payload, ACTOR.get() if actor == "worker:local" else actor)

    def _execute(self, task, ticket, audit_id, expected_revision):
        action = task["action"]
        if (action["kind"] != "demo.noop" or ticket is not None
                or action["target_scope"] != ["repo:demo"]):
            raise worker.ExecError("MOCK_SCOPE_DENIED")
        scenario = action["params"].get("note")
        if scenario not in self.adapter.capabilities:
            raise worker.ExecError("MOCK_SCOPE_DENIED")
        if scenario == "review" and not task["approval_ref"]:
            raise worker.ExecError("APPROVAL_REQUIRED")
        outcome = self.adapter.execute(
            Work(task["task_id"], PROJECT, task["attempt"], scenario))
        if outcome.error_code:
            raise worker.ExecError(outcome.error_code)
        return {
            "agent_id": self.adapter.agent_id,
            "exit_code": 0,
            "message": outcome.message,
            "simulated": True,
            "usage": {"input_tokens": 0, "output_tokens": 0, "cost_micros": 0},
        }


class Platform:
    def __init__(self, state_dir, extra_adapters=()):
        root = Path(state_dir).resolve()
        adapters = (MockAgent(), *extra_adapters)
        if len({agent.agent_id for agent in adapters}) != len(adapters):
            raise ValueError("DUPLICATE_AGENT")
        store = DemoStore(root, PROJECT)
        self.engines = {agent.agent_id: MockEngine(root, store, agent) for agent in adapters}
        self.engine = self.engines["mock-local"]

    def close(self):
        self.engine.close()

    def agents(self):
        return [{"agent_id": agent.agent_id, "kind": "mock",
                 "capabilities": list(agent.capabilities), "state": "ready"}
                for agent in (engine.adapter for engine in self.engines.values())]

    def _owned_task(self, task_id):
        if not self.engine.store.owns_task(task_id):
            logging.warning("Mock access denied: task outside project or unknown")
            raise APIError(404, "NOT_FOUND")
        return self.engine.get(task_id)

    @staticmethod
    def _agent_can_run(engine, task):
        action = task["action"]
        return (action["kind"] == "demo.noop"
                and action["target_scope"] == ["repo:" + engine.store.project]
                and not task.get("credential_ref")
                and action["params"].get("note") in engine.adapter.capabilities)

    def _check_agent_scope(self, engine, task):
        if not self._agent_can_run(engine, task):
            logging.warning("Mock dispatch denied: task outside configured Agent scope")
            raise APIError(404, "NOT_FOUND")

    def _view(self, task):
        approval_id = task["approval_ref"]
        approval = self.engine.store.read_approval(approval_id) if approval_id else None
        return {
            "task_id": task["task_id"],
            "project_id": PROJECT,
            "scenario": task["action"]["params"]["note"],
            "state": task["state"],
            "revision": task["revision"],
            "attempt": task["attempt"],
            "created_at": task["created_at"],
            "updated_at": task["updated_at"],
            "error_code": task["error"]["code"] if task["error"] else None,
            "approval": {"approval_id": approval_id, "state": approval["state"]}
            if approval else None,
        }

    def _write_gate(self):
        """V2.3.1: a degraded migration-evidence database accepts no writes.

        Set by the orchestrator after the reopen health check. Legacy demo
        endpoints share the same database, so they are gated here as well.
        """
        if getattr(self.engine.store, "v231_write_blocked", False):
            raise APIError(503, "MIGRATION_" + getattr(
                self.engine.store, "v231_health", "DEGRADED") + "_READ_ONLY")

    def submit(self, key, scenario, *, namespace="operator"):
        self._write_gate()
        action = {
            "kind": "demo.noop",
            "target_scope": ["repo:demo"],
            "params": {"note": scenario},
            "inputs_digest": "sha256:" + worker.sha256_hex(scenario.encode("ascii")),
        }
        scoped_key = worker.sha256_hex(f"demo\x00{namespace}\x00{key}".encode("ascii"))
        with self.engine.store.transaction():
            task, replay = self.engine.create({"request_key": scoped_key, "action": action})
            if replay:
                self._owned_task(task["task_id"])
                if task["request_key"] != scoped_key:
                    logging.error("Mock submission replay denied: mismatched task binding")
                    raise APIError(500, "SUBMISSION_BINDING_INVALID")
                if task["action"] != action:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT")
            else:
                self.engine.store.register_task(task['task_id'])
                task = self.engine.enqueue(task["task_id"])
                if scenario == "review":
                    task, _ = self.engine.request_approval(task["task_id"])
            return self._view(task), replay

    def task(self, task_id):
        with self.engine.store.transaction():
            return self._view(self._owned_task(task_id))

    def approval(self, task_id, approved, revision):
        self._write_gate()
        with self.engine.store.transaction():
            self._owned_task(task_id)
            if self.engine.store.workflow_task(task_id):
                raise APIError(404, "NOT_FOUND")
            task = self.engine.grant_approval(
                task_id, approver_id=ACTOR.get(), approved=approved,
                expected_revision=revision)
            return self._view(task)

    def cancel(self, task_id):
        self._write_gate()
        with self.engine.store.transaction():
            self._owned_task(task_id)
            if self.engine.store.workflow_task(task_id):
                raise APIError(404, "NOT_FOUND")
            _, task = self.engine.request_cancel(task_id, requested_by=ACTOR.get())
            return self._view(task)

    def dispatch_next(self, key, agent_id="mock-local", task_id=None):
        self._write_gate()
        engine = self.engines.get(agent_id)
        if engine is None:
            raise APIError(404, "AGENT_NOT_FOUND")
        store = engine.store
        key_hash = worker.sha256_hex(key.encode("ascii"))
        fingerprint = worker.digest({"task_id": task_id})
        with store.transaction():
            receipt = store.dispatch_receipt(agent_id, key_hash)
            if receipt is not None:
                response = json.loads(receipt["response"])
                if response is not None:
                    if response.get("project_id") != store.project:
                        logging.warning("Mock dispatch replay denied: cached project mismatch")
                        raise APIError(404, "NOT_FOUND")
                    current = self._owned_task(response["task_id"])
                    if store.workflow_task(response["task_id"]):
                        raise APIError(404, "NOT_FOUND")
                    self._check_agent_scope(engine, current)
                if receipt["fingerprint"] != fingerprint:
                    raise APIError(409, "IDEMPOTENCY_CONFLICT")
                return response

            if task_id is None:
                candidates = (engine.get(task_id) for task_id in store.project_task_ids()
                              if not store.workflow_task(task_id))
                task = min((task for task in candidates if task["state"] == "QUEUED"
                            and self._agent_can_run(engine, task)),
                           key=lambda row: (row["created_at"], row["task_id"]), default=None)
            else:
                task = self._owned_task(task_id)
                if store.workflow_task(task_id):
                    raise APIError(404, "NOT_FOUND")
                self._check_agent_scope(engine, task)
                if task["state"] != "QUEUED":
                    raise APIError(409, "TASK_NOT_QUEUED")

            response = None
            if task is not None:
                actor_token = ACTOR.set("agent:" + engine.adapter.agent_id)
                try:
                    _, task = engine.run(task["task_id"], worker.Broker())
                    response = self._view(task)
                finally:
                    ACTOR.reset(actor_token)
            store.save_dispatch_receipt(agent_id, key_hash, fingerprint, response)
            return response

    def result(self, task_id):
        with self.engine.store.transaction():
            task = self._owned_task(task_id)
            if task["state"] != "SUCCEEDED":
                raise APIError(409, "RESULT_UNAVAILABLE")
            result = self.engine.store.read_artifact(task_id, "result.json")
            if result is None:
                raise APIError(500, "RESULT_INCONSISTENT")
            return result

    def audit(self, task_id):
        with self.engine.store.transaction():
            self._owned_task(task_id)
            return self.engine.ledger(task_id)
