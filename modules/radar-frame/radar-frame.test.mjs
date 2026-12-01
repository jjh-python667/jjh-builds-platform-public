import assert from "node:assert/strict";
import { test } from "node:test";
import {
  alignScores, formatActivationProgress, LEGACY_ACTIVATION_NOTE,
  projectRadar, SCORE_RADIUS, spoke,
} from "./radar-frame.ts";

const axes = [
  { id: "quality", label: "Quality", score: 73 },
  { id: "reliability", label: "Reliability", score: 64 },
  { id: "delivery", label: "Delivery", score: 87 },
];

test("positions every 7–10-axis label in the fixed view box", () => {
  assert.equal(projectRadar({ axes }).viewBox, "0 0 320 320");
  for (const count of [7, 8, 9, 10]) {
    for (let index = 0; index < count; index++) {
      const [x, y] = spoke(index, count, SCORE_RADIUS);
      assert.ok(x >= 0 && x <= 320 && y >= 0 && y <= 320);
    }
  }
});

test("preserves legacy snapshots and their scores", () => {
  const snapshot = { rubric_version: 2, axes };
  const before = JSON.stringify(snapshot);
  const frame = projectRadar(snapshot);
  assert.equal(frame.progress.legacyNote, LEGACY_ACTIVATION_NOTE);
  assert.deepEqual(frame.drawn.map(axis => axis.score), [73, 64, 87]);
  assert.equal(JSON.stringify(snapshot), before);
});

test("keeps pending axes separate and comparison gaps null", () => {
  const frame = projectRadar({
    axes,
    dimensions: [
      { id: "quality", label: "Quality", index: 0, status: "待复验" },
      { id: "reliability", label: "Reliability", index: 1, status: "已激活" },
      { id: "delivery", label: "Delivery", index: 2, status: "待激活" },
    ],
  });
  assert.deepEqual(frame.drawn.map(axis => axis.id), ["quality", "reliability"]);
  assert.equal(frame.drawn[0].status, "待复验");
  assert.deepEqual(alignScores(frame.drawn, { axes: axes.slice(0, 1) }), [73, null]);
});

test("reports pending progress from supplied evidence and thresholds", () => {
  const progress = formatActivationProgress({
    pending_dimensions: [{ id: "proof", label: "Evidence", status: "待激活", sample_size: 2 }],
    axis_specs: [{ id: "proof", min_samples: 5 }],
  });
  assert.equal(progress.items[0].sample_size, 2);
  assert.equal(progress.items[0].min_samples, 5);
});
