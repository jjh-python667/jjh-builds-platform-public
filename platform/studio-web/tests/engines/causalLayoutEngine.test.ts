import { describe, expect, it } from 'vitest';
import type { CausalEdge, CausalNode, CausalStage } from '../../src/contracts/gnomon';
import { createCausalLayoutEngine } from '../../src/engines/causalLayoutEngine';

function parseSvgPolyline(d: string): Array<{ x: number; y: number }> {
  const tokens = d.trim().split(/\s+/);
  const points: Array<{ x: number; y: number }> = [];
  let i = 0;
  while (i < tokens.length) {
    const cmd = tokens[i++];
    if (cmd === 'M' || cmd === 'L') {
      const x = Number(tokens[i++]);
      const y = Number(tokens[i++]);
      points.push({ x, y });
    } else {
      throw new Error(`Unexpected SVG path command "${cmd}" in "${d}"`);
    }
  }
  return points;
}

function assertStrict45Or90PcbPath(d: string): void {
  const pts = parseSvgPolyline(d);
  expect(pts.length).toBeGreaterThanOrEqual(2);
  for (let i = 1; i < pts.length; i++) {
    const dx = pts[i]!.x - pts[i - 1]!.x;
    const dy = pts[i]!.y - pts[i - 1]!.y;
    const isHorizontal = dy === 0 && dx !== 0;
    const isVertical = dx === 0 && dy !== 0;
    const is45Diagonal = dx !== 0 && Math.abs(dx) === Math.abs(dy);
    expect(isHorizontal || isVertical || is45Diagonal).toBe(true);
  }
}

describe('CausalLayoutEngine', () => {
  const engine = createCausalLayoutEngine();

  it('layers nodes strictly by CausalStage order and emits 100% 45°/90° orthogonal PCB SVG paths', () => {
    const stages: CausalStage[] = [
      'command',
      'egress_gate',
      'router',
      'z3_proof',
      'wasm_sandbox',
      'shadow_worktree',
      'merkle_ledger',
    ];

    const nodes: CausalNode[] = [
      ...stages.map((stage, i) => ({
        id: `n-${stage}`,
        traceId: 'trace-1',
        spanId: `s-${i}`,
        parentSpanId: i > 0 ? `s-${i - 1}` : null,
        stage,
        title: stage,
        metric: '2ms',
        status: 'ok' as const,
        timestampMs: i * 10,
      })),
      {
        id: 'n-shadow-alt',
        traceId: 'trace-1',
        spanId: 's-alt',
        parentSpanId: 's-4',
        stage: 'shadow_worktree',
        title: 'alt branch',
        metric: '3ms',
        status: 'ok',
        timestampMs: 55,
      },
    ];

    const edges: CausalEdge[] = [
      { fromId: 'n-command', toId: 'n-egress_gate' },
      { fromId: 'n-egress_gate', toId: 'n-router' },
      { fromId: 'n-router', toId: 'n-z3_proof' },
      { fromId: 'n-z3_proof', toId: 'n-wasm_sandbox' },
      { fromId: 'n-wasm_sandbox', toId: 'n-shadow_worktree' },
      { fromId: 'n-wasm_sandbox', toId: 'n-shadow-alt' },
      { fromId: 'n-shadow_worktree', toId: 'n-merkle_ledger' },
      { fromId: 'n-shadow-alt', toId: 'n-merkle_ledger' },
      // Also test feedback / reverse-stage edge orthogonality
      { fromId: 'n-shadow-alt', toId: 'n-router' },
    ];

    const { positions, paths } = engine.computeLayout(nodes, edges, 960, 420);

    for (let i = 1; i < stages.length; i++) {
      const prevPos = positions[`n-${stages[i - 1]}`]!;
      const currPos = positions[`n-${stages[i]}`]!;
      expect(currPos.x).toBeGreaterThan(prevPos.x);
    }

    expect(paths).toHaveLength(edges.length);
    for (const p of paths) {
      assertStrict45Or90PcbPath(p.d);
    }
  });

  it('untangles crossed bipartite causal branches to zero crossings', () => {
    const nodes: CausalNode[] = [
      {
        id: 'rTop',
        traceId: 't',
        spanId: '1',
        parentSpanId: null,
        stage: 'router',
        title: 'Top Router',
        metric: '1ms',
        status: 'ok',
        timestampMs: 1,
      },
      {
        id: 'rBot',
        traceId: 't',
        spanId: '2',
        parentSpanId: null,
        stage: 'router',
        title: 'Bot Router',
        metric: '1ms',
        status: 'ok',
        timestampMs: 2,
      },
      // Deliberately reversed initial timestamp order on target layer
      {
        id: 'sForBot',
        traceId: 't',
        spanId: '3',
        parentSpanId: '2',
        stage: 'shadow_worktree',
        title: 'Shadow For Bot',
        metric: '1ms',
        status: 'ok',
        timestampMs: 3,
      },
      {
        id: 'sForTop',
        traceId: 't',
        spanId: '4',
        parentSpanId: '1',
        stage: 'shadow_worktree',
        title: 'Shadow For Top',
        metric: '1ms',
        status: 'ok',
        timestampMs: 4,
      },
    ];

    const edges: CausalEdge[] = [
      { fromId: 'rTop', toId: 'sForTop' },
      { fromId: 'rBot', toId: 'sForBot' },
    ];

    const { positions } = engine.computeLayout(nodes, edges, 600, 300);
    const topOrder = positions.rTop!.y < positions.rBot!.y;
    const shadowOrder = positions.sForTop!.y < positions.sForBot!.y;
    expect(topOrder).toBe(shadowOrder);
  });

  it('resolves exact upstream causal chains in O(V + E) time without polluting sibling branches', () => {
    const nodes: CausalNode[] = [
      { id: 'A', traceId: 't', spanId: '1', parentSpanId: null, stage: 'command', title: 'A', metric: '', status: 'ok', timestampMs: 1 },
      { id: 'B', traceId: 't', spanId: '2', parentSpanId: '1', stage: 'router', title: 'B', metric: '', status: 'ok', timestampMs: 2 },
      { id: 'C', traceId: 't', spanId: '3', parentSpanId: '1', stage: 'router', title: 'C', metric: '', status: 'ok', timestampMs: 3 },
      { id: 'D', traceId: 't', spanId: '4', parentSpanId: '2', stage: 'shadow_worktree', title: 'D', metric: '', status: 'ok', timestampMs: 4 },
      { id: 'E', traceId: 't', spanId: '5', parentSpanId: '3', stage: 'shadow_worktree', title: 'E', metric: '', status: 'ok', timestampMs: 5 },
      { id: 'F', traceId: 't', spanId: '6', parentSpanId: '4', stage: 'merkle_ledger', title: 'F', metric: '', status: 'ok', timestampMs: 6 },
    ];
    const edges: CausalEdge[] = [
      { fromId: 'A', toId: 'B' },
      { fromId: 'A', toId: 'C' },
      { fromId: 'B', toId: 'D' },
      { fromId: 'C', toId: 'E' },
      { fromId: 'D', toId: 'F' },
    ];

    const chainD = engine.getUpstreamChain('D', nodes, edges);
    expect(Array.from(chainD.nodeIds).sort()).toEqual(['A', 'B', 'D']);
    expect(Array.from(chainD.edgeKeys).sort()).toEqual(['A->B', 'B->D']);
    expect(chainD.nodeIds.has('C')).toBe(false);
    expect(chainD.nodeIds.has('E')).toBe(false);

    const unknown = engine.getUpstreamChain('MISSING', nodes, edges);
    expect(unknown.nodeIds.size).toBe(0);
    expect(unknown.edgeKeys.size).toBe(0);

    // O(V + E) linear-time verification on 4,000-node DAG
    const bigNodes: CausalNode[] = Array.from({ length: 4000 }, (_, i) => ({
      id: `v${i}`,
      traceId: 'perf',
      spanId: `sp${i}`,
      parentSpanId: i > 0 ? `sp${i - 1}` : null,
      stage: 'router',
      title: `Node ${i}`,
      metric: '1ms',
      status: 'ok',
      timestampMs: i,
    }));
    const bigEdges: CausalEdge[] = Array.from({ length: 3999 }, (_, i) => ({
      fromId: `v${i}`,
      toId: `v${i + 1}`,
    }));

    const t0 = performance.now();
    const fullChain = engine.getUpstreamChain('v3999', bigNodes, bigEdges);
    const elapsedMs = performance.now() - t0;

    expect(fullChain.nodeIds.size).toBe(4000);
    expect(fullChain.edgeKeys.size).toBe(3999);
    expect(elapsedMs).toBeLessThan(25);
  });
});
