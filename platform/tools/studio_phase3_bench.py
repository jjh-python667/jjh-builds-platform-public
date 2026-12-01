"""Repeat Phase 3 against the real local model and isolated /v2 service."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]

from core.relay_decision_deck import MODES, read_source
from core.studio_local import LocalModelScheduler
from core.studio_metacognition import AdaptiveScheduler, ChangePoint, inquiry_plan
from core.studio_shadow import _git
from test_studio_phase3 import SKILL, isolated, make_task, plan, selection


def ms(fn, *, rounds=1):
    start = perf_counter()
    result = fn()
    for _ in range(rounds - 1):
        fn()
    return round((perf_counter() - start) * 1000 / rounds, 4), result


def benchmark(root, origin, models_root):
    models = LocalModelScheduler(models_root, origin=origin)
    with TemporaryDirectory(prefix=".bench-", dir=root) as directory:
        with isolated(Path(directory), models) as (client, source, gw, tokens, app, _):
            delay = {}
            for streak in (20, 30, 60):
                detector = ChangePoint()
                for _ in range(streak):
                    detector.observe(True)
                delay[str(streak)] = next(i for i in range(1, 5) if detector.observe(False)[0])
            efe_ms, efe = ms(lambda: inquiry_plan(
                .6, clarity=.45, cloud_ready=.78, latency_cost=.2, allow_cloud=True), rounds=500)
            adaptive = AdaptiveScheduler()
            rng = Random(20261128)
            scheduling = [ms(lambda: adaptive.rank(
                ("repair", "heavy", False), ["local:model", "cloud:one", "cloud:two"],
                [(9, 2), (6, 3), (3, 3)], [.85, .67, .5], rng,
            ))[0] for _ in range(20)]
            head = _git(source, "rev-parse", "HEAD")
            prefetch_ms, content = ms(lambda: read_source(source, "calc.py", ()), rounds=50)
            assert _git(source, "status", "--porcelain") == ""
            task, url = make_task(
                gw, tokens, description="calculate must return zero for negative input, otherwise x + 2."
                                        " Support both a minimal expression fix and a guard clause refactor.",
            )
            deck_ms, (sign, deck) = ms(lambda: plan(client, task, url, timeout=360))
            assert [option["kind"] for option in deck["options"]] == list(MODES)
            assert all(len(option.get("sha256", "")) == 64 for option in deck["options"]), deck["options"]
            assert deck["options"][2]["exit_code"] == 1, deck["options"]
            deployable = [option for option in deck["options"][:2] if option["selectable"]]
            assert deployable, deck["options"]
            assert not list(app.decision_deck.root.iterdir())
            winning_kind = deployable[0]["kind"]
            sign_ms, signed = ms(lambda: client.call("POST", sign, selection(deck, winning_kind)))
            assert signed["receipt"]["verifier_status"] == "SUCCESS"
            assert signed["options"] == []
            assert _git(source, "rev-parse", "HEAD") == head and _git(source, "status", "--porcelain") == ""
            assert (source / "calc.py").read_bytes() == content
            client.call("POST", "/api/studio/evolution/facts", {
                "project": "demo", "subject": "receipt", "predicate": "preference",
                "value": "Show concise verification results", "valid_from": 0,
            }, want=201)
            evolution_ms, evolved = ms(lambda: client.call(
                "POST", "/api/studio/evolution/run", {"project": "demo", "skill": SKILL},
            ))
            assert evolved["state"] == "complete" and evolved["evolution"]["best"]["holdout_passed"] == 2
            return {
                "bocpd_detection_steps": delay,
                "efe_ms": efe_ms,
                "efe": efe,
                "cfr_ids_median_ms": median(scheduling),
                "readonly_prefetch_ms": prefetch_ms,
                "source_sha256": sha256(content).hexdigest(),
                "deck_total_ms": deck_ms, "delivery_ms": sign_ms,
                "branches": {option["kind"]: {
                    key: option[key] for key in ("duration_ms", "cleanup_ms", "exit_code", "sha256", "patch_sha256", "selectable")
                } | {"job": option["tests"]["job_object_used"]} for option in deck["options"]},
                "delivery": {"selection": winning_kind, "verifier_status": signed["receipt"]["verifier_status"],
                             "bundle_sha256": signed["receipt"]["bundle_sha256"]},
                "clean_project": True, "remaining_shadow_dirs": 0,
                "evolution_ms": evolution_ms, "evolution": evolved,
            }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--ollama-origin", required=True)
    parser.add_argument("--models-root", type=Path, required=True)
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)
    print(json.dumps(benchmark(args.scratch, args.ollama_origin, args.models_root), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
