"""Provider registry and primal-dual contextual LinUCB for control-plane routing."""

from collections import deque
from dataclasses import dataclass, field
from math import isfinite, sqrt
from threading import RLock
from time import monotonic

import numpy as np

FEATURES = ("bias", "complexity", "urgency", "locality", "load")


@dataclass(frozen=True)
class Context:
    complexity: float = 0.3
    urgency: float = 0.5
    locality: float = 1.0
    load: float = 0.0

    def vector(self):
        features = np.array([1.0, self.complexity, self.urgency, self.locality, self.load])
        if not np.all(np.isfinite(features) & (features >= 0) & (features <= 1)):
            raise ValueError("Routing context must be in [0, 1]")
        return features


@dataclass
class _Arm:
    inverse: np.ndarray = field(default_factory=lambda: np.eye(len(FEATURES)))
    rewards: np.ndarray = field(default_factory=lambda: np.zeros(len(FEATURES)))
    latency_dual: float = 0
    error_dual: float = 0
    window: deque = field(default_factory=lambda: deque(maxlen=64))
    samples: int = 0


class PrimalDualLinUCB:
    def __init__(self, providers, *, deadline=3.0, error_limit=0.05, exploration=0.25, step=0.35):
        self.arms = {provider: _Arm() for provider in providers}
        self.deadline, self.error_limit = deadline, error_limit
        self.exploration, self.step = exploration, step
        self.lock = RLock()

    def observe(self, provider, context, *, latency, failed, reward):
        if not isfinite(latency) or latency < 0 or not isfinite(reward) or not 0 <= reward <= 1:
            raise ValueError("Invalid routing feedback")
        x = context.vector()
        with self.lock:
            arm = self.arms[provider]
            arm.samples += 1
            projected = arm.inverse @ x
            arm.inverse -= np.outer(projected, projected) / (1 + x @ projected)
            arm.rewards += x * reward
            arm.window.append((latency, bool(failed)))
            latency_load = sum(seconds for seconds, _ in arm.window) / len(arm.window) / self.deadline
            error_rate = sum(error for _, error in arm.window) / len(arm.window)
            arm.latency_dual = max(0.0, arm.latency_dual + self.step * (latency_load - 1))
            arm.error_dual = max(0.0, arm.error_dual + self.step * (error_rate - self.error_limit))

    def rank(self, context, availability, *, allow_probe=False, exclude=(), quota_risk=None):
        x = context.vector()
        excluded = set(exclude)
        ranked = []
        with self.lock:
            for provider, arm in self.arms.items():
                state = availability.get(provider, "unavailable")
                predicted_reward = float(x @ arm.inverse @ arm.rewards)
                uncertainty = sqrt(max(0, float(x @ arm.inverse @ x)))
                latency = max((entry[0] for entry in arm.window), default=None)
                error_rate = (sum(entry[1] for entry in arm.window) / len(arm.window)
                              if arm.window else None)
                cold = len(arm.window) < 3
                risk = (quota_risk or {}).get(provider, 0.0)
                reason = ("excluded" if provider in excluded
                          else state if state != "active"
                          else "quota_projection" if risk >= 0.98
                          else "latency_limit" if latency is not None and latency >= self.deadline
                          else "error_limit" if error_rate is not None and error_rate > self.error_limit
                          else "cold_start" if cold and not allow_probe else None)
                cost = arm.latency_dual * (latency or 0) / self.deadline + arm.error_dual * (error_rate or 0)
                ranked.append({
                    "id": provider, "status": state, "eligible": reason is None, "reason": reason,
                    "score": round(predicted_reward + self.exploration * uncertainty - cost - risk, 5),
                    "quota_risk": round(risk, 4),
                    "weights": (arm.inverse @ arm.rewards).round(5).tolist(),
                    "lambda_latency": round(arm.latency_dual, 5), "lambda_error": round(arm.error_dual, 5),
                    "latency_max_ms": None if latency is None else round(latency * 1000, 2),
                    "error_rate": error_rate, "samples": arm.samples, "cold": cold,
                })
        return sorted(ranked, key=lambda row: (not row["eligible"], -row["score"], row["id"]))

    def choose(self, context, availability, **options):
        return next((row["id"] for row in self.rank(context, availability, **options) if row["eligible"]), None)


@dataclass(frozen=True)
class Provider:
    id: str
    label: str
    subjects: tuple[str, ...]
    capability: str


PROVIDERS = (
    Provider("antigravity_vm", "Antigravity", ("antigravity-candidate",), "executor"),
    Provider("codex_local", "Codex", ("codex",), "executor"),
    Provider("cursor_agent", "Cursor", ("cursor-agent", "cursor"), "executor"),
    Provider("grokbot_bob", "BoB", ("grokbot",), "gateway"),
    Provider("grok", "Grok", (), "reserved"),
)


class ProviderRegistry:
    """Registry status follows real adapters/subjects. It keeps credentials out of routing."""

    def __init__(self):
        self.providers = {provider.id: provider for provider in PROVIDERS}
        self.subjects = {subject: provider.id for provider in PROVIDERS for subject in provider.subjects}
        self.policy = PrimalDualLinUCB(self.providers)
        self.lock = RLock()
        self.clock = monotonic
        self.available = {provider.id: "reserved" if provider.capability == "reserved" else "unavailable"
                          for provider in PROVIDERS}

    def update(self, *, subjects, codex_ready):
        active = set(subjects)
        with self.lock:
            self.available.update({
                "antigravity_vm": "protected_offline",
                "codex_local": "active" if codex_ready and "codex" in active else "unavailable",
                "cursor_agent": "active" if active.intersection(self.providers["cursor_agent"].subjects) else "unavailable",
                "grokbot_bob": "active" if "grokbot" in active else "unavailable",
            })

    def observe(self, provider, context, *, latency, failed):
        self.policy.observe(provider, context, latency=latency, failed=failed, reward=0.0 if failed else 1.0)

    def view(self, context=Context()):
        with self.lock:
            ranks = self.policy.rank(context, dict(self.available))
        first = next((row for row in ranks if row["eligible"]), None)
        return {
            "providers": [{**row, "label": self.providers[row["id"]].label,
                           "capability": self.providers[row["id"]].capability} for row in ranks],
            "selected": first["id"] if first else None, "deadline_ms": round(self.policy.deadline * 1000),
            "error_limit": self.policy.error_limit, "features": list(FEATURES),
        }

    def relay_order(self, candidates, context):
        """Rank compatible live executors and retain unmatched legacy adapters."""
        with self.lock:
            states = dict(self.available)
        ranks = self.policy.rank(context, states)
        order = {row["id"]: i for i, row in enumerate(ranks) if row["eligible"]}
        safe = [item for item in candidates if self.subjects.get(item["subject_id"]) in order]
        explicit_legacy = [item for item in candidates if item["subject_id"] not in self.subjects]
        return sorted(safe, key=lambda item: order[self.subjects[item["subject_id"]]]) + explicit_legacy

    @staticmethod
    def relay_context(reason, excluded):
        return Context(complexity=0.65, urgency=0.9 if reason == "RELAY_FALLBACK" else 0.5,
                       load=min(1.0, excluded / 5))

    def probe_local(self, context, checks, *, clock=monotonic):
        """Only caller-supplied, side-effect-free probes may explore a cold arm."""
        with self.lock:
            states = dict(self.available)
        for row in self.policy.rank(context, states, allow_probe=True):
            provider = row["id"]
            if states[provider] != "active" or provider not in checks:
                continue
            # Continue probing quarantined arms so a clean sliding window can recover them.
            started = clock()
            try:
                failed = not checks[provider]()
            except (OSError, TimeoutError):
                failed = True
            self.observe(provider, context, latency=clock() - started, failed=failed)
