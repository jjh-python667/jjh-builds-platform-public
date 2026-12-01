"""Race independent, cancellable inference calls and retain bounded calibration."""
import asyncio
from collections import deque
from threading import Lock

from .safety_conformal import OnlineConformal


class TailCalibration:
    def __init__(self):
        self.lock = Lock()
        self.channels = {}

    def observe(self, channel, seconds):
        with self.lock:
            self.channels.setdefault(channel, OnlineConformal()).observe(seconds)

    def boundary(self, channel):
        with self.lock:
            model = self.channels.get(channel)
            return model.interval(90)["high"] if model else None


async def race(primary, backup, *, boundary, deadline, valid=bool):
    """Calls own their cancellation cleanup. The backup starts only on a miss."""
    tasks = {asyncio.create_task(primary()): "primary"}
    winner = None
    try:
        async with asyncio.timeout(deadline):
            if backup is not None and boundary is not None:
                await asyncio.wait(tasks, timeout=max(0, boundary))
            while tasks:
                if backup is not None and boundary is not None and not any(task.done() for task in tasks):
                    tasks[asyncio.create_task(backup())] = "backup"
                    backup = None
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in sorted(done, key=lambda item: tasks[item] != "primary"):
                    branch = tasks.pop(task)
                    try:
                        value = task.result()
                        if valid(value):
                            winner = (branch, value)
                            return winner
                    except (OSError, ValueError, TimeoutError):
                        pass
                if not tasks and backup is not None:
                    tasks[asyncio.create_task(backup())] = "backup"
                    backup = None
        return winner
    finally:
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


class ShadowCalibration:
    """Pairs independent validation results. Keep sampled prompts outside the ledger."""
    def __init__(self, limit=64):
        self.results = deque(maxlen=limit)
        self.lock = Lock()

    def record(self, policy, context, primary, backup):
        for channel, seconds, passed, quality in (primary, backup):
            policy.observe(channel, context, latency=seconds, failed=not passed,
                           reward=quality if passed else 0)
        with self.lock:
            self.results.append({"main": primary[0], "backup": backup[0],
                                 "latency_delta_ms": round((backup[1] - primary[1]) * 1000, 2),
                                 "quality_delta": round(backup[3] - primary[3], 4)})
