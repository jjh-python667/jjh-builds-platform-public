"""Persist and assemble the M7 run topology."""

import json
import re
from datetime import datetime, timezone
from uuid import uuid4

TYPES = {"root", "workflow", "subagent", "tool"}
STATUSES = {"pending", "running", "waiting", "done", "failed", "paused"}
WAKEABLE = {"waiting", "failed", "paused"}
TERMINAL = {"done", "failed"}
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,160}")


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Topology:
    def __init__(self, db):
        self.db = db

    def upsert(self, node_id, **data):
        if not IDENTIFIER.fullmatch(node_id):
            raise ValueError("Invalid node ID")
        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM agent_nodes WHERE node_id=?", (node_id,)).fetchone()
            node = dict(previous) if previous else {}
            identity = ("run_id", "parent_id", "node_type")
            if previous and any(key in data and data[key] != node[key] for key in identity):
                raise ValueError("Node identity cannot change")
            node.update({key: data[key] for key in (*identity, "name", "role_tag", "status",
                                                  "message", "progress_text", "model_name") if key in data})
            node.setdefault("parent_id", None)
            node.setdefault("status", "pending")
            for key in ("role_tag", "message", "progress_text", "model_name"):
                node.setdefault(key, "")
            kind, run_id, parent = (node.get(key) for key in ("node_type", "run_id", "parent_id"))
            if (kind not in TYPES or not isinstance(run_id, str) or not IDENTIFIER.fullmatch(run_id)
                    or run_id == "latest" or not node.get("name") or node["status"] not in STATUSES):
                raise ValueError("Invalid topology node")
            if kind == "root":
                if parent is not None or db.execute(
                    "SELECT 1 FROM agent_nodes WHERE run_id=? AND node_type='root' AND node_id<>?",
                    (run_id, node_id),
                ).fetchone():
                    raise ValueError("A run may have only one root")
            else:
                ancestor = db.execute("SELECT run_id,node_type FROM agent_nodes WHERE node_id=?", (parent,)).fetchone()
                expected = "root" if kind == "workflow" else "workflow"
                if ancestor is None or tuple(ancestor) != (run_id, expected):
                    raise ValueError("Parent must exist in the same run at the preceding layer")
            now = data.get("updated_at") or timestamp()
            started = data.get("started_at") or now
            finished = data.get("finished_at")
            for value in (now, started, finished):
                if value is not None:
                    if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
                        raise ValueError("Invalid topology timestamp")
            if previous and data.get("updated_at") and now < previous["updated_at"]:
                return dict(previous)
            node.update(node_id=node_id, updated_at=now)
            node.setdefault("started_at", started)
            node.setdefault("detail_json", "{}")
            if "detail" in data:
                node["detail_json"] = json.dumps(data["detail"], ensure_ascii=False, allow_nan=False)
            node["finished_at"] = (finished or node.get("finished_at") or now) if node["status"] in TERMINAL else None
            if node["status"] not in WAKEABLE:
                node["wake_requested"] = 0
            node.setdefault("wake_requested", 0)
            columns = tuple(node)
            update = ",".join(f"{key}=excluded.{key}" for key in columns if key != "node_id")
            db.execute(
                f"INSERT INTO agent_nodes ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)}) "
                f"ON CONFLICT(node_id) DO UPDATE SET {update}", tuple(node.values()),
            )
        return node

    def wake(self, node_id):
        with self.db.connect() as db:
            row = db.execute("""
                UPDATE agent_nodes SET wake_requested=1,updated_at=?
                WHERE node_id=? AND status IN ('waiting','paused','failed') AND node_type IN ('subagent','tool')
                  AND COALESCE(json_extract(detail_json,'$.wake_supported'), 1) <> 0
                RETURNING run_id,node_id,wake_requested
                """, (timestamp(), node_id)).fetchone()
            if row is None:
                raise LookupError("No wakeable node with that ID")
            return dict(row)

    def consume(self, run_id):
        with self.db.connect() as db:
            rows = db.execute("""
                UPDATE agent_nodes SET wake_requested=0,updated_at=?
                WHERE run_id=? AND wake_requested=1 RETURNING node_id
                """, (timestamp(), run_id)).fetchall()
            return sorted(row[0] for row in rows)

    def runs(self):
        with self.db.connect() as db:
            rows = db.execute("""
                SELECT root.run_id, root.name, root.started_at, root.finished_at, root.status,
                       (SELECT count(*) FROM agent_nodes AS node WHERE node.run_id=root.run_id) AS node_count
                FROM agent_nodes AS root WHERE root.node_type='root'
                ORDER BY root.started_at DESC, root.rowid DESC LIMIT 100
                """)
            return [dict(row) for row in rows]

    def tree(self, run_id="latest"):
        with self.db.connect() as db:
            if run_id == "latest":
                row = db.execute("""SELECT run_id FROM agent_nodes WHERE node_type='root'
                                    ORDER BY started_at DESC,rowid DESC LIMIT 1""").fetchone()
                run_id = row[0] if row else None
            rows = [dict(row) for row in db.execute(
                "SELECT * FROM agent_nodes WHERE run_id=? ORDER BY started_at,rowid", (run_id,),
            )]
        counts = dict.fromkeys(sorted(STATUSES), 0)
        nodes = {row["node_id"]: dict(row, children=[]) for row in rows}
        roots = []
        for row in rows:
            counts[row["status"]] += 1
            node = nodes[row["node_id"]]
            if row["parent_id"] is None:
                roots.append(node)
            else:
                nodes[row["parent_id"]]["children"].append(node)
        return {"run_id": run_id, "roots": roots, "counts": counts, "events": rows}


class Run:
    def __init__(self, pulse, name, roles, *, run_id=None, leaf_type="subagent", retryable=True, bus=None):
        from orchestrator.core.event_bus import DevPulseSubscriber, EventBus

        self.bus = bus if bus is not None else EventBus(DevPulseSubscriber(pulse, synchronous_topology=True))
        self.id = run_id or uuid4().hex
        self.workflow = f"{self.id}-workflow"
        self.roles = dict(roles)
        self.leaf_type = leaf_type
        self.retryable = retryable
        self.name = name

    def start(self):
        self._emit(self.id, None, "running", name="18767", node_type="root")
        self._emit(self.workflow, self.id, "running", name=self.name, node_type="workflow",
                   progress_text=f"0/{len(self.roles)} 成员")
        for key, label in self.roles.items():
            self.leaf(key, "pending", label=label)

    def node_id(self, key):
        return f"{self.id}-{key}"

    def leaf(self, key, status, *, label=None, **fields):
        if not self.retryable:
            fields["detail"] = dict(fields.get("detail", {}), wake_supported=False)
        return self._emit(self.node_id(key), self.workflow, status, name=label or self.roles[key],
                          node_type=self.leaf_type, role_tag=key, **fields)

    def progress(self, completed, status="running"):
        fields = {"progress_text": f"{completed}/{len(self.roles)} 成员"}
        self._emit(self.workflow, self.id, status, **fields)
        self._emit(self.id, None, status, **fields)

    def _emit(self, node_id, parent_id, status, **fields):
        from orchestrator.core.event_bus import PlatformEvent

        event = PlatformEvent("topology", self.id, node_id, parent_id,
                              worker=fields.get("role_tag", "system"),
                              action="topology", status=status, payload=fields)
        return self.bus.emit(event).get("DevPulseSubscriber")
