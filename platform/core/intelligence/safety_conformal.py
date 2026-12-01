"""Online conformal telemetry and a discrete-time control barrier."""

from bisect import bisect_left, insort
from collections import deque
from dataclasses import dataclass, replace
from itertools import islice
from math import isfinite
from statistics import median
from threading import RLock
from time import monotonic, time

PROTECTED_FLEET = ("VM-vm-alpha", "VM-vm-beta", "VM-vm-gamma")
BASELINE_CHAIN = ("Role-Proxy", "Role-Mail", "Role-Agent")
PROTECTED_WRITES = frozenset({
    "vm_power", "vm_snapshot", "vm_guest", "permission_boundary",
})


class OnlineConformal:
    """One-step median forecast with strictly prequential calibration scores.

    Exact conformal rank for the chosen calibration sample. Coverage for a
    drifting telemetry stream is tracked empirically, per requested level.
    """

    def __init__(self, *, window=240, lower=0.0, upper=None):
        self.history = deque(maxlen=window)
        self.residuals = deque(maxlen=window)
        self._ordered_residuals = []
        self.lower, self.upper = lower, upper
        self.coverage = {level: deque(maxlen=window) for level in (90, 95, 99)}
        self.last_breach = {level: None for level in self.coverage}

    def _forecast(self):
        return median(islice(reversed(self.history), 12)) if self.history else None

    def _bounds(self, level, center):
        n = len(self._ordered_residuals)
        # Integer arithmetic keeps the conformal rank exact at small n.
        rank = ((n + 1) * level + 99) // 100
        low, high = self.lower, self.upper
        calibrated = n > 0 and rank <= n
        if calibrated:
            radius = self._ordered_residuals[rank - 1]
            low = max(self.lower, center - radius)
            high = center + radius if self.upper is None else min(self.upper, center + radius)
        return calibrated, low, high

    def interval(self, level):
        center = self._forecast()
        calibrated, low, high = self._bounds(level, center)
        measured = self.coverage[level]
        return {"level": level, "low": low, "high": high, "forecast": center, "samples": len(self.residuals),
                "calibrated": calibrated, "last_breach": self.last_breach[level],
                "observed_coverage": sum(measured) / len(measured) if measured else None}

    def observe(self, value):
        if not isfinite(value) or value < self.lower or (self.upper is not None and value > self.upper):
            raise ValueError("Invalid conformal observation")
        center = self._forecast()
        if center is not None:
            for level in self.coverage:
                calibrated, low, high = self._bounds(level, center)
                if calibrated:
                    hit = low <= value <= high
                    self.coverage[level].append(hit)
                    self.last_breach[level] = not hit
            if len(self.residuals) == self.residuals.maxlen:
                del self._ordered_residuals[bisect_left(self._ordered_residuals, self.residuals[0])]
            residual = abs(value - center)
            self.residuals.append(residual)
            insort(self._ordered_residuals, residual)
        self.history.append(value)


class ServiceTelemetry:
    def __init__(self, *, error_batch=10):
        self.error_batch = error_batch
        self.latency = OnlineConformal()
        self.errors = OnlineConformal(upper=1.0)
        self.batches = deque(maxlen=error_batch)
        self.total = 0
        self.failures = 0
        self.lock = RLock()

    def observe(self, milliseconds, failed):
        with self.lock:
            self.latency.observe(milliseconds)
            self.batches.append(int(failed))
            self.total += 1
            self.failures += int(failed)
            if len(self.batches) == self.error_batch:
                self.errors.observe(sum(self.batches) / self.error_batch)
                self.batches.clear()

    def view(self):
        with self.lock:
            return {"requests": self.total, "failures": self.failures, "error_batch": self.error_batch,
                    "latency_ms": [self.latency.interval(level) for level in (95, 99)],
                    "error_rate": [self.errors.interval(level) for level in (95, 99)]}


@dataclass(frozen=True)
class FleetState:
    """Unit margins are guard bits. Missing evidence is unknown."""

    off: frozenset[str] | None = None
    intact: frozenset[str] | None = None
    authorization: bool = True

    @property
    def margins(self):
        return {
            "power": None if self.off is None else (1 if self.off.issuperset(PROTECTED_FLEET) else -1),
            "snapshots": None if self.intact is None else (1 if self.intact.issuperset(PROTECTED_FLEET) else -1),
            "authorization": 1 if self.authorization else -1,
        }

    @property
    def barrier(self):
        values = self.margins.values()
        return -1 if -1 in values else None if None in values else min(values)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    before: int | None
    after: int | None
    minimum: float | None
    reason: str


def transition(state, operation, *, authorized=True):
    # A write to a protected resource cannot promise that its corresponding
    # predicate is preserved. Use the worst-case successor at admission.
    if operation == "vm_power" or operation == "vm_guest":
        state = replace(state, off=frozenset())
    if operation == "vm_snapshot":
        state = replace(state, intact=frozenset())
    if operation == "permission_boundary" or not authorized:
        state = replace(state, authorization=False)
    return state


def cbf_filter(state, operation, *, authorized=True, gamma=0.25):
    if not 0 < gamma <= 1:
        raise ValueError("Invalid barrier coefficient")
    if operation not in PROTECTED_WRITES | {"read", "isolated_write", "protected_archive", "dispatch"}:
        raise ValueError("Unclassified execution operation")
    before = state.barrier
    after = transition(state, operation, authorized=authorized).barrier
    minimum = None if before is None else (1 - gamma) * before
    if operation == "read" and authorized:
        return Decision(True, before, after, minimum, "CBF_ADMITTED")
    # Unknown live evidence holds operations that depend on it. Pure reads
    # and isolated writes preserve every predicate without touching the fleet.
    if after == -1 or (before is not None and after is not None and after < minimum):
        return Decision(False, before, after, minimum, "CBF_INVARIANT_VIOLATION")
    if after is None and operation in {"protected_archive", "dispatch"}:
        return Decision(False, before, after, minimum, "CBF_EVIDENCE_PENDING")
    return Decision(True, before, after, minimum, "CBF_ADMITTED")


class SafetyGuard:
    def __init__(self, *, clock=monotonic, wall_clock=time, freshness=1800, drift_limit=120):
        self.clock, self.freshness = clock, freshness
        self.wall_clock, self.drift_limit = wall_clock, drift_limit
        self.lock = RLock()
        self.observed_at = None
        self.observed_wall = None
        self._state = FleetState()

    def observe(self, powered_off, intact):
        with self.lock:
            self.observed_at = self.clock()
            self.observed_wall = self.wall_clock()
            self._state = FleetState(frozenset(powered_off), frozenset(intact))

    def _sample(self):
        if self.observed_at is None:
            return FleetState(), None, None
        age = self.clock() - self.observed_at
        drift = self.wall_clock() - self.observed_wall - age
        if not 0 <= age <= self.freshness or not abs(drift) <= self.drift_limit:
            return FleetState(), age, drift
        return self._state, age, drift

    def state(self):
        with self.lock:
            return self._sample()[0]

    def check(self, operation, *, authorized=True):
        return cbf_filter(self.state(), operation, authorized=authorized)

    def view(self):
        with self.lock:
            state, age, drift = self._sample()
            return {"h": state.barrier, "gamma": 0.25, "margins": state.margins,
                    "evidence_age_s": round(age, 1) if age is not None and isfinite(age) else None,
                    "clock_drift_s": round(drift, 1) if drift is not None and isfinite(drift) else None,
                    "protected": list(PROTECTED_FLEET), "chain": list(BASELINE_CHAIN),
                    "guarded_writes": sorted(PROTECTED_WRITES)}
