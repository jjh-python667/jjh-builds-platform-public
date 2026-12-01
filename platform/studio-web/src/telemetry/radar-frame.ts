/** Fixed-frame radar for scoring version 10d-v1 and stored 7-axis snapshots.

The chart frame is always `0 0 320 320`. Axis count comes from `dimensions`
when that field is present, otherwise from `axes`. Pending axes stay off the
polygon. A stored snapshot is never given 10d fields it did not already have.
*/

export const RADAR_VIEWBOX = "0 0 320 320";
export const RADAR_CENTER = 160;
export const PLOT_RADIUS = 84;
export const LABEL_RADIUS = 100;
export const SCORE_RADIUS = 114;
const RING_SCORES = [25, 50, 75, 100];

const COUNT_LABEL = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九", "十"];

export type RadarAxisInput = {
  id: string;
  label: string;
  score?: number | null;
  delta?: number | null;
  coverage?: number | null;
  status?: string;
  sample_size?: number | null;
  missing_receipts?: string[];
  min_samples?: number | null;
};

export type RadarDimensionInput = {
  id: string;
  label: string;
  index?: number;
  status?: string;
  scoring_version?: string;
  activated_at?: string | null;
};

export type PendingDimensionInput = {
  id: string;
  label: string;
  status?: string;
  missing_receipts?: string[];
  sample_size?: number | null;
  coverage?: number | null;
  min_samples?: number | null;
  min_coverage?: number | null;
};

export type RadarAxisSpecInput = {
  id: string;
  label?: string;
  min_samples?: number | null;
  min_coverage?: number | null;
};

export type RadarSnapshotInput = {
  scoring_version?: string;
  rubric_version?: number;
  dimensions?: RadarDimensionInput[];
  axes?: RadarAxisInput[];
  pending_dimensions?: PendingDimensionInput[];
  axis_specs?: RadarAxisSpecInput[];
};

export type DrawnAxis = {
  id: string;
  label: string;
  index: number;
  status: "已激活" | "待复验" | "未采样";
  score: number | null;
  delta: number | null;
  coverage: number | null;
};

export type PendingAxis = {
  id: string;
  label: string;
  status: "待激活";
  missing_receipts: string[];
  sample_size: number | null;
  coverage: number | null;
  min_samples: number | null;
};

export type ActivationProgressItem = {
  id: string;
  label: string;
  shortLabel: string;
  status: "待激活" | "待复验";
  sample_size: number | null;
  min_samples: number | null;
  coverage: number | null;
  missing_receipts: string[];
  text: string;
};

export type ActivationProgress = {
  declared: boolean;
  legacyNote: string | null;
  items: ActivationProgressItem[];
  caption: string;
};

export type RadarModel = {
  viewBox: typeof RADAR_VIEWBOX;
  drawn: DrawnAxis[];
  pending: PendingAxis[];
  /** True only when the stored snapshot already has `pending_dimensions`. */
  pendingDeclared: boolean;
  progress: ActivationProgress;
  scoring_version?: string;
};

export function axisCountLabel(count: number) {
  return (COUNT_LABEL[count] ?? String(count)) + "维";
}

export function formatScore(value: number) {
  if (!Number.isFinite(value)) return "未采样";
  const rounded = Math.round(value * 10) / 10;
  return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
}

export function formatSigned(value: number) {
  if (!Number.isFinite(value)) return "未采样";
  const rounded = Math.round(value * 10) / 10;
  const body = Number.isInteger(rounded) ? String(Math.abs(rounded)) : Math.abs(rounded).toFixed(1);
  if (rounded > 0) return "+" + body;
  if (rounded < 0) return "-" + body;
  return "0";
}

function finiteOrNull(value: number | null | undefined) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

const PROGRESS_SHORT_LABEL: Record<string, string> = {
  local_bridge: "桥接",
  workflow_loop: "工作流",
  channel_metering: "计量",
};

export const LEGACY_ACTIVATION_NOTE = "旧七轴快照，激活进度将在下次评估后显示";

export function formatActivationProgress(snapshot: RadarSnapshotInput): ActivationProgress {
  const declared = Array.isArray(snapshot.pending_dimensions);
  if (!declared && !snapshot.scoring_version) {
    if (snapshot.rubric_version != null) {
      return { declared: false, legacyNote: LEGACY_ACTIVATION_NOTE, items: [], caption: LEGACY_ACTIVATION_NOTE };
    }
    return { declared: false, legacyNote: null, items: [], caption: "" };
  }
  const specs = new Map((snapshot.axis_specs ?? []).map(spec => [spec.id, spec]));
  const items: ActivationProgressItem[] = [];
  for (const item of snapshot.pending_dimensions ?? []) {
    const minSamples = finiteOrNull(item.min_samples) ?? finiteOrNull(specs.get(item.id)?.min_samples);
    const sampleSize = finiteOrNull(item.sample_size);
    const shortLabel = PROGRESS_SHORT_LABEL[item.id] ?? item.label;
    const ratio = sampleSize != null && minSamples != null
      ? `${Math.trunc(sampleSize)}/${Math.trunc(minSamples)}`
      : sampleSize != null ? `${Math.trunc(sampleSize)} 份样本` : null;
    items.push({
      id: item.id,
      label: item.label,
      shortLabel,
      status: "待激活",
      sample_size: sampleSize,
      min_samples: minSamples,
      coverage: finiteOrNull(item.coverage),
      missing_receipts: item.missing_receipts ?? [],
      text: ratio ? `${shortLabel} ${ratio}` : shortLabel,
    });
  }
  const caption = declared ? ("待激活：" + (items.length ? items.map(item => item.text).join("、") : "无")) : "";
  return { declared, legacyNote: null, items, caption };
}

function drawnStatus(status: string | undefined, score: number | null): DrawnAxis["status"] {
  if (status === "待复验") return "待复验";
  if (status === "未采样" || score == null) return "未采样";
  return "已激活";
}

export function projectRadar(snapshot: RadarSnapshotInput): RadarModel {
  const axes = snapshot.axes ?? [];
  const byId = new Map(axes.map(axis => [axis.id, axis]));
  const source = snapshot.dimensions
    ? snapshot.dimensions.map((item, order) => ({ item, order, index: item.index ?? order }))
    : axes.map((axis, order) => ({
      item: { id: axis.id, label: axis.label, index: order, status: axis.status },
      order,
      index: order,
    }));
  source.sort((left, right) => left.index - right.index || left.order - right.order);
  const drawn: DrawnAxis[] = [];
  for (const entry of source) {
    if (entry.item.status === "待激活") continue;
    const axis = byId.get(entry.item.id);
    const score = finiteOrNull(axis?.score);
    drawn.push({
      id: entry.item.id,
      label: entry.item.label || axis?.label || entry.item.id,
      index: entry.index,
      status: drawnStatus(entry.item.status, score),
      score,
      delta: finiteOrNull(axis?.delta),
      coverage: finiteOrNull(axis?.coverage),
    });
  }
  const specs = new Map((snapshot.axis_specs ?? []).map(spec => [spec.id, spec]));
  const pending = (snapshot.pending_dimensions ?? []).map(item => ({
    id: item.id,
    label: item.label,
    status: "待激活" as const,
    missing_receipts: item.missing_receipts ?? [],
    sample_size: finiteOrNull(item.sample_size),
    coverage: finiteOrNull(item.coverage),
    min_samples: finiteOrNull(item.min_samples) ?? finiteOrNull(specs.get(item.id)?.min_samples),
  }));
  const model: RadarModel = {
    viewBox: RADAR_VIEWBOX, drawn, pending,
    pendingDeclared: Array.isArray(snapshot.pending_dimensions),
    progress: formatActivationProgress(snapshot),
  };
  if (snapshot.scoring_version) model.scoring_version = snapshot.scoring_version;
  return model;
}

export function alignScores(drawn: DrawnAxis[], other: RadarSnapshotInput | null | undefined) {
  if (!other) return drawn.map(axis => axis.score);
  const known = new Set<string>();
  for (const axis of other.axes ?? []) known.add(axis.id);
  for (const item of other.dimensions ?? []) known.add(item.id);
  const byId = new Map(projectRadar(other).drawn.map(axis => [axis.id, axis.score]));
  return drawn.map(axis => known.has(axis.id) ? byId.get(axis.id) ?? null : null);
}

export function spoke(index: number, count: number, radius: number): [number, number] {
  const safe = Math.max(1, count);
  const angle = (Math.PI * 2 * index) / safe - Math.PI / 2;
  return [RADAR_CENTER + radius * Math.cos(angle), RADAR_CENTER + radius * Math.sin(angle)];
}

export function ringPoint(score: number, index: number, count: number): [number, number] {
  const clamped = Math.max(0, Math.min(100, score));
  return spoke(index, count, (clamped / 100) * PLOT_RADIUS);
}

export function polygonPath(values: Array<number | null>, count: number) {
  const parts: string[] = [];
  values.forEach((value, index) => {
    if (value == null || !Number.isFinite(value)) return;
    const [x, y] = ringPoint(value, index, count);
    parts.push(x.toFixed(2) + "," + y.toFixed(2));
  });
  if (parts.length < 3) return "";
  return "M" + parts.join(" L") + " Z";
}

export function ringPaths(count: number) {
  return RING_SCORES.map(score => ({ score, d: polygonPath(Array(count).fill(score), count) }));
}

export const SWEEP_PATH = "M160 160 L160 76 A84 84 0 0 1 202 87.16 Z";
