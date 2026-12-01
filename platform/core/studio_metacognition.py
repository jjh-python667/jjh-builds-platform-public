"""Bounded online inference and scheduling over already authorized actions."""

from collections import deque
from dataclasses import dataclass
from itertools import combinations
from math import ceil, log
from random import Random

from .metacog_router import ConformalCascade


def entropy(probability):
    return -sum(p * log(p) for p in (probability, 1 - probability) if p > 0)


@dataclass(frozen=True)
class Experiment:
    name: str
    positive_if_good: float
    positive_if_bad: float
    cost: float

    def evaluate(self, belief, preferred=.9):
        p = belief * self.positive_if_good + (1 - belief) * self.positive_if_bad
        ambiguity = belief * entropy(self.positive_if_good) + (1 - belief) * entropy(self.positive_if_bad)
        information = max(0., entropy(p) - ambiguity)
        preference_cost = -p * log(preferred) - (1 - p) * log(1 - preferred)
        return preference_cost - information + self.cost, information


def inquiry_plan(belief, *, clarity, cloud_ready, latency_cost, allow_cloud):
    """Expected preference, information value, and net utility for permitted inquiries."""
    options = [
        Experiment("probe", .9, .2, .06 + latency_cost * .15),
        Experiment("clarify", .95, .15 + .75 * clarity, .25),
    ]
    if allow_cloud:
        options.append(Experiment("direct_cloud", .5 + .49 * cloud_ready,
                                  .35 + .55 * cloud_ready, .28 + latency_cost * .3))
    results = {}
    for action in options:
        energy, information = action.evaluate(belief)
        results[action.name] = {"free_energy": energy, "information_nats": information, "net": -energy}
    return results


class ChangePoint:
    """Run-length filtering with a Beta-Bernoulli predictive distribution."""

    def __init__(self, *, hazard=.05, prior=(1., 1.), window=96):
        self.hazard, self.prior, self.window = hazard, prior, window
        self.runs = [(1., *prior)]
        self.observations = 0

    @property
    def mean(self):
        return sum(weight * a / (a + b) for weight, a, b in self.runs)

    def observe(self, success):
        outcome = int(success)
        a, b = self.prior
        restart = self.hazard * (a if success else b) / (a + b)
        updated = [(restart, a + outcome, b + 1 - outcome)]
        for weight, a, b in self.runs[:self.window - 1]:
            likelihood = (a if success else b) / (a + b)
            updated.append((weight * likelihood * (1 - self.hazard), a + outcome, b + 1 - outcome))
        norm = sum(weight for weight, _, _ in updated)
        self.runs = [(weight / norm, a, b) for weight, a, b in updated]
        recent = sum(weight for weight, _, _ in self.runs[:2])
        changed = self.observations >= 8 and recent >= .5
        if changed:
            self.runs = self.runs[:2]
            self.runs = [(weight / recent, a, b) for weight, a, b in self.runs]
            self.observations = 0
        self.observations += 1
        return changed, recent


def information_directed(gaps, gains):
    """Minimize squared regret / information over all singletons and pairs."""
    def ratio(gap, gain):
        return gap * gap / max(1e-12, gain)

    best = min(range(len(gaps)), key=lambda i: ratio(gaps[i], gains[i]))
    score = ratio(gaps[best], gains[best])
    support = ((best, 1.),)
    for left, right in combinations(range(len(gaps)), 2):
        dg, di = gaps[left] - gaps[right], gains[left] - gains[right]
        if abs(dg * di) < 1e-12:
            continue
        p = (di * gaps[right] - 2 * dg * gains[right]) / (dg * di)
        if 0 < p < 1:
            value = ratio(gaps[right] + p * dg, gains[right] + p * di)
            if value < score:
                score, support = value, ((left, p), (right, 1 - p))
    return support


class RegretPolicy:
    """Tabular counterfactual regret matching at bounded information sets."""

    def __init__(self, limit=128):
        self.limit = limit
        self.regrets = {}

    def step(self, context, names, utilities, gains, reach, expected_best, *, update=True):
        key = context, tuple(names)
        if update and key not in self.regrets and len(self.regrets) >= self.limit:
            del self.regrets[next(iter(self.regrets))]
        regrets = list(self.regrets.get(key, [0.] * len(names)))
        positive = [max(0., value) for value in regrets]
        weight = sum(positive)
        policy = [value / weight for value in positive] if weight else [1 / len(names)] * len(names)
        expected = sum(a * b for a, b in zip(policy, utilities))
        if update:
            for i, utility in enumerate(utilities):
                regrets[i] += reach * (utility - expected)
            self.regrets[key] = regrets
        gaps = [max(0., expected_best - value) for value in utilities]
        directed = dict(information_directed(gaps, gains))
        exploration = 1 / (1 + sum(abs(value) for value in regrets) ** .5)
        return [(1 - exploration) * prob + exploration * directed.get(i, 0.)
                for i, prob in enumerate(policy)]


def posterior_experiments(posteriors, signals, rng=None):
    """Expected information about the best arm from a binary observation."""
    rng = rng or Random()
    draws = [tuple(rng.betavariate(a, b) for a, b in posteriors) for _ in range(96)]
    winners = [max(range(len(draw)), key=draw.__getitem__) for draw in draws]
    counts = {winner: winners.count(winner) for winner in set(winners)}
    gains = []
    for signal in signals:
        probabilities = [signal(draw) for draw in draws]
        grouped = {key: 0. for key in counts}
        for winner, probability in zip(winners, probabilities):
            grouped[winner] += probability
        gains.append(max(0., entropy(sum(probabilities) / len(draws)) - sum(
            count / len(draws) * entropy(grouped[key] / count) for key, count in counts.items()
        )))
    return gains, sum(max(draw) for draw in draws) / len(draws)


def conformal_set(calibration, probabilities, *, alpha=.1):
    """Split-conformal prediction set for nonconformity 1 - p(true label)."""
    scores = sorted(calibration)
    rank = ceil((len(scores) + 1) * (1 - alpha))
    threshold = scores[rank - 1] if 0 < rank <= len(scores) else 1.
    return frozenset(name for name, probability in probabilities.items() if 1 - probability <= threshold)


def topology(steps, completed, slots):
    """Schedule ready vertices in value order within the available slots."""
    available = ((-value, name) for name, (dependencies, value) in steps.items()
                 if name not in completed and dependencies <= completed)
    return tuple(name for _, name in sorted(available)[:slots])


class AdaptiveScheduler:
    def __init__(self):
        self.regret = RegretPolicy()
        self.calibration = ConformalCascade()

    def rank(self, context, names, posteriors, base_scores, rng, *, feedback=False):
        means = [a / (a + b) for a, b in posteriors]
        signals = [lambda draw, index=i: draw[index] for i in range(len(names))]
        gains, expected_best = posterior_experiments(posteriors, signals, rng)
        policy = self.regret.step(context, names, means, gains, 1., expected_best, update=False)
        rank = [score + .25 * probability for score, probability in zip(base_scores, policy)]
        return (rank, (context, tuple(names), tuple(means), tuple(gains), expected_best)) if feedback else rank

    def feedback(self, plan, chosen, outcome):
        context, names, means, gains, expected_best = plan
        if chosen in names:
            realized = [float(outcome) if name == chosen else mean for name, mean in zip(names, means)]
            self.regret.step(context, names, realized, gains, 1., expected_best)

    def forecast(self, namespace, mode):
        return self.calibration.assessment(namespace, mode)

    def assessment(self, namespace, mode):
        forecast = self.forecast(namespace, mode)
        return forecast.probability, forecast.labels

    def observe(self, namespace, mode, outcome, forecast=None):
        self.calibration.observe(namespace, mode, outcome, forecast)
