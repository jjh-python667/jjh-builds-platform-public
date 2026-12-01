export type GnomonTheme = 'alabaster' | 'obsidian';
export type LayoutMode = 'foundry_split' | 'command_folio';
export type SovereigntyMode = 'cloud' | 'local_only';
export type ShadowBranchKind =
  | 'minimal_surgical'
  | 'architectural_fix'
  | 'safe_replan_or_reject';

export const GNOMON_HALLMARKS = {
  systemCode: 'APEX // GNOMON · CAL.01',
  operatorAlias: '工匠',
  edgeInscription: 'APEX // GNOMON · CAL.01 — CRAFTED FOR 工匠',
  commitStampLabel: '工匠 · 落锁',
  motto: '命运会反复出题，直到你给出新的答案。',
  formulaLatex: "\\mathbf{T}' = \\mathbf{T}\\cdot \\exp\\!\\left(-\\frac{i\\hbar}{E\\tau}\\cdot\\frac{\\Delta S}{k_B}\\right)",
  formulaUnicode: "T' = T · exp(−(iħ / Eτ) · (ΔS / k_B))",
  apcaTargets: {
    primaryInkMinLc: 92,
    graphiteInkRangeLc: [58, 62] as const,
    blindDebossRangeLc: [22, 25] as const,
    loupeSharpenedAlpha: 0.82,
    loupeRadiusPx: 140,
    maxVermilionAreaRatio: 0.05,
  },
  motion: {
    shutterHoldMs: 350,
    irisTransitionMs: 260,
    idleSleepDelayMs: 15_000,
    activeFps: 60,
    sleepFps: 10,
  },
} as const;

export interface GnomonPaletteSnapshot {
  theme: GnomonTheme;
  canvasBg: string;
  obsidianWellBg: string;
  inkPrimary: string;
  inkGraphite: string;
  inkDeboss: string;
  vermilion: string;
  hairlineLight: string;
  hairlineShadow: string;
}

export interface EgressTelemetry {
  activeEndpoint: 'primary_proxy' | 'backup_clash' | 'local_ollama';
  rttMs: number;
  transportFaultFrozen: boolean;
  lastFailoverMs: number | null;
  lastFailoverAtIso: string | null;
}

export interface TourbillonTelemetry {
  releaseId: string;
  leaseGeneration: number;
  sovereignty: SovereigntyMode;
  activeModel: string;
  bocpdChangeProb: number;
  bocpdHistory: readonly number[];
  aciThreshold: number;
  vramUsedMb: number;
  vramTotalMb: number;
  vramTempC: number;
  vramPinnedHotSet: readonly string[];
  z3P95Ms: number;
  z3LastStatus: 'sat' | 'unsat' | 'idle';
  merkleRoot: string;
  walSeq: number;
  isTaskActive: boolean;
  egress: EgressTelemetry;
}

export interface WalStepRecord {
  seq: number;
  idempotencyKey: string | null;
  recordId?: string;
  traceId?: string;
  merkleRoot?: string;
  label: string;
  durationMs: number;
  replayedFromWal: boolean;
  egressFailover: boolean;
  exitCode: number | null;
  tokenCost: number;
  timestampIso: string;
  timestampNs?: string;
  snapshotSummary: string;
}

export type CausalStage =
  | 'command'
  | 'egress_gate'
  | 'router'
  | 'z3_proof'
  | 'wasm_sandbox'
  | 'shadow_worktree'
  | 'merkle_ledger';

export interface CausalNode {
  id: string;
  traceId: string;
  spanId: string;
  parentSpanId: string | null;
  stage: CausalStage;
  title: string;
  metric: string;
  status: 'ok' | 'warn' | 'blocked';
  timestampMs: number;
  timestampNs?: string;
  merkleRoot?: string;
}

export interface CausalEdge {
  fromId: string;
  toId: string;
}

export interface DiffLine {
  index: number;
  filePath: string;
  oldLine: number | null;
  newLine: number | null;
  kind: 'context' | 'add' | 'del' | 'hunk';
  content: string;
}

export interface ShadowBranchCandidate {
  kind: ShadowBranchKind;
  title: string;
  summary: string;
  sha256: string;
  revision: string;
  headCommit: string;
  leaseGeneration: number;
  exitCode: number;
  criticVerdict: 'approved' | 'rejected' | 'pending';
  criticNote: string;
  criticQuorum?: { required: boolean; families: readonly string[] };
  selectable?: boolean;
  filesChanged: number;
  additions: number;
  deletions: number;
  diffLines: readonly DiffLine[];
}

export type CommitOutcome =
  | {
      status: 'COMMITTED';
      branch: ShadowBranchKind;
      sha256: string;
      stampText: typeof GNOMON_HALLMARKS.commitStampLabel;
      committedAtIso: string;
    }
  | {
      status: 'REPLANNED';
      branch: ShadowBranchKind;
    }
  | {
      status: 'STALE_409';
      reason: string;
      driftedFields: ReadonlyArray<'revision' | 'head_commit' | 'lease_generation' | 'source_file' | 'state' | 'attempt_id'>;
      expectedRevision: string;
      actualRevision: string;
      expectedHead: string;
      actualHead: string;
    }
  | { status: 'REJECTED_409'; reason: string };

export interface FormalBlockReport {
  id: string;
  engine: 'z3' | 'wasmtime';
  verdict: 'unsat' | 'trapped';
  durationMs: number;
  constraintSummary: string;
  counterexample: Readonly<Record<string, string | number | boolean>>;
  blockedPath: string;
  traceId: string;
}

export interface BitemporalMemoryItem {
  id: string;
  canonicalEntity: string;
  title: string;
  summary: string;
  validFrom: string;
  validTo: string | null;
  supersededBy: string | null;
  transactionFrom?: string;
  transactionTo?: string | null;
}

export interface ITourbillonEngine {
  mount(canvas: HTMLCanvasElement, initialPalette: GnomonPaletteSnapshot): void;
  updatePalette(palette: GnomonPaletteSnapshot): void;
  updateTelemetry(telemetry: TourbillonTelemetry): void;
  notifyInteraction(): void;
  getCurrentFpsMode(): 60 | 10;
  destroy(): void;
}

export type HorologySoundEvent =
  | 'detent'
  | 'z3_ratchet'
  | 'shutter_lock'
  | 'reject_409'
  | 'iris_shift'
  | 'shutter_ratchet'
  | 'shutter_return';

export interface IHorologyAudioEngine {
  play(event: HorologySoundEvent, tooth?: number): void;
  setMuted(muted: boolean): void;
  isMuted(): boolean;
  unlock(): void;
}

export interface OrthogonalTracePath {
  fromId: string;
  toId: string;
  svgPathD: string;
  nodePositions: Readonly<Record<string, { x: number; y: number }>>;
}

export interface ICausalLayoutEngine {
  computeLayout(
    nodes: readonly CausalNode[],
    edges: readonly CausalEdge[],
    width: number,
    height: number
  ): {
    positions: Readonly<Record<string, { x: number; y: number; w: number; h: number }>>;
    paths: readonly { fromId: string; toId: string; d: string }[];
  };
  getUpstreamChain(
    targetNodeId: string,
    nodes: readonly CausalNode[],
    edges: readonly CausalEdge[]
  ): { nodeIds: ReadonlySet<string>; edgeKeys: ReadonlySet<string> };
}

export interface WalFisheyeTick {
  step: WalStepRecord;
  x: number;
  scale: number;
  heightPx: number;
  isFocused: boolean;
}

export interface IWalFisheyeEngine {
  computeTicks(
    steps: readonly WalStepRecord[],
    widthPx: number,
    hoverX: number | null
  ): {
    ticks: readonly WalFisheyeTick[];
    focusedStep: WalStepRecord | null;
  };
}

export interface VirtualDiffSlice {
  totalHeightPx: number;
  offsetTopPx: number;
  visibleLines: readonly DiffLine[];
  startIndex: number;
  endIndex: number;
  minimapMarks: readonly { yRatio: number; kind: 'add' | 'del' }[];
}

export interface IVirtualDiffEngine {
  computeSlice(
    lines: readonly DiffLine[],
    scrollTopPx: number,
    viewportHeightPx: number,
    rowHeightPx: number,
    overscan?: number
  ): VirtualDiffSlice;
}

export interface GnomonTrace {
  causalNodes: readonly CausalNode[];
  causalEdges: readonly CausalEdge[];
}

export interface ChronosFrame extends GnomonTrace {
  step: WalStepRecord;
  previousXray: boolean;
  messages: GnomonAppState["activeSessionMessages"];
  walSteps: readonly WalStepRecord[];
}

export interface MovementReceipt {
  gpu: { source: string; total: number; free: number; temperature: number | null; pinned: string[]; pinned_bytes?: number | null; resident?: string[] | null; name?: string | null } | null;
  preemptions: number | null;
  ood: { passed: number | null; groups: number | null; sprt: string | null; decision: string | null } | null;
  saga: { seq: number; phase: string; timestamp_ns: string }[];
}

export type CommandReceipt = { ttft?: number; rate?: number; traceId: string };
export type CommandOptions = { model?: string; local?: boolean; onReceipt?: (receipt: CommandReceipt) => void };

export interface GnomonAppState {
  theme: GnomonTheme;
  xrayOpen: boolean;
  layoutMode: LayoutMode;
  muted: boolean;
  telemetry: TourbillonTelemetry;
  walSteps: readonly WalStepRecord[];
  walReplaySweepId: number;
  replay?: ChronosFrame;
  traceFocus?: string;
  movement?: MovementReceipt;
  causalNodes: readonly CausalNode[];
  causalEdges: readonly CausalEdge[];
  branches: readonly ShadowBranchCandidate[];
  selectedBranch: ShadowBranchKind | null;
  lastCommitOutcome: CommitOutcome | null;
  formalBlock: FormalBlockReport | null;
  memories: readonly BitemporalMemoryItem[];
  activeSessionMessages: readonly {
    id: string;
    role: 'operator' | 'apex';
    content: string;
    traceId?: string;
    turnId?: string;
    timestampIso: string;
  }[];
  connectionStatus: 'live' | 'auth_required' | 'reconnecting' | 'offline_local';
}

export interface IGnomonStore {
  getState(): GnomonAppState;
  subscribe(listener: () => void): () => void;
  connect(baseUrl?: string): void;
  disconnect(): void;
  setTheme(theme: GnomonTheme): void;
  setXrayOpen(open: boolean): void;
  lockReplay(step: WalStepRecord): void;
  returnToPresent(): void;
  focusTrace(query: string): Promise<boolean>;
  inspectMovement(): Promise<void>;
  setLayoutMode(mode: LayoutMode): void;
  setMuted(muted: boolean): void;
  selectBranch(kind: ShadowBranchKind | null): void;
  toggleLocalOnly(localOnly: boolean): Promise<void>;
  submitCommand(prompt: string, options?: CommandOptions): Promise<void>;
  cancelCommand(): void;
  clearCommandHistory(): void;
  prepareDecisionDeck(taskId: string, request: Record<string, unknown>): Promise<void>;
  commitSelectedBranch(kind: ShadowBranchKind): Promise<CommitOutcome>;
  __injectCourtScenario(
    scenario:
      | 'empty_alabaster'
      | 'zen_active'
      | 'triptych_10k_diff'
      | 'stale_409'
      | 'committed_seal'
      | 'xray_flight_recorder'
      | 'formal_unsat_block'
      | 'stress_50hz_start'
      | 'stress_50hz_stop'
  ): void;
}

export interface GnomonEngineBundle {
  tourbillon: ITourbillonEngine;
  audio: IHorologyAudioEngine;
  causalLayout: ICausalLayoutEngine;
  walFisheye: IWalFisheyeEngine;
  virtualDiff: IVirtualDiffEngine;
  store: IGnomonStore;
}
