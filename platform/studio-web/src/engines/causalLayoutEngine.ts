import type {
  CausalEdge,
  CausalNode,
  CausalStage,
  ICausalLayoutEngine,
} from '../contracts/gnomon';

const STAGE_ORDER: Readonly<Record<CausalStage, number>> = {
  command: 0,
  egress_gate: 1,
  router: 2,
  z3_proof: 3,
  wasm_sandbox: 4,
  shadow_worktree: 5,
  merkle_ledger: 6,
};

interface Point {
  readonly x: number;
  readonly y: number;
}

function appendPoint(pts: Point[], x: number, y: number): void {
  const rx = Math.round(x);
  const ry = Math.round(y);
  const last = pts[pts.length - 1];
  if (!last || last.x !== rx || last.y !== ry) {
    pts.push({ x: rx, y: ry });
  }
}

/**
 * Generates a strict 45°/90° orthogonal PCB trace SVG path (`M x y L x y ...`).
 * Every segment has either dx === 0 (90°), dy === 0 (0°/180°), or |dx| === |dy| (exact 45°).
 */
export function buildOrthogonalPcbPath(
  x0Raw: number,
  y0Raw: number,
  x1Raw: number,
  y1Raw: number,
  laneIndex = 0,
  laneCount = 1
): string {
  const x0 = Math.round(x0Raw);
  const y0 = Math.round(y0Raw);
  const x1 = Math.round(x1Raw);
  const y1 = Math.round(y1Raw);

  if (x0 === x1 && y0 === y1) {
    return `M ${x0} ${y0}`;
  }

  const pts: Point[] = [];
  appendPoint(pts, x0, y0);

  const dx = x1 - x0;
  const dy = y1 - y0;
  const ady = Math.abs(dy);
  const sy = dy >= 0 ? 1 : -1;

  if (dy === 0 && dx >= 0) {
    appendPoint(pts, x1, y1);
  } else if (dx === 0) {
    appendPoint(pts, x1, y1);
  } else if (dx > 0 && dx >= ady) {
    // Horizontal lead-out -> exact 45° diagonal (ady, sy * ady) -> horizontal lead-in
    const slack = dx - ady;
    const centeredOffset =
      laneCount > 1
        ? Math.round(((laneIndex + 0.5) / laneCount) * slack)
        : Math.floor(slack / 2);
    const lead = Math.max(0, Math.min(slack, centeredOffset));
    const xa = x0 + lead;
    const xb = xa + ady;
    appendPoint(pts, xa, y0);
    appendPoint(pts, xb, y1);
    appendPoint(pts, x1, y1);
  } else if (dx > 0) {
    // Steep vertical delta (0 < dx < |dy|): 45° chamfer -> 90° vertical trunk -> 45° chamfer
    const c1 = Math.max(
      0,
      Math.min(
        dx,
        laneCount > 1 ? Math.round(((laneIndex + 1) / (laneCount + 1)) * dx) : Math.floor(dx / 2)
      )
    );
    const c2 = dx - c1;
    const xm = x0 + c1;
    appendPoint(pts, xm, y0 + sy * c1);
    appendPoint(pts, xm, y1 - sy * c2);
    appendPoint(pts, x1, y1);
  } else {
    // Reverse / feedback edge (dx < 0): 90° orthogonal + 45° chamfered PCB bypass bus
    const jog = 14 + Math.max(0, laneIndex) * 6;
    const chamfer = 6;
    const clearance = 28 + Math.max(0, laneIndex) * 8;
    const bypassY = sy >= 0 ? Math.max(y0, y1) + clearance : Math.min(y0, y1) - clearance;
    const bDir = bypassY >= y0 ? 1 : -1;
    const inDir = y1 >= bypassY ? 1 : -1;

    const outX = x0 + jog;
    const inX = x1 - jog;

    appendPoint(pts, outX - chamfer, y0);
    appendPoint(pts, outX, y0 + bDir * chamfer);
    appendPoint(pts, outX, bypassY - bDir * chamfer);
    appendPoint(pts, outX - chamfer, bypassY);
    appendPoint(pts, inX + chamfer, bypassY);
    appendPoint(pts, inX, bypassY + inDir * chamfer);
    appendPoint(pts, inX, y1 - inDir * chamfer);
    appendPoint(pts, inX + chamfer, y1);
    appendPoint(pts, x1, y1);
  }

  let d = `M ${pts[0]!.x} ${pts[0]!.y}`;
  for (let i = 1; i < pts.length; i++) {
    d += ` L ${pts[i]!.x} ${pts[i]!.y}`;
  }
  return d;
}

function countBipartiteCrossings(
  leftIds: readonly string[],
  rightIds: readonly string[],
  forwardAdj: ReadonlyMap<string, readonly string[]>
): number {
  const rightPos = new Map<string, number>();
  for (let i = 0; i < rightIds.length; i++) {
    rightPos.set(rightIds[i]!, i);
  }
  const pairs: Array<{ u: number; v: number }> = [];
  for (let u = 0; u < leftIds.length; u++) {
    const targets = forwardAdj.get(leftIds[u]!) ?? [];
    for (const tid of targets) {
      const v = rightPos.get(tid);
      if (v !== undefined) {
        pairs.push({ u, v });
      }
    }
  }
  let crossings = 0;
  for (let i = 0; i < pairs.length; i++) {
    const a = pairs[i]!;
    for (let j = i + 1; j < pairs.length; j++) {
      const b = pairs[j]!;
      if ((a.u < b.u && a.v > b.v) || (a.u > b.u && a.v < b.v)) {
        crossings++;
      }
    }
  }
  return crossings;
}

export class CausalLayoutEngine implements ICausalLayoutEngine {
  readonly computeLayout = (
    nodes: readonly CausalNode[],
    edges: readonly CausalEdge[],
    width: number,
    height: number
  ): {
    positions: Readonly<Record<string, { x: number; y: number; w: number; h: number }>>;
    paths: readonly { fromId: string; toId: string; d: string }[];
  } => {
    if (nodes.length === 0) {
      return { positions: {}, paths: [] };
    }

    const safeW = Math.max(220, Number.isFinite(width) && width > 0 ? width : 800);
    const safeH = Math.max(100, Number.isFinite(height) && height > 0 ? height : 360);

    const nodeById = new Map<string, CausalNode>();
    for (const node of nodes) {
      nodeById.set(node.id, node);
    }

    const forwardAdj = new Map<string, string[]>();
    const reverseAdj = new Map<string, string[]>();
    for (const node of nodes) {
      forwardAdj.set(node.id, []);
      reverseAdj.set(node.id, []);
    }

    const validEdges: CausalEdge[] = [];
    for (const edge of edges) {
      if (nodeById.has(edge.fromId) && nodeById.has(edge.toId)) {
        validEdges.push(edge);
        if (edge.fromId !== edge.toId) {
          forwardAdj.get(edge.fromId)!.push(edge.toId);
          reverseAdj.get(edge.toId)!.push(edge.fromId);
        }
      }
    }

    // 1. Stage-respecting topological rank assignment
    const rawRank = new Map<string, number>();
    for (const node of nodes) {
      rawRank.set(node.id, (STAGE_ORDER[node.stage] ?? 0) * 16);
    }

    // Bounded relaxation for intra-stage causal chains (guards against cycles)
    const maxPasses = Math.min(12, nodes.length);
    for (let pass = 0; pass < maxPasses; pass++) {
      let changed = false;
      for (const edge of validEdges) {
        if (edge.fromId === edge.toId) continue;
        const uNode = nodeById.get(edge.fromId)!;
        const vNode = nodeById.get(edge.toId)!;
        const uStage = STAGE_ORDER[uNode.stage] ?? 0;
        const vStage = STAGE_ORDER[vNode.stage] ?? 0;
        if (uStage === vStage) {
          const nextRank = Math.min(uStage * 16 + 15, (rawRank.get(edge.fromId) ?? 0) + 1);
          if (nextRank > (rawRank.get(edge.toId) ?? 0)) {
            rawRank.set(edge.toId, nextRank);
            changed = true;
          }
        }
      }
      if (!changed) break;
    }

    const distinctRanks = Array.from(new Set(rawRank.values())).sort((a, b) => a - b);
    const rankToCol = new Map<number, number>();
    distinctRanks.forEach((r, idx) => rankToCol.set(r, idx));

    const columns: string[][] = Array.from({ length: distinctRanks.length }, () => []);
    const sortedInitial = [...nodes].sort(
      (a, b) => a.timestampMs - b.timestampMs || a.id.localeCompare(b.id)
    );
    for (const node of sortedInitial) {
      const colIdx = rankToCol.get(rawRank.get(node.id)!)!;
      columns[colIdx]!.push(node.id);
    }

    // 2. Sugiyama barycenter + adjacent transpose crossing minimization
    const rowIndexMap = new Map<string, number>();
    const syncRowIndices = (): void => {
      for (const col of columns) {
        for (let i = 0; i < col.length; i++) {
          rowIndexMap.set(col[i]!, i);
        }
      }
    };
    syncRowIndices();

    for (let sweep = 0; sweep < 6; sweep++) {
      // Left-to-right barycenter
      for (let c = 1; c < columns.length; c++) {
        const col = columns[c]!;
        if (col.length <= 1) continue;
        const bary = new Map<string, number>();
        for (let i = 0; i < col.length; i++) {
          const id = col[i]!;
          const preds = (reverseAdj.get(id) ?? []).filter(
            (p) => rankToCol.get(rawRank.get(p)!)! < c
          );
          if (preds.length > 0) {
            const sum = preds.reduce((acc, p) => acc + (rowIndexMap.get(p) ?? 0), 0);
            bary.set(id, sum / preds.length);
          } else {
            bary.set(id, i);
          }
        }
        col.sort((a, b) => (bary.get(a)! - bary.get(b)!) || a.localeCompare(b));
        syncRowIndices();
      }

      // Right-to-left barycenter
      for (let c = columns.length - 2; c >= 0; c--) {
        const col = columns[c]!;
        if (col.length <= 1) continue;
        const bary = new Map<string, number>();
        for (let i = 0; i < col.length; i++) {
          const id = col[i]!;
          const succs = (forwardAdj.get(id) ?? []).filter(
            (s) => rankToCol.get(rawRank.get(s)!)! > c
          );
          if (succs.length > 0) {
            const sum = succs.reduce((acc, s) => acc + (rowIndexMap.get(s) ?? 0), 0);
            bary.set(id, sum / succs.length);
          } else {
            bary.set(id, i);
          }
        }
        col.sort((a, b) => (bary.get(a)! - bary.get(b)!) || a.localeCompare(b));
        syncRowIndices();
      }

      // Adjacent transpose local refinement
      for (let c = 0; c < columns.length; c++) {
        const col = columns[c]!;
        for (let i = 0; i + 1 < col.length; i++) {
          const beforeLeft =
            c > 0 ? countBipartiteCrossings(columns[c - 1]!, col, forwardAdj) : 0;
          const beforeRight =
            c + 1 < columns.length ? countBipartiteCrossings(col, columns[c + 1]!, forwardAdj) : 0;

          const tmp = col[i]!;
          col[i] = col[i + 1]!;
          col[i + 1] = tmp;

          const afterLeft =
            c > 0 ? countBipartiteCrossings(columns[c - 1]!, col, forwardAdj) : 0;
          const afterRight =
            c + 1 < columns.length ? countBipartiteCrossings(col, columns[c + 1]!, forwardAdj) : 0;

          if (afterLeft + afterRight > beforeLeft + beforeRight) {
            col[i + 1] = col[i]!;
            col[i] = tmp;
          }
        }
        syncRowIndices();
      }
    }

    // 3. Compute crisp integer bounding boxes within [0, safeW] x [0, safeH]
    const numCols = columns.length;
    const maxRows = Math.max(1, ...columns.map((c) => c.length));
    const padX = Math.min(20, Math.max(8, Math.round(safeW * 0.025)));
    const padY = Math.min(18, Math.max(8, Math.round(safeH * 0.05)));
    const innerW = Math.max(64, safeW - padX * 2);
    const innerH = Math.max(40, safeH - padY * 2);

    const minColGap = numCols > 1 ? Math.max(16, Math.round(innerW * 0.04)) : 0;
    const nodeW =
      numCols === 1
        ? Math.min(148, Math.max(56, innerW))
        : Math.max(
            40,
            Math.min(132, Math.floor((innerW - minColGap * (numCols - 1)) / numCols))
          );

    const minRowGap = maxRows > 1 ? Math.max(10, Math.round(innerH * 0.04)) : 0;
    const nodeH = Math.max(
      24,
      Math.min(46, Math.floor((innerH - minRowGap * (maxRows - 1)) / maxRows))
    );

    const positions: Record<string, { x: number; y: number; w: number; h: number }> = {};

    for (let c = 0; c < numCols; c++) {
      const col = columns[c]!;
      const colX =
        numCols === 1
          ? Math.round((safeW - nodeW) / 2)
          : Math.round(padX + (c * (innerW - nodeW)) / (numCols - 1));

      const count = col.length;
      const groupSpanH = count * nodeH + Math.max(0, count - 1) * Math.max(minRowGap, 14);
      const effectiveSpanH = Math.min(innerH, groupSpanH);
      const startY = Math.round((safeH - effectiveSpanH) / 2);
      const stepY =
        count > 1 ? (effectiveSpanH - nodeH) / (count - 1) : 0;

      for (let r = 0; r < count; r++) {
        const id = col[r]!;
        positions[id] = {
          x: colX,
          y: Math.round(startY + r * stepY),
          w: nodeW,
          h: nodeH,
        };
      }
    }

    // 4. Route 45°/90° PCB traces with sorted port pin offsets to avoid trace overlap
    const outEdgesByNode = new Map<string, number[]>();
    const inEdgesByNode = new Map<string, number[]>();
    validEdges.forEach((edge, idx) => {
      let outs = outEdgesByNode.get(edge.fromId);
      if (!outs) {
        outs = [];
        outEdgesByNode.set(edge.fromId, outs);
      }
      outs.push(idx);

      let ins = inEdgesByNode.get(edge.toId);
      if (!ins) {
        ins = [];
        inEdgesByNode.set(edge.toId, ins);
      }
      ins.push(idx);
    });

    for (const list of outEdgesByNode.values()) {
      list.sort(
        (a, b) => positions[validEdges[a]!.toId]!.y - positions[validEdges[b]!.toId]!.y
      );
    }
    for (const list of inEdgesByNode.values()) {
      list.sort(
        (a, b) => positions[validEdges[a]!.fromId]!.y - positions[validEdges[b]!.fromId]!.y
      );
    }

    const paths = validEdges.map((edge, idx) => {
      const src = positions[edge.fromId]!;
      const dst = positions[edge.toId]!;

      const outs = outEdgesByNode.get(edge.fromId)!;
      const outSlot = outs.indexOf(idx);
      const outPinSpan = Math.min(src.h - 8, (outs.length - 1) * 5);
      const outPinOffset =
        outs.length > 1
          ? Math.round(-outPinSpan / 2 + (outSlot * outPinSpan) / (outs.length - 1))
          : 0;

      const ins = inEdgesByNode.get(edge.toId)!;
      const inSlot = ins.indexOf(idx);
      const inPinSpan = Math.min(dst.h - 8, (ins.length - 1) * 5);
      const inPinOffset =
        ins.length > 1
          ? Math.round(-inPinSpan / 2 + (inSlot * inPinSpan) / (ins.length - 1))
          : 0;

      const startX = src.x + src.w;
      const startY = src.y + Math.round(src.h / 2) + outPinOffset;
      const endX = dst.x;
      const endY = dst.y + Math.round(dst.h / 2) + inPinOffset;

      const d = buildOrthogonalPcbPath(startX, startY, endX, endY, outSlot, outs.length);
      return { fromId: edge.fromId, toId: edge.toId, d };
    });

    return { positions, paths };
  };

  /**
   * O(V + E) reverse-BFS upstream causal chain provenance resolver.
   */
  readonly getUpstreamChain = (
    targetNodeId: string,
    nodes: readonly CausalNode[],
    edges: readonly CausalEdge[]
  ): { nodeIds: ReadonlySet<string>; edgeKeys: ReadonlySet<string> } => {
    const validNodes = new Set<string>();
    for (let i = 0; i < nodes.length; i++) {
      validNodes.add(nodes[i]!.id);
    }

    if (nodes.length > 0 && !validNodes.has(targetNodeId)) {
      return { nodeIds: new Set<string>(), edgeKeys: new Set<string>() };
    }

    const reverseAdj = new Map<string, Array<{ fromId: string; key: string }>>();

    if (edges.length > 0) {
      for (let i = 0; i < edges.length; i++) {
        const edge = edges[i]!;
        if (
          nodes.length > 0 &&
          (!validNodes.has(edge.fromId) || !validNodes.has(edge.toId))
        ) {
          continue;
        }
        let bucket = reverseAdj.get(edge.toId);
        if (!bucket) {
          bucket = [];
          reverseAdj.set(edge.toId, bucket);
        }
        bucket.push({ fromId: edge.fromId, key: `${edge.fromId}->${edge.toId}` });
      }
    } else if (nodes.length > 0) {
      // Fallback to W3C span parent-child hierarchy when explicit edge list is empty
      const spanToId = new Map<string, string>();
      for (let i = 0; i < nodes.length; i++) {
        spanToId.set(nodes[i]!.spanId, nodes[i]!.id);
      }
      for (let i = 0; i < nodes.length; i++) {
        const node = nodes[i]!;
        if (!node.parentSpanId) continue;
        const parentId = spanToId.get(node.parentSpanId);
        if (!parentId) continue;
        let bucket = reverseAdj.get(node.id);
        if (!bucket) {
          bucket = [];
          reverseAdj.set(node.id, bucket);
        }
        bucket.push({ fromId: parentId, key: `${parentId}->${node.id}` });
      }
    }

    if (nodes.length === 0 && !reverseAdj.has(targetNodeId)) {
      let existsAsSource = false;
      for (let i = 0; i < edges.length; i++) {
        if (edges[i]!.fromId === targetNodeId) {
          existsAsSource = true;
          break;
        }
      }
      if (!existsAsSource) {
        return { nodeIds: new Set<string>(), edgeKeys: new Set<string>() };
      }
    }

    const nodeIds = new Set<string>([targetNodeId]);
    const edgeKeys = new Set<string>();
    const queue: string[] = [targetNodeId];
    let head = 0;

    while (head < queue.length) {
      const current = queue[head++]!;
      const incoming = reverseAdj.get(current);
      if (!incoming) continue;
      for (let i = 0; i < incoming.length; i++) {
        const { fromId, key } = incoming[i]!;
        edgeKeys.add(key);
        if (!nodeIds.has(fromId)) {
          nodeIds.add(fromId);
          queue.push(fromId);
        }
      }
    }

    return { nodeIds, edgeKeys };
  };
}

export function createCausalLayoutEngine(): ICausalLayoutEngine {
  return new CausalLayoutEngine();
}
