# Release preflight

Check that the staged release matches its backend identity and that consecutive healthy samples come from one new process. The decision helpers can hold on a fingerprint mismatch and request rollback when the replacement process stays unhealthy.

Requires Python 3.11 or later. Unzip the module and run `python -B -m unittest -v`.

```python
from cold_start_precheck import health_streak

samples = [
    {"pid": 22, "old_pid": 13, "ok": True, "status": 200}
    for _ in range(3)
]
assert health_streak(samples)["ready"]
```

The caller gathers observations and owns scheduling, shutdown and activation. Verify the supervisor's actual launch directory separately. The optional binding helper accepts an explicit address and uses a short-lived local socket.
