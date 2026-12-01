# Radar evolution

Extend the seven-axis base snapshot to eight, nine and ten axes as bridge, workflow and metering evidence meets its thresholds. The activation map preserves each axis's first activation. An activated axis can move to recheck when its evidence becomes stale.

The package contains the scoring and projection code, the base rubric, and isolated cases from the platform test suite. It uses Python 3.11 or later. Run the cases after extracting the ZIP.

```sh
python -B -m unittest -v
```

```python
from evolution_model import score_radar
from radar_evolution import extend_radar_snapshot, collect_extended_evidence

def evaluate(connection, now, previous=None):
    base = {"axes": score_radar({}, previous, now)}
    evidence = collect_extended_evidence(connection, now)
    return extend_radar_snapshot(base, evidence, now, previous=previous)
```

The example starts with no base measurements. Pass the caller's own measured metrics to `score_radar` for a real evaluation. Open existing SQLite evidence in read-only mode. The bundled tests use synthetic receipts and in-memory databases.
