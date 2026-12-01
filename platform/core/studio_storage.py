"""Bounded Studio files and workspace snapshots outside the source tree."""

from hashlib import sha256
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
from threading import RLock
from uuid import uuid4

from orchestrator.state.event_store import _replace_file

from .ai_ecosystem import _file_identity, _plain
from .quota_router import checked_quota_path, validate_runtime_dir
from .service import APIError


STUDIO_ROOT = Path(r"${STUDIO_ROOT}\data\studio-v3")
STUDIO_SECRET_DIR = Path(r"${RUNTIME_ROOT}\secrets")
RECORD_ID = re.compile(r"[0-9a-f]{32}")
WORKSPACE_LIMIT = 2 * 1024 * 1024
AGENT_LIMIT = 48
HANDOFF_LIMIT = 160


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def studio_root(path):
    path = validate_runtime_dir(path)
    if {part.casefold() for part in path.parts} & {"18767-shares", "18767-private", "fleet", "lease"}:
        raise ValueError("Studio storage must be separate from private and shared runtime data")
    return path


def read_plain(path, limit):
    path = checked_quota_path(path)
    before = path.lstat()
    if not _plain(before, directory=False) or before.st_size > limit:
        raise ValueError("Unsafe or oversized Studio file")
    with path.open("rb") as handle:
        opened = os.fstat(handle.fileno())
        if not _plain(opened, directory=False) or _file_identity(opened) != _file_identity(before):
            raise ValueError("Studio file changed during open")
        data = handle.read(limit + 1)
        if len(data) > limit or _file_identity(path.lstat()) != _file_identity(before):
            raise ValueError("Studio file changed during read")
    return data


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def atomic_document(path, value, limit=WORKSPACE_LIMIT):
    path = checked_quota_path(path)
    data = canonical(value)
    if len(data) > limit:
        raise APIError(409, "STUDIO_STORAGE_LIMIT")
    path.parent.mkdir(parents=True, exist_ok=True)
    checked_quota_path(path)
    try:
        if not _plain(path.lstat(), directory=False):
            raise ValueError("Unsafe Studio destination")
    except FileNotFoundError:
        pass
    _replace_file(path, data, temp_suffix=".tmp")


def _check_workspace(doc):
    if (not isinstance(doc, dict) or set(doc) != {"schema", "revision", "agents", "handoffs"}
            or type(doc["schema"]) is not int or doc["schema"] != 1 or type(doc["revision"]) is not int
            or doc["revision"] < 0):
        raise ValueError("Invalid Studio workspace")
    for key, limit in (("agents", AGENT_LIMIT), ("handoffs", HANDOFF_LIMIT)):
        records = doc[key]
        if not isinstance(records, dict) or len(records) > limit:
            raise ValueError("Invalid Studio records")
        if any(not RECORD_ID.fullmatch(k) or not isinstance(v, dict) or v.get("id") != k
               for k, v in records.items()):
            raise ValueError("Invalid Studio record identifier")
    return doc


class Workspace:
    def __init__(self, root):
        self.root = studio_root(root)
        self.lock = RLock()
        self.path = self.root / "workspace.json"
        self.snapshots = self.root / "snapshots"

    def read(self):
        with self.lock:
            try:
                return _check_workspace(json.loads(read_plain(self.path, WORKSPACE_LIMIT)))
            except FileNotFoundError:
                return {"schema": 1, "revision": 0, "agents": {}, "handoffs": {}}
            except (OSError, TypeError, ValueError, RecursionError):
                raise APIError(503, "STUDIO_WORKSPACE_UNAVAILABLE") from None

    def commit(self, doc):
        with self.lock:
            doc["revision"] += 1
            try:
                atomic_document(self.path, _check_workspace(doc))
            except (OSError, TypeError, ValueError):
                raise APIError(503, "STUDIO_WORKSPACE_UNAVAILABLE") from None

    def capture(self, label, *, reason="manual"):
        with self.lock:
            if len(self._snapshot_paths()) >= 128:
                raise APIError(409, "STUDIO_SNAPSHOT_LIMIT")
            doc = self.read()
            if any(row.get("state") == "dispatching" for row in doc["handoffs"].values()):
                raise APIError(409, "STUDIO_DISPATCH_IN_PROGRESS")
            meta = {
                "id": uuid4().hex, "label": label, "created_at": now(), "reason": reason,
                "agents": len(doc["agents"]), "handoffs": len(doc["handoffs"]),
            }
            payload = {"meta": meta, "workspace": doc}
            try:
                atomic_document(self.snapshots / (meta["id"] + ".json"), {
                    **payload, "sha256": sha256(canonical(payload)).hexdigest(),
                }, WORKSPACE_LIMIT + 4096)
            except (OSError, ValueError):
                raise APIError(503, "STUDIO_SNAPSHOT_UNAVAILABLE") from None
            return meta

    def _snapshot_paths(self):
        try:
            folder = checked_quota_path(self.snapshots)
            if not folder.exists():
                return []
            return [p for p in folder.iterdir() if p.suffix == ".json" and RECORD_ID.fullmatch(p.stem)]
        except (OSError, ValueError):
            raise APIError(503, "STUDIO_SNAPSHOT_UNAVAILABLE") from None

    def _load_snapshot(self, key):
        if not isinstance(key, str) or not RECORD_ID.fullmatch(key):
            raise APIError(404, "STUDIO_SNAPSHOT_NOT_FOUND")
        try:
            data = json.loads(read_plain(self.snapshots / (key + ".json"), WORKSPACE_LIMIT + 4096))
            payload = {"meta": data["meta"], "workspace": _check_workspace(data["workspace"])}
            meta = payload["meta"]
            doc = payload["workspace"]
            if (set(data) != {"meta", "workspace", "sha256"}
                    or set(meta) != {"id", "label", "created_at", "reason", "agents", "handoffs"}
                    or meta["id"] != key or meta["reason"] not in ("manual", "before_restore")
                    or not isinstance(meta["label"], str) or not 1 <= len(meta["label"]) <= 80
                    or not isinstance(meta["created_at"], str) or len(meta["created_at"]) != 25
                    or type(meta["agents"]) is not int or meta["agents"] != len(doc["agents"])
                    or type(meta["handoffs"]) is not int or meta["handoffs"] != len(doc["handoffs"])
                    or sha256(canonical(payload)).hexdigest() != data["sha256"]):
                raise ValueError("Snapshot checksum mismatch")
            return payload
        except FileNotFoundError:
            raise APIError(404, "STUDIO_SNAPSHOT_NOT_FOUND") from None
        except (OSError, TypeError, KeyError, ValueError, RecursionError):
            raise APIError(409, "STUDIO_SNAPSHOT_INVALID") from None

    def list_snapshots(self):
        with self.lock:
            items = []
            for path in self._snapshot_paths():
                try:
                    items.append(self._load_snapshot(path.stem)["meta"])
                except APIError:
                    continue
            return sorted(items, key=lambda row: row["created_at"], reverse=True)

    def restore(self, key, expected_revision, verify_workspace):
        with self.lock:
            live = self.read()
            if live["revision"] != expected_revision:
                raise APIError(409, "STUDIO_REVISION_CHANGED")
            if any(row.get("state") == "dispatching" for row in live["handoffs"].values()):
                raise APIError(409, "STUDIO_DISPATCH_IN_PROGRESS")
            selected = self._load_snapshot(key)
            target = selected["workspace"]
            verify_workspace(target)
            if any(row.get("state") == "dispatching" for row in target["handoffs"].values()):
                raise APIError(409, "STUDIO_SNAPSHOT_DISPATCH_IN_PROGRESS")
            previous = self.capture("回滚前自动备份", reason="before_restore")
            target["revision"] = live["revision"]
            self.commit(target)
            return {"restored": selected["meta"], "backup": previous, "revision": target["revision"]}

    def storage(self):
        try:
            root = checked_quota_path(self.root)
            available = next(path for path in (root, *root.parents) if path.is_dir())
            usage = shutil.disk_usage(available)
        except (OSError, ValueError, StopIteration):
            raise APIError(503, "STUDIO_STORAGE_UNAVAILABLE") from None
        return {"drive": root.drive, "root": str(root), "total_bytes": usage.total,
                "free_bytes": usage.free, "used_bytes": usage.used}
