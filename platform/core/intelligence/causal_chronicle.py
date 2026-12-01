"""A small linear structural causal model for version and audit evidence."""

from collections import deque
from dataclasses import dataclass, field
from math import exp, isfinite


@dataclass(frozen=True)
class Link:
    parent: str
    weight: float
    evidence: str


@dataclass(frozen=True)
class Node:
    id: str
    title: str
    kind: str
    observed: dict[str, float]
    parents: tuple[Link, ...] = ()
    baseline: dict[str, float] = field(default_factory=dict)


class ChronicleSCM:
    """Abduct structural residuals, intervene on a node, then propagate."""

    def __init__(self, nodes):
        self.nodes = {node.id: node for node in nodes}
        if len(self.nodes) != len(nodes):
            raise ValueError("Duplicate causal node")
        children = {node.id: [] for node in nodes}
        indegree = {node.id: len(node.parents) for node in nodes}
        for node in nodes:
            for edge in node.parents:
                if edge.parent not in self.nodes or not isfinite(edge.weight):
                    raise ValueError("Invalid chronicle edge")
                children[edge.parent].append(node.id)
        ready = deque(key for key, count in indegree.items() if count == 0)
        order = []
        while ready:
            key = ready.popleft()
            order.append(key)
            for child in children[key]:
                indegree[child] -= 1
                if not indegree[child]:
                    ready.append(child)
        if len(order) != len(nodes):
            raise ValueError("Cycle in chronicle")
        self.order = order
        self.rank = {key: index for index, key in enumerate(order)}

    def _evaluate(self, metric, interventions):
        values = {}
        for key in self.order:
            node = self.nodes[key]
            if metric not in node.observed:
                continue
            if key in interventions:
                values[key] = interventions[key]
                continue
            # Express the propagation as observed X plus the weighted departure
            # of each parent from its factual value. The same residual is held fixed.
            values[key] = node.observed[metric] + sum(
                edge.weight * (values[edge.parent] - self.nodes[edge.parent].observed[metric])
                for edge in node.parents if edge.parent in values
            )
        return values

    def counterfactual(self, target, metric, interventions):
        if any(key not in self.nodes or metric not in self.nodes[key].observed or not isfinite(value)
               for key, value in interventions.items()):
            raise ValueError("Invalid intervention")
        return self._evaluate(metric, interventions).get(target)

    def explain(self, target, metric, *, limit=4, max_depth=4):
        node = self.nodes[target]
        if metric not in node.observed:
            return []
        to_visit = deque([(target, 0)])
        distances = {target: 0}
        paths = {target: []}
        weights = {target: 1.0}
        # Sum the products of edge coefficients over all directed paths to
        # the outcome. In a linear SCM this equals explicit re-evaluation.
        reachable = set()
        while to_visit:
            child, depth = to_visit.popleft()
            reachable.add(child)
            if depth == max_depth:
                continue
            for edge in self.nodes[child].parents:
                if metric in self.nodes[edge.parent].observed and edge.parent not in distances:
                    distances[edge.parent] = depth + 1
                    paths[edge.parent] = [edge.evidence, *paths[child]]
                    to_visit.append((edge.parent, depth + 1))
        for child in sorted(reachable, key=self.rank.__getitem__, reverse=True):
            for edge in self.nodes[child].parents:
                if edge.parent in reachable:
                    weights[edge.parent] = weights.get(edge.parent, 0.0) + weights.get(child, 0.0) * edge.weight
        contributions = []
        for key, path in paths.items():
            parent = self.nodes[key]
            if key == target or metric not in parent.baseline:
                continue
            effect = weights.get(key, 0.0) * (parent.observed[metric] - parent.baseline[metric])
            if abs(effect) > 1e-7:
                contributions.append({
                    "id": key, "title": parent.title, "kind": parent.kind,
                    "effect": round(effect, 3), "counterfactual": round(node.observed[metric] - effect, 3),
                    "path": path,
                })
        return sorted(contributions, key=lambda item: -abs(item["effect"]))[:limit]

    def risk_prior(self, outcomes, metrics):
        """A decayed, beta-smoothed empirical rate of adverse residuals."""
        rates = {}
        for metric in metrics:
            failures, exposure = 0.5, 4.0
            used = 0
            for age, key in enumerate(reversed(outcomes)):
                node = self.nodes[key]
                if metric not in node.observed or metric not in node.baseline:
                    continue
                delta = node.observed[metric] - node.baseline[metric]
                adverse = delta > 300 if metric == "latency_ms" else delta < -1
                weight = exp(-age / 12)
                exposure += weight
                failures += weight * adverse
                used += 1
            rates[metric] = {"probability": round(failures / exposure, 4), "observations": used}
        return rates
