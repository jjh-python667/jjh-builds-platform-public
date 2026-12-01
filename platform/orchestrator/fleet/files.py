"""Atomic, per-machine file exchange. The share permissions are set outside Python."""

import json
import stat
from pathlib import Path

from orchestrator.state.event_store import _replace_file

from .models import VM_IDS


def checked(path):
    path = Path(path).absolute()
    if ".." in path.parts:
        raise ValueError("Fleet path traversal rejected")
    for component in (*reversed(path.parents), path):
        try:
            attributes = component.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(attributes.st_mode)
                or getattr(attributes, "st_file_attributes", 0) & 0x400):
            raise ValueError("Fleet links and reparse points are forbidden")
    return path


def atomic_bytes(path, data):
    path = checked(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(checked(path), data, temp_suffix=".tmp")


def atomic_json(path, data):
    atomic_bytes(path, json.dumps(data, ensure_ascii=False, sort_keys=True,
                                  allow_nan=False).encode("utf-8"))


def read_json(path, default=None):
    try:
        with checked(path).open(encoding="utf-8") as stream:
            data = stream.read(1024 * 1024 + 1)
            if len(data) > 1024 * 1024:
                raise ValueError("Fleet message exceeds size limit")
            return json.loads(data)
    except FileNotFoundError:
        return default


class FleetBus:
    def __init__(self, root):
        self.root = checked(root)

    def area(self, vm_id, direction):
        if vm_id not in VM_IDS or direction not in {"in", "out"}:
            raise ValueError("Invalid fleet partition")
        return checked(self.root / vm_id / direction)

    def prepare(self, vm_id):
        for direction in ("in", "out"):
            self.area(vm_id, direction).mkdir(parents=True, exist_ok=True)

    def desired(self, vm_id):
        return checked(self.area(vm_id, "in") / "desired_config.json")

    def reported(self, vm_id):
        return checked(self.area(vm_id, "out") / "reported_status.json")
