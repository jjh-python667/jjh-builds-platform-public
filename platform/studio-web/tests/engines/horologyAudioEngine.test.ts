import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { HorologySoundEvent } from '../../src/contracts/gnomon';
import { createHorologyAudioEngine } from '../../src/engines/horologyAudioEngine';

const ALL_EVENTS: readonly HorologySoundEvent[] = [
  'detent',
  'z3_ratchet',
  'shutter_lock',
  'reject_409',
  'iris_shift',
  'shutter_ratchet',
  'shutter_return',
];

describe('HorologyAudioEngine', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('keeps source strictly under 80 lines with zero external audio file references', () => {
    const filePath = resolve(__dirname, '../../src/engines/horologyAudioEngine.ts');
    const source = readFileSync(filePath, 'utf8');
    const lineCount = source.trimEnd().split(/\r?\n/).length;
    expect(lineCount).toBeLessThan(80);
    expect(source).not.toMatch(/\.(mp3|wav|ogg|aac|flac)\b/i);
  });

  it('obeys browser first-gesture unlock discipline and synthesizes all seven damped voices in < 20ms', () => {
    const scheduledStops: Array<{ start: number; stop: number; wave: string }> = [];
    const frequencies: number[] = [];
    let constructedCount = 0;
    let resumeCalled = 0;

    class MockAudioContext {
      state: AudioContextState = 'suspended';
      currentTime = 10.0;
      destination = {};

      constructor() {
        constructedCount++;
      }

      resume(): Promise<void> {
        resumeCalled++;
        this.state = 'running';
        return Promise.resolve();
      }

      createBiquadFilter() {
        return {
          type: 'bandpass',
          frequency: { setValueAtTime: vi.fn() },
          Q: { setValueAtTime: vi.fn() },
          connect: vi.fn(),
        };
      }

      createGain() {
        return {
          gain: {
            setValueAtTime: vi.fn(),
            linearRampToValueAtTime: vi.fn(),
            exponentialRampToValueAtTime: vi.fn(),
          },
          connect: vi.fn(),
        };
      }

      createOscillator() {
        let startAt = 0;
        const osc = {
          type: 'sine',
          frequency: {
            setValueAtTime: (hz: number) => frequencies.push(hz),
            exponentialRampToValueAtTime: vi.fn(),
          },
          connect: vi.fn(),
          start: (t: number) => {
            startAt = t;
          },
          stop: (t: number) => {
            scheduledStops.push({ start: startAt, stop: t, wave: osc.type });
          },
        };
        return osc;
      }
    }

    vi.stubGlobal('AudioContext', MockAudioContext);

    const engine = createHorologyAudioEngine();

    // Playing before first user gesture unlock must NOT instantiate AudioContext
    for (const evt of ALL_EVENTS) {
      engine.play(evt);
    }
    expect(constructedCount).toBe(0);
    expect(scheduledStops).toHaveLength(0);

    // Unlock via user gesture
    engine.unlock();
    expect(constructedCount).toBe(1);
    expect(resumeCalled).toBe(1);

    // Synthesize all seven events and verify each voice duration < 20ms
    for (const evt of ALL_EVENTS) {
      const before = scheduledStops.length;
      engine.play(evt);
      expect(scheduledStops.length).toBeGreaterThan(before);
    }

    for (const item of scheduledStops) {
      const durationMs = (item.stop - item.start) * 1000;
      expect(durationMs).toBeGreaterThan(0);
      expect(durationMs).toBeLessThan(20);
    }

    const start = frequencies.length;
    [0, 1, 2, 3, 99, -1, Number.NaN].forEach((tooth) => engine.play("shutter_ratchet", tooth));
    const teeth = frequencies.slice(start);
    expect(teeth.slice(0, 4)).toEqual([...teeth.slice(0, 4)].sort((a, b) => a - b));
    expect(new Set(teeth.slice(0, 4)).size).toBe(4);
    expect(teeth[4]).toBe(teeth[3]);
    expect(teeth.slice(5)).toEqual([teeth[0], teeth[0]]);
    engine.play("shutter_return");
    expect(scheduledStops.at(-1)?.wave).toBe("sine");

    // Mute suppresses output cleanly
    const countBeforeMute = scheduledStops.length;
    engine.setMuted(true);
    expect(engine.isMuted()).toBe(true);
    engine.play('shutter_lock');
    expect(scheduledStops.length).toBe(countBeforeMute);
  });

  it('degrades silently without throwing when audio hardware or Web Audio API is absent or broken', () => {
    vi.stubGlobal('AudioContext', undefined);
    const noAudioEngine = createHorologyAudioEngine();
    expect(() => {
      noAudioEngine.unlock();
      for (const evt of ALL_EVENTS) {
        noAudioEngine.play(evt);
      }
    }).not.toThrow();

    // Broken hardware throwing on constructor / oscillator creation
    vi.stubGlobal(
      'AudioContext',
      class BrokenAudio {
        state = 'running';
        currentTime = 0;
        createBiquadFilter() {
          throw new Error('Device unavailable');
        }
      }
    );
    const brokenEngine = createHorologyAudioEngine();
    expect(() => {
      brokenEngine.unlock();
      brokenEngine.play('reject_409');
    }).not.toThrow();
  });
});
