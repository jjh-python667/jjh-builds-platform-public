"""PID closed-loop rate/risk controller, account/proxy circuit breaker, and fail-closed proxy guard.

Safety invariants:
  * An account or proxy with an ``OPEN`` circuit breaker is strictly excluded from
    dispatching (never eats real business tasks while unhealthy).
  * When ``proxy_required=True``, any missing, unreachable, colliding, or tripped
    proxy immediately fails closed with ``DIRECT_CONNECT_BLOCKED`` — zero naked
    direct connections are ever permitted.
  * Half-open probe recovery automatically tests cooldown expiration with a single
    bounded probe before smoothly restoring dispatch weight.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import math
from typing import Any

from .dual_track import format_proxy_address, parse_proxy_address
from .proxy_ping import ProxyPing, parse_probe_address
from .service import APIError


class BreakerState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


@dataclass
class PIDSnapshot:
    risk_pressure: float
    error: float
    p_term: float
    i_term: float
    d_term: float
    control_u: float
    concurrency_limit: int
    min_interval_s: float
    dispatch_weight: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "risk_pressure": round(self.risk_pressure, 4),
            "error": round(self.error, 4),
            "p_term": round(self.p_term, 4),
            "i_term": round(self.i_term, 4),
            "d_term": round(self.d_term, 4),
            "control_u": round(self.control_u, 4),
            "concurrency_limit": self.concurrency_limit,
            "min_interval_s": round(self.min_interval_s, 2),
            "dispatch_weight": round(self.dispatch_weight, 4),
        }


@dataclass
class ProxyCheckResult:
    allowed: bool
    code: str
    reason: str
    proxy_healthy: bool
    latency_ms: float | None = None


class PIDRiskController:
    """Discrete-time anti-windup PID controller regulating concurrency, spacing, and weight."""

    def __init__(
        self,
        *,
        kp: float = 1.45,
        ki: float = 0.38,
        kd: float = 0.22,
        target_risk: float = 0.05,
        base_concurrency: int = 3,
        base_interval_s: float = 12.0,
        baseline_latency_ms: float = 450.0,
        window: int = 20,
    ):
        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.target_risk = max(0.0, min(0.5, float(target_risk)))
        self.base_concurrency = max(1, int(base_concurrency))
        self.base_interval_s = max(1.0, float(base_interval_s))
        self.baseline_latency_ms = max(50.0, float(baseline_latency_ms))
        self.window = max(5, int(window))

        self._samples: deque[float] = deque(maxlen=self.window)
        self._integral: float = 0.0
        self._prev_error: float = 0.0
        self._last_ts: float | None = None
        self._last_snapshot = PIDSnapshot(
            risk_pressure=0.0,
            error=-self.target_risk,
            p_term=0.0,
            i_term=0.0,
            d_term=0.0,
            control_u=0.0,
            concurrency_limit=self.base_concurrency,
            min_interval_s=self.base_interval_s,
            dispatch_weight=1.0,
        )

    @property
    def snapshot(self) -> PIDSnapshot:
        return self._last_snapshot

    def observe(
        self,
        *,
        now_ts: float,
        rate_limited: bool = False,
        challenge: bool = False,
        error: bool = False,
        latency_ms: float | None = None,
        proxy_jitter: float = 0.0,
    ) -> PIDSnapshot:
        """Feed one telemetry sample and compute updated PID actuation outputs."""
        sample_risk = 0.0
        if challenge:
            sample_risk += 0.90
        if rate_limited:
            sample_risk += 0.65
        if error:
            sample_risk += 0.45
        if latency_ms is not None and latency_ms > self.baseline_latency_ms:
            ratio = (float(latency_ms) - self.baseline_latency_ms) / self.baseline_latency_ms
            sample_risk += min(0.35, ratio * 0.14)
        if proxy_jitter > 0:
            sample_risk += min(0.45, float(proxy_jitter) * 0.45)
        sample_risk = max(0.0, min(1.0, sample_risk))

        self._samples.append(sample_risk)
        # Exponentially emphasize recent observations inside the window so spikes react fast
        weights = [1.0 + 0.18 * idx for idx in range(len(self._samples))]
        risk_pressure = sum(w * s for w, s in zip(weights, self._samples)) / max(1e-9, sum(weights))
        # Immediate spike pass-through so a single 429 or challenge registers right away
        risk_pressure = max(risk_pressure, sample_risk * 0.72)

        dt = 1.0 if self._last_ts is None else max(0.25, min(30.0, (now_ts - self._last_ts) / 10.0))
        self._last_ts = now_ts

        err = risk_pressure - self.target_risk
        # Anti-windup clamped integral; decays gracefully when risk stays below setpoint
        if err < 0:
            self._integral = max(0.0, self._integral * 0.78 + err * dt * 0.25)
        else:
            self._integral = max(0.0, min(2.5, self._integral + err * dt))

        d_raw = (err - self._prev_error) / dt
        d_term = max(-0.4, min(0.8, self.kd * d_raw))
        self._prev_error = err

        p_term = self.kp * max(0.0, err)
        i_term = self.ki * self._integral
        u = max(0.0, min(3.0, p_term + i_term + max(0.0, d_term)))

        if u >= 2.2:
            conc = 0
        elif u >= 1.25:
            conc = 1
        elif u >= 0.55:
            conc = max(1, self.base_concurrency - 1)
        else:
            conc = self.base_concurrency

        interval_s = self.base_interval_s * (1.0 + 2.2 * u)
        dispatch_weight = max(0.05, min(1.0, math.exp(-0.95 * u)))

        self._last_snapshot = PIDSnapshot(
            risk_pressure=risk_pressure,
            error=err,
            p_term=p_term,
            i_term=i_term,
            d_term=d_term,
            control_u=u,
            concurrency_limit=conc,
            min_interval_s=interval_s,
            dispatch_weight=dispatch_weight,
        )
        return self._last_snapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "samples": [round(s, 4) for s in self._samples],
            "integral": round(self._integral, 4),
            "prev_error": round(self._prev_error, 4),
            "last_ts": self._last_ts,
            "snapshot": self._last_snapshot.to_dict(),
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any] | None) -> PIDRiskController:
        ctrl = cls()
        if not isinstance(doc, dict):
            return ctrl
        for s in (doc.get("samples") or ())[-ctrl.window:]:
            ctrl._samples.append(max(0.0, min(1.0, float(s))))
        ctrl._integral = max(0.0, min(2.5, float(doc.get("integral") or 0.0)))
        ctrl._prev_error = float(doc.get("prev_error") or 0.0)
        ctrl._last_ts = float(doc["last_ts"]) if doc.get("last_ts") is not None else None
        snap = doc.get("snapshot")
        if isinstance(snap, dict):
            ctrl._last_snapshot = PIDSnapshot(
                risk_pressure=float(snap.get("risk_pressure") or 0.0),
                error=float(snap.get("error") or 0.0),
                p_term=float(snap.get("p_term") or 0.0),
                i_term=float(snap.get("i_term") or 0.0),
                d_term=float(snap.get("d_term") or 0.0),
                control_u=float(snap.get("control_u") or 0.0),
                concurrency_limit=int(snap.get("concurrency_limit", ctrl.base_concurrency)),
                min_interval_s=float(snap.get("min_interval_s", ctrl.base_interval_s)),
                dispatch_weight=float(snap.get("dispatch_weight", 1.0)),
            )
        return ctrl


class CircuitBreaker:
    """Three-state circuit breaker with exponential backoff and automatic half-open probe recovery."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        rate_limit_threshold: int = 2,
        base_cooldown_s: float = 180.0,
        max_cooldown_s: float = 3600.0,
    ):
        self.failure_threshold = max(1, int(failure_threshold))
        self.rate_limit_threshold = max(1, int(rate_limit_threshold))
        self.base_cooldown_s = max(5.0, float(base_cooldown_s))
        self.max_cooldown_s = max(self.base_cooldown_s, float(max_cooldown_s))

        self.state: BreakerState = BreakerState.CLOSED
        self.consecutive_failures: int = 0
        self.consecutive_429: int = 0
        self.trip_count: int = 0
        self.open_until: float = 0.0
        self.last_reason: str = ""
        self.probe_in_flight: bool = False

    def refresh(self, now_ts: float) -> BreakerState:
        """Advance ``OPEN -> HALF_OPEN`` automatically once cooldown elapses."""
        if self.state == BreakerState.OPEN and now_ts >= self.open_until:
            self.state = BreakerState.HALF_OPEN
            self.probe_in_flight = False
        return self.state

    def can_dispatch(self, now_ts: float, *, allow_probe: bool = False) -> bool:
        """Return whether an account/proxy can accept traffic (strictly False while OPEN)."""
        state = self.refresh(now_ts)
        if state == BreakerState.CLOSED:
            return True
        if state == BreakerState.HALF_OPEN and allow_probe and not self.probe_in_flight:
            return True
        return False

    def begin_probe(self, now_ts: float) -> bool:
        """Reserve the single bounded half-open recovery probe."""
        if self.refresh(now_ts) == BreakerState.HALF_OPEN and not self.probe_in_flight:
            self.probe_in_flight = True
            return True
        return False

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self.consecutive_429 = 0
        self.probe_in_flight = False
        if self.state in (BreakerState.HALF_OPEN, BreakerState.OPEN):
            self.state = BreakerState.CLOSED
            self.open_until = 0.0
            self.last_reason = ""
            self.trip_count = max(0, self.trip_count - 1)

    def record_failure(
        self,
        now_ts: float,
        *,
        rate_limited: bool = False,
        hard_trip: bool = False,
        reason: str = "ERROR",
        cooldown_override_s: float | None = None,
    ) -> bool:
        """Record failure; returns True if circuit is now OPEN."""
        self.probe_in_flight = False
        self.consecutive_failures += 1
        if rate_limited:
            self.consecutive_429 += 1

        should_trip = (
            hard_trip
            or self.state == BreakerState.HALF_OPEN
            or self.consecutive_failures >= self.failure_threshold
            or self.consecutive_429 >= self.rate_limit_threshold
        )
        if should_trip:
            self.trip(now_ts, reason=reason, cooldown_override_s=cooldown_override_s)
            return True
        return False

    def trip(self, now_ts: float, *, reason: str = "CIRCUIT_OPEN", cooldown_override_s: float | None = None) -> None:
        self.trip_count += 1
        self.state = BreakerState.OPEN
        self.probe_in_flight = False
        self.last_reason = str(reason)[:120]
        if cooldown_override_s is not None and cooldown_override_s > 0:
            cooldown = min(self.max_cooldown_s, float(cooldown_override_s))
        else:
            cooldown = min(self.max_cooldown_s, self.base_cooldown_s * (2 ** min(5, self.trip_count - 1)))
        self.open_until = now_ts + cooldown

    def reset_after_human(self) -> None:
        self.state = BreakerState.CLOSED
        self.consecutive_failures = 0
        self.consecutive_429 = 0
        self.open_until = 0.0
        self.probe_in_flight = False
        self.last_reason = ""

    def to_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        if now_ts is not None:
            self.refresh(now_ts)
        remaining = max(0.0, self.open_until - now_ts) if now_ts is not None and self.state == BreakerState.OPEN else 0.0
        return {
            "state": self.state.value,
            "consecutive_failures": self.consecutive_failures,
            "consecutive_429": self.consecutive_429,
            "trip_count": self.trip_count,
            "open_until": round(self.open_until, 3),
            "cooldown_remaining_s": round(remaining, 1),
            "last_reason": self.last_reason,
            "probe_in_flight": self.probe_in_flight,
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any] | None, **kwargs) -> CircuitBreaker:
        cb = cls(**kwargs)
        if not isinstance(doc, dict):
            return cb
        try:
            cb.state = BreakerState(str(doc.get("state") or BreakerState.CLOSED.value))
        except ValueError:
            cb.state = BreakerState.CLOSED
        cb.consecutive_failures = max(0, int(doc.get("consecutive_failures") or 0))
        cb.consecutive_429 = max(0, int(doc.get("consecutive_429") or 0))
        cb.trip_count = max(0, int(doc.get("trip_count") or 0))
        cb.open_until = float(doc.get("open_until") or 0.0)
        cb.last_reason = str(doc.get("last_reason") or "")[:120]
        cb.probe_in_flight = bool(doc.get("probe_in_flight", False))
        return cb


class ProxyFailClosedGuard:
    """Enforces zero-naked-connect (零裸连) and zero-collision proxy isolation per account."""

    def __init__(self, *, ping_fn=None):
        self._ping = ping_fn or ProxyPing().check

    @staticmethod
    def parse_structured(proxy_address: str) -> dict[str, Any] | None:
        """Parse and canonicalize a structured proxy config compatible with probe_tcp and browser --proxy-server."""
        raw = (proxy_address or "").strip()
        if not raw:
            return None
        try:
            scheme, host, port = parse_proxy_address(raw)
        except APIError:
            return None
        canonical = format_proxy_address(scheme, host, port)
        if not canonical or parse_probe_address(canonical) is None:
            return None
        return {
            "scheme": scheme,
            "host": host,
            "port": int(port),
            "address": canonical,
        }

    def validate(
        self,
        *,
        account_id: str,
        proxy_endpoint: str,
        proxy_required: bool = True,
        proxy_status: str,
        proxy_breaker: CircuitBreaker,
        active_bindings: dict[str, str],
        now_ts: float,
        allow_probe: bool = False,
    ) -> ProxyCheckResult:
        # Fail-closed unconditionally: local/direct exemptions are permanently prohibited.
        if not proxy_required:
            return ProxyCheckResult(
                allowed=False,
                code="DIRECT_CONNECT_BLOCKED",
                reason="已禁用免代理豁免，所有账号必须经由独立代理通道出口。",
                proxy_healthy=False,
            )

        parsed = self.parse_structured(proxy_endpoint)
        if parsed is None:
            return ProxyCheckResult(
                allowed=False,
                code="DIRECT_CONNECT_BLOCKED",
                reason="未绑定有效结构化独立代理（需含协议/主机/端口），已阻断裸连直出。",
                proxy_healthy=False,
            )

        my_addr = parsed["address"].lower()
        my_host = parsed["host"].lower()
        # Enforce 1:1 proxy isolation across active accounts (零串号/零同出口撞车)
        colliders = []
        for other_id, other_ep in active_bindings.items():
            if other_id == account_id or not other_ep:
                continue
            other_parsed = self.parse_structured(other_ep)
            if other_parsed is not None:
                if other_parsed["address"].lower() == my_addr or other_parsed["host"].lower() == my_host:
                    colliders.append(other_id)
            elif other_ep.strip().lower() in (my_addr, my_host):
                colliders.append(other_id)
        if colliders:
            return ProxyCheckResult(
                allowed=False,
                code="PROXY_COLLISION_BLOCKED",
                reason="检测到代理出口与其他账号冲突，已拦截以防止串号。",
                proxy_healthy=False,
            )

        if proxy_status in ("disconnected", "unreachable", "error"):
            return ProxyCheckResult(
                allowed=False,
                code="DIRECT_CONNECT_BLOCKED",
                reason="绑定代理已断开，严格禁止裸连，已自动拦截流量。",
                proxy_healthy=False,
            )

        if not proxy_breaker.can_dispatch(now_ts, allow_probe=allow_probe):
            return ProxyCheckResult(
                allowed=False,
                code="PROXY_CIRCUIT_OPEN",
                reason="代理通道处于熔断冷却期，严格禁止降级裸连。",
                proxy_healthy=False,
            )

        return ProxyCheckResult(
            allowed=True,
            code="OK",
            reason="独立代理链路健康。",
            proxy_healthy=True,
        )

    def probe_tcp(self, proxy_address: str) -> ProxyCheckResult:
        structured = self.parse_structured(proxy_address)
        parsed = parse_probe_address(structured["address"]) if structured else None
        if parsed is None:
            return ProxyCheckResult(
                allowed=False,
                code="DIRECT_CONNECT_BLOCKED",
                reason="代理地址格式无效（需 host:port 或 scheme://host:port），拒绝裸连。",
                proxy_healthy=False,
            )
        result = self._ping(parsed)
        ok = bool(result.get("reachable"))
        return ProxyCheckResult(
            allowed=ok,
            code="OK" if ok else "DIRECT_CONNECT_BLOCKED",
            reason=str(result.get("message") or ("代理可达" if ok else "代理不可达，已阻断裸连")),
            proxy_healthy=ok,
            latency_ms=result.get("latency_ms"),
        )


@dataclass
class AccountRiskState:
    account_id: str
    proxy_id: str
    pid: PIDRiskController = field(default_factory=PIDRiskController)
    account_breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    proxy_breaker: CircuitBreaker = field(
        default_factory=lambda: CircuitBreaker(failure_threshold=2, rate_limit_threshold=2, base_cooldown_s=120.0)
    )
    proxy_status: str = "healthy"  # "healthy" | "degraded" | "disconnected"
    proxy_stability: float = 0.96
    avg_latency_ms: float = 380.0
    total_requests: int = 0
    total_successes: int = 0

    @property
    def success_rate(self) -> float:
        if self.total_requests == 0:
            return 0.90
        return max(0.0, min(1.0, self.total_successes / self.total_requests))

    @property
    def health_score(self) -> float:
        snap = self.pid.snapshot
        if self.account_breaker.state == BreakerState.OPEN or self.proxy_breaker.state == BreakerState.OPEN:
            return 0.08
        if self.proxy_status == "disconnected":
            return 0.05
        score = (
            0.40 * self.success_rate
            + 0.30 * self.proxy_stability
            + 0.30 * snap.dispatch_weight
        )
        if self.account_breaker.state == BreakerState.HALF_OPEN or self.proxy_breaker.state == BreakerState.HALF_OPEN:
            score *= 0.65
        return max(0.0, min(1.0, round(score, 4)))

    def record_outcome(
        self,
        *,
        now_ts: float,
        success: bool,
        rate_limited: bool = False,
        challenge: bool = False,
        proxy_error: bool = False,
        latency_ms: float | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        self.total_requests += 1
        if latency_ms is not None and latency_ms > 0:
            self.avg_latency_ms = 0.72 * self.avg_latency_ms + 0.28 * float(latency_ms)

        if success:
            self.total_successes += 1
            self.proxy_stability = min(1.0, self.proxy_stability * 0.9 + 0.1)
            if self.proxy_status == "degraded":
                self.proxy_status = "healthy"
            self.account_breaker.record_success()
            self.proxy_breaker.record_success()
            snap = self.pid.observe(now_ts=now_ts, latency_ms=latency_ms)
            return {"tripped": False, "pid": snap.to_dict()}

        jitter = 0.9 if proxy_error else (0.35 if rate_limited else 0.15)
        if proxy_error:
            self.proxy_status = "disconnected"
            self.proxy_stability = max(0.05, self.proxy_stability * 0.55)
            self.proxy_breaker.record_failure(
                now_ts, hard_trip=True, reason=reason or "PROXY_DISCONNECTED"
            )
        acct_tripped = self.account_breaker.record_failure(
            now_ts,
            rate_limited=rate_limited,
            hard_trip=challenge,
            reason=reason or ("RATE_LIMIT_429" if rate_limited else "CHALLENGE" if challenge else "FAULT"),
        )
        snap = self.pid.observe(
            now_ts=now_ts,
            rate_limited=rate_limited,
            challenge=challenge,
            error=(not rate_limited and not challenge),
            latency_ms=latency_ms,
            proxy_jitter=jitter,
        )
        # If PID drives concurrency to 0, ensure circuit breaker isolates the account smoothly
        if snap.concurrency_limit == 0 and self.account_breaker.state == BreakerState.CLOSED:
            self.account_breaker.trip(now_ts, reason="PID_PRESSURE_ISOLATION")
            acct_tripped = True
        return {
            "tripped": acct_tripped or (self.proxy_breaker.state == BreakerState.OPEN),
            "pid": snap.to_dict(),
        }

    def to_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        return {
            "account_id": self.account_id,
            "proxy_id": self.proxy_id,
            "pid": self.pid.to_dict(),
            "account_breaker": self.account_breaker.to_dict(now_ts),
            "proxy_breaker": self.proxy_breaker.to_dict(now_ts),
            "proxy_status": self.proxy_status,
            "proxy_stability": round(self.proxy_stability, 4),
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "total_requests": self.total_requests,
            "total_successes": self.total_successes,
            "success_rate": round(self.success_rate, 4),
            "health_score": self.health_score,
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any]) -> AccountRiskState:
        return cls(
            account_id=str(doc.get("account_id") or ""),
            proxy_id=str(doc.get("proxy_id") or ""),
            pid=PIDRiskController.from_dict(doc.get("pid")),
            account_breaker=CircuitBreaker.from_dict(doc.get("account_breaker")),
            proxy_breaker=CircuitBreaker.from_dict(
                doc.get("proxy_breaker"), failure_threshold=2, rate_limit_threshold=2, base_cooldown_s=120.0
            ),
            proxy_status=str(doc.get("proxy_status") or "healthy"),
            proxy_stability=max(0.0, min(1.0, float(doc.get("proxy_stability", 0.96)))),
            avg_latency_ms=max(10.0, float(doc.get("avg_latency_ms", 380.0))),
            total_requests=max(0, int(doc.get("total_requests") or 0)),
            total_successes=max(0, int(doc.get("total_successes") or 0)),
        )
