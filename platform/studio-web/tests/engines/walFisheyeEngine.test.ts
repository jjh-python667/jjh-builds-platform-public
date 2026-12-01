import { describe, expect, it } from 'vitest';
import type { WalStepRecord } from '../../src/contracts/gnomon';
import { createWalFisheyeEngine } from '../../src/engines/walFisheyeEngine';

function makeSteps(count: number): WalStepRecord[] {
  return Array.from({ length: count }, (_, i) => ({
    seq: i + 1,
    idempotencyKey: `wal-${i + 1}`,
    label: `Step ${i + 1}`,
    durationMs: 4 + (i % 10),
    replayedFromWal: i < 2,
    egressFailover: i === 7,
    exitCode: 0,
    tokenCost: 32,
    timestampIso: '2026-11-28T03:50:00.000Z',
    snapshotSummary: `Snapshot #${i + 1}`,
  }));
}

describe('WalFisheyeEngine', () => {
  const engine = createWalFisheyeEngine();

  it('produces uniform unmagnified ticks when hoverX is null and handles empty input', () => {
    expect(engine.computeTicks([], 800, 200)).toEqual({ ticks: [], focusedStep: null });

    const steps = makeSteps(25);
    const idle = engine.computeTicks(steps, 600, null);
    expect(idle.focusedStep).toBeNull();
    expect(idle.ticks).toHaveLength(25);
    for (const tick of idle.ticks) {
      expect(tick.scale).toBe(1);
      expect(tick.isFocused).toBe(false);
      expect(tick.x).toBeGreaterThanOrEqual(0);
      expect(tick.x).toBeLessThanOrEqual(600);
    }
  });

  it('applies smooth bell-curve magnification up to 2.8x with monotonic horizontal reflow and zero boundary overflow', () => {
    const steps = makeSteps(41);
    const widthPx = 800;

    // Hover directly at midpoint (step index 20 ->seq 21)
    const mid = engine.computeTicks(steps, widthPx, 400);
    expect(mid.focusedStep?.seq).toBe(21);
    expect(mid.ticks.filter((t) => t.isFocused)).toHaveLength(1);

    const centerTick = mid.ticks[20]!;
    expect(centerTick.isFocused).toBe(true);
    expect(centerTick.scale).toBeCloseTo(2.8, 3);

    // Bell curve symmetry & monotonic falloff away from focus
    expect(mid.ticks[19]!.scale).toBeLessThan(centerTick.scale);
    expect(mid.ticks[18]!.scale).toBeLessThan(mid.ticks[19]!.scale);
    expect(mid.ticks[19]!.scale).toBeCloseTo(mid.ticks[21]!.scale, 4);

    // Horizontal spacing near focus is magnified compared to unhovered uniform spacing
    const idle = engine.computeTicks(steps, widthPx, null);
    const baseGap = idle.ticks[21]!.x - idle.ticks[20]!.x;
    const magnifiedGap = mid.ticks[21]!.x - mid.ticks[20]!.x;
    expect(magnifiedGap).toBeGreaterThan(baseGap * 2.2);

    // Test extreme hover positions including edges and out-of-range coordinates
    for (const hx of [-120, 0, 2, 400, 798, 800, 950]) {
      const res = engine.computeTicks(steps, widthPx, hx);
      expect(res.focusedStep).not.toBeNull();
      for (let i = 0; i < res.ticks.length; i++) {
        const t = res.ticks[i]!;
        expect(t.x).toBeGreaterThanOrEqual(0);
        expect(t.x).toBeLessThanOrEqual(widthPx);
        expect(t.scale).toBeGreaterThanOrEqual(1);
        expect(t.scale).toBeLessThanOrEqual(2.8);
        if (i > 0) {
          expect(t.x).toBeGreaterThan(res.ticks[i - 1]!.x);
        }
      }
    }
  });
});
