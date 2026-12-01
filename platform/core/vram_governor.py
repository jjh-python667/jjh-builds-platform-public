"""Direct NVML sampling and a preemptible, model-affine local inference queue."""

from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from dataclasses import dataclass, field
import os
from pathlib import Path
from threading import Condition, Event, Lock
from time import monotonic

from .flight_recorder import decision_span


_PRIORITY = ContextVar("studio_inference_priority", default="interactive")
_MIB = 1024 ** 2


@contextmanager
def inference_priority(priority):
    token = _PRIORITY.set(priority)
    try:
        yield
    finally:
        _PRIORITY.reset(token)


@dataclass(frozen=True)
class VramSnapshot:
    total: int
    free: int
    temperature: int | None
    source: str
    name: str | None = None


class _Memory(ctypes.Structure):
    _fields_ = [(key, ctypes.c_ulonglong) for key in ("total", "free", "used")]


class NVML:
    def __init__(self, fallback=None, *, index=0):
        self._fallback = fallback or (lambda: VramSnapshot(0, 0, None, "unavailable"))
        self._index = index
        self._lock = Lock()
        self._handle = None
        self._driver = None
        self._initialized = False
        self._name = None

    def _load(self):
        if os.name == "nt":
            system = Path(os.environ.get("SystemRoot", r"${WINDIR}")) / "System32/nvml.dll"
            legacy = Path(os.environ.get("ProgramW6432", r"${PROGRAM_FILES}")) / "NVIDIA Corporation/NVSMI/nvml.dll"
            driver = ctypes.WinDLL(str(system if system.is_file() else legacy))
        else:
            driver = ctypes.CDLL("libnvidia-ml.so.1")
        if driver.nvmlInit_v2() != 0:
            return
        try:
            handle = ctypes.c_void_p()
            get_handle = driver.nvmlDeviceGetHandleByIndex_v2
            get_handle.argtypes = (ctypes.c_uint, ctypes.POINTER(ctypes.c_void_p))
            if get_handle(self._index, ctypes.byref(handle)) != 0:
                driver.nvmlShutdown()
                return
            driver.nvmlDeviceGetMemoryInfo.argtypes = (ctypes.c_void_p, ctypes.POINTER(_Memory))
            driver.nvmlDeviceGetTemperature.argtypes = (ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(ctypes.c_uint))
            name = ctypes.create_string_buffer(96)
            device_name = driver.nvmlDeviceGetName
            device_name.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint)
            if device_name(handle, name, len(name)) == 0:
                self._name = name.value.decode("utf-8", errors="replace")
        except (OSError, AttributeError):
            driver.nvmlShutdown()
            raise
        self._driver, self._handle = driver, handle

    def snapshot(self):
        with self._lock:
            if not self._initialized:
                self._initialized = True
                try:
                    self._load()
                except (OSError, AttributeError):
                    pass
            if self._handle is not None:
                memory, temperature = _Memory(), ctypes.c_uint()
                if self._driver.nvmlDeviceGetMemoryInfo(self._handle, ctypes.byref(memory)) == 0:
                    measured = self._driver.nvmlDeviceGetTemperature(self._handle, 0, ctypes.byref(temperature)) == 0
                    return VramSnapshot(memory.total, memory.free, temperature.value if measured else None, "nvml", self._name)
        return self._fallback()

    def close(self):
        with self._lock:
            if self._driver is not None:
                self._driver.nvmlShutdown()
                self._driver, self._handle = None, None


@dataclass(eq=False)
class ModelLease:
    model: str
    priority: str
    order: int
    stopped: Event = field(default_factory=Event)
    _cancel: object = None
    _lock: Lock = field(default_factory=Lock)

    def cancellable(self, callback):
        with self._lock:
            self._cancel = callback
            stopped = self.stopped.is_set()
        if stopped:
            callback()

    def preempt(self):
        with self._lock:
            if self.stopped.is_set():
                return False
            self.stopped.set()
            cancel = self._cancel
        if cancel is not None:
            cancel()
        return True


class ModelAffinityQueue:
    def __init__(self, *, pinned=(), hysteresis=.15, capacity=64, clock=monotonic):
        self.pinned = frozenset(pinned)
        self.hysteresis, self.capacity, self.clock = hysteresis, capacity, clock
        self._condition = Condition()
        self._buckets = {}
        self._active = None
        self._hot = None
        self._switch_at = 0.
        self._ticket = 0
        self.preemptions = self.switches = self.avoidable_switches = 0

    def queue_depth(self):
        with self._condition:
            return sum(len(bucket) for bucket in self._buckets.values())

    def _remove(self, lease):
        bucket = self._buckets[lease.model]
        bucket.remove(lease)
        if not bucket:
            del self._buckets[lease.model]

    def acquire(self, model, timeout, *, priority=None):
        priority = priority or _PRIORITY.get()
        if priority not in ("interactive", "shadow", "prefetch", "dream"):
            raise ValueError("Invalid inference priority")
        with self._condition:
            waiting = (job for bucket in self._buckets.values() for job in bucket)
            # A backlog of speculative work cannot consume foreground admission.
            if sum((job.priority == "interactive") == (priority == "interactive") for job in waiting) >= self.capacity:
                return None
            self._ticket += 1
            lease = ModelLease(model, priority, self._ticket)
            self._buckets.setdefault(model, deque()).append(lease)
            active = self._active if priority == "interactive" else None
            self._condition.notify_all()
        if active is not None and active.priority != "interactive" and active.preempt():
            with self._condition:
                self.preemptions += 1
        deadline = self.clock() + timeout
        with self._condition:
            while True:
                now = self.clock()
                all_jobs = [job for jobs in self._buckets.values() for job in jobs]
                foreground = [job for job in all_jobs if job.priority == "interactive"]
                warm = self._buckets.get(self._hot)
                choices = foreground or warm or all_jobs
                selected = min(choices, key=lambda job: job.order)
                cold_delay = (self._switch_at - now
                              if self._hot is not None and selected.model != self._hot and not foreground else 0.)
                if self._active is None and selected is lease and cold_delay <= 0:
                    self._remove(lease)
                    self._active = lease
                    return lease
                remaining = deadline - now
                if remaining <= 0:
                    self._remove(lease)
                    self._condition.notify_all()
                    return None
                self._condition.wait(min(remaining, cold_delay) if cold_delay > 0 else remaining)

    def loaded(self, lease):
        with self._condition:
            if self._active is not lease:
                raise RuntimeError("Model lease is not active")
            if self._hot is not None and self._hot != lease.model:
                self.switches += 1
                if lease.priority != "interactive" and self._buckets.get(self._hot):
                    self.avoidable_switches += 1
            if self._hot != lease.model:
                self._hot = lease.model
                self._switch_at = self.clock() + self.hysteresis

    def release(self, lease):
        with self._condition:
            if self._active is not lease:
                raise RuntimeError("Model lease is not active")
            self._active = None
            self._condition.notify_all()


def record_vram(snapshot):
    with decision_span("gpu.admission", nvml=snapshot.source, vram_free_bytes=snapshot.free,
                       vram_total_bytes=snapshot.total, temperature_c=snapshot.temperature):
        pass
