"""Immutable platform events and fault-isolated delivery."""

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from types import MappingProxyType

from orchestrator.state.event_store import EventStore

logger = logging.getLogger(__name__)


def _freeze(value):
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(map(_freeze, value))
    if value is None or isinstance(value, (str, bool, int)) or (
            isinstance(value, float) and math.isfinite(value)):
        return value
    raise ValueError("Platform event payload must contain JSON data")


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return list(map(_plain, value))
    return value


@dataclass(frozen=True, slots=True)
class PlatformEvent:
    event_type: str
    run_id: str
    node_id: str | None = None
    parent_id: str | None = None
    worker: str = "system"
    action: str = ""
    status: str = "RUNNING"
    payload: Mapping = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self):
        if isinstance(self.timestamp, str):
            object.__setattr__(self, "timestamp", datetime.fromisoformat(self.timestamp))
        if self.timestamp.utcoffset() is None:
            raise ValueError("Platform event timestamp must include a timezone")
        object.__setattr__(self, "timestamp", self.timestamp.astimezone(timezone.utc))
        if not isinstance(self.payload, Mapping):
            raise ValueError("Platform event payload must be an object")
        object.__setattr__(self, "payload", _freeze(self.payload))


class EventBus:
    def __init__(self, *subscribers):
        self.subscribers = tuple(subscribers)

    def emit(self, event: PlatformEvent):
        results = {}
        for subscriber in self.subscribers:
            name = type(subscriber).__name__
            try:
                results[name] = subscriber(event)
            except Exception as exc:
                logger.warning("Platform event subscriber failed", extra={
                    "subscriber": name, "event_type": event.event_type, "run_id": event.run_id,
                    "error_type": type(exc).__name__,
                })
        return results


class EventStoreSubscriber:
    def __init__(self, root):
        self.root = Path(root).resolve()

    def __call__(self, event):
        for name in ("state/events.db", "logs/events.jsonl", "history/snapshots"):
            path = self.root / name
            if path.resolve() != path:
                raise ValueError("Platform event storage cannot use symlinks")
        status = event.status.upper()
        verdict = {"DONE": "PASS", "FAILED": "FAIL", "CRITICAL": "FAIL", "ERROR": "FAIL",
                   "PASS_WITH_MINORS": "PASS", "DEPLOYED": "PASS"}.get(status, status)
        topology = event.event_type == "topology"
        timeline = {"topology": "platform-topology", "memory": "platform-memory"}.get(event.event_type)
        metadata = dict(_plain(event.payload.get("metadata", {})))
        metadata.setdefault("status", event.status)
        metadata.update(run_id=event.run_id, node_id=event.node_id, parent_id=event.parent_id,
                        event_type=event.event_type)
        if topology:
            metadata["topology"] = _plain(event.payload)
        return EventStore(self.root).record_event(
            str(event.payload.get("state_name", event.event_type.upper())), event.worker,
            event.action or event.event_type,
            verdict=verdict if verdict in {"PASS", "FAIL", "RUNNING", "ABORTED"} else "RUNNING",
            duration_sec=event.payload.get("duration_sec", 0), cost_cny=event.payload.get("cost_cny", 0),
            screenshot_refs=_plain(event.payload.get("screenshot_refs", ())),
            metadata=metadata,
            occurred_at=event.timestamp, require_git=False,
            timeline_id=timeline, capture_checkout=timeline is None,
        )


def ledger_line(event):
    def column(value):
        return " ".join(str(value).replace("|", " ").split())[:100]

    stamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    worker, action = column(event.worker) or "system", column(event.action or event.event_type)
    commit = column(event.payload.get("git_commit", ""))
    duration = float(event.payload.get("duration_sec", 0))
    cost = float(event.payload.get("cost_cny", 0))
    if not all(math.isfinite(value) and value >= 0 for value in (duration, cost)):
        raise ValueError("Invalid ledger duration or cost")
    return f"{stamp} | {worker} | {action} | {commit} | {duration:.6f}s | ¥{cost:.8f}\n"


class LedgerFileSubscriber:
    _lock = Lock()

    def __init__(self, root):
        root = Path(root).resolve()
        self.path = root / "logs" / "run_ledger.log"

    def __call__(self, event):
        if event.event_type == "topology":
            return None
        line = ledger_line(event).encode("utf-8")
        with self._lock:
            if self.path.resolve() != self.path:
                raise ValueError("Platform ledger cannot use symlinks")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a+b") as stream:
                if stream.seek(0, 2):
                    stream.seek(-1, 2)
                    if stream.read(1) != b"\n":
                        line = b"\n" + line
                stream.write(line)
        return self.path


class DevPulseSubscriber:
    def __init__(self, pulse, *, synchronous_topology=False):
        self.pulse = pulse
        self.synchronous_topology = synchronous_topology

    def __call__(self, event):
        if event.event_type == "topology":
            fields = dict(_plain(event.payload), status=event.status,
                          updated_at=event.timestamp.isoformat(timespec="microseconds"))
            upsert = (self.pulse.upsert_topology_node if self.synchronous_topology
                      else self.pulse.queue_topology_node)
            return upsert(event.node_id, run_id=event.run_id, parent_id=event.parent_id, **fields)
        self.pulse.queue_event(event.status, event.worker, str(event.payload.get("task", "")),
                               ledger_line(event).encode("utf-8"))
        return None


class MemoryProposalSubscriber:
    def __init__(self, repair):
        self.repair = repair

    def __call__(self, event):
        if event.payload.get("previous_status") == "FAIL" and event.status in {"PASS", "PASS_WITH_MINORS"}:
            lesson = _plain(event.payload.get("repair", {}))
            if lesson:
                return self.repair(lesson)
        return None


def platform_bus(root, pulse, *, repair=None):
    if repair is None:
        from orchestrator.memory.lifecycle import MemoryGateway

        repair = MemoryGateway(root, pulse).on_fix_resolved
    return EventBus(EventStoreSubscriber(root), DevPulseSubscriber(pulse),
                    LedgerFileSubscriber(root), MemoryProposalSubscriber(repair))
