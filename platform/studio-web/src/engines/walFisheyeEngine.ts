import type {
  IWalFisheyeEngine,
  WalFisheyeTick,
  WalStepRecord,
} from '../contracts/gnomon';

const MAX_MAGNIFICATION = 2.8;
const DISTORTION_GAIN = MAX_MAGNIFICATION - 1.0; // 1.8 -> peak derivative d + 1 = 2.8x

/**
 * 1D Sarkar-Brown continuous fisheye coordinate warp on [0, 1].
 * Strictly bijective & C1-smooth: F(0) = 0, F(uFocus) = uFocus, F(1) = 1, F'(uFocus) = 2.8.
 * Guarantees magnified local spacing near uFocus while strictly preventing edge overflow.
 */
export function warpNormalizedFisheye(u: number, uFocus: number, d = DISTORTION_GAIN): number {
  const cu = u <= 0 ? 0 : u >= 1 ? 1 : u;
  const cf = uFocus <= 0 ? 0 : uFocus >= 1 ? 1 : uFocus;

  if (d <= 0 || Math.abs(cu - cf) < 1e-12) {
    return cu;
  }

  if (cu < cf) {
    // cf > 0 guaranteed since cu >= 0 and cu < cf
    const delta = (cu - cf) / cf; // in [-1, 0)
    return cf * (1 + ((d + 1) * delta) / (1 - d * delta));
  }

  // cu > cf => cf < 1 guaranteed since cu <= 1
  const delta = (cu - cf) / (1 - cf); // in (0, 1]
  return cf + (1 - cf) * (((d + 1) * delta) / (1 + d * delta));
}

function baseTickHeight(step: WalStepRecord, index: number): number {
  if (step.egressFailover) return 7;
  if (step.replayedFromWal) return 6;
  if (index % 5 === 0) return 5.5;
  return 3.5;
}

export class WalFisheyeEngine implements IWalFisheyeEngine {
  readonly computeTicks = (
    steps: readonly WalStepRecord[],
    widthPx: number,
    hoverX: number | null
  ): {
    ticks: readonly WalFisheyeTick[];
    focusedStep: WalStepRecord | null;
  } => {
    const n = steps.length;
    if (n === 0 || !Number.isFinite(widthPx) || widthPx <= 0) {
      return { ticks: [], focusedStep: null };
    }

    // Reserve a safe 2px edge inset (when width >= 8px) so 2px stroke ticks never bleed past [0, widthPx]
    const edgeInset = widthPx >= 8 ? Math.min(4, Math.max(1, widthPx * 0.01)) : 0;
    const minX = edgeInset;
    const maxX = Math.max(minX, widthPx - edgeInset);
    const span = maxX - minX;

    const hasHover = hoverX !== null && Number.isFinite(hoverX);

    if (n === 1) {
      const only = steps[0]!;
      const centerX = widthPx * 0.5;
      if (!hasHover) {
        const h0 = baseTickHeight(only, 0);
        return {
          ticks: [{ step: only, x: centerX, scale: 1, heightPx: h0, isFocused: false }],
          focusedStep: null,
        };
      }
      const sigma = Math.max(24, widthPx * 0.12);
      const clampedHover = Math.max(0, Math.min(widthPx, hoverX!));
      const dist = centerX - clampedHover;
      const bell = Math.exp(-(dist * dist) / (2 * sigma * sigma));
      const scale = Math.min(MAX_MAGNIFICATION, 1 + DISTORTION_GAIN * bell);
      const baseH = baseTickHeight(only, 0);
      return {
        ticks: [
          {
            step: only,
            x: centerX,
            scale,
            heightPx: baseH * scale,
            isFocused: true,
          },
        ],
        focusedStep: only,
      };
    }

    if (!hasHover || span <= 0) {
      const ticks: WalFisheyeTick[] = new Array(n);
      for (let i = 0; i < n; i++) {
        const step = steps[i]!;
        const u = i / (n - 1);
        const h0 = baseTickHeight(step, i);
        ticks[i] = {
          step,
          x: minX + u * span,
          scale: 1,
          heightPx: h0,
          isFocused: false,
        };
      }
      return { ticks, focusedStep: null };
    }

    const clampedHover = Math.max(minX, Math.min(maxX, hoverX!));
    const uFocus = (clampedHover - minX) / span;

    // Adaptive Gaussian bell width: covers ~3-6 neighboring ticks smoothly while bounded in px
    const avgGapPx = span / (n - 1);
    const sigma = Math.max(20, Math.min(96, Math.max(span * 0.08, avgGapPx * 2.4)));
    const twoSigmaSq = 2 * sigma * sigma;

    let closestIdx = 0;
    let closestDist = Infinity;
    for (let i = 0; i < n; i++) {
      const baseX = minX + (i / (n - 1)) * span;
      const d = Math.abs(baseX - clampedHover);
      if (d < closestDist) {
        closestDist = d;
        closestIdx = i;
      }
    }

    const ticks: WalFisheyeTick[] = new Array(n);
    for (let i = 0; i < n; i++) {
      const step = steps[i]!;
      const u = i / (n - 1);
      const baseX = minX + u * span;
      const warpedU = warpNormalizedFisheye(u, uFocus, DISTORTION_GAIN);
      const warpedX = Math.max(0, Math.min(widthPx, minX + warpedU * span));

      const dx = baseX - clampedHover;
      const bell = Math.exp(-(dx * dx) / twoSigmaSq);
      const scale = Math.min(MAX_MAGNIFICATION, Math.max(1, 1 + DISTORTION_GAIN * bell));
      const baseH = baseTickHeight(step, i);

      ticks[i] = {
        step,
        x: warpedX,
        scale,
        heightPx: baseH * scale,
        isFocused: i === closestIdx,
      };
    }

    return {
      ticks,
      focusedStep: steps[closestIdx] ?? null,
    };
  };
}

export function createWalFisheyeEngine(): IWalFisheyeEngine {
  return new WalFisheyeEngine();
}
