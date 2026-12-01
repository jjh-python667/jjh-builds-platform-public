"""Hierarchical Beta-Bernoulli shrinkage and Gibbs–Candès online calibration."""

from collections import deque
from dataclasses import dataclass
from math import ceil
from threading import RLock


def shrinkage(own, group, population, *, mass=4.):
    """Estimate a group prior from held-aside peers, then update with own evidence."""
    successes, total = population
    global_rate = (2.5 + successes) / (3.5 + total)
    group_hits, group_total = group
    base = (mass * global_rate + group_hits) / (mass + group_total)
    hits, n = own
    return hits + mass * base, n - hits + mass * (1 - base)


@dataclass(frozen=True)
class Forecast:
    probability: float
    labels: frozenset[str]
    threshold: float
    alpha: float


class AdaptiveConformal:
    def __init__(self, *, target=.1, gamma=.04, window=96):
        if not 0 < target < 1 or not 0 < gamma <= 1 or window < 1:
            raise ValueError("Invalid conformal configuration")
        self.target, self.gamma, self.alpha = target, gamma, target
        self.scores = deque(maxlen=window)
        self.misses = self.observations = 0

    def predict(self, p):
        rank = ceil((len(self.scores) + 1) * (1 - self.alpha))
        threshold = -1. if rank <= 0 else 1. if rank > len(self.scores) else sorted(self.scores)[rank - 1]
        # Extreme quantiles must yield the full or empty set for the coverage bound.
        labels = frozenset(label for label, score in (("accept", 1 - p), ("revise", p)) if score <= threshold)
        return Forecast(p, labels, threshold, self.alpha)

    def observe(self, forecast, passed):
        missed = int(("accept" if passed else "revise") not in forecast.labels)
        self.alpha += self.gamma * (self.target - missed)
        self.scores.append(1 - forecast.probability if passed else forecast.probability)
        self.misses += missed
        self.observations += 1
        return missed

    def finite_horizon_error_bound(self):
        if not self.observations:
            return None
        return (max(self.target, 1 - self.target) + self.gamma) / (self.gamma * self.observations)


class ConformalCascade:
    def __init__(self, limit=128):
        self._personal, self._groups = {}, {}
        self._population = deque(maxlen=512)
        self._limit = limit
        self._lock = RLock()

    def _predict(self, namespace, mode):
        key = namespace, mode
        labels = self._personal.get(key)
        my_samples = labels[0] if labels else ()
        group = [hit for who, hit in self._groups.get(mode, ()) if who != namespace]
        population = [hit for who, other, hit in self._population if who != namespace and other != mode]
        a, b = shrinkage((sum(my_samples), len(my_samples)), (sum(group), len(group)),
                         (sum(population), len(population)))
        aci = labels[1] if labels else AdaptiveConformal()
        return aci.predict(a / (a + b))

    def assessment(self, namespace, mode):
        with self._lock:
            return self._predict(namespace, mode)

    def observe(self, namespace, mode, passed, forecast=None):
        if type(passed) is not bool:
            raise ValueError("An observed binary outcome is required")
        with self._lock:
            key = namespace, mode
            forecast = forecast or self._predict(namespace, mode)
            if key not in self._personal and len(self._personal) >= self._limit:
                del self._personal[next(iter(self._personal))]
            samples, aci = self._personal.setdefault(key, (deque(maxlen=96), AdaptiveConformal()))
            aci.observe(forecast, passed)
            samples.append(passed)
            if mode not in self._groups and len(self._groups) >= self._limit:
                del self._groups[next(iter(self._groups))]
            self._groups.setdefault(mode, deque(maxlen=128)).append((namespace, passed))
            self._population.append((namespace, mode, passed))
