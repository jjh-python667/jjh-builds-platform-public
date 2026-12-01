"""Dynamic entitlement profiler and Contextual Thompson Sampling (LinTS) business dispatcher.

Continuously evaluates each managed account's real-time entitlement tier, remaining
quota, maturity, health score, proxy stability, and PID dispatch weight to partition
accounts into ``pro_business`` / ``warming`` / ``cooling`` / ``attention`` / ``paused``
pools. When a Pro real-business task arrives, a Bayesian linear contextual bandit
(LinTS) automatically selects the highest-value healthy account without manual picking.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import random
from typing import Any

from .autonomy_risk import AccountRiskState, BreakerState, ProxyCheckResult


CONTEXT_DIM = 7

TIER_STRENGTH: dict[str, float] = {
    "pro_max": 1.00,
    "pro": 0.88,
    "plus": 0.68,
    "standard": 0.38,
    "free": 0.15,
    "unknown": 0.20,
}
PRO_TIERS = frozenset({"pro_max", "pro", "plus"})

# Informed cold-start prior weights aligned with CONTEXT_DIM features
PRIOR_MEAN: tuple[float, ...] = (0.10, 0.38, 0.28, 0.26, 0.16, 0.22, 0.22)


@dataclass(frozen=True)
class TaskContext:
    task_type: str = "pro_coding"  # "pro_coding" | "pro_research" | "pro_analysis" | "general"
    estimated_minutes: float = 5.0
    pro_required: bool = True
    priority: int = 1


@dataclass(frozen=True)
class EntitlementProfile:
    account_id: str
    workspace_id: str
    label: str
    tier: str
    pro_capable: bool
    remaining_quota_pct: float
    cooldown_until: float
    health_score: float
    maturity_score: float
    proxy_stability: float
    recent_success_rate: float
    avg_latency_ms: float
    pid_dispatch_weight: float
    pid_concurrency_limit: int
    pool: str  # "pro_business" | "warming" | "cooling" | "attention" | "paused"
    eligible_for_pro_business: bool
    probe_source: str
    updated_at: float
    in_flight: int = 0
    next_eligible_at: float = 0.0
    memory_risk_penalty: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "workspace_id": self.workspace_id,
            "label": self.label,
            "tier": self.tier,
            "pro_capable": self.pro_capable,
            "remaining_quota_pct": round(self.remaining_quota_pct, 1),
            "cooldown_until": round(self.cooldown_until, 3),
            "health_score": round(self.health_score, 4),
            "maturity_score": round(self.maturity_score, 1),
            "proxy_stability": round(self.proxy_stability, 4),
            "recent_success_rate": round(self.recent_success_rate, 4),
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "pid_dispatch_weight": round(self.pid_dispatch_weight, 4),
            "pid_concurrency_limit": self.pid_concurrency_limit,
            "in_flight": self.in_flight,
            "next_eligible_at": round(self.next_eligible_at, 3),
            "memory_risk_penalty": round(self.memory_risk_penalty, 4),
            "pool": self.pool,
            "eligible_for_pro_business": self.eligible_for_pro_business,
            "probe_source": self.probe_source,
            "updated_at": round(self.updated_at, 3),
        }


def normalize_tier(raw: str | None) -> str:
    val = str(raw or "standard").strip().lower().replace("-", "_").replace(" ", "_")
    if val in ("pro_max", "promax", "ultra", "max", "enterprise"):
        return "pro_max"
    if val in ("pro", "team", "business"):
        return "pro"
    if val in ("plus", "premium"):
        return "plus"
    if val in ("free", "trial"):
        return "free"
    if val in ("standard", "basic"):
        return "standard"
    return "unknown"


class EntitlementProfiler:
    """Synthesizes account entitlement profiles from local state and read-only Quota/Fleet telemetry."""

    def __init__(
        self,
        *,
        min_business_quota_pct: float = 12.0,
        min_business_health: float = 0.45,
        min_business_maturity: float = 30.0,
    ):
        self.min_business_quota_pct = float(min_business_quota_pct)
        self.min_business_health = float(min_business_health)
        self.min_business_maturity = float(min_business_maturity)

    def evaluate(
        self,
        *,
        account: dict[str, Any],
        risk: AccountRiskState,
        proxy_check: ProxyCheckResult,
        maturity_score: float,
        now_ts: float,
        quota_slot: dict[str, Any] | None = None,
        fleet_node: dict[str, Any] | None = None,
        in_flight: int = 0,
        last_dispatch_at: float = 0.0,
        memory_risk_penalty: float = 0.0,
    ) -> EntitlementProfile:
        tier = normalize_tier(account.get("entitlement_tier"))
        quota_pct = float(account.get("remaining_quota_pct", 100.0))
        probe_source = "local"

        # Read-only merge from QuotaRouter slot telemetry if linked
        if isinstance(quota_slot, dict):
            probe_source = "quota_router"
            if quota_slot.get("remaining_pct") is not None:
                quota_pct = max(0.0, min(100.0, float(quota_slot["remaining_pct"])))
            slot_stage = str(quota_slot.get("stage") or "").upper()
            if slot_stage in ("COOLDOWN", "EXHAUSTED", "RATE_LIMITED"):
                quota_pct = min(quota_pct, 0.0)

        # Strictly read-only merge from Fleet node status (never mutates Fleet!)
        eff_maturity = float(maturity_score)
        if isinstance(fleet_node, dict):
            reported = fleet_node.get("reported") or {}
            if reported.get("maturity_score") is not None:
                eff_maturity = max(eff_maturity, float(reported["maturity_score"]))
                probe_source = "fleet_readonly"

        pro_capable = tier in PRO_TIERS
        pid_snap = risk.pid.snapshot
        acct_state = risk.account_breaker.refresh(now_ts)
        proxy_state = risk.proxy_breaker.refresh(now_ts)
        cooldown_until = max(risk.account_breaker.open_until, risk.proxy_breaker.open_until)
        mem_penalty = max(0.0, min(0.75, float(memory_risk_penalty)))
        eff_health = max(0.0, min(1.0, risk.health_score - mem_penalty))
        active_in_flight = max(0, int(in_flight))
        next_eligible = (float(last_dispatch_at) + float(pid_snap.min_interval_s)) if last_dispatch_at > 0.0 else 0.0

        managed_locked = bool(account.get("managed_locked", False))
        login_verified = bool(account.get("login_verified", False))
        needs_human = bool(account.get("needs_human", False))

        # Determine pool cleanly
        if needs_human or not login_verified:
            pool = "attention"
        elif not managed_locked:
            pool = "paused"
        elif not proxy_check.allowed:
            pool = "cooling" if proxy_state == BreakerState.OPEN else "attention"
        elif acct_state == BreakerState.OPEN or proxy_state == BreakerState.OPEN:
            pool = "cooling"
        elif pid_snap.concurrency_limit <= 0 or quota_pct < self.min_business_quota_pct:
            pool = "cooling"
        elif (
            pro_capable
            and eff_health >= self.min_business_health
            and eff_maturity >= self.min_business_maturity
            and acct_state == BreakerState.CLOSED
            and proxy_state == BreakerState.CLOSED
        ):
            pool = "pro_business"
        else:
            pool = "warming"

        eligible_pro = (
            pool == "pro_business"
            and proxy_check.allowed
            and acct_state == BreakerState.CLOSED
            and proxy_state == BreakerState.CLOSED
            and pid_snap.concurrency_limit > 0
            and active_in_flight < pid_snap.concurrency_limit
            and (next_eligible <= now_ts)
            and quota_pct >= self.min_business_quota_pct
        )

        return EntitlementProfile(
            account_id=str(account["account_id"]),
            workspace_id=str(account.get("workspace_id") or "default"),
            label=str(account.get("label") or account["account_id"]),
            tier=tier,
            pro_capable=pro_capable,
            remaining_quota_pct=max(0.0, min(100.0, quota_pct)),
            cooldown_until=cooldown_until if pool == "cooling" else 0.0,
            health_score=round(eff_health, 4),
            maturity_score=max(0.0, min(100.0, eff_maturity)),
            proxy_stability=risk.proxy_stability,
            recent_success_rate=risk.success_rate,
            avg_latency_ms=risk.avg_latency_ms,
            pid_dispatch_weight=pid_snap.dispatch_weight,
            pid_concurrency_limit=pid_snap.concurrency_limit,
            pool=pool,
            eligible_for_pro_business=eligible_pro,
            probe_source=probe_source,
            updated_at=now_ts,
            in_flight=active_in_flight,
            next_eligible_at=next_eligible,
            memory_risk_penalty=mem_penalty,
        )


def build_context_vector(profile: EntitlementProfile, task: TaskContext) -> list[float]:
    """Construct normalized 7-D context vector x(account, task) in [0, 1]^7."""
    tier_val = TIER_STRENGTH.get(profile.tier, 0.20)
    quota_ratio = max(0.0, min(1.0, profile.remaining_quota_pct / 100.0))
    health_mat = 0.65 * profile.health_score + 0.35 * (profile.maturity_score / 100.0)
    latency_quality = max(0.1, min(1.0, 1.0 - (profile.avg_latency_ms - 250.0) / 3500.0))
    net_quality = max(0.0, min(1.0, profile.proxy_stability * latency_quality))

    # Estimate task workload demand vs account headroom
    duration_need = min(1.0, max(0.1, float(task.estimated_minutes) / 25.0))
    if task.task_type in ("pro_coding", "pro_deep_analysis", "pro_analysis", "pro_research"):
        type_match = tier_val * (0.55 + 0.45 * quota_ratio)
    else:
        type_match = 0.50 + 0.30 * quota_ratio + 0.20 * tier_val
    # Penalize mismatch when long task meets low remaining quota
    headroom_fit = max(0.05, min(1.0, type_match - max(0.0, duration_need - quota_ratio) * 0.45))

    return [
        1.0,
        round(tier_val, 4),
        round(quota_ratio, 4),
        round(max(0.0, min(1.0, health_mat)), 4),
        round(net_quality, 4),
        round(headroom_fit, 4),
        round(max(0.0, min(1.0, profile.recent_success_rate)), 4),
    ]


# ---- Pure-Python Positive-Definite Linear Algebra for Bayesian LinTS ----

def _identity(dim: int, scale: float = 1.0) -> list[list[float]]:
    return [[scale if i == j else 0.0 for j in range(dim)] for i in range(dim)]


def _cholesky(matrix: list[list[float]]) -> list[list[float]]:
    n = len(matrix)
    L = [[0.0] * n for _ in range(n)]
    for i in range(n):
        for j in range(i + 1):
            s = sum(L[i][k] * L[j][k] for k in range(j))
            if i == j:
                val = matrix[i][i] - s
                if val <= 1e-10:
                    val = 1e-6
                L[i][j] = math.sqrt(val)
            else:
                L[i][j] = (matrix[i][j] - s) / L[j][j]
    return L


def _solve_lower(L: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    y = [0.0] * n
    for i in range(n):
        s = sum(L[i][k] * y[k] for k in range(i))
        y[i] = (b[i] - s) / L[i][i]
    return y


def _solve_upper_from_lower(L: list[list[float]], y: list[float]) -> list[float]:
    n = len(y)
    x = [0.0] * n
    for i in range(n - 1, -1, -1):
        s = sum(L[k][i] * x[k] for k in range(i + 1, n))
        x[i] = (y[i] - s) / L[i][i]
    return x


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


class _LinTSArm:
    """Bayesian linear posterior N(B^-1 f, v^2 B^-1) for one account arm."""

    def __init__(self, dim: int = CONTEXT_DIM, *, reg: float = 1.0, forgetting: float = 0.985):
        self.dim = dim
        self.reg = float(reg)
        self.forgetting = float(forgetting)
        self.B: list[list[float]] = _identity(dim, self.reg)
        self.f: list[float] = [self.reg * w for w in PRIOR_MEAN[:dim]]
        self.updates: int = 0
        self.reward_sum: float = 0.0

    def posterior_mean(self) -> list[float]:
        L = _cholesky(self.B)
        y = _solve_lower(L, self.f)
        return _solve_upper_from_lower(L, y)

    def sample_theta(self, *, v: float = 0.18, rng: random.Random | None = None, explore: bool = True) -> list[float]:
        L = _cholesky(self.B)
        mu = _solve_upper_from_lower(L, _solve_lower(L, self.f))
        if not explore:
            return mu
        gen = rng or random.SystemRandom()
        z = [gen.gauss(0.0, 1.0) for _ in range(self.dim)]
        # Since B = L L^T, cov = B^-1 = L^-T L^-1; L^-T z has covariance B^-1!
        noise = _solve_upper_from_lower(L, z)
        return [m + v * n for m, n in zip(mu, noise)]

    def update(self, x: list[float], reward: float) -> None:
        r = max(0.0, min(1.0, float(reward)))
        g = self.forgetting
        inv_g = 1.0 - g
        for i in range(self.dim):
            self.f[i] = g * self.f[i] + inv_g * self.reg * PRIOR_MEAN[i] + r * x[i]
            for j in range(self.dim):
                prior_ij = self.reg if i == j else 0.0
                self.B[i][j] = g * self.B[i][j] + inv_g * prior_ij + x[i] * x[j]
        self.updates += 1
        self.reward_sum += r

    def to_dict(self) -> dict[str, Any]:
        return {
            "B": [[round(v, 5) for v in row] for row in self.B],
            "f": [round(v, 5) for v in self.f],
            "updates": self.updates,
            "reward_sum": round(self.reward_sum, 4),
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any] | None) -> _LinTSArm:
        arm = cls()
        if not isinstance(doc, dict):
            return arm
        B = doc.get("B")
        f = doc.get("f")
        if (
            isinstance(B, list)
            and len(B) == arm.dim
            and all(isinstance(r, list) and len(r) == arm.dim for r in B)
            and isinstance(f, list)
            and len(f) == arm.dim
        ):
            arm.B = [[float(v) for v in row] for row in B]
            arm.f = [float(v) for v in f]
        arm.updates = max(0, int(doc.get("updates") or 0))
        arm.reward_sum = float(doc.get("reward_sum") or 0.0)
        return arm


@dataclass(frozen=True)
class DispatchCandidateScore:
    account_id: str
    score: float
    expected_reward: float
    pid_weight: float
    pool: str
    tier: str
    context: list[float]


class ContextualBanditDispatcher:
    """Contextual Thompson Sampling dispatcher selecting optimal Pro accounts for real business."""

    def __init__(self, *, exploration_v: float = 0.16):
        self.exploration_v = max(0.02, min(0.8, float(exploration_v)))
        self._arms: dict[str, _LinTSArm] = {}

    def _arm(self, account_id: str) -> _LinTSArm:
        arm = self._arms.get(account_id)
        if arm is None:
            arm = self._arms[account_id] = _LinTSArm()
        return arm

    def rank(
        self,
        profiles: list[EntitlementProfile],
        task: TaskContext,
        *,
        exclude_accounts: set[str] | frozenset[str] = frozenset(),
        rng: random.Random | None = None,
        explore: bool = True,
        now_ts: float | None = None,
    ) -> list[DispatchCandidateScore]:
        """Rank eligible accounts via Contextual Thompson Sampling modulated by PID weights & memory risk."""
        scored: list[DispatchCandidateScore] = []
        for profile in profiles:
            if profile.account_id in exclude_accounts:
                continue
            # Hard exclusions: never dispatch to cooling/attention/paused or zero/exhausted PID concurrency or spacing cooldown
            if profile.pool in ("cooling", "attention", "paused") or profile.pid_concurrency_limit <= 0:
                continue
            if profile.in_flight >= profile.pid_concurrency_limit:
                continue
            if now_ts is not None and profile.next_eligible_at > now_ts:
                continue
            if task.pro_required and not profile.eligible_for_pro_business:
                continue
            if not task.pro_required and profile.pool not in ("pro_business", "warming"):
                continue

            x = build_context_vector(profile, task)
            arm = self._arm(profile.account_id)
            mu = arm.posterior_mean()
            theta = arm.sample_theta(v=self.exploration_v, rng=rng, explore=explore)
            expected = _dot(x, mu)
            sampled = _dot(x, theta)

            # Combine contextual sample with real-time entitlement priority, PID throttle weight, and memory risk guard
            tier_bonus = 0.25 if profile.tier == "pro_max" else (0.15 if profile.tier == "pro" else 0.0)
            quota_guard = 1.0 if profile.remaining_quota_pct >= 25.0 else max(0.35, profile.remaining_quota_pct / 25.0)
            memory_guard = max(0.25, 1.0 - profile.memory_risk_penalty)
            final_score = (sampled + tier_bonus) * max(0.05, profile.pid_dispatch_weight) * quota_guard * memory_guard

            scored.append(
                DispatchCandidateScore(
                    account_id=profile.account_id,
                    score=round(final_score, 5),
                    expected_reward=round(expected, 5),
                    pid_weight=round(profile.pid_dispatch_weight, 4),
                    pool=profile.pool,
                    tier=profile.tier,
                    context=x,
                )
            )
        scored.sort(key=lambda item: item.score, reverse=True)
        return scored

    def select(
        self,
        profiles: list[EntitlementProfile],
        task: TaskContext,
        *,
        exclude_accounts: set[str] | frozenset[str] = frozenset(),
        rng: random.Random | None = None,
        explore: bool = True,
        now_ts: float | None = None,
    ) -> DispatchCandidateScore | None:
        ranked = self.rank(profiles, task, exclude_accounts=exclude_accounts, rng=rng, explore=explore, now_ts=now_ts)
        return ranked[0] if ranked else None

    def record_feedback(
        self,
        account_id: str,
        context: list[float],
        *,
        success: bool,
        latency_ms: float | None = None,
        rate_limited: bool = False,
        migrated_away: bool = False,
    ) -> float:
        """Update account's Bayesian linear posterior with observed task outcome reward."""
        if not context or len(context) != CONTEXT_DIM:
            return 0.0
        if success and not migrated_away:
            lat_factor = 1.0
            if latency_ms is not None and latency_ms > 800.0:
                lat_factor = max(0.55, 1.0 - (float(latency_ms) - 800.0) / 12000.0)
            reward = round(0.65 + 0.35 * lat_factor, 4)
        elif rate_limited:
            reward = 0.02
        elif migrated_away:
            reward = 0.08
        else:
            reward = 0.05
        self._arm(account_id).update(context, reward)
        return reward

    def diagnostics(self) -> dict[str, Any]:
        arms_diag = {}
        for account_id, arm in self._arms.items():
            mean_w = arm.posterior_mean()
            avg_reward = (arm.reward_sum / arm.updates) if arm.updates else None
            arms_diag[account_id] = {
                "updates": arm.updates,
                "avg_reward": round(avg_reward, 4) if avg_reward is not None else None,
                "posterior_weights": [round(w, 4) for w in mean_w],
            }
        return {"exploration_v": self.exploration_v, "arms": arms_diag}

    def to_dict(self) -> dict[str, Any]:
        return {
            "exploration_v": self.exploration_v,
            "arms": {k: v.to_dict() for k, v in self._arms.items()},
        }

    def load_dict(self, doc: dict[str, Any] | None) -> None:
        if not isinstance(doc, dict):
            return
        arms = doc.get("arms")
        if isinstance(arms, dict):
            for acct_id, raw in list(arms.items())[:128]:
                if isinstance(acct_id, str) and isinstance(raw, dict):
                    self._arms[acct_id] = _LinTSArm.from_dict(raw)
