"""V2.4 local benchmark (synthetic, in-process gateway; no network).

Run: py -3 -X utf8 -B tests/v24_benchmark.py --tasks 120
"""
import argparse
import json
from pathlib import Path
import statistics
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.service import Platform
from core.v24_platform import PlatformV24


TOKENS = {subject: (subject.replace("-", "_") + "k" * 40)[:40]
          for subject in ("grokbot", "codex", "deepseek", "claude-cage",
                          "mock-agent", "chatgpt-review", "operator")}


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, int(len(ordered) * fraction) - 1))]


def run(tasks):
    root_dir = TemporaryDirectory(prefix="jjh-v24-bench-")
    root = Path(root_dir.name)
    platform = Platform(root)
    try:
        gateway = PlatformV24(platform, tokens=TOKENS, clock=lambda: 1000.0)
        submit_ms, cycle_ms, claim_ms = [], [], []
        for index in range(tasks):
            started = perf_counter()
            task, _ = gateway.submit_task(TOKENS["grokbot"], {"title": "bench %04d" % index},
                                          "bench-%04d" % index)
            submit_ms.append((perf_counter() - started) * 1000)
            started = perf_counter()
            work = gateway.claim_step(TOKENS["mock-agent"])
            claim_ms.append((perf_counter() - started) * 1000)
            gateway.finish_step(TOKENS["mock-agent"], work["attempt_id"],
                                work["generation"],
                                output="def add(a, b):\n    return a + b\n")
            review = gateway.claim_step(TOKENS["chatgpt-review"])
            gateway.finish_step(TOKENS["chatgpt-review"], review["attempt_id"],
                                review["generation"], output="approved", accepted=True)
            cycle_ms.append((perf_counter() - started) * 1000)
        gateway.dispatch_outbox()
        with gateway.transaction() as conn:
            counts = {
                "tasks": conn.execute("SELECT COUNT(*) FROM v24_task_links").fetchone()[0],
                "events": conn.execute("SELECT COUNT(*) FROM v24_events").fetchone()[0],
                "outbox": conn.execute("SELECT COUNT(*) FROM v24_outbox").fetchone()[0],
                "leases": conn.execute("SELECT COUNT(*) FROM v231_leases").fetchone()[0],
            }
        database = (root / "v22-mock.sqlite3").stat().st_size
        print(json.dumps({
            "tasks": tasks,
            "submit_ms": {"median": round(statistics.median(submit_ms), 2),
                          "p95": round(percentile(submit_ms, 0.95), 2)},
            "claim_ms": {"median": round(statistics.median(claim_ms), 2),
                         "p95": round(percentile(claim_ms, 0.95), 2)},
            "execution_cycle_ms": {"median": round(statistics.median(cycle_ms), 2),
                                   "p95": round(percentile(cycle_ms, 0.95), 2)},
            "database_bytes": database,
            "counts": counts,
            "transport": "MOCK", "real_paid_calls": 0,
        }, indent=2, sort_keys=True))
    finally:
        platform.close()
        root_dir.cleanup()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", type=int, default=120)
    args = parser.parse_args()
    if not 1 <= args.tasks <= 500:
        parser.error("--tasks must be between 1 and 500")
    run(args.tasks)


if __name__ == "__main__":
    main()