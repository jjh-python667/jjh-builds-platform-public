import type { CausalNode, CausalStage, ChronosFrame, DiffLine, WalStepRecord } from "../contracts/gnomon";

const STAGE_LABELS: Record<CausalStage, string> = {
  command: "指令入闸",
  egress_gate: "出口校验",
  router: "BOCPD 路由",
  z3_proof: "围栏可满足性",
  wasm_sandbox: "确定性沙箱",
  shadow_worktree: "影子改测",
  merkle_ledger: "封盘落账",
};

function dedupeSegments(parts: readonly string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const part of parts) {
    for (const raw of part.split(" · ")) {
      const token = raw.trim();
      if (token && !seen.has(token)) {
        seen.add(token);
        out.push(token);
      }
    }
  }
  return out;
}

export function recorderSubtitle(
  replayStep: WalStepRecord | undefined,
  focusedNode: CausalNode | undefined,
): string | null {
  if (replayStep) {
    const summary = replayStep.snapshotSummary.startsWith("Step #")
      ? replayStep.snapshotSummary
      : `Step #${replayStep.seq} · ${replayStep.label}`;
    return dedupeSegments([
      `Step #${replayStep.seq}`,
      replayStep.label,
      summary,
      `${replayStep.durationMs} ms`,
    ]).join(" · ");
  }
  if (!focusedNode) return null;
  const titleParts = dedupeSegments([focusedNode.title]);
  const labeled = titleParts.length >= 2 ? titleParts : [...titleParts, STAGE_LABELS[focusedNode.stage]];
  return dedupeSegments([...labeled, focusedNode.metric]).join(" · ");
}

export type CaliperCommand =
  | { kind: "replay"; seq: number }
  | { kind: "file" | "trace"; query: string }
  | { kind: "sovereignty"; local: boolean };

export function parseCaliperCommand(value: string): CaliperCommand | null {
  const text = value.trim();
  if (/^#[0-9]+$/.test(text)) {
    const seq = Number(text.slice(1));
    return Number.isSafeInteger(seq) && seq > 0 ? { kind: "replay", seq } : null;
  }
  const query = text.slice(1).trim();
  if (query && text.startsWith("@")) return { kind: "file", query };
  if (query && text.startsWith("!")) return { kind: "trace", query };
  if (/^(local|cloud)$/i.test(text)) return { kind: "sovereignty", local: text.toLowerCase() === "local" };
  return null;
}

export function walRecordKey(step: WalStepRecord): string {
  return step.recordId ?? step.idempotencyKey ?? String(step.seq);
}

export function findDiffFile(lines: readonly DiffLine[], query: string): number {
  const normalized = query.replaceAll("\\", "/").toLowerCase();
  const exact = lines.findIndex((line) => line.filePath.toLowerCase() === normalized);
  if (exact >= 0) return exact;
  const matches = [...new Set(lines.map((line) => line.filePath))]
    .filter((file) => file.toLowerCase().endsWith("/" + normalized));
  return matches.length === 1 ? lines.findIndex((line) => line.filePath === matches[0]) : -1;
}

export function nextHunk(lines: readonly DiffLine[], line: number, direction: -1 | 1): number | null {
  for (let i = line + direction; i >= 0 && i < lines.length; i += direction) {
    if (lines[i].kind === "hunk") return i;
  }
  return null;
}

export function lockedOffset(top: number, sourceMax: number, targetMax: number): number {
  return sourceMax > 0 ? Math.max(0, Math.min(1, top / sourceMax)) * Math.max(0, targetMax) : 0;
}

export function replayContext(frame: ChronosFrame) {
  const cutoff = Date.parse(frame.step.timestampIso);
  const cutoffNs = frame.step.timestampNs ? BigInt(frame.step.timestampNs) : null;
  const reachedAt = (milliseconds: number, nanoseconds?: string) =>
    cutoffNs !== null && nanoseconds ? BigInt(nanoseconds) <= cutoffNs : milliseconds <= cutoff;
  const present = frame.causalNodes.filter((node) => reachedAt(node.timestampMs, node.timestampNs));
  const reached = new Set(present.map((node) => node.id));
  const latestRoot = present.reduce<(typeof present)[number] | undefined>((latest, node) => {
    if (!node.merkleRoot) return latest;
    if (!latest || (node.timestampNs && latest.timestampNs
      ? BigInt(node.timestampNs) >= BigInt(latest.timestampNs)
      : node.timestampMs >= latest.timestampMs)) return node;
    return latest;
  }, undefined);
  return {
    reached,
    merkleRoot: frame.step.merkleRoot ?? latestRoot?.merkleRoot,
    messages: frame.messages.filter((message) => Date.parse(message.timestampIso) <= cutoff),
    steps: frame.walSteps.filter((step) => reachedAt(Date.parse(step.timestampIso), step.timestampNs)),
  };
}
