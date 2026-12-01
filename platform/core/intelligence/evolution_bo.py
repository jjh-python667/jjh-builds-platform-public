"""Multi-output Gaussian process, Monte Carlo EHVI and a MAP-Elites archive."""

from dataclasses import dataclass

import numpy as np

DIMENSION_COUNT = 7


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    targets: tuple[float, ...]
    effort: float
    risk: float = 0.0
    prior_gain: tuple[float, ...] = (0.0,) * DIMENSION_COUNT
    evidence: str = ""

    @property
    def features(self):
        return (*self.targets, self.effort, self.risk)

    @property
    def cell(self):
        return int(np.argmax(self.targets)), min(2, int(self.effort * 3))


@dataclass(frozen=True)
class Observation:
    action: Action
    delta: tuple[float, ...]


class MultiOutputGP:
    """Intrinsic coregionalization with a shared Matérn-3/2 kernel.

    Rotating the outputs by the eigensystem of B factors Kx ⊗ B + noise*I
    into seven small systems. Prediction preserves cross-output covariance.
    """

    def __init__(self, observations, *, length_scale=1.0, noise=9.0):
        self.length_scale = length_scale
        self.x = np.asarray([o.action.features for o in observations], dtype=float)
        if not len(self.x):
            return
        residuals = np.asarray([np.subtract(o.delta, o.action.prior_gain) for o in observations])
        empirical = residuals.T @ residuals / len(self.x)
        # Shrink sparse output evidence toward a positive definite prior.
        weights, self.rotation = np.linalg.eigh(0.65 * empirical + 0.35 * np.eye(DIMENSION_COUNT) * 36)
        self.weights = np.maximum(weights, 1e-8)
        kernel = self._kernel(self.x, self.x)
        identity = np.eye(len(self.x))
        self.cholesky = [
            np.linalg.cholesky(weight * kernel + (noise + 1e-8) * identity)
            for weight in self.weights
        ]
        rotated = residuals @ self.rotation
        self.alpha = np.stack([
            np.linalg.solve(chol.T, np.linalg.solve(chol, rotated[:, i]))
            for i, chol in enumerate(self.cholesky)
        ])

    def _kernel(self, left, right):
        radius = np.sqrt(3) * np.linalg.norm(left[:, None] - right[None, :], axis=-1) / self.length_scale
        return (1 + radius) * np.exp(-radius)

    def predict(self, actions):
        means = np.asarray([action.prior_gain for action in actions], dtype=float)
        if not len(self.x):
            return means, np.broadcast_to(np.eye(DIMENSION_COUNT) * 36, (len(actions), 7, 7)).copy()
        cross = self._kernel(np.asarray([action.features for action in actions]), self.x).T
        cross = self.weights[:, None, None] * cross
        means += np.einsum("ij,ijk->ki", self.alpha, cross) @ self.rotation.T
        variances = np.stack([
            np.maximum(1e-8, self.weights[i] - np.sum(np.linalg.solve(chol, cross[i]) ** 2, axis=0))
            for i, chol in enumerate(self.cholesky)
        ], axis=1)
        covariances = np.einsum("ik,nk,jk->nij", self.rotation, variances, self.rotation)
        return means, covariances


def pareto_mask(points):
    points = np.asarray(points, dtype=float)
    stronger = np.all(points[:, None, :] >= points[None, :, :], axis=-1)
    stronger &= np.any(points[:, None, :] > points[None, :, :], axis=-1)
    return ~np.any(stronger, axis=0)


def marginal_hypervolume(draws, front, anchor, unit_samples):
    """Integrate each draw's new dominated volume, stratified outside anchor.

    Inputs use the same [0, 1] score box and zero reference. The seven
    non-overlapping slabs are ordered by their first axis exceeding anchor.
    """
    volumes = np.zeros(len(draws))
    front = np.asarray(front, dtype=float).reshape(-1, DIMENSION_COUNT)
    for axis in range(DIMENSION_COUNT):
        upper = draws.copy()
        upper[:, :axis] = np.minimum(upper[:, :axis], anchor[:axis])
        low = np.zeros_like(upper)
        low[:, axis] = anchor[axis]
        widths = np.maximum(0.0, upper - low)
        volume = np.prod(widths, axis=1)
        active = volume > 0
        if not np.any(active):
            continue
        queries = low[active, None, :] + widths[active, None, :] * unit_samples
        covered = np.zeros(queries.shape[:2], dtype=bool)
        for point in front:
            # The anchor cannot cover a point inside this slab.
            if point[axis] > anchor[axis]:
                covered |= np.all(point >= queries, axis=-1)
        volumes[active] += volume[active] * (1 - np.mean(covered, axis=1))
    return volumes


class MapElites:
    def __init__(self):
        self.cells = {}

    def offer(self, cell, fitness, record):
        current = self.cells.get(cell)
        if current is None or fitness > current[0]:
            self.cells[cell] = (fitness, record)

    def ranked(self):
        return [item for _, item in sorted(self.cells.values(), key=lambda value: -value[0])]


def propose(current, history, observations, actions, *, seed=18767, draws=128, integration=64):
    current = np.asarray(current, dtype=float)
    if not actions:
        return {"training_samples": len(observations), "profile": current.tolist(),
                "pareto": [], "proposals": [], "archive": []}
    past = np.unique(np.vstack([history, current]) if len(history) else np.array([current]), axis=0)
    front = past[pareto_mask(past)] / 100
    model = MultiOutputGP(observations)
    means, covariances = model.predict(actions)
    rng = np.random.default_rng(seed)
    standard = rng.standard_normal((draws, DIMENSION_COUNT))
    integration_points = rng.random((integration, DIMENSION_COUNT))
    archive = MapElites()
    predicted = []
    for action, mean, covariance in zip(actions, means, covariances):
        samples = np.clip(current + mean + standard @ np.linalg.cholesky(covariance).T, 0, 100)
        improvements = marginal_hypervolume(samples / 100, front, current / 100, integration_points)
        # The bounded posterior expectation accounts for both ceiling and floor.
        profile = samples.mean(axis=0)
        result = {
            "id": action.id, "title": action.title, "evidence": action.evidence,
            "ehvi": round(float(improvements.mean() * 100), 6),
            "probability": round(float(np.mean(improvements > 0)), 3),
            "prediction": profile.round(2).tolist(),
            "gain": (profile - current).round(2).tolist(),
            "sigma": samples.std(axis=0).round(2).tolist(),
            "axis": action.cell[0], "effort_band": action.cell[1],
        }
        predicted.append(result)
        archive.offer(action.cell, result["ehvi"], result)
    elite = archive.ranked()
    # If sparse descriptors occupy fewer than three cells, fill from the remaining candidates.
    chosen = elite[:3]
    if len(chosen) < 3:
        used = {item["id"] for item in chosen}
        chosen += sorted((item for item in predicted if item["id"] not in used),
                         key=lambda item: -item["ehvi"])[:3 - len(chosen)]
    combined = np.vstack([past, [item["prediction"] for item in elite]])
    mask = pareto_mask(combined)[len(past):]
    pareto = [item for item, keep in zip(elite, mask) if keep]
    profile = (pareto[0]["prediction"] if pareto else
               (past[pareto_mask(past)][np.argmax(np.prod(past[pareto_mask(past)], axis=1))]).tolist())
    return {
        "training_samples": len(observations), "profile": profile,
        "pareto": [{"id": item["id"], "coordinates": item["prediction"]} for item in pareto],
        "proposals": chosen,
        "archive": [{"id": item["id"], "axis": item["axis"], "effort_band": item["effort_band"],
                     "ehvi": item["ehvi"]} for item in elite],
    }
