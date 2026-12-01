"""Local-time scheduling and durable per-day warming limits."""

from datetime import date, timedelta
from random import SystemRandom
from zoneinfo import ZoneInfo

from orchestrator.fleet.files import atomic_json, read_json

TASKS = (
    "Explain the purpose of a README in two sentences.",
    "Explain what sorted([3, 1, 2]) returns in Python.",
    "Suggest two ways to organize local project notes.",
)


class Warmer:
    def __init__(self, path, *, rng=None):
        self.path, self.rng = path, rng or SystemRandom()

    def reset(self):
        atomic_json(self.path, {})

    def tick(self, config, now, *, allowed, run):
        policy = config.warming_policy
        local = now.astimezone(ZoneInfo(config.timezone))
        today = local.date()
        if not policy.enabled or not policy.start_hour <= local.hour < policy.end_hour or not allowed():
            return None
        state = read_json(self.path, {})
        if state.get("day") != today.isoformat():
            state.update(day=today.isoformat(), count=0,
                         next_at=now.timestamp() + self.rng.uniform(300, 1500))
            atomic_json(self.path, state)
        if state["count"] >= policy.daily_limit or now.timestamp() < state["next_at"]:
            return None
        state.update(count=state["count"] + 1, next_at=now.timestamp() + self.rng.uniform(1200, 5700))
        atomic_json(self.path, state)
        if not run(self.rng.choice(TASKS), self.rng.uniform(3, 12), self.rng.uniform(1, 5)):
            return None
        last_day = state.get("credited")
        if last_day != today.isoformat():
            previous = state.get("score", 0) if last_day and date.fromisoformat(last_day) == today - timedelta(days=1) else 0
            state.update(credited=today.isoformat(), score=min(100, previous + 35))
            atomic_json(self.path, state)
        return state["score"]
