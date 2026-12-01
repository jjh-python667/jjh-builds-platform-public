# Route health

Rank candidate channels with bounded latency samples, a success-rate estimate, in-flight work, queue lag and cooldown state. Each ranking row includes its eligibility and the components of the score.

Requires Python 3.11 or later. Unzip the module and run `python -B -m unittest -v`.

```python
from route_health import RouteHealth

routes = RouteHealth()
routes.observe("fast", 90, failed=False)
routes.observe("slow", 1100, failed=False)
ranking = routes.rank(["slow", "fast"], credentials={"fast": True, "slow": True})
assert ranking[0]["id"] == "fast"
```

The caller supplies credentials as availability booleans, applies cooldown decisions and classifies client cancellation before recording observations. The module calculates rankings locally.
