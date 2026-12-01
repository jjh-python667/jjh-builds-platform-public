import { describe, expect, it } from "vitest";
import {
  LABEL_RADIUS, LEGACY_ACTIVATION_NOTE, PLOT_RADIUS, RADAR_VIEWBOX, SCORE_RADIUS, alignScores,
  formatActivationProgress, polygonPath, projectRadar, spoke,
} from "../../src/telemetry/radar-frame";

const LEGACY = [
  ["resilience", "容错韧性", 76.2],
  ["safety", "安全确定", 93.7],
  ["offline", "离线主权", 92.7],
  ["interaction", "交互仪器", 70.9],
  ["rendering", "渲染纪律", 88.8],
  ["design", "审美艺术", 100],
  ["delivery", "交付运维", 87.6],
] as const;

function legacySnapshot() {
  return {
    rubric_version: 2,
    axes: LEGACY.map(([id, label, score]) => ({ id, label, score, delta: 0, coverage: 100 })),
  };
}

describe("10d radar frame", () => {
  it("replays a stored 7-axis snapshot without injecting 10d fields", () => {
    const stored = legacySnapshot();
    const encoded = JSON.stringify(stored);
    const model = projectRadar(stored);
    expect(JSON.stringify(stored)).toBe(encoded);
    expect(model.viewBox).toBe(RADAR_VIEWBOX);
    expect(model.scoring_version).toBeUndefined();
    expect(model.pendingDeclared).toBe(false);
    expect(model.pending).toEqual([]);
    expect(model.progress.legacyNote).toBe(LEGACY_ACTIVATION_NOTE);
    expect(model.progress.caption).toBe(LEGACY_ACTIVATION_NOTE);
    expect(model.progress.items).toEqual([]);
    expect(model.drawn.map(axis => axis.id)).toEqual(LEGACY.map(([id]) => id));
    expect(model.drawn.every(axis => axis.status === "已激活")).toBe(true);
    expect(model.drawn.map(axis => axis.score)).not.toContain(0);
  });

  it("draws dimensions, keeps a stale axis in place, and leaves pending axes off the polygon", () => {
    const model = projectRadar({
      scoring_version: "10d-v1",
      dimensions: [
        ...LEGACY.map(([id, label], index) => ({ id, label, index, status: "已激活" })),
        { id: "local_bridge", label: "本地桥接可靠性", index: 7, status: "待复验" },
        { id: "workflow_loop", label: "工作流执行闭环", index: 8, status: "待激活" },
      ],
      axes: [
        ...LEGACY.map(([id, label, score]) => ({ id, label, score })),
        { id: "local_bridge", label: "本地桥接可靠性", score: 41.5, delta: -2, coverage: 40, status: "待复验" },
      ],
      pending_dimensions: [
        { id: "workflow_loop", label: "工作流执行闭环", status: "待激活", missing_receipts: ["resume"], sample_size: 1, coverage: 0.25 },
        { id: "channel_metering", label: "跨渠道计量质量", status: "待激活", missing_receipts: ["deepseek"] },
      ],
    });
    expect(model.scoring_version).toBe("10d-v1");
    expect(model.drawn.map(axis => axis.id)).toEqual([...LEGACY.map(([id]) => id), "local_bridge"]);
    expect(model.drawn[7]).toMatchObject({ id: "local_bridge", index: 7, status: "待复验", score: 41.5 });
    expect(model.pending.map(axis => axis.status)).toEqual(["待激活", "待激活"]);
    expect(model.drawn.map(axis => axis.id)).not.toContain("channel_metering");
    const aligned = alignScores(model.drawn, legacySnapshot());
    expect(aligned.slice(0, 7).every(score => score != null && score !== 0)).toBe(true);
    expect(aligned[7]).toBeNull();
    expect(aligned).not.toContain(0);
  });

  it("keeps every 7/8/9/10 anchor inside the fixed 320 frame and does not plot gaps as zero", () => {
    for (const count of [7, 8, 9, 10]) {
      for (let index = 0; index < count; index++) {
        for (const radius of [PLOT_RADIUS, LABEL_RADIUS, SCORE_RADIUS]) {
          const [x, y] = spoke(index, count, radius);
          expect(x).toBeGreaterThanOrEqual(12);
          expect(x).toBeLessThanOrEqual(308);
          expect(y).toBeGreaterThanOrEqual(12);
          expect(y).toBeLessThanOrEqual(308);
        }
      }
    }
    const gapped = polygonPath([80, null, 70, 60, 50, 40, 30, 20], 8);
    expect(gapped.startsWith("M")).toBe(true);
    expect(gapped.split(" L")).toHaveLength(7);
    expect(polygonPath([null, null, 10], 3)).toBe("");
  });

  it("shows stored sample progress for pending axes and stays quiet on git-archive scores", () => {
    const stored = {
      scoring_version: "10d-v1",
      pending_dimensions: [
        { id: "local_bridge", label: "本地桥接可靠性", status: "待激活", sample_size: 1, coverage: 12.5, missing_receipts: ["handshake"] },
        { id: "workflow_loop", label: "工作流执行闭环", status: "待激活", sample_size: 0, missing_receipts: ["workflow_jobs"] },
        { id: "channel_metering", label: "跨渠道计量质量", status: "待激活", sample_size: 3, missing_receipts: ["gemini"] },
      ],
      axis_specs: [
        { id: "local_bridge", min_samples: 8 },
        { id: "workflow_loop", min_samples: 8 },
        { id: "channel_metering", min_samples: 12 },
      ],
      axes: LEGACY.map(([id, label, score]) => ({ id, label, score })),
    };
    const encoded = JSON.stringify(stored);
    const progress = formatActivationProgress(stored);
    expect(JSON.stringify(stored)).toBe(encoded);
    expect(progress.caption).toBe("待激活：桥接 1/8、工作流 0/8、计量 3/12");
    expect(progress.items.map(item => item.sample_size)).toEqual([1, 0, 3]);
    expect(progress.legacyNote).toBeNull();
    const model = projectRadar(stored);
    expect(model.progress.caption).toBe(progress.caption);
    expect(model.drawn.map(axis => axis.score)).toEqual(LEGACY.map(([, , score]) => score));
    expect(model.drawn.map(axis => axis.id)).not.toContain("local_bridge");
    const chronicle = formatActivationProgress({
      axes: LEGACY.map(([id, label, score]) => ({ id, label, score })),
    });
    expect(chronicle.caption).toBe("");
    expect(chronicle.legacyNote).toBeNull();
    expect(chronicle.declared).toBe(false);
  });

  it("does not show a pending placeholder when an old snapshot omits pending_dimensions", () => {
    const progress = formatActivationProgress(legacySnapshot());
    expect(progress.declared).toBe(false);
    expect(progress.caption).toBe(LEGACY_ACTIVATION_NOTE);
    expect(progress.caption).not.toContain("待激活：—");
    expect(progress.caption).not.toContain("待激活：无");
  });
});
