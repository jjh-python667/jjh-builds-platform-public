import {
  GNOMON_HALLMARKS,
  type GnomonPaletteSnapshot,
  type ITourbillonEngine,
  type TourbillonTelemetry,
} from '../contracts/gnomon';

const BALANCE_VPH = 28_800;
const BALANCE_OSC_HZ = BALANCE_VPH / 7_200; // 4 full oscillations/s = 8 beats/s (28,800 vph)
const BOCPD_SLOTS = 32;
const VRAM_CELLS = 16;
const SPRING_OMEGA = 18; // rad/s natural frequency for crisp horological damping

export interface SpringState {
  value: number;
  velocity: number;
  target: number;
}

/**
 * Exact analytical integration for a critically damped harmonic oscillator (zeta = 1.0).
 * Unconditionally stable for arbitrary dt (both 16.67ms @ 60fps and 100ms @ 10fps) with zero overshoot.
 */
export function stepCriticallyDampedSpring(
  value: number,
  velocity: number,
  target: number,
  omega: number,
  dtSec: number
): { value: number; velocity: number } {
  if (!Number.isFinite(dtSec) || dtSec <= 0) {
    return { value, velocity };
  }
  const clampedDt = Math.min(dtSec, 0.25);
  const w = Math.max(0.5, omega);
  const delta = value - target;
  if (Math.abs(delta) < 1e-6 && Math.abs(velocity) < 1e-6) {
    return { value: target, velocity: 0 };
  }
  const expTerm = Math.exp(-w * clampedDt);
  const nextValue = target + (delta * (1 + w * clampedDt) + velocity * clampedDt) * expTerm;
  const nextVelocity = (velocity * (1 - w * clampedDt) - w * w * delta * clampedDt) * expTerm;
  return { value: nextValue, velocity: nextVelocity };
}

/**
 * Windows fractional DPI (100% / 125% / 150% / 200%) subpixel sharpening alignment.
 * Maps CSS coordinate `v` onto exact physical pixel centers `(k + 0.5) / dpr`.
 */
export function alignSubpixel(v: number, dpr: number): number {
  const safeDpr = Number.isFinite(dpr) && dpr > 0 ? dpr : 1;
  return Math.round(v * safeDpr) / safeDpr + 0.5 / safeDpr;
}

const DEFAULT_TELEMETRY: TourbillonTelemetry = {
  releaseId: '2818dc4aeb4b5a9aec615d06f983385d',
  leaseGeneration: 1,
  sovereignty: 'cloud',
  activeModel: 'qwen2.5-coder:7b',
  bocpdChangeProb: 0.04,
  bocpdHistory: [],
  aciThreshold: 0.65,
  vramUsedMb: 0,
  vramTotalMb: 8192,
  vramTempC: 42,
  vramPinnedHotSet: [],
  z3P95Ms: 2.4,
  z3LastStatus: 'idle',
  merkleRoot: '0'.repeat(64),
  walSeq: 0,
  isTaskActive: false,
  egress: {
    activeEndpoint: 'primary_proxy',
    rttMs: 18,
    transportFaultFrozen: false,
    lastFailoverMs: null,
    lastFailoverAtIso: null,
  },
};

function makeSpring(initial: number): SpringState {
  return { value: initial, velocity: 0, target: initial };
}

function clamp01(v: number): number {
  if (!Number.isFinite(v)) return 0;
  return v < 0 ? 0 : v > 1 ? 1 : v;
}

export class TourbillonEngine implements ITourbillonEngine {
  private canvas: HTMLCanvasElement | null = null;
  private ctx: CanvasRenderingContext2D | null = null;
  private palette: GnomonPaletteSnapshot | null = null;
  private telemetry: TourbillonTelemetry = DEFAULT_TELEMETRY;

  private dpr = 1;
  private cssWidth = 240;
  private cssHeight = 160;
  private fpsMode: 60 | 10 = GNOMON_HALLMARKS.motion.activeFps;

  private mounted = false;
  private lastInteractionMs = 0;
  private lastFrameMs = 0;
  private phaseSec = 0;

  private rafId: number | null = null;
  private sleepTimerId: ReturnType<typeof setTimeout> | null = null;
  private idleDeadlineTimerId: ReturnType<typeof setTimeout> | null = null;

  private detachMediaListener: (() => void) | null = null;
  private detachVisibilityListener: (() => void) | null = null;
  private resizeObserver: ResizeObserver | null = null;

  private readonly bocpdSpring = makeSpring(DEFAULT_TELEMETRY.bocpdChangeProb);
  private readonly aciSpring = makeSpring(DEFAULT_TELEMETRY.aciThreshold);
  private readonly vramRatioSpring = makeSpring(0);
  private readonly vramTempSpring = makeSpring(DEFAULT_TELEMETRY.vramTempC);
  private readonly z3MsSpring = makeSpring(DEFAULT_TELEMETRY.z3P95Ms);
  private readonly rttSpring = makeSpring(DEFAULT_TELEMETRY.egress.rttMs);
  private readonly waveformSprings: SpringState[] = Array.from({ length: BOCPD_SLOTS }, () =>
    makeSpring(0.04)
  );

  readonly mount = (canvas: HTMLCanvasElement, initialPalette: GnomonPaletteSnapshot): void => {
    this.destroy();
    this.canvas = canvas;
    this.palette = initialPalette;
    this.ctx = canvas.getContext('2d');
    this.mounted = true;

    const now = this.nowMs();
    this.lastInteractionMs = now;
    this.lastFrameMs = now;

    this.syncDprAndSize();
    this.bindDprWatcher();
    this.bindVisibilityWatcher();
    this.bindResizeWatcher();

    this.reconcileFpsMode(now);
    this.stepAndRender(now, 1 / 60);
    this.scheduleNextTick(now);
  };

  readonly updatePalette = (palette: GnomonPaletteSnapshot): void => {
    this.palette = palette;
    if (this.mounted && !this.isHidden()) {
      this.renderFrame();
    }
  };

  readonly updateTelemetry = (telemetry: TourbillonTelemetry): void => {
    this.telemetry = telemetry;
    this.bocpdSpring.target = clamp01(telemetry.bocpdChangeProb);
    this.aciSpring.target = clamp01(telemetry.aciThreshold);
    const totalVram = Math.max(1, telemetry.vramTotalMb);
    this.vramRatioSpring.target = clamp01(telemetry.vramUsedMb / totalVram);
    this.vramTempSpring.target = Math.max(0, Math.min(110, telemetry.vramTempC));
    this.z3MsSpring.target = Math.max(0, Math.min(500, telemetry.z3P95Ms));
    this.rttSpring.target = Math.max(0, Math.min(2000, telemetry.egress.rttMs));

    const hist = telemetry.bocpdHistory;
    for (let i = 0; i < BOCPD_SLOTS; i++) {
      const srcIdx = hist.length - BOCPD_SLOTS + i;
      const sample =
        srcIdx >= 0 && srcIdx < hist.length
          ? clamp01(hist[srcIdx] ?? 0)
          : i === BOCPD_SLOTS - 1
            ? clamp01(telemetry.bocpdChangeProb)
            : this.waveformSprings[i]!.target;
      this.waveformSprings[i]!.target = sample;
    }

    const now = this.nowMs();
    if (telemetry.isTaskActive) {
      this.lastInteractionMs = now;
    }
    if (this.mounted) {
      const prevMode = this.fpsMode;
      this.reconcileFpsMode(now);
      if (telemetry.isTaskActive && prevMode === 10 && this.fpsMode === 60) {
        this.wakeImmediately(now);
      } else {
        this.armIdleTransitionTimer(now);
      }
    }
  };

  readonly notifyInteraction = (): void => {
    const now = this.nowMs();
    this.lastInteractionMs = now;
    if (!this.mounted) {
      this.fpsMode = this.isHidden()
        ? GNOMON_HALLMARKS.motion.sleepFps
        : GNOMON_HALLMARKS.motion.activeFps;
      return;
    }
    this.reconcileFpsMode(now);
    if (this.fpsMode === 60) {
      this.wakeImmediately(now);
    }
  };

  readonly getCurrentFpsMode = (): 60 | 10 => {
    this.reconcileFpsMode(this.nowMs());
    return this.fpsMode;
  };

  readonly destroy = (): void => {
    this.mounted = false;
    this.cancelScheduledTicks();
    if (this.idleDeadlineTimerId !== null) {
      clearTimeout(this.idleDeadlineTimerId);
      this.idleDeadlineTimerId = null;
    }
    this.detachMediaListener?.();
    this.detachMediaListener = null;
    this.detachVisibilityListener?.();
    this.detachVisibilityListener = null;
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    this.ctx = null;
    this.canvas = null;
  };

  /** Exposed for deterministic unit-test inspection of spring-interpolated state. */
  getSpringDiagnostics(): {
    dpr: number;
    bocpdValue: number;
    aciValue: number;
    vramRatioValue: number;
    z3MsValue: number;
  } {
    return {
      dpr: this.dpr,
      bocpdValue: this.bocpdSpring.value,
      aciValue: this.aciSpring.value,
      vramRatioValue: this.vramRatioSpring.value,
      z3MsValue: this.z3MsSpring.value,
    };
  }

  private nowMs(): number {
    if (typeof performance !== 'undefined' && typeof performance.now === 'function') {
      return performance.now();
    }
    return Date.now();
  }

  private isHidden(): boolean {
    if (typeof document !== 'undefined' && typeof document.hidden === 'boolean') {
      return document.hidden;
    }
    return false;
  }

  private readDpr(): number {
    const raw = typeof window !== 'undefined' ? window.devicePixelRatio : 1;
    return Number.isFinite(raw) && raw > 0 ? raw : 1;
  }

  private reconcileFpsMode(now: number): void {
    const idleElapsed = now - this.lastInteractionMs;
    const shouldSleep =
      this.isHidden() ||
      (!this.telemetry.isTaskActive && idleElapsed >= GNOMON_HALLMARKS.motion.idleSleepDelayMs);
    this.fpsMode = shouldSleep
      ? GNOMON_HALLMARKS.motion.sleepFps
      : GNOMON_HALLMARKS.motion.activeFps;
  }

  private wakeImmediately(now: number): void {
    this.cancelScheduledTicks();
    this.armIdleTransitionTimer(now);
    this.scheduleNextTick(now);
  }

  private armIdleTransitionTimer(now: number): void {
    if (this.idleDeadlineTimerId !== null) {
      clearTimeout(this.idleDeadlineTimerId);
      this.idleDeadlineTimerId = null;
    }
    if (!this.mounted || this.isHidden() || this.telemetry.isTaskActive) {
      return;
    }
    const remaining = Math.max(
      0,
      GNOMON_HALLMARKS.motion.idleSleepDelayMs - (now - this.lastInteractionMs)
    );
    this.idleDeadlineTimerId = setTimeout(() => {
      this.idleDeadlineTimerId = null;
      if (!this.mounted) return;
      const tickNow = this.nowMs();
      const prev = this.fpsMode;
      this.reconcileFpsMode(tickNow);
      if (prev === 60 && this.fpsMode === 10) {
        this.cancelScheduledTicks();
        this.scheduleNextTick(tickNow);
      }
    }, remaining);
  }

  private cancelScheduledTicks(): void {
    if (this.rafId !== null) {
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(this.rafId);
      } else {
        clearTimeout(this.rafId);
      }
      this.rafId = null;
    }
    if (this.sleepTimerId !== null) {
      clearTimeout(this.sleepTimerId);
      this.sleepTimerId = null;
    }
  }

  private scheduleNextTick(now: number): void {
    if (!this.mounted) return;
    this.reconcileFpsMode(now);

    if (this.fpsMode === 10) {
      if (this.sleepTimerId !== null) return;
      const intervalMs = Math.round(1000 / GNOMON_HALLMARKS.motion.sleepFps);
      this.sleepTimerId = setTimeout(() => {
        this.sleepTimerId = null;
        if (!this.mounted) return;
        const t = this.nowMs();
        const dtSec = Math.max(0.001, (t - this.lastFrameMs) / 1000);
        this.lastFrameMs = t;
        this.stepAndRender(t, dtSec);
        this.scheduleNextTick(t);
      }, intervalMs);
      return;
    }

    if (this.rafId !== null) return;
    this.armIdleTransitionTimer(now);
    const cb = (frameTime?: number): void => {
      this.rafId = null;
      if (!this.mounted) return;
      const t = typeof frameTime === 'number' && Number.isFinite(frameTime) ? frameTime : this.nowMs();
      const dtSec = Math.max(0.001, (t - this.lastFrameMs) / 1000);
      this.lastFrameMs = t;
      this.reconcileFpsMode(t);
      this.stepAndRender(t, dtSec);
      this.scheduleNextTick(t);
    };

    if (typeof requestAnimationFrame === 'function') {
      this.rafId = requestAnimationFrame(cb);
    } else {
      this.rafId = setTimeout(() => cb(this.nowMs()), 16) as unknown as number;
    }
  }

  private syncDprAndSize(): void {
    const canvas = this.canvas;
    if (!canvas) return;
    this.dpr = this.readDpr();

    const rect =
      typeof canvas.getBoundingClientRect === 'function'
        ? canvas.getBoundingClientRect()
        : { width: 0, height: 0 };
    const cssW =
      rect.width > 0
        ? rect.width
        : canvas.clientWidth > 0
          ? canvas.clientWidth
          : canvas.width > 0
            ? canvas.width
            : 240;
    const cssH =
      rect.height > 0
        ? rect.height
        : canvas.clientHeight > 0
          ? canvas.clientHeight
          : canvas.height > 0
            ? canvas.height
            : 160;

    this.cssWidth = cssW;
    this.cssHeight = cssH;

    const targetW = Math.max(1, Math.round(cssW * this.dpr));
    const targetH = Math.max(1, Math.round(cssH * this.dpr));
    if (canvas.width !== targetW) canvas.width = targetW;
    if (canvas.height !== targetH) canvas.height = targetH;

    if (this.ctx && typeof this.ctx.setTransform === 'function') {
      this.ctx.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
    }
  }

  private bindDprWatcher(): void {
    this.detachMediaListener?.();
    this.detachMediaListener = null;
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
      return;
    }
    const query = `(resolution: ${this.dpr}dppx)`;
    let mql: MediaQueryList;
    try {
      mql = window.matchMedia(query);
    } catch {
      return;
    }
    const onChange = (): void => {
      if (!this.mounted) return;
      this.syncDprAndSize();
      this.bindDprWatcher();
      if (!this.isHidden()) {
        this.renderFrame();
      }
    };
    if (typeof mql.addEventListener === 'function') {
      mql.addEventListener('change', onChange);
      this.detachMediaListener = () => mql.removeEventListener('change', onChange);
    } else if (typeof mql.addListener === 'function') {
      mql.addListener(onChange);
      this.detachMediaListener = () => mql.removeListener(onChange);
    }
  }

  private bindVisibilityWatcher(): void {
    this.detachVisibilityListener?.();
    this.detachVisibilityListener = null;
    if (typeof document === 'undefined' || typeof document.addEventListener !== 'function') {
      return;
    }
    const onVisibility = (): void => {
      if (!this.mounted) return;
      const now = this.nowMs();
      this.cancelScheduledTicks();
      this.reconcileFpsMode(now);
      if (!this.isHidden()) {
        this.lastFrameMs = now;
        this.stepAndRender(now, 1 / 60);
      }
      this.scheduleNextTick(now);
    };
    document.addEventListener('visibilitychange', onVisibility);
    this.detachVisibilityListener = () =>
      document.removeEventListener('visibilitychange', onVisibility);
  }

  private bindResizeWatcher(): void {
    this.resizeObserver?.disconnect();
    this.resizeObserver = null;
    if (typeof ResizeObserver === 'undefined' || !this.canvas) {
      return;
    }
    try {
      this.resizeObserver = new ResizeObserver(() => {
        if (!this.mounted) return;
        this.syncDprAndSize();
        if (!this.isHidden()) {
          this.renderFrame();
        }
      });
      this.resizeObserver.observe(this.canvas);
    } catch {
      this.resizeObserver = null;
    }
  }

  private stepSprings(dtSec: number): void {
    const advance = (s: SpringState): void => {
      const next = stepCriticallyDampedSpring(s.value, s.velocity, s.target, SPRING_OMEGA, dtSec);
      s.value = next.value;
      s.velocity = next.velocity;
    };
    advance(this.bocpdSpring);
    advance(this.aciSpring);
    advance(this.vramRatioSpring);
    advance(this.vramTempSpring);
    advance(this.z3MsSpring);
    advance(this.rttSpring);
    for (let i = 0; i < this.waveformSprings.length; i++) {
      advance(this.waveformSprings[i]!);
    }
  }

  private stepAndRender(_nowMs: number, dtSec: number): void {
    this.phaseSec = (this.phaseSec + dtSec) % 3600;
    this.stepSprings(dtSec);
    // Zero GPU contention when hidden in background tab
    if (this.isHidden()) {
      return;
    }
    this.renderFrame();
  }

  private renderFrame(): void {
    const ctx = this.ctx;
    const palette = this.palette;
    if (!ctx || !palette) return;

    const dpr = this.dpr;
    const snap = (v: number): number => alignSubpixel(v, dpr);
    const px = 1 / dpr;
    const w = this.cssWidth;
    const h = this.cssHeight;

    ctx.clearRect(0, 0, w, h);
    ctx.fillStyle = palette.canvasBg;
    ctx.fillRect(0, 0, w, h);

    // Off-center eccentric obsidian tourbillon well (shifted toward left-golden ratio 0.38w)
    const minDim = Math.max(48, Math.min(w * 0.62, h * 0.86));
    const outerR = Math.max(20, minDim * 0.46);
    const cx = snap(Math.min(w - outerR - 8, Math.max(outerR + 8, w * 0.38)));
    const cy = snap(h * 0.5);

    // Obsidian sunken well & concentric chapter rings
    ctx.fillStyle = palette.obsidianWellBg;
    ctx.beginPath();
    ctx.arc(cx, cy, snap(outerR), 0, Math.PI * 2);
    ctx.fill();

    const rings: ReadonlyArray<{ ratio: number; color: string }> = [
      { ratio: 1.0, color: palette.hairlineShadow },
      { ratio: 0.94, color: palette.hairlineLight },
      { ratio: 0.74, color: palette.inkDeboss },
      { ratio: 0.42, color: palette.inkGraphite },
    ];
    ctx.lineWidth = px;
    for (const ring of rings) {
      ctx.strokeStyle = ring.color;
      ctx.beginPath();
      ctx.arc(cx, cy, snap(outerR * ring.ratio), 0, Math.PI * 2);
      ctx.stroke();
    }

    // 60 radial Z3 & horology chapter graduations (strict subpixel physical-center snapped)
    const z3Status = this.telemetry.z3LastStatus;
    const z3DeflectIdx = Math.min(59, Math.max(0, Math.round(this.z3MsSpring.value * 0.6) % 60));
    for (let i = 0; i < 60; i++) {
      const angle = (i / 60) * Math.PI * 2 - Math.PI / 2;
      const isMajor = i % 5 === 0;
      const innerTickR = outerR * (isMajor ? 0.82 : 0.87);
      const outerTickR = outerR * 0.93;
      const x0 = snap(cx + Math.cos(angle) * innerTickR);
      const y0 = snap(cy + Math.sin(angle) * innerTickR);
      const x1 = snap(cx + Math.cos(angle) * outerTickR);
      const y1 = snap(cy + Math.sin(angle) * outerTickR);

      ctx.strokeStyle =
        i === z3DeflectIdx && z3Status === 'unsat'
          ? palette.vermilion
          : isMajor
            ? palette.inkGraphite
            : palette.inkDeboss;
      ctx.lineWidth = px;
      ctx.beginPath();
      ctx.moveTo(x0, y0);
      ctx.lineTo(x1, y1);
      ctx.stroke();
    }

    // 28,800 vph (4 Hz oscillation = 8 beats/sec) restrained micro-balance wheel & 60s carriage
    const carriageAngle = (this.phaseSec / 60) * Math.PI * 2;
    const balanceSwing = 0.28 * Math.sin(2 * Math.PI * BALANCE_OSC_HZ * this.phaseSec);
    const wheelAngle = carriageAngle + balanceSwing;
    const balanceR = outerR * 0.36;

    ctx.strokeStyle = palette.theme === 'alabaster' ? palette.hairlineLight : palette.inkPrimary;
    ctx.lineWidth = px;
    for (let arm = 0; arm < 3; arm++) {
      const a = wheelAngle + (arm * Math.PI * 2) / 3;
      const ax0 = snap(cx + Math.cos(a) * (outerR * 0.08));
      const ay0 = snap(cy + Math.sin(a) * (outerR * 0.08));
      const ax1 = snap(cx + Math.cos(a) * balanceR);
      const ay1 = snap(cy + Math.sin(a) * balanceR);
      ctx.beginPath();
      ctx.moveTo(ax0, ay0);
      ctx.lineTo(ax1, ay1);
      ctx.stroke();
    }

    // Center escapement jewel (vermilion strictly micro-sized < 0.5% area)
    ctx.fillStyle =
      this.bocpdSpring.value >= this.aciSpring.value || z3Status === 'unsat'
        ? palette.vermilion
        : palette.inkGraphite;
    ctx.beginPath();
    ctx.arc(cx, cy, snap(Math.max(1.5, outerR * 0.045)), 0, Math.PI * 2);
    ctx.fill();

    // BOCPD changepoint pulse curve + ACI threshold vernier cursor (right instrument bridge)
    const rightX0 = snap(Math.min(w - 12, cx + outerR + 12));
    const rightW = Math.max(36, w - rightX0 - 8);
    const waveTop = snap(cy - outerR * 0.82);
    const waveH = Math.max(20, outerR * 0.62);

    if (w - (cx + outerR) >= 44) {
      // ACI threshold cursor line
      const aciY = snap(waveTop + (1 - clamp01(this.aciSpring.value)) * waveH);
      ctx.strokeStyle =
        this.bocpdSpring.value >= this.aciSpring.value ? palette.vermilion : palette.inkDeboss;
      ctx.lineWidth = px;
      ctx.beginPath();
      ctx.moveTo(rightX0, aciY);
      ctx.lineTo(snap(rightX0 + rightW), aciY);
      ctx.stroke();

      // BOCPD spring-interpolated pulse curve
      ctx.strokeStyle = palette.inkPrimary;
      ctx.lineWidth = px;
      ctx.beginPath();
      for (let i = 0; i < BOCPD_SLOTS; i++) {
        const vx = snap(rightX0 + (i / (BOCPD_SLOTS - 1)) * rightW);
        const vy = snap(waveTop + (1 - clamp01(this.waveformSprings[i]!.value)) * waveH);
        if (i === 0) ctx.moveTo(vx, vy);
        else ctx.lineTo(vx, vy);
      }
      ctx.stroke();

      // NVML VRAM block micro-matrix (2 rows x 8 cols = 16 blocks)
      const matrixTop = snap(waveTop + waveH + 8);
      const cols = 8;
      const rows = VRAM_CELLS / cols;
      const gap = 2;
      const cellW = Math.max(3, Math.floor((rightW - gap * (cols - 1)) / cols));
      const cellH = 4;
      const activeCells = Math.round(clamp01(this.vramRatioSpring.value) * VRAM_CELLS);
      const pinnedCount = Math.min(VRAM_CELLS, this.telemetry.vramPinnedHotSet.length);

      for (let idx = 0; idx < VRAM_CELLS; idx++) {
        const r = Math.floor(idx / cols);
        const c = idx % cols;
        const bx = snap(rightX0 + c * (cellW + gap));
        const by = snap(matrixTop + r * (cellH + gap));
        const isPinned = idx < pinnedCount;
        const isUsed = idx < activeCells;

        ctx.fillStyle = isPinned
          ? palette.inkPrimary
          : isUsed
            ? palette.inkGraphite
            : palette.obsidianWellBg;
        ctx.fillRect(bx, by, cellW, cellH);
        ctx.strokeStyle = palette.inkDeboss;
        ctx.lineWidth = px;
        ctx.strokeRect(bx, by, cellW, cellH);
      }

      // Micro-engraved Edition B formula + 64-bit Merkle root stream
      if (typeof ctx.fillText === 'function') {
        ctx.textBaseline = 'alphabetic';
        ctx.font = '500 8px ui-monospace, SFMono-Regular, Menlo, monospace';
        ctx.fillStyle = palette.inkDeboss;
        ctx.fillText(GNOMON_HALLMARKS.formulaUnicode, rightX0, snap(matrixTop + rows * (cellH + gap) + 11), rightW);

        const merkle64 = (this.telemetry.merkleRoot || '0'.repeat(16)).slice(0, 16).toUpperCase();
        const statusLine = `M:${merkle64} · W#${this.telemetry.walSeq} · ${Math.round(this.vramTempSpring.value)}°C`;
        ctx.fillStyle = palette.inkGraphite;
        ctx.fillText(statusLine, rightX0, snap(matrixTop + rows * (cellH + gap) + 22));
      }
    } else if (typeof ctx.fillText === 'function') {
      // Compact dial mode: inscribe Edition B formula & 64-bit Merkle directly on inner dial bridge
      ctx.textBaseline = 'middle';
      ctx.font = '500 7px ui-monospace, SFMono-Regular, Menlo, monospace';
      ctx.fillStyle = palette.inkDeboss;
      ctx.fillText(GNOMON_HALLMARKS.formulaUnicode.slice(0, 26), snap(cx - outerR * 0.62), snap(cy + outerR * 0.56));
      const merkle64 = (this.telemetry.merkleRoot || '0'.repeat(16)).slice(0, 16).toUpperCase();
      ctx.fillStyle = palette.inkGraphite;
      ctx.fillText(merkle64, snap(cx - outerR * 0.48), snap(cy - outerR * 0.56));
    }
  }
}

export function createTourbillonEngine(): ITourbillonEngine {
  return new TourbillonEngine();
}
