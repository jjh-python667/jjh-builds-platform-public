"""Smooth window burn and project it over a short allocation horizon."""
from dataclasses import dataclass
from math import exp


@dataclass(frozen=True)
class QuotaPacing:
    remaining: float
    observed_at: float
    reset_at: float | None
    burn: float | None = None
    series: tuple[float, ...] = ()

    def update(self, remaining, observed_at, reset_at):
        if observed_at <= self.observed_at:
            return self
        if self.reset_at != reset_at or remaining > self.remaining:
            return QuotaPacing(remaining, observed_at, reset_at)
        hours = (observed_at - self.observed_at) / 3600
        slope = (self.remaining - remaining) / hours
        alpha = 1 - exp(-hours / 0.25)
        burn = slope if self.burn is None else self.burn + alpha * (slope - self.burn)
        return QuotaPacing(remaining, observed_at, reset_at, burn, (*self.series[-19:], burn))

    def projected_remaining(self, now):
        elapsed = max(0, now - self.observed_at) / 3600
        return max(0, self.remaining - (self.burn or 0) * elapsed)

    def eta(self, now):
        remaining = self.projected_remaining(now)
        if remaining == 0:
            return 0.0
        if not self.burn:
            return None
        minutes = remaining / self.burn * 60
        return None if self.reset_at and now + minutes * 60 >= self.reset_at else round(minutes, 1)

    def risk(self, now, reserve=12.0, horizon_min=20):
        eta = self.eta(now)
        if eta is not None and eta <= horizon_min:
            return 1.0
        if self.reset_at and now + horizon_min * 60 >= self.reset_at:
            return max(0.0, 1 - self.projected_remaining(now) / reserve)
        projected = self.projected_remaining(now) - (self.burn or 0) * horizon_min / 60
        return max(0.0, min(1.0, 1 - projected / reserve))
