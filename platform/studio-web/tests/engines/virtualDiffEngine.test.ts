import { describe, expect, it } from 'vitest';
import type { DiffLine } from '../../src/contracts/gnomon';
import { createVirtualDiffEngine } from '../../src/engines/virtualDiffEngine';
import { generate10kMultiFileDiff } from '../../src/store/gnomonStore';

describe('VirtualDiffEngine', () => {
  const engine = createVirtualDiffEngine();

  it('computes 10,000+ line slices in < 1ms with zero CLS invariants and normalized minimapMarks', () => {
    const { diffLines } = generate10kMultiFileDiff('minimal_surgical', 12_000);
    expect(diffLines).toHaveLength(12_000);

    // Warm up JIT once on a separate small array so we measure true cold-cache 12k performance
    engine.computeSlice(diffLines.slice(0, 32), 0, 200, 20, 4);

    const tCold0 = performance.now();
    const firstSlice = engine.computeSlice(diffLines, 48_000, 600, 20, 6);
    const coldMs = performance.now() - tCold0;

    const tWarm0 = performance.now();
    const secondSlice = engine.computeSlice(diffLines, 96_250, 600, 20, 6);
    const warmMs = performance.now() - tWarm0;

    expect(coldMs).toBeLessThan(1.0);
    expect(warmMs).toBeLessThan(1.0);

    // CLS = 0 invariants: constant totalHeightPx & exact row-aligned offsetTopPx
    expect(firstSlice.totalHeightPx).toBe(12_000 * 20);
    expect(secondSlice.totalHeightPx).toBe(12_000 * 20);
    expect(firstSlice.offsetTopPx).toBe(firstSlice.startIndex * 20);
    expect(secondSlice.offsetTopPx).toBe(secondSlice.startIndex * 20);
    expect(firstSlice.visibleLines.length).toBe(firstSlice.endIndex - firstSlice.startIndex);
    expect(firstSlice.visibleLines.length).toBe(30 + 12); // 600/20 + 2*overscan

    expect(firstSlice.minimapMarks.length).toBeGreaterThan(0);
    for (const mark of firstSlice.minimapMarks) {
      expect(mark.yRatio).toBeGreaterThanOrEqual(0);
      expect(mark.yRatio).toBeLessThanOrEqual(1);
      expect(mark.kind === 'add' || mark.kind === 'del').toBe(true);
    }
  });

  it('never misses a single isolated 1-line addition or deletion inside a 10,000-line context file', () => {
    const lines: DiffLine[] = Array.from({ length: 10_000 }, (_, i) => ({
      index: i,
      filePath: 'core/isolated.py',
      oldLine: i === 7_777 ? null : i + 1,
      newLine: i === 2_222 ? null : i + 1,
      kind: i === 2_222 ? 'del' : i === 7_777 ? 'add' : 'context',
      content: '  pass',
    }));

    const slice = engine.computeSlice(lines, 0, 400, 20, 4);
    expect(slice.minimapMarks).toEqual([
      { yRatio: 2_222 / 10_000, kind: 'del' },
      { yRatio: 7_777 / 10_000, kind: 'add' },
    ]);
  });
});
