"""Nightly MAP-Elites search over proved, sandboxed skill expressions."""

import ast
from dataclasses import dataclass
from hashlib import sha256
from importlib.util import find_spec
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
from tempfile import TemporaryDirectory
from statistics import median
from time import perf_counter_ns
import tokenize
from io import StringIO

from .evolution_gate import contract_id
from .flight_recorder import decision_span

from .service import APIError
from .studio_phase2 import _ask
from .studio_shadow import _environment
from .studio_skill_compiler import compile_skill, i32
from .studio_storage import canonical
from .studio_surgery import ObjectGrammar


_EXPR = ObjectGrammar({"expression": {"type": "string", "maxLength": 1200}})


@dataclass(frozen=True)
class Elite:
    expression: str
    wasm: bytes
    nodes: int
    conditionals: int
    train_passed: int
    holdout_passed: int
    training_hits: tuple[bool, ...]
    duration_ns: int
    tokens: int

    @property
    def cell(self):
        return self.nodes // 5, self.conditionals

    @property
    def quality(self):
        return (self.holdout_passed, self.train_passed, -self.nodes, -self.tokens, -self.duration_ns)

    def view(self):
        return {"expression": self.expression, "nodes": self.nodes, "conditionals": self.conditionals,
                "train_passed": self.train_passed, "holdout_passed": self.holdout_passed,
                "wasm_bytes": len(self.wasm), "dsl_tokens": self.tokens, "latency_ns": self.duration_ns,
                "sha256": sha256(self.wasm).hexdigest()}


def optimize_prompt(spec, root):
    installed = find_spec("dspy")
    if installed is None:
        raise APIError(503, "STUDIO_DSPY_UNAVAILABLE")
    # -I -S disables PYTHONPATH and startup hooks. Import only installed package roots
    # supplied by the trusted parent interpreter, after the child's socket audit hook.
    roots = [str(Path(installed.origin).resolve().parent.parent)]
    roots.extend(str(Path(path).resolve()) for path in sys.path
                 if path and Path(path).name.lower() == "site-packages")
    with TemporaryDirectory(prefix=".dspy-", dir=root) as folder:
        work = Path(folder)
        try:
            result = subprocess.run(
                [sys.executable, "-I", "-S", "-B", str(Path(__file__).with_name("studio_dspy_optimizer.py")), *roots],
                input=canonical({key: spec[key] for key in ("train", "validation", "seeds")}),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=work, env={**_environment(work), "USERPROFILE": str(work)},
                timeout=30, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            data = json.loads(result.stdout)
            if set(data) != {"holdout_passed", "holdout_cases", "k", "baseline_passed", "examples", "instruction"}:
                raise ValueError
            return data
        except (OSError, ValueError, subprocess.SubprocessError):
            raise APIError(503, "STUDIO_DSPY_FAILED") from None


def _guard_mutation(parent, vectors):
    """Fit a pure affine patch to a contiguous residual at either boundary."""
    points = sorted(zip(vectors, parent.training_hits))
    for i in range(2, len(points) - 1):
        left, right = points[:i], points[i:]
        for residual, baseline, comparison in ((left, right, "<"), (right, left, ">=")):
            if all(hit for _, hit in baseline) and any(not hit for _, hit in residual):
                (x0, y0), (x1, y1) = residual[0][0], residual[1][0]
                slope, remainder = divmod(y1 - y0, x1 - x0)
                intercept = y0 - slope * x0
                if (remainder or not i32(slope) or not i32(intercept)
                        or any(slope * x + intercept != expected for (x, expected), _ in residual)):
                    continue
                if slope == 0:
                    patch = str(intercept)
                else:
                    patch = f"{slope} * x + {intercept}"
                return f"({patch}) if x {comparison} {right[0][0][0]} else ({parent.expression})"
    return None


def evolve(spec, root, models, authorize, forbidden, *, rng=None, gate=None, contract=None, incumbent=None):
    rng = rng or Random(int.from_bytes(sha256(canonical(spec)).digest()[:8]))
    train = spec["train"]
    validation = spec["validation"]
    contract = contract or contract_id(spec)
    authorize("tool", "planned", "planned", 1)
    prompt = optimize_prompt(spec, root)
    archive = {}
    seen = set()

    def admit(expression):
        key = expression.strip()
        if key in seen:
            return None
        seen.add(key)
        authorize("wasm", "planned", "executed", 1)
        skill = compile_skill(key)
        times = []
        training_hits = []
        for x, expected in train:
            started = perf_counter_ns()
            training_hits.append(skill.run(x) == expected)
            times.append(perf_counter_ns() - started)
        training_hits = tuple(training_hits)
        train_count = sum(training_hits)
        validation_count = sum(skill.run(x) == expected for x, expected in validation)
        branches = sum(isinstance(node, ast.IfExp) for node in ast.walk(ast.parse(key, mode="eval")))
        tokens = sum(token.type in (tokenize.NAME, tokenize.NUMBER, tokenize.OP)
                     for token in tokenize.generate_tokens(StringIO(skill.expression).readline))
        elite = Elite(skill.expression, skill.wasm, skill.nodes, branches, train_count, validation_count,
                      training_hits, int(median(times)), tokens)
        current = archive.get(elite.cell)
        if current is None or (elite.train_passed, -elite.nodes, -elite.tokens) > (
                current.train_passed, -current.nodes, -current.tokens):
            archive[elite.cell] = elite
        return elite

    baseline = admit(spec["seeds"][0])
    for expression in spec["seeds"][1:]:
        admit(expression)

    residual_parent = max(archive.values(), key=lambda elite: (elite.train_passed, -elite.nodes))
    guard = _guard_mutation(residual_parent, train)
    if guard is not None:
        admit(guard)

    # Mutation only sees training residuals. Freeze the challenger before opening the blind suite.
    model = os.environ.get("JJH_PHASE3_EVOLUTION_MODEL", os.environ.get("JJH_PHASE1_CODE_MODEL", "qwen2.5-coder:7b"))
    rejected = 0
    paired_prompt = (gate is not None and gate.has_suite(contract, "prompt")
                     and prompt["holdout_passed"] > prompt["baseline_passed"])
    frozen_prompt = []
    for attempt in range(3):
        paired = paired_prompt and attempt < 2
        parent = residual_parent if paired else rng.choice(tuple(archive.values()))
        examples = train[:1] if paired and attempt == 0 else prompt["examples"]
        authorize("generate", "planned", "generated", 1)
        compiled = None
        try:
            proposal = _ask(
                models, model,
                prompt["instruction"] + " Return JSON expression. No calls, attributes, imports, or side effects.",
                {"parent": parent.expression, "examples": examples, "training": train,
                 "score": parent.train_passed, "request": "Improve correctness or reduce expression complexity."},
                _EXPR, forbidden, predict=200,
            )
            admit(proposal["expression"])
            if paired:
                compiled = compile_skill(proposal["expression"].strip())
        except APIError as exc:
            if exc.status not in (400, 409) and exc.code != "STUDIO_SKILL_UNSAFE_EXPRESSION":
                raise
            rejected += 1
        if paired:
            frozen_prompt.append(compiled)

    elites = list(archive.values())
    best = max(elites, key=lambda elite: (elite.holdout_passed, elite.train_passed, -elite.nodes, -elite.tokens))
    front = []
    for elite in elites:
        quality = elite.quality
        if not any(other is not elite and all(a >= b for a, b in zip(other.quality, quality))
                   and other.quality != quality for other in elites):
            front.append(elite.view())
    result = {"baseline": baseline.view(), "best": best.view(), "cells": len(archive),
              "pareto": front, "evaluations": len(seen), "rejected": rejected, "dspy": prompt}
    result["ood"] = {"decision": "oracle_rejected", "groups": 0}
    result["prompt_ood"] = {"decision": "unpromoted", "groups": 0}
    promoted = None
    if gate is not None:
        disclosed = [x for x, _ in [*train, *validation]]
        fallback = compile_skill(incumbent or baseline.expression)
        if best.train_passed == len(train) and best.holdout_passed == len(validation):
            proof_started = perf_counter_ns()
            proved = prove_vectors(best.expression, [*train, *validation])
            with decision_span("evolution.z3", z3_ms=(perf_counter_ns() - proof_started) / 1_000_000):
                pass
            if proved:
                result["ood"] = gate.assess(contract, "skill", sha256(best.wasm).hexdigest(),
                                            compile_skill(best.expression).run, fallback.run, disclosed=disclosed)
                if result["ood"]["decision"] == "superior":
                    promoted = best
        if paired_prompt and all(frozen_prompt):
            control, challenger = frozen_prompt
            if prove_vectors(challenger.expression, [*train, *validation]):
                version = sha256(canonical(prompt) + challenger.wasm).hexdigest()
                result["prompt_ood"] = gate.assess(contract, "prompt", version, challenger.run, control.run,
                                                   disclosed=disclosed)
    return result, promoted


def prove_vectors(expression, samples):
    import z3

    ctx = z3.Context()
    variable = z3.BitVec("x", 32, ctx=ctx)

    def translate(node):
        if isinstance(node, ast.Constant):
            return z3.BitVecVal(node.value, 32, ctx=ctx)
        if isinstance(node, ast.Name):
            return variable
        if isinstance(node, ast.UnaryOp):
            return -translate(node.operand)
        if isinstance(node, ast.IfExp):
            return z3.If(translate(node.test) != 0, translate(node.body), translate(node.orelse))
        if isinstance(node, ast.Compare):
            from operator import eq, ge, gt, le, lt, ne

            compare = {ast.Lt: lt, ast.LtE: le, ast.Gt: gt, ast.GtE: ge, ast.Eq: eq, ast.NotEq: ne}
            decision = compare[type(node.ops[0])](translate(node.left), translate(node.comparators[0]))
            return z3.If(decision, z3.BitVecVal(1, 32, ctx=ctx), z3.BitVecVal(0, 32, ctx=ctx))
        from operator import add, mul, sub

        return {ast.Add: add, ast.Sub: sub, ast.Mult: mul}[type(node.op)](translate(node.left), translate(node.right))

    result = translate(ast.parse(expression, mode="eval").body)
    solver = z3.Solver(ctx=ctx)
    solver.set(timeout=40)
    solver.add(z3.Or(*(z3.And(variable == x, result != y) for x, y in samples)))
    return solver.check() == z3.unsat
