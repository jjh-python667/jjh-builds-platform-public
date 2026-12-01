"""Incremental SMT checks for the Studio Phase 2 capability and state boundary."""

from dataclasses import dataclass
from threading import local
from time import perf_counter

from .flight_recorder import decision_span

from .service import APIError


EDGES = {
    "plan": (("queued", "planned"), ("interrupted", "planned")),
    "tool": (("planned", "planned"),),
    "generate": (("planned", "generated"), ("repair", "generated")),
    "check": (("generated", "checked"),),
    "review": (("checked", "reviewed"),),
    "revise": (("generated", "repair"), ("checked", "repair"), ("reviewed", "repair")),
    "wasm": (("planned", "executed"),),
    "publish": (("reviewed", "published"), ("executed", "published")),
    "interrupt": tuple((state, "interrupted") for state in (
        "queued", "planned", "generated", "checked", "reviewed", "repair", "executed",
    )),
}
STATES = {name: i for i, name in enumerate(sorted({s for edge in EDGES.values() for p in edge for s in p}))}
ACTIONS = {name: i for i, name in enumerate(EDGES)}
MAX_WORK = 12
_LOCAL = local()


@dataclass(frozen=True)
class Claim:
    action: str
    before: str
    after: str
    authorized: bool = True
    same_scope: bool = True
    planner: bool = True
    inbound_private: bool = True
    outbound_private: bool = True
    external: bool = False
    declared: bool = True
    reviewed: bool = False
    spend: int = 0
    cost: int = 0
    budget: int = MAX_WORK


class Theorems:
    def __init__(self):
        try:
            import z3
        except ImportError:
            raise APIError(503, "STUDIO_PHASE2_DEPENDENCY") from None
        self.z3 = z3
        ctx = z3.Context()
        self.solver = z3.Solver(ctx=ctx)
        self.solver.set(timeout=20)
        bits = ("authorized", "same_scope", "planner", "inbound_private", "outbound_private",
                "external", "declared", "reviewed")
        ints = ("action", "before", "after", "spend", "cost", "budget")
        self.vars = {name: z3.Bool(name, ctx=ctx) for name in bits}
        self.vars.update({name: z3.Int(name, ctx=ctx) for name in ints})
        v = self.vars
        self.constraints = {
            "scope": z3.And(v["authorized"], v["same_scope"], v["planner"], v["declared"]),
            "privacy": z3.Implies(v["inbound_private"], z3.And(v["outbound_private"], z3.Not(v["external"]))),
            "budget": z3.And(v["spend"] >= 0, v["cost"] >= 0, v["budget"] <= MAX_WORK,
                             v["spend"] + v["cost"] <= v["budget"]),
            "review": z3.Implies(z3.And(v["action"] == ACTIONS["publish"], v["before"] == STATES["reviewed"]), v["reviewed"]),
            "edge": z3.Or(*(
                z3.And(v["action"] == ACTIONS[action], v["before"] == STATES[before], v["after"] == STATES[after])
                for action, pairs in EDGES.items() for before, after in pairs
            )),
        }
        self.solver.add(*self.constraints.values())

    def verdict(self, claim: Claim):
        try:
            mapping = {**vars(claim), "action": ACTIONS[claim.action], "before": STATES[claim.before], "after": STATES[claim.after]}
        except KeyError:
            return "unsat"
        push = [var == mapping[name] for name, var in self.vars.items()]
        return str(self.solver.check(*push))

    def counterexamples(self):
        v, z = self.vars, self.z3
        violations = {
            "cross_scope": z.Not(v["same_scope"]),
            "untrusted_tool": z.Or(z.Not(v["declared"]), z.Not(v["planner"])),
            "privacy_downgrade": z.And(v["inbound_private"], z.Or(v["external"], z.Not(v["outbound_private"]))),
            "budget_overrun": v["spend"] + v["cost"] > v["budget"],
            "unreviewed_publish": z.And(v["action"] == ACTIONS["publish"], v["before"] == STATES["reviewed"], z.Not(v["reviewed"])),
            "skip_review": z.And(v["action"] == ACTIONS["publish"], v["before"] == STATES["generated"]),
        }
        return {name: str(self.solver.check(expr)) for name, expr in violations.items()}


def require(claim):
    solver = getattr(_LOCAL, "theorems", None)
    if solver is None:
        solver = _LOCAL.theorems = Theorems()
    started = perf_counter()
    verdict = solver.verdict(claim)
    with decision_span("policy.proof", z3_ms=(perf_counter() - started) * 1000):
        pass
    if verdict != "sat":
        raise APIError(403, "STUDIO_POLICY_DENIED")
