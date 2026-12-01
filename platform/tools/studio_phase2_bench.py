"""Local measurement of policy, Wasmtime, lineage, and native structured output."""

import argparse
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.service import APIError
from core.studio_ledger import ActionGraph
from core.studio_local import LocalModelScheduler
from core.studio_phase2 import CodePlan, code_job
from core.studio_policy import Claim, Theorems
from core.studio_shadow import StudioTools
from core.studio_wasm import execute
from tools.studio_phase1_bench import ms, timings


def solver_bench():
    solver = Theorems()
    proofs = solver.counterexamples()
    assert set(proofs.values()) == {"unsat"}
    good = Claim("generate", "planned", "generated", spend=3, cost=3)
    cases = [
        (good, "sat"),
        (replace(good, same_scope=False), "unsat"),
        (replace(good, outbound_private=False), "unsat"),
        (replace(good, spend=11), "unsat"),
        (replace(good, declared=False), "unsat"),
    ]
    for _ in range(10):
        for claim, expected in cases:
            assert solver.verdict(claim) == expected
    samples = []
    for _ in range(200):
        for claim, expected in cases:
            start = perf_counter()
            assert solver.verdict(claim) == expected
            samples.append(ms(start))
    stat = timings(samples)
    return {"count": len(samples), "median_ms": stat["p50_ms"], "p95_ms": stat["p95_ms"],
            "max_ms": max(samples), "counterexamples": proofs, "version": solver.z3.get_version_string()}


def wasm_bench():
    from importlib.metadata import version
    from wasmtime import wat2wasm

    raw = wat2wasm("""(module
      (import "wasi_snapshot_preview1" "args_sizes_get" (func $args (param i32 i32) (result i32)))
      (memory (export "memory") 1)
      (func (export "run") (param i32) (result i32)
        i32.const 0 i32.const 4 call $args drop local.get 0 i32.const 0 i32.load i32.add))""")
    samples = []
    for x in range(30):
        start = perf_counter()
        assert execute(raw, x, "args") == x
        samples.append(ms(start))
    attacks = {
        "filesystem": '(module (import "wasi_snapshot_preview1" "path_open" (func)))',
        "network": '(module (import "wasi_snapshot_preview1" "sock_accept" (func)))',
        "stdout": '(module (import "wasi_snapshot_preview1" "fd_write" (func)))',
        "memory": '(module (memory 48) (func (export "run") (param i32) (result i32) local.get 0))',
        "fuel": '(module (func (export "run") (param i32) (result i32) (loop $x br $x) i32.const 0))',
    }
    denied = {}
    for scenario, program in attacks.items():
        raw = wat2wasm(program)
        start = perf_counter()
        try:
            execute(raw, 7, "args")
        except APIError as exc:
            denied[scenario] = {"code": exc.code, "ms": ms(start)}
        else:
            raise RuntimeError("Wasm policy failed to block " + scenario)
    return {"version": version("wasmtime"), "cold_engine_module_store": timings(samples), "blocked": denied}


def graph_bench(root):
    graph = ActionGraph(root, "proof-scope", "proof-job", "proof-input")
    graph.transition("plan", "planned", {})
    generated = graph.transition("generate", "generated", {})
    graph.transition("check", "checked", {})
    graph.transition("review", "reviewed", {"decision": "accept"}, evidence=generated)
    head = graph.transition("publish", "published", {"verified": True})
    samples = []
    for _ in range(100):
        start = perf_counter()
        reopened = ActionGraph(root, "proof-scope", "proof-job", "proof-input", create=False)
        assert reopened.verify_receipt(head, {"verified": True}) == 6
        samples.append(ms(start))
    with sqlite3.connect(graph.path) as db:
        db.execute("UPDATE nodes SET content='{}' WHERE hash=?", (generated,))
    try:
        reopened.verify_receipt(head, {"verified": True})
    except APIError as exc:
        return {"nodes": 6, "verify": timings(samples), "tampered_ancestor": exc.code}
    raise RuntimeError("Merkle verification did not detect corruption")


def native_bench(area, origin, models_root, tools_root):
    project = area / "native"
    project.mkdir()
    source = project / "main.py"
    initial = b"def calculate():\n    return 1\n"
    source.write_bytes(initial)
    plan = CodePlan.from_operator({"path": "main.py", "prompt":
                                   "Change the function to return 2. Replace exactly 'return 1' with 'return 2'."})
    graph = ActionGraph(area, "native-scope", "native-job", "native-fixture")
    models = LocalModelScheduler(models_root, origin=origin, max_resident=1)
    start = perf_counter()
    result = code_job(area / "shadow", graph, models, StudioTools(tools_root), plan,
                      project, lambda: (lambda: project, ()), ())
    head = graph.transition("publish", "published", result)
    assert "+    return 2" in result["patch"] and source.read_bytes() == initial
    return {"ms": ms(start), "receipt_nodes": graph.verify_receipt(head, result),
            "source_untouched": True, "native_schema_generator_and_critic": True, "text_edit": result["text_edit"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--ollama-origin", required=True)
    parser.add_argument("--models-root", type=Path, required=True)
    parser.add_argument("--tools-root", type=Path, required=True)
    args = parser.parse_args()
    if urlsplit(args.ollama_origin).port in (11434, 18767):
        parser.error("Use a disposable loopback Ollama")
    with TemporaryDirectory(prefix="phase2-bench-", dir=args.scratch) as temporary:
        area = Path(temporary)
        results = {"smt": solver_bench(), "wasmtime": wasm_bench(), "merkle_dag": graph_bench(area)}
        print("SMT, Wasmtime, and Merkle-DAG benchmark complete", file=sys.stderr, flush=True)
        results["native_pipeline"] = native_bench(area, args.ollama_origin, args.models_root, args.tools_root)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
