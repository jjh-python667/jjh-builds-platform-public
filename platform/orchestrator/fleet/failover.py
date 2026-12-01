"""Single-writer handoff leases and memory-gated power transitions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from math import isfinite
from time import monotonic, sleep

from .files import atomic_json, checked, read_json
from .models import VM_IDS, utcnow

AT_REST = {"saved", "poweroff"}
PIPELINE_MEMORY_GIB = 6.0
SERIAL_MEMORY_GIB = 4.0


class WakeBlocked(ValueError):
    """Available memory prevents a new guest from starting."""


def available_gib(probe):
    try:
        value = float(probe())
    except (OSError, RuntimeError, ValueError, TypeError, OverflowError):
        return None
    return value if isfinite(value) and value >= 0 else None


class HandoffLease:
    def __init__(self, workspace, *, clock=utcnow, ttl=60):
        self.path = checked(workspace / "_FLEET_LEASE.json")
        self.clock = clock
        self.ttl = ttl

    def read(self):
        lease = read_json(self.path, self.empty())
        try:
            if (lease["owner_vm_id"] not in (*VM_IDS, None)
                    or type(lease["fencing_token"]) is not int or lease["fencing_token"] < 0
                    or type(lease["ttl_seconds"]) is not int or lease["ttl_seconds"] <= 0
                    or datetime.fromisoformat(lease["acquired_at"]).utcoffset() is None):
                raise ValueError
        except (KeyError, TypeError, ValueError):
            raise ValueError("Invalid fleet lease") from None
        return lease

    def empty(self):
        return {"owner_vm_id": None, "fencing_token": 0,
                "acquired_at": self.clock().isoformat(), "ttl_seconds": self.ttl}

    def live(self, lease):
        acquired = datetime.fromisoformat(lease["acquired_at"])
        age = (self.clock() - acquired).total_seconds()
        return bool(lease["owner_vm_id"] and -30 <= age < lease["ttl_seconds"])

    def _write(self, owner, token):
        lease = {"owner_vm_id": owner, "fencing_token": token, "acquired_at": self.clock().isoformat(),
                 "ttl_seconds": self.ttl}
        atomic_json(self.path, lease)
        return lease

    def release(self, owner):
        old = self.read()
        if old["owner_vm_id"] == owner:
            self._write(None, old["fencing_token"])

    def acquire(self, owner, *, previous_fenced=False):
        old = self.read()
        if self.live(old) and not previous_fenced:
            raise ValueError("Handoff lease still owned")
        return self._write(owner, old["fencing_token"] + 1)

    def renew(self, owner):
        old = self.read()
        if old["owner_vm_id"] == owner and self.live(old):
            self._write(owner, old["fencing_token"])


def wait_for(check, timeout, interval=0.25):
    deadline = monotonic() + timeout
    while True:
        result = check()
        if result:
            return result
        if monotonic() >= deadline:
            raise TimeoutError("Fleet operation timed out")
        sleep(interval)


def transition(host, lease, source, target, *, memory, drain, ready, emit, timeout):
    def start(free):
        if free is None or free < SERIAL_MEMORY_GIB:
            raise WakeBlocked("Wake blocked by available memory")
        emit(target, "STARTING")
        host.start(target)

    available = available_gib(memory)
    if available is None or available < SERIAL_MEMORY_GIB:
        raise WakeBlocked("Wake blocked by available memory")
    drained = False
    if source and host.state(source) not in AT_REST:
        drained = drain(source)
        if drained:
            lease.release(source)
        emit(source, "SAVING")
        overlap_memory = available_gib(memory) if drained else None
        overlap = overlap_memory is not None and overlap_memory >= PIPELINE_MEMORY_GIB
        if overlap:
            with ThreadPoolExecutor(max_workers=1) as executor:
                save = executor.submit(host.save, source)
                wait_for(lambda: save.done() or host.state(source) in {"saving", "saved"}, timeout)
                free = available_gib(memory)
                if save.done() or free is None or free < PIPELINE_MEMORY_GIB:
                    save.result()
                    if host.state(source) != "saved":
                        raise ValueError("Source save unconfirmed")
                    free = available_gib(memory)
                start(free)
                save.result()
            emit(source, "SAVED")
        else:
            host.save(source)
            wait_for(lambda: host.state(source) == "saved", timeout)
            emit(source, "SAVED")
            start(available_gib(memory))
    else:
        start(available_gib(memory))
    if source and host.state(source) not in AT_REST:
        raise ValueError("Source VM is not safely stopped")
    ready(target)
    grant = lease.acquire(target, previous_fenced=bool(source))
    emit(target, "ACTIVE", {"fencing_token": grant["fencing_token"]})
    return grant
