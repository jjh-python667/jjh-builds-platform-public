import type { HorologySoundEvent, IHorologyAudioEngine } from '../contracts/gnomon';

interface VoiceSpec {
  readonly wave: OscillatorType;
  readonly f0: number;
  readonly f1: number;
  readonly filter: BiquadFilterType;
  readonly cutoff: number;
  readonly q: number;
  readonly gain: number;
  readonly durSec: number;
  readonly ratio?: number;
}

const VOICES: Readonly<Record<HorologySoundEvent, VoiceSpec>> = {
  detent: { wave: 'triangle', f0: 2650, f1: 920, filter: 'bandpass', cutoff: 1950, q: 4.2, gain: 0.045, durSec: 0.011 },
  z3_ratchet: { wave: 'sawtooth', f0: 3400, f1: 1680, filter: 'highpass', cutoff: 2200, q: 3.6, gain: 0.038, durSec: 0.014, ratio: 1.5 },
  shutter_lock: { wave: 'triangle', f0: 1480, f1: 310, filter: 'lowpass', cutoff: 1350, q: 2.4, gain: 0.065, durSec: 0.018, ratio: 0.5 },
  reject_409: { wave: 'square', f0: 680, f1: 260, filter: 'bandpass', cutoff: 760, q: 5.0, gain: 0.052, durSec: 0.018, ratio: 1.414 },
  shutter_ratchet: { wave: 'triangle', f0: 1550, f1: 860, filter: 'bandpass', cutoff: 1600, q: 3.7, gain: 0.018, durSec: 0.010 },
  shutter_return: { wave: 'sine', f0: 1280, f1: 390, filter: 'lowpass', cutoff: 1150, q: 1.6, gain: 0.022, durSec: 0.016 },
  iris_shift: { wave: 'sine', f0: 1850, f1: 2750, filter: 'bandpass', cutoff: 2300, q: 3.1, gain: 0.034, durSec: 0.015 },
};

type AudioCtor = new () => AudioContext;
export class HorologyAudioEngine implements IHorologyAudioEngine {
  private ctx: AudioContext | null = null;
  private muted = false;
  private unlocked = false;
  readonly isMuted = (): boolean => this.muted;
  readonly setMuted = (muted: boolean): void => { this.muted = Boolean(muted); };

  readonly unlock = (): void => {
    try {
      const g = globalThis as unknown as { AudioContext?: AudioCtor; webkitAudioContext?: AudioCtor };
      const Ctor = g.AudioContext ?? g.webkitAudioContext;
      if (!Ctor) return;
      if (!this.ctx) this.ctx = new Ctor();
      if (this.ctx.state === 'suspended' && typeof this.ctx.resume === 'function') {
        void Promise.resolve(this.ctx.resume()).catch(() => {});
      }
      this.unlocked = true;
    } catch { this.ctx = null; }
  };

  readonly play = (event: HorologySoundEvent, tooth = 0): void => {
    if (this.muted || !this.unlocked || !this.ctx || this.ctx.state === 'closed') return;
    const spec = VOICES[event];
    if (!spec) return;
    const index = Number.isInteger(tooth) ? Math.min(3, Math.max(0, tooth)) : 0;
    const pitch = event === 'shutter_ratchet' ? 1 + 0.055 * index : 1;
    try {
      const t0 = Math.max(0, this.ctx.currentTime || 0);
      const tEnd = t0 + Math.min(0.019, spec.durSec);
      const biquad = this.ctx.createBiquadFilter();
      biquad.type = spec.filter;
      biquad.frequency.setValueAtTime(spec.cutoff * pitch, t0);
      biquad.Q.setValueAtTime(spec.q, t0);
      const env = this.ctx.createGain();
      env.gain.setValueAtTime(0.0001, t0);
      env.gain.linearRampToValueAtTime(spec.gain, t0 + 0.0012);
      env.gain.exponentialRampToValueAtTime(0.0001, tEnd);
      biquad.connect(env);
      env.connect(this.ctx.destination);
      for (const mul of spec.ratio ? [1, spec.ratio] : [1]) {
        const osc = this.ctx.createOscillator();
        osc.type = spec.wave;
        osc.frequency.setValueAtTime(spec.f0 * mul * pitch, t0);
        osc.frequency.exponentialRampToValueAtTime(Math.max(40, spec.f1 * mul * pitch), tEnd);
        osc.connect(biquad);
        osc.start(t0);
        osc.stop(tEnd);
      }
    } catch { /* Silent degradation without audio device */ }
  };
}
export function createHorologyAudioEngine(): IHorologyAudioEngine {
  return new HorologyAudioEngine();
}
