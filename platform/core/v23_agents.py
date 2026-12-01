"""Persisted registry and project-scoped capability matching."""
import json
from uuid import uuid4

from .service import APIError, PROJECT


CAPABILITIES = {"python.write", "python.review"}
MODES = {"online", "offline", "disabled"}


def json_text(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class AgentRegistry:
    def __init__(self, clock, audit):
        self.clock = clock
        self.audit = audit

    def seed(self, conn):
        for agent_id, name, capability in (
                ("mock-v23-writer", "Mock Agent A", "python.write"),
                ("mock-v23-reviewer", "Mock Agent B", "python.review")):
            if not conn.execute("SELECT 1 FROM v23_agents WHERE agent_id=?", (agent_id,)).fetchone():
                self.create(conn, {"name": name, "capabilities": [capability]}, agent_id)

    def create(self, conn, data, internal_id=None):
        now = self.clock()
        agent_id = internal_id or "agt_" + uuid4().hex
        info = self._validated(data, {})
        conn.execute("INSERT INTO v23_agents VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (agent_id, info["name"], "mock", "mock", info["status"],
                      json_text(info["capabilities"]), json_text(info["supported_task_types"]),
                      json_text(info["project_permissions"]), now, now))
        self.audit(conn, None, "agent.registered", {"agent_id": agent_id})
        return self.get(conn, agent_id)

    def get(self, conn, agent_id):
        row = conn.execute("SELECT * FROM v23_agents WHERE agent_id=?", (agent_id,)).fetchone()
        if row is None:
            raise APIError(404, "AGENT_NOT_FOUND")
        return self._view(conn, row)

    def list(self, conn):
        rows = conn.execute("SELECT * FROM v23_agents ORDER BY created_at, rowid").fetchall()
        return [self._view(conn, row) for row in rows]

    def update(self, conn, agent_id, data):
        current = self.get(conn, agent_id)
        if current["status"] == "busy":
            raise APIError(409, "AGENT_BUSY")
        info = self._validated(data, current)
        conn.execute(
            """UPDATE v23_agents SET name=?,mode=?,capabilities=?,supported_task_types=?,
               project_permissions=?,updated_at=? WHERE agent_id=?""",
            (info["name"], info["status"], json_text(info["capabilities"]),
             json_text(info["supported_task_types"]), json_text(info["project_permissions"]),
             self.clock(), agent_id))
        self.audit(conn, None, "agent.updated", {"agent_id": agent_id, "fields": sorted(data)})
        return self.get(conn, agent_id)

    def match(self, conn, workflow, phase, only=None):
        for agent in self.list(conn):
            agent_id = agent["agent_id"]
            if only is not None and agent_id != only:
                continue
            writer = workflow["writer_id"]
            is_independent = agent_id != writer if phase == "review" else not writer or writer == agent_id
            if is_independent and self._eligible(agent, workflow, phase):
                return agent_id
        return None

    def availability(self, conn, agent_id, workflow, phase):
        """Return ``(True, None)`` when the agent may execute this phase now.

        Otherwise return ``(False, reason)`` with a stable machine reason such as
        ``offline``, ``disabled``, ``project_scope``, ``capability``,
        ``task_type`` or ``busy``. Used to decide rework reassignment.
        """
        try:
            agent = self.get(conn, agent_id)
        except APIError:
            return False, "not_found"
        if agent["status"] == "disabled":
            return False, "disabled"
        if agent["status"] == "offline":
            return False, "offline"
        if agent["status"] == "busy":
            return False, "busy"
        if workflow["project"] not in agent["project_permissions"]:
            return False, "project_scope"
        if workflow["task_type"] not in agent["supported_task_types"]:
            return False, "task_type"
        if "python." + phase not in agent["capabilities"]:
            return False, "capability"
        if phase == "review" and agent_id == workflow["writer_id"]:
            return False, "not_independent"
        return True, None

    def match_substitute(self, conn, workflow, phase, exclude=()):
        """First eligible agent for a phase, in stable registry order.

        Used for rework reassignment when the original agent cannot continue.
        Reviewer independence from the current writer is still enforced.
        """
        excluded = set(exclude)
        for agent in self.list(conn):
            agent_id = agent["agent_id"]
            if agent_id in excluded:
                continue
            if phase == "review" and agent_id == workflow["writer_id"]:
                continue
            if self._eligible(agent, workflow, phase):
                return agent_id
        return None

    @staticmethod
    def _eligible(agent, workflow, phase):
        return (agent["status"] == "online"
                and workflow["project"] in agent["project_permissions"]
                and workflow["task_type"] in agent["supported_task_types"]
                and "python." + phase in agent["capabilities"])

    @staticmethod
    def _view(conn, row):
        data = dict(row)
        status = data.pop("mode")
        if status == "online" and conn.execute(
                "SELECT 1 FROM v23_executions WHERE agent_id=? AND state='running'",
                (data["agent_id"],)).fetchone():
            status = "busy"
        data["status"] = status
        for field in ("capabilities", "supported_task_types", "project_permissions"):
            data[field] = json.loads(data[field])
        return data

    @staticmethod
    def _validated(data, current):
        defaults = {"status": "online", "supported_task_types": ["python"],
                    "project_permissions": [PROJECT], "provider": "mock", "adapter_type": "mock"}
        fields = set(defaults) | {"name", "capabilities"}
        if not data or set(data) - fields:
            raise APIError(400, "INVALID_AGENT")
        info = {**defaults, **current, **data}
        if (not isinstance(info.get("name"), str) or not 1 <= len(info["name"].strip()) <= 80
                or not isinstance(info["status"], str) or info["status"] not in MODES
                or info["provider"] != "mock" or info["adapter_type"] != "mock"):
            raise APIError(400, "INVALID_AGENT")
        for field, allowed in (("capabilities", CAPABILITIES), ("supported_task_types", {"python"}),
                               ("project_permissions", {PROJECT})):
            values = info.get(field)
            if (not isinstance(values, list) or len(values) > len(allowed)
                    or any(not isinstance(value, str) or value not in allowed for value in values)
                    or len(set(values)) != len(values)):
                raise APIError(400, "INVALID_AGENT_SCOPE")
        info["name"] = info["name"].strip()
        return info
