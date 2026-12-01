import type { GnomonEngineBundle } from '../contracts/gnomon';
import { createGnomonStore, GnomonStore, type GnomonStoreHooks } from '../store/gnomonStore';
import { CausalLayoutEngine, createCausalLayoutEngine } from './causalLayoutEngine';
import { createHorologyAudioEngine, HorologyAudioEngine } from './horologyAudioEngine';
import { createTourbillonEngine, TourbillonEngine } from './tourbillonEngine';
import { createVirtualDiffEngine, VirtualDiffEngine } from './virtualDiffEngine';
import { createWalFisheyeEngine, WalFisheyeEngine } from './walFisheyeEngine';

export interface GnomonBundleOptions {
  readonly getAuthToken?: () => string;
}

export function createGnomonEngineBundle(options: GnomonBundleOptions = {}): GnomonEngineBundle {
  const tourbillon = createTourbillonEngine();
  const audio = createHorologyAudioEngine();
  const causalLayout = createCausalLayoutEngine();
  const walFisheye = createWalFisheyeEngine();
  const virtualDiff = createVirtualDiffEngine();

  const hooks: GnomonStoreHooks = {
    onTelemetryUpdate: (telemetry) => {
      tourbillon.updateTelemetry(telemetry);
    },
    onMutedChange: (muted) => {
      audio.setMuted(muted);
    },
    onSound: (event) => {
      audio.play(event);
    },
    getAuthToken: options.getAuthToken,
  };

  const store = createGnomonStore(hooks);
  audio.setMuted(store.getState().muted);
  tourbillon.updateTelemetry(store.getState().telemetry);

  return {
    tourbillon,
    audio,
    causalLayout,
    walFisheye,
    virtualDiff,
    store,
  };
}

export {
  CausalLayoutEngine,
  createCausalLayoutEngine,
  createGnomonStore,
  createHorologyAudioEngine,
  createTourbillonEngine,
  createVirtualDiffEngine,
  createWalFisheyeEngine,
  GnomonStore,
  HorologyAudioEngine,
  TourbillonEngine,
  VirtualDiffEngine,
  WalFisheyeEngine,
};
