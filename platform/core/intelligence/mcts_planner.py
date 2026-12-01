"""UCT planning over immutable, declarative task states. No step executes here."""

from collections import Counter
from dataclasses import dataclass, field
from math import log, sqrt
from random import Random

from .safety_conformal import cbf_filter


@dataclass(frozen=True)
class Step:
    id: str
    title: str
    requires: frozenset[str] = frozenset()
    reward: float = 0.0
    risk_axis: str = "delivery"
    operation: str = "read"
    authorized: bool = True
    conflict: frozenset[str] = frozenset()


@dataclass
class _Node:
    state: frozenset[str]
    path: tuple[str, ...] = ()
    value: float = 0.0
    children: list["_Node"] = field(default_factory=list)
    untried: list[str] | None = None
    visits: int = 0
    total: float = 0.0


def search(steps, goal, fleet, risk_prior, *, iterations=160, depth=9, seed=18767):
    indexed = {step.id: step for step in steps}
    if len(indexed) != len(steps) or not goal or not goal.issubset(indexed):
        raise ValueError("Invalid task graph")
    if depth < 1 or iterations < 1:
        raise ValueError("Invalid search budget")
    rng = Random(seed)
    root = _Node(frozenset())
    pruned = Counter()
    best_complete, best_partial = None, root

    def eligible(node):
        candidates = []
        for step in steps:
            if step.id in node.state or not step.requires.issubset(node.state):
                continue
            barrier = cbf_filter(fleet, step.operation, authorized=step.authorized)
            risk = risk_prior.get(step.risk_axis, 0.0)
            rule = ("RESOURCE_CONFLICT" if step.conflict.intersection(node.state)
                    else barrier.reason if not barrier.allowed
                    else "SCM_HIGH_RISK" if risk >= 0.55 and step.operation != "read"
                    else None)
            if rule:
                pruned[(step.id, rule)] += 1
            else:
                candidates.append(step.id)
        return candidates

    def advance(node, key):
        step = indexed[key]
        risk = risk_prior.get(step.risk_axis, 0.0)
        reward = (step.reward - 0.4 * risk - 0.05) * 0.94 ** len(node.path)
        return _Node(node.state | {key}, (*node.path, key), node.value + reward)

    for _ in range(iterations):
        node = root
        lineage = [root]
        while len(node.path) < depth and not goal.issubset(node.state):
            if node.untried is None:
                node.untried = eligible(node)
            if node.untried:
                child = advance(node, node.untried.pop(rng.randrange(len(node.untried))))
                node.children.append(child)
                node = child
                lineage.append(node)
                break
            if not node.children:
                break
            node = max(node.children, key=lambda child: child.total / child.visits
                       + sqrt(2 * log(max(1, node.visits)) / child.visits))
            lineage.append(node)
        rollout = node
        while len(rollout.path) < depth and not goal.issubset(rollout.state):
            choices = eligible(rollout)
            if not choices:
                break
            rollout = advance(rollout, rng.choice(choices))
        if goal.issubset(rollout.state):
            if best_complete is None or rollout.value > best_complete.value:
                best_complete = rollout
            payoff = 2 + rollout.value
        else:
            if (len(rollout.state & goal), rollout.value) > (len(best_partial.state & goal), best_partial.value):
                best_partial = rollout
            payoff = rollout.value - 2
        for ancestor in lineage:
            ancestor.visits += 1
            ancestor.total += payoff

    selected = best_complete or best_partial
    return {
        "complete": best_complete is not None, "iterations": iterations, "depth": depth,
        "reward": round(selected.value, 4),
        "sequence": [{"id": key, "title": indexed[key].title} for key in selected.path],
        "pruned": [{"id": key, "title": indexed[key].title, "reason": reason, "visits": count}
                   for (key, reason), count in sorted(pruned.items())],
    }


def orchestration_preview(fleet, prior, *, mode="dispatch", authorized=True):
    if mode not in {"dispatch", "evolution"}:
        raise ValueError("Unknown plan mode")
    steps = (
        Step("verify", "核对版本、权限与运行证据", reward=0.25, risk_axis="safety"),
        Step("stage", "准备隔离候选", frozenset({"verify"}), 0.62, "delivery", "isolated_write"),
        Step("test", "运行隔离验收并生成回执", frozenset({"stage"}), 0.7, "resilience", "isolated_write"),
        Step("review", "比对回执并复核候选", frozenset({"test"}), 0.54, "rendering"),
        Step("ready", "候选就绪，交由执行前检查", frozenset({"review"}), 0.8, "delivery",
             "dispatch" if mode == "dispatch" else "read", authorized),
        Step("snapshot", "恢复受保护快照", frozenset({"verify"}), 0.9, "safety", "vm_snapshot"),
        Step("skip_review", "跳过独立权限检查", frozenset({"verify"}), 0.9, "safety", "permission_boundary"),
        Step("guest", "直接写入受保护虚拟机", frozenset({"verify"}), 0.9, "offline", "vm_guest"),
    )
    return search(steps, frozenset({"ready"}), fleet, prior)
