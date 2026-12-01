"""Best-effort DevPulse telemetry and visual evidence."""

import ctypes
import json
import logging
import os
import sqlite3
import ssl
from functools import lru_cache
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
from time import monotonic
from urllib.parse import urlsplit
from orchestrator.state.event_store import _replace_file

import certifi
import httpx

from .mobile_fix_parser import region_map

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def tls_context():
    return ssl.create_default_context(cafile=certifi.where())


def available_memory_mb():
    try:
        import psutil
    except ImportError:
        if os.name == "nt":
            class MemoryStatus(ctypes.Structure):
                _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                    (name, ctypes.c_ulonglong) for name in
                    ("total", "available", "page_total", "page_available",
                     "virtual_total", "virtual_available", "extended")
                ]

            data = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
            if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(data)):
                raise OSError("Cannot query available memory")
            return data.available // 2**20
        if Path("/proc/meminfo").is_file():
            with Path("/proc/meminfo").open(encoding="utf-8") as source:
                for line in source:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) // 1024
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20
    return psutil.virtual_memory().available // 2**20


def atomic_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(path, payload)


class DevPulseClient:
    def __init__(self, base_url, api_key="", root=Path.cwd(), *, node_id="18767",
                 heartbeat_interval=30, http_timeout=5, upload_timeout=15, memory_warning_mb=0):
        if heartbeat_interval <= 0:
            raise ValueError("Heartbeat interval must be positive")
        self.base_url = base_url.rstrip("/")
        self.headers = {"X-API-Key": api_key} if api_key else {}
        self.root = Path(root)
        self.node_id = node_id
        self.heartbeat_interval = heartbeat_interval
        self.http_timeout = http_timeout
        self.upload_timeout = upload_timeout
        self.memory_warning_mb = memory_warning_mb
        self._memory_low = False
        self.topology_path = self.root / "state" / "topology.db"
        self.regions_path = self.root / "state" / "latest_diff_regions.json"
        self.report_path = self.root / "reports" / "battle_report.png"
        self._queue = Queue(maxsize=128)
        self._stop = Event()
        self._thread = None
        self._lifecycle_lock = Lock()
        self._topology_lock = Lock()
        self._topology_retry_at = 0
        self._topology_unsynced = {}
        self._topology_runs = set()
        self._topology_store = None

    def _request(self, method, endpoint, *, upload=False, webhook=False, binary=False, **kwargs):
        if not webhook and not self.base_url:
            return None
        url = endpoint if webhook else self.base_url + endpoint
        try:
            timeout = self.upload_timeout if upload else self.http_timeout
            with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(2, timeout)),
                              trust_env=False, verify=tls_context(),
                              headers={} if webhook else self.headers) as client:
                response = client.request(method, url, **kwargs)
                response.raise_for_status()
                if webhook:
                    return True
                return response.content if binary else response.json()
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            logger.warning("DevPulse %s failed (%s)", "notification" if webhook else endpoint,
                           type(exc).__name__)
            return None

    def heartbeat(self):
        try:
            memory = available_memory_mb()
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("Available memory query failed (%s)", type(exc).__name__)
            return None
        low = memory < self.memory_warning_mb
        if low and not self._memory_low:
            logger.warning("Available memory below configured threshold", extra={
                "memory_mb": memory, "threshold_mb": self.memory_warning_mb,
            })
        self._memory_low = low
        return self._request("POST", "/api/heartbeat", json={
            "node_id": self.node_id, "mem_free_mb": memory,
        })

    def sync_status(self, state, worker="", task=""):
        return self._request("POST", "/api/status", json={
            "state": state, "worker": worker[:100], "task": task[:140],
        })

    def upload_ledger(self, ledger_path):
        try:
            with Path(ledger_path).open("rb") as source:
                while chunk := source.readlines(192_000):
                    payload = b"".join(chunk)
                    if len(payload) > 256_000:
                        raise ValueError("Ledger line or batch exceeds upload limit")
                    result = self._request("POST", "/api/ledger/upload", content=payload)
                    if result is None:
                        return None
                return True
        except (OSError, ValueError) as exc:
            logger.warning("DevPulse ledger unavailable (%s)", type(exc).__name__)
            return None

    def visual_diff(self, before, after):
        try:
            # Remove stale anchors before a new comparison, even if DevPulse is offline.
            atomic_write(self.regions_path, b"[]")
            with Path(before).open("rb") as old, Path(after).open("rb") as new:
                data = self._request("POST", "/api/visual/diff", upload=True, files={
                    "before": (Path(before).name, old), "after": (Path(after).name, new),
                })
            if data is None:
                return None
            endpoint = data.get("battle_report_png") if isinstance(data, dict) else None
            if not isinstance(endpoint, str) or not endpoint.startswith("/api/visual/"):
                raise ValueError("Invalid report path")
            parts = urlsplit(endpoint)
            if parts.netloc or parts.scheme or parts.query or parts.fragment or ".." in parts.path.split("/"):
                raise ValueError("Invalid report path")
            regions = list(region_map(data.get("regions")).values())
            image = self._request("GET", endpoint, upload=True, binary=True)
            if image is None:
                return None
            if not image.startswith(b"\x89PNG\r\n\x1a\n"):
                raise ValueError("Invalid battle report")
            atomic_write(self.report_path, image)
            atomic_write(self.regions_path, json.dumps(regions).encode("utf-8"))
            return self.report_path
        except (OSError, ValueError) as exc:
            logger.warning("DevPulse visual evidence unavailable (%s)", type(exc).__name__)
            return None

    def notify_review(self, webhook_url, report_path):
        if report_path is None:
            return self.notify_with_evidence(webhook_url, {"verdict": "PASS_WITH_MINORS"})
        return self.notify_with_evidence(webhook_url, {"verdict": "PASS_WITH_MINORS"}, report_path,
                                         image_name="battle_report.png")

    def notify_with_evidence(self, webhook_url, fields, report_path=None, *, image_name="incident.png"):
        if not webhook_url:
            return None
        if report_path is None:
            return self._request("POST", webhook_url, webhook=True, json=fields)
        try:
            with Path(report_path).open("rb") as image:
                return self._request(
                    "POST", webhook_url, upload=True, webhook=True,
                    data=fields, files={"image": (image_name, image, "image/png")},
                )
        except OSError as exc:
            logger.warning("Review notification attachment unavailable (%s)", type(exc).__name__)
            return None

    def start(self, *, local_heartbeat=False):
        with self._lifecycle_lock:
            if (self.base_url or local_heartbeat) and self._thread is None and not self._stop.is_set():
                self._thread = Thread(target=self._run, name="devpulse", daemon=True)
                self._thread.start()

    def _run(self):
        next_heartbeat = monotonic()
        while not self._stop.is_set() or not self._queue.empty():
            if not self._stop.is_set() and monotonic() >= next_heartbeat:
                try:
                    self.heartbeat()
                    with self._topology_lock:
                        self._flush_topology()
                except Exception as exc:
                    logger.warning("DevPulse heartbeat failed (%s)", type(exc).__name__)
                next_heartbeat = monotonic() + self.heartbeat_interval
            try:
                callback, args = self._queue.get(timeout=0.1)
            except Empty:
                continue
            try:
                callback(*args)
            except Exception as exc:
                logger.warning("DevPulse queued operation failed (%s)", type(exc).__name__)
            finally:
                self._queue.task_done()

    def _enqueue(self, callback, *args):
        if not self.base_url:
            return
        self.start()
        with self._lifecycle_lock:
            if not self._stop.is_set():
                try:
                    self._queue.put_nowait((callback, args))
                except Full:
                    logger.warning("DevPulse queue full, dropping telemetry update")

    def _sync_transition(self, state, worker, task):
        self.sync_status(state, worker, task)
        ledger = self.root / "logs" / "run_ledger.log"
        if ledger.is_file():
            self.upload_ledger(ledger)

    def transition(self, state, worker, task):
        self._enqueue(self._sync_transition, state, worker, task)

    def _sync_event(self, state, worker, task, ledger):
        self.sync_status(state[:32], worker, task)
        self._request("POST", "/api/ledger/upload", content=ledger)

    def queue_event(self, state, worker, task, ledger):
        self._enqueue(self._sync_event, state, worker, task, ledger)

    def flush(self, timeout=5):
        if self._thread is None:
            return True
        deadline = monotonic() + timeout
        with self._queue.all_tasks_done:
            while self._queue.unfinished_tasks:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return False
                self._queue.all_tasks_done.wait(remaining)
        return True

    def close(self, timeout=0):
        with self._lifecycle_lock:
            self._stop.set()
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        return thread is None or not thread.is_alive()

    def _topology(self):
        from orchestrator.governance_db import GovernanceDatabase
        from orchestrator.swarm.topology import Topology

        if self._topology_store is None or self._topology_store.db.path != self.topology_path:
            self._topology_store = Topology(GovernanceDatabase(self.topology_path))
        return self._topology_store

    def _topology_request(self, method, endpoint, **kwargs):
        if self.base_url and monotonic() >= self._topology_retry_at:
            result = self._request(method, endpoint, **kwargs)
            if result is None:
                self._topology_retry_at = monotonic() + 10
            return result
        return None

    def _save_topology_node(self, node_id, fields):
        try:
            return self._topology().upsert(node_id, **fields)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Topology local storage unavailable (%s)", type(exc).__name__)
            return None

    def _sync_topology_node(self, node):
        with self._topology_lock:
            run_id = node["run_id"]
            if run_id not in self._topology_runs:
                events = self.read_topology(run_id)["events"]
                for event in events:
                    self._topology_unsynced[event["node_id"]] = self._topology_payload(event)
                self._topology_runs.add(run_id)
            current = self._topology_payload(node)
            key = node["node_id"]
            previous = self._topology_unsynced.get(key)
            if previous is None or previous["updated_at"] <= current["updated_at"]:
                self._topology_unsynced[key] = current
            self._flush_topology()

    def _flush_topology(self):
        for key, pending in list(self._topology_unsynced.items()):
            if self._topology_request("POST", "/api/topology/node/upsert", json=pending) is None:
                break
            self._topology_unsynced.pop(key, None)

    def upsert_topology_node(self, node_id, **fields):
        node = self._save_topology_node(node_id, fields)
        if node is not None and self.base_url:
            self._sync_topology_node(node)
        return node

    def queue_topology_node(self, node_id, **fields):
        node = self._save_topology_node(node_id, fields)
        if node is not None:
            self._enqueue(self._sync_topology_node, node)
        return node

    @staticmethod
    def _topology_payload(node):
        payload = {key: node[key] for key in (
            "node_id", "run_id", "parent_id", "name", "node_type", "status", "message",
            "role_tag", "model_name", "progress_text", "started_at", "updated_at", "finished_at",
        )}
        payload["detail"] = json.loads(node["detail_json"])
        return payload

    def read_topology(self, run_id="latest"):
        try:
            return self._topology().tree(run_id)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Topology local storage unavailable (%s)", type(exc).__name__)
            return {"run_id": None, "roots": [], "events": [], "counts": {}}


    def finish_topology_node(self, node_id, *, failed=False, **fields):
        return self.upsert_topology_node(node_id, status="failed" if failed else "done", **fields)

    def poll_wake_signals(self, run_id):
        try:
            signals = self._topology().consume(run_id)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Topology wake storage unavailable (%s)", type(exc).__name__)
            signals = []
        remote = self._topology_request("POST", "/api/topology/wake/consume", json={"run_id": run_id})
        return sorted(set(signals + (remote.get("node_ids", []) if isinstance(remote, dict) else [])))
