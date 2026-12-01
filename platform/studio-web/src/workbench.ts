import { createContext, useContext } from "react";
import type { Engine } from "./types";

export const presets = {
  developer: "开发助手",
  planner: "架构拆解",
  reviewer: "犀利审稿",
  editor: "精简润色",
} as const;

export type Preset = keyof typeof presets | "";

export type DiffHunk = {
  op: string;
  old_start: number;
  old_end: number;
  new_start: number;
  new_end: number;
  removed: string[];
  added: string[];
};

export type ArtifactVersion = {
  version: number;
  document: string;
  summary: string;
  created_at?: string;
};

export type SourceRef = {
  kind: "turn" | "canvas" | "memory" | "handoff";
  id: string;
  revision?: number;
};

export type ProvenanceMeta = {
  privacy?: "standard" | "local_only";
  sourceRefs?: SourceRef[];
};

export type Artifact = {
  id: string;
  docId?: string;
  privacy?: "standard" | "local_only";
  sourceRefs?: SourceRef[];
  title: string;
  text: string;
  format: "markdown" | "code" | "json";
  language?: string;
  versions?: ArtifactVersion[];
  activeVersion?: number;
  lastDiff?: {
    summary: string;
    hunks: DiffHunk[];
    changedStart: number;
    changedEnd: number;
    stamp: number;
  };
};

export type RelaySeed = {
  key: number;
  target: Engine;
  requirement: string;
  privacy?: "standard" | "local_only";
  sourceRefs?: SourceRef[];
};

export type StudioControls = {
  agentId: string;
  selectAgent: (id: string) => void;
  preset: Preset;
  selectPreset: (preset: Preset) => void;
  conversation: number;
  newConversation: () => void;
  allowCloud: boolean;
  setAllowCloud: (enabled: boolean) => void;
  busy: boolean;
  setBusy: (busy: boolean) => void;
  openArtifact: (artifact?: Artifact) => void;
  updateArtifact: (updater: (prev: Artifact | undefined) => Artifact | undefined) => void;
  openOps: () => void;
  prepareRelay: (target: Engine, input?: string, provenance?: ProvenanceMeta) => void;
  relaySeed?: RelaySeed;
  clearRelaySeed: () => void;
};

export const StudioContext = createContext<StudioControls | null>(null);

export function useStudio() {
  const controls = useContext(StudioContext);
  if (!controls) throw new Error("Studio controls are required");
  return controls;
}
