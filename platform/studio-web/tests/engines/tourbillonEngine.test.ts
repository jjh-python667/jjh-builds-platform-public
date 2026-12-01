import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  GNOMON_HALLMARKS,
  type GnomonPaletteSnapshot,
  type TourbillonTelemetry,
} from '../../src/contracts/gnomon';
import {
  alignSubpixel,
  stepCriticallyDampedSpring,
  TourbillonEngine,
} from '../../src/engines/tourbillonEngine';

const PALETTE: GnomonPaletteSnapshot = {
  theme: 'alabaster',
  canvasBg: '#F6F4EF',
  obsidianWellBg: '#141517',
  inkPrimary: '#18181A',
  inkGraphite: '#5A5B60',
  inkDeboss: '#B8B5AC',
  vermilion: '#C94735',
  hairlineLight: '#FFFFFF',
  hairlineShadow: '#D6D2C8',
};

const BASE_TELEMETRY: TourbillonTelemetry = {
  releaseId: '2818dc4aeb4b5a9aec615d06f983385d',
  leaseGeneration: 35,
  sovereignty: 'cloud',
  activeModel: 'qwen2.5-coder:7b',
  bocpdChangeProb: 0.08,
  bocpdHistory: [0.04, 0.06, 0.08, 0.07],
  aciThreshold: 0.65,
  vramUsedMb: 4096,
  vramTotalMb: 8192,
  vramTempC: 48,
  vramPinnedHotSet: ['qwen2.5-coder:7b'],
  z3P95Ms: 3.5,
  z3LastStatus: 'sat',
  merkleRoot: 'a1b2c3d4e5f60718293a4b5c6d7e8f90a1b2c3d4e5f60718293a4b5c6d7e8f90',
  walSeq: 64,
  isTaskActive: false,
  egress: {
    activeEndpoint: 'primary_proxy',
    rttMs: 18,
    transportFaultFrozen: false,
    lastFailoverMs: null,
    lastFailoverAtIso: null,
  },
};

interface MockCanvasHarness {
  canvas: HTMLCanvasElement;
  coords: Array<{ op: string; x: number; y: number }>;
  texts: string[];
  transforms: Array<[number, number, number, number, number, number]>;
  drawCount: () => number;
}

function createMockCanvas(cssWidth = 280, cssHeight = 160): MockCanvasHarness {
  const coords: Array<{ op: string; x: number; y: number }> = [];
  const texts: string[] = [];
  const transforms: Array<[number, number, number, number, number, number]> = [];
  let draws = 0;

  const ctx = {
    fillStyle: '',
    strokeStyle: '',
    lineWidth: 1,
    font: '',
    textBaseline: 'alphabetic',
    setTransform: (a: number, b: number, c: number, d: number, e: number, f: number) => {
      transforms.push([a, b, c, d, e, f]);
    },
    clearRect: () => {
      draws++;
    },
    fillRect: () => {},
    strokeRect: (x: number, y: number) => {
      coords.push({ op: 'strokeRect', x, y });
    },
    beginPath: () => {},
    moveTo: (x: number, y: number) => {
      coords.push({ op: 'moveTo', x, y });
    },
    lineTo: (x: number, y: number) => {
      coords.push({ op: 'lineTo', x, y });
    },
    arc: (x: number, y: number) => {
      coords.push({ op: 'arc', x, y });
    },
    stroke: () => {},
    fill: () => {},
    fillText: (text: string, x: number, y: number) => {
      texts.push(text);
      coords.push({ op: 'fillText', x, y });
    },
  } as unknown as CanvasRenderingContext2D;

  const canvas = {
    width: cssWidth,
    height: cssHeight,
    clientWidth: cssWidth,
    clientHeight: cssHeight,
    getBoundingClientRect: () => ({
      width: cssWidth,
      height: cssHeight,
      top: 0,
      left: 0,
      right: cssWidth,
      bottom: cssHeight,
      x: 0,
      y: 0,
      toJSON: () => ({}),
    }),
    getContext: (kind: string) => (kind === '2d' ? ctx : null),
  } as unknown as HTMLCanvasElement;

  return {
    canvas,
    coords,
    texts,
    transforms,
    drawCount: () => draws,
  };
}

describe('TourbillonEngine', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('aligns all 1px hairlines and arcs to exact physical pixel centers on Windows 125% and 150% DPI and dynamically updates across monitors', () => {
    const mediaListeners = new Map<string, () => void>();
    let currentDpr = 1.25;
    let hidden = false;

    const fakeDoc = {
      get hidden() {
        return hidden;
      },
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    };

    const fakeWin = {
      get devicePixelRatio() {
        return currentDpr;
      },
      matchMedia: vi.fn((query: string) => ({
        matches: true,
        media: query,
        addEventListener: (_evt: string, cb: () => void) => {
          mediaListeners.set(query, cb);
        },
        removeEventListener: (_evt: string) => {
          mediaListeners.delete(query);
        },
      })),
    };

    vi.stubGlobal('window', fakeWin);
    vi.stubGlobal('document', fakeDoc);

    for (const sample of [0, 13.3, 47.89, 105.125, 199.99]) {
      const p125 = alignSubpixel(sample, 1.25) * 1.25;
      expect(Math.abs((p125 - Math.floor(p125)) - 0.5)).toBeLessThan(1e-9);
      const p150 = alignSubpixel(sample, 1.5) * 1.5;
      expect(Math.abs((p150 - Math.floor(p150)) - 0.5)).toBeLessThan(1e-9);
    }

    const harness = createMockCanvas(280, 160);
    const engine = new TourbillonEngine();
    engine.updateTelemetry(BASE_TELEMETRY);
    engine.mount(harness.canvas, PALETTE);

    expect(harness.canvas.width).toBe(Math.round(280 * 1.25));
    expect(harness.canvas.height).toBe(Math.round(160 * 1.25));
    expect(mediaListeners.has('(resolution: 1.25dppx)')).toBe(true);
    expect(harness.texts.some((t) => t.includes(GNOMON_HALLMARKS.formulaUnicode))).toBe(true);
    expect(harness.texts.some((t) => t.includes('A1B2C3D4E5F60718'))).toBe(true);

    // Every recorded coordinate at 125% DPI maps to (k + 0.5) physical pixels
    expect(harness.coords.length).toBeGreaterThan(60);
    for (const c of harness.coords) {
      const physX = c.x * 1.25;
      const physY = c.y * 1.25;
      expect(Math.abs(physX - Math.floor(physX) - 0.5)).toBeLessThan(1e-6);
      expect(Math.abs(physY - Math.floor(physY) - 0.5)).toBeLessThan(1e-6);
    }

    // Simulate dragging window from 125% monitor onto 150% monitor
    harness.coords.length = 0;
    currentDpr = 1.5;
    const trigger125 = mediaListeners.get('(resolution: 1.25dppx)');
    expect(trigger125).toBeDefined();
    trigger125!();

    expect(harness.canvas.width).toBe(Math.round(280 * 1.5));
    expect(harness.canvas.height).toBe(Math.round(160 * 1.5));
    expect(mediaListeners.has('(resolution: 1.5dppx)')).toBe(true);

    for (const c of harness.coords) {
      const physX = c.x * 1.5;
      const physY = c.y * 1.5;
      expect(Math.abs(physX - Math.floor(physX) - 0.5)).toBeLessThan(1e-6);
      expect(Math.abs(physY - Math.floor(physY) - 0.5)).toBeLessThan(1e-6);
    }

    hidden = true;
    engine.destroy();
  });

  it('smoothly throttles to 10fps after 15s idle or document.hidden, and wakes to 60fps in 0ms on interaction or active task', () => {
    let hidden = false;
    const visHandlers: Array<() => void> = [];

    vi.stubGlobal('window', { devicePixelRatio: 1 });
    vi.stubGlobal('document', {
      get hidden() {
        return hidden;
      },
      addEventListener: (_evt: string, cb: () => void) => {
        visHandlers.push(cb);
      },
      removeEventListener: () => {
        visHandlers.length = 0;
      },
    });

    const harness = createMockCanvas(260, 160);
    const engine = new TourbillonEngine();
    engine.mount(harness.canvas, PALETTE);

    expect(engine.getCurrentFpsMode()).toBe(60);

    // Still active at 14.9s
    vi.advanceTimersByTime(14_900);
    expect(engine.getCurrentFpsMode()).toBe(60);

    // Crosses 15,000ms idle threshold -> drops to 10fps sleep mode
    vi.advanceTimersByTime(100);
    expect(engine.getCurrentFpsMode()).toBe(10);

    // 0ms instant wake via notifyInteraction()
    engine.notifyInteraction();
    expect(engine.getCurrentFpsMode()).toBe(60);

    // Idle again -> 10fps, then 0ms wake via isTaskActive: true
    vi.advanceTimersByTime(15_000);
    expect(engine.getCurrentFpsMode()).toBe(10);

    engine.updateTelemetry({ ...BASE_TELEMETRY, isTaskActive: true });
    expect(engine.getCurrentFpsMode()).toBe(60);

    // Even after 30s, stays at 60fps while task is active
    vi.advanceTimersByTime(30_000);
    expect(engine.getCurrentFpsMode()).toBe(60);

    // Background tab hidden -> immediate 10fps with zero GPU draw calls while hidden
    hidden = true;
    visHandlers.forEach((fn) => fn());
    expect(engine.getCurrentFpsMode()).toBe(10);
    const drawsBeforeHidden = harness.drawCount();
    vi.advanceTimersByTime(500);
    expect(harness.drawCount()).toBe(drawsBeforeHidden);

    // Tab visible again -> instant 60fps
    hidden = false;
    visHandlers.forEach((fn) => fn());
    expect(engine.getCurrentFpsMode()).toBe(60);

    engine.destroy();
  });

  it('uses critically damped spring interpolation without overshoot or discontinuous jumps', () => {
    let pos = 0;
    let vel = 0;
    const target = 1.0;

    let prev = pos;
    for (let step = 0; step < 60; step++) {
      const next = stepCriticallyDampedSpring(pos, vel, target, 18, 1 / 60);
      expect(next.value).toBeGreaterThanOrEqual(prev - 1e-9);
      expect(next.value).toBeLessThanOrEqual(target + 1e-9); // Zero overshoot
      prev = next.value;
      pos = next.value;
      vel = next.velocity;
    }
    expect(pos).toBeCloseTo(target, 3);

    // Verify engine needle transitions smoothly rather than snapping on sudden telemetry jump
    vi.stubGlobal('window', { devicePixelRatio: 1 });
    vi.stubGlobal('document', {
      hidden: false,
      addEventListener: () => {},
      removeEventListener: () => {},
    });

    const harness = createMockCanvas();
    const engine = new TourbillonEngine();
    engine.mount(harness.canvas, PALETTE);
    engine.updateTelemetry({ ...BASE_TELEMETRY, bocpdChangeProb: 0.95, z3P95Ms: 120 });

    const initialDiag = engine.getSpringDiagnostics();
    expect(initialDiag.bocpdValue).toBeLessThan(0.95);

    vi.advanceTimersByTime(64);
    const midDiag = engine.getSpringDiagnostics();
    expect(midDiag.bocpdValue).toBeGreaterThan(initialDiag.bocpdValue);
    expect(midDiag.bocpdValue).toBeLessThanOrEqual(0.95);

    vi.advanceTimersByTime(600);
    const settledDiag = engine.getSpringDiagnostics();
    expect(settledDiag.bocpdValue).toBeCloseTo(0.95, 2);
    expect(settledDiag.z3MsValue).toBeCloseTo(120, 1);

    engine.destroy();
  });
});
