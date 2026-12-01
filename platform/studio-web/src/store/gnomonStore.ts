import { walRecordKey } from '../engines/caliper';
import { ApiError, consumeChatStream } from '../api';
import { frameBudget } from '../engines/frameBudget';
import type { CommandOptions } from '../contracts/gnomon';
import {
  GNOMON_HALLMARKS,
  type BitemporalMemoryItem,
  type CausalEdge,
  type CausalNode,
  type CausalStage,
  type CommitOutcome,
  type DiffLine,
  type EgressTelemetry,
  type FormalBlockReport,
  type GnomonAppState,
  type GnomonTheme,
  type GnomonTrace,
  type MovementReceipt,
  type HorologySoundEvent,
  type IGnomonStore,
  type LayoutMode,
  type ShadowBranchCandidate,
  type ShadowBranchKind,
  type SovereigntyMode,
  type TourbillonTelemetry,
  type WalStepRecord,
} from '../contracts/gnomon';

export type CourtScenario = Parameters<IGnomonStore['__injectCourtScenario']>[0];
export type DriftedFenceField =
  | 'revision'
  | 'head_commit'
  | 'lease_generation'
  | 'source_file'
  | 'state'
  | 'attempt_id';

export interface TelemetryFramePatch {
  readonly releaseId?: string;
  readonly leaseGeneration?: number;
  readonly sovereignty?: SovereigntyMode;
  readonly activeModel?: string;
  readonly bocpdChangeProb?: number;
  readonly aciThreshold?: number;
  readonly vramUsedMb?: number;
  readonly vramTotalMb?: number;
  readonly vramTempC?: number;
  readonly vramPinnedHotSet?: readonly string[];
  readonly z3P95Ms?: number;
  readonly z3LastStatus?: 'sat' | 'unsat' | 'idle';
  readonly merkleRoot?: string;
  readonly walSeq?: number;
  readonly isTaskActive?: boolean;
  readonly egress?: Partial<EgressTelemetry>;
}

const BOCPD_HISTORY_MAX = 64;
const RING_BUFFER_CAPACITY = 512;
const BASELINE_RELEASE_ID = '2818dc4aeb4b5a9aec615d06f983385d';
const BASELINE_HEAD_COMMIT = 'c210f20a1c46';
const BRANCH_TITLES: Record<ShadowBranchKind, string> = {
  minimal_surgical: '最小外科修订',
  architectural_fix: '结构级加固',
  safe_replan_or_reject: '安全重拟退路',
};

interface DecisionDeck {
  id: string;
  state: 'preparing' | 'ready' | 'selected' | 'stale';
  fence: {
    revision: number;
    head_commit: string;
    lease_generation: number;
    source_sha256: string;
    attempt_id: string | null;
    state: string;
  };
  options: Array<{
    kind: ShadowBranchKind;
    sha256?: string;
    patch?: string;
    file?: string;
    files?: string[];
    exit_code?: number;
    selectable?: boolean;
    critics?: { required: boolean; families: string[] };
    tests?: { passed: number; executed: number };
  }>;
}

/**
 * Fixed-slot circular buffer for high-frequency (50Hz+) telemetry bursts.
 * Guarantees lossless BOCPD history preservation even if > capacity frames arrive before a single rAF.
 */
export class TelemetryRingBuffer {
  private readonly slots: Array<TelemetryFramePatch | undefined>;
  private head = 0;
  private count = 0;
  private readonly overflowBocpd: number[] = [];

  constructor(capacity = RING_BUFFER_CAPACITY) {
    this.slots = new Array<TelemetryFramePatch | undefined>(Math.max(8, capacity));
  }

  get size(): number {
    return this.count;
  }

  push(patch: TelemetryFramePatch): void {
    const egress = patch.egress;
    const frame = egress ? {
      ...patch,
      egress: Object.fromEntries(Object.entries(egress).filter(([, value]) => value !== undefined)),
    } : patch;
    const cap = this.slots.length;
    if (this.count === cap) {
      // Fold oldest slot losslessly into the next slot so zero telemetry updates are ever dropped
      const oldest = this.slots[this.head]!;
      if (oldest.bocpdChangeProb !== undefined) {
        this.overflowBocpd.push(oldest.bocpdChangeProb);
        if (this.overflowBocpd.length > BOCPD_HISTORY_MAX) {
          this.overflowBocpd.shift();
        }
      }
      const nextIdx = (this.head + 1) % cap;
      const second = this.slots[nextIdx]!;
      this.slots[nextIdx] = {
        ...oldest,
        ...second,
        egress:
          oldest.egress || second.egress
            ? { ...oldest.egress, ...second.egress }
            : undefined,
      };
      this.slots[this.head] = undefined;
      this.head = nextIdx;
      this.count--;
    }

    const tail = (this.head + this.count) % cap;
    this.slots[tail] = frame;
    this.count++;
  }

  drainInto(current: TourbillonTelemetry): TourbillonTelemetry | null {
    if (this.count === 0 && this.overflowBocpd.length === 0) {
      return null;
    }

    const cap = this.slots.length;
    let next: TourbillonTelemetry = current;
    let nextEgress: EgressTelemetry = current.egress;
    const historyBuf = [...current.bocpdHistory, ...this.overflowBocpd];
    this.overflowBocpd.length = 0;

    for (let i = 0; i < this.count; i++) {
      const idx = (this.head + i) % cap;
      const frame = this.slots[idx]!;
      this.slots[idx] = undefined;

      if (frame.bocpdChangeProb !== undefined && Number.isFinite(frame.bocpdChangeProb)) {
        historyBuf.push(Math.max(0, Math.min(1, frame.bocpdChangeProb)));
      }
      if (frame.egress) {
        nextEgress = { ...nextEgress, ...frame.egress };
      }

      next = {
        releaseId: frame.releaseId ?? next.releaseId,
        leaseGeneration: frame.leaseGeneration ?? next.leaseGeneration,
        sovereignty: frame.sovereignty ?? next.sovereignty,
        activeModel: frame.activeModel ?? next.activeModel,
        bocpdChangeProb:
          frame.bocpdChangeProb !== undefined
            ? Math.max(0, Math.min(1, frame.bocpdChangeProb))
            : next.bocpdChangeProb,
        bocpdHistory: next.bocpdHistory,
        aciThreshold:
          frame.aciThreshold !== undefined
            ? Math.max(0, Math.min(1, frame.aciThreshold))
            : next.aciThreshold,
        vramUsedMb: frame.vramUsedMb ?? next.vramUsedMb,
        vramTotalMb: frame.vramTotalMb ?? next.vramTotalMb,
        vramTempC: frame.vramTempC ?? next.vramTempC,
        vramPinnedHotSet: frame.vramPinnedHotSet ?? next.vramPinnedHotSet,
        z3P95Ms: frame.z3P95Ms ?? next.z3P95Ms,
        z3LastStatus: frame.z3LastStatus ?? next.z3LastStatus,
        merkleRoot: frame.merkleRoot ?? next.merkleRoot,
        walSeq: frame.walSeq ?? next.walSeq,
        isTaskActive: frame.isTaskActive ?? next.isTaskActive,
        egress: nextEgress,
      };
    }

    this.head = 0;
    this.count = 0;

    const boundedHistory =
      historyBuf.length > BOCPD_HISTORY_MAX
        ? historyBuf.slice(historyBuf.length - BOCPD_HISTORY_MAX)
        : historyBuf;

    return {
      ...next,
      bocpdHistory: boundedHistory,
    };
  }

  clear(): void {
    this.slots.fill(undefined);
    this.head = 0;
    this.count = 0;
    this.overflowBocpd.length = 0;
  }
}

function deterministicHex64(seed: number): string {
  let h1 = (0x9e3779b9 ^ seed) >>> 0;
  let h2 = (0x85ebca6b ^ (seed * 31 + 7)) >>> 0;
  let out = '';
  for (let i = 0; i < 8; i++) {
    h1 = Math.imul(h1 ^ (h1 >>> 16), 0x7feb352d) >>> 0;
    h2 = Math.imul(h2 ^ (h2 >>> 15), 0x846ca68b) >>> 0;
    out += h1.toString(16).padStart(8, '0') + h2.toString(16).padStart(8, '0');
  }
  return out.slice(0, 64);
}

function randomRunId32(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID().replace(/-/g, '');
  }
  return deterministicHex64(Date.now()).slice(0, 32);
}

const DIFF_FILE_SPECS: ReadonlyArray<{
  readonly path: string;
  readonly lines: ReadonlyArray<string>;
}> = [
  {
    path: 'core/relay_decision_deck.py',
    lines: [
      'fence, source, task_text, forbidden = access()',
      'if asdict(fence) != item["fence"]: raise APIError(409, _STALE)',
      'with inference_priority("shadow"), inference_lock:',
      'receipt = gw.v40.submit_manual_delivery(token, task_id, attempt_id=attempt_id, generation=generation)',
    ],
  },
  {
    path: 'core/shadow_worktree.py',
    lines: [
      'snapshot = DetachedSnapshot.freeze(seed)',
      'files, patch = apply_changes(work, proposal, request.files)',
      'suite_sha = sha256(canonical(receipts)).hexdigest()',
      'bundle.rename(destination)',
    ],
  },
  {
    path: 'core/flight_recorder.py',
    lines: [
      'span = DecisionSpan(trace, token_hex(8), parent, flags, scope, name, time_ns())',
      'fields["duration_ms"] = (perf_counter() - started) * 1000',
      'return db.execute("INSERT INTO decision_spans VALUES(?,?,?,?,?,?,?,?)", params).lastrowid',
      'rows = self.actor.read(lambda db: db.execute(sql, params).fetchall())',
    ],
  },
  {
    path: 'core/vram_governor.py',
    lines: [
      'foreground = [job for job in all_jobs if job.priority == "interactive"]',
      'if active is not None and active.priority != "interactive" and active.preempt():',
      'with decision_span("gpu.admission", nvml=snapshot.source, vram_free_bytes=snapshot.free):',
      'self._switch_at = self.clock() + self.hysteresis',
    ],
  },
  {
    path: 'studio-web/src/store/gnomonStore.ts',
    lines: [
      'const merged = this.ringBuffer.drainInto(this.state.telemetry);',
      'if (!merged) return;',
      'this.commitState({ ...this.state, telemetry: merged });',
      'return parseStale409Response(decoded, candidate);',
    ],
  },
];

/**
 * Generates a realistic 10,000-line multi-file unified diff with valid hunk headers and line numbers.
 */
export function generate10kMultiFileDiff(
  branchKind: ShadowBranchKind,
  totalLines = 10_000
): {
  readonly diffLines: readonly DiffLine[];
  readonly filesChanged: number;
  readonly additions: number;
  readonly deletions: number;
} {
  const count = Math.max(100, totalLines);
  const diffLines: DiffLine[] = new Array<DiffLine>(count);
  const perFile = Math.floor(count / DIFF_FILE_SPECS.length);
  const branchSalt =
    branchKind === 'minimal_surgical' ? 1 : branchKind === 'architectural_fix' ? 2 : 3;

  let additions = 0;
  let deletions = 0;
  let oldCursor = 1;
  let newCursor = 1;
  let currentFileIdx = -1;

  for (let i = 0; i < count; i++) {
    const fileIdx = Math.min(DIFF_FILE_SPECS.length - 1, Math.floor(i / perFile));
    const spec = DIFF_FILE_SPECS[fileIdx]!;
    if (fileIdx !== currentFileIdx) {
      currentFileIdx = fileIdx;
      oldCursor = 10 + branchSalt * 4;
      newCursor = 10 + branchSalt * 4;
    }

    const localIdx = i - fileIdx * perFile;
    if (localIdx % 125 === 0) {
      diffLines[i] = {
        index: i,
        filePath: spec.path,
        oldLine: null,
        newLine: null,
        kind: 'hunk',
        content: `@@ -${oldCursor},64 +${newCursor},68 @@`,
      };
      continue;
    }

    const mod = (i + branchSalt * 7) % 19;
    const snippet = spec.lines[(i + branchSalt) % spec.lines.length]!;
    if (mod === 3 || mod === 11) {
      deletions++;
      diffLines[i] = {
        index: i,
        filePath: spec.path,
        oldLine: oldCursor++,
        newLine: null,
        kind: 'del',
        content: `-  ${snippet}`,
      };
    } else if (mod === 4 || mod === 12 || mod === 15) {
      additions++;
      diffLines[i] = {
        index: i,
        filePath: spec.path,
        oldLine: null,
        newLine: newCursor++,
        kind: 'add',
        content: `+  ${snippet} // [${branchKind}#${i}]`,
      };
    } else {
      diffLines[i] = {
        index: i,
        filePath: spec.path,
        oldLine: oldCursor++,
        newLine: newCursor++,
        kind: 'context',
        content: `   ${snippet}`,
      };
    }
  }

  return {
    diffLines,
    filesChanged: DIFF_FILE_SPECS.length,
    additions,
    deletions,
  };
}

let cachedTriptychBranches: readonly ShadowBranchCandidate[] | null = null;

function getCourtTriptychBranches(): readonly ShadowBranchCandidate[] {
  if (cachedTriptychBranches) return cachedTriptychBranches;

  const surgical = generate10kMultiFileDiff('minimal_surgical', 10_000);
  const architectural = generate10kMultiFileDiff('architectural_fix', 10_000);
  const replan = generate10kMultiFileDiff('safe_replan_or_reject', 10_000);

  cachedTriptychBranches = [
    {
      kind: 'minimal_surgical',
      title: '最小外科修订 · Minimal Surgical',
      summary: '仅收敛单点围栏校验与 AST 等价区间，零公共签名扩散。',
      sha256: deterministicHex64(101),
      revision: 'r35',
      headCommit: BASELINE_HEAD_COMMIT,
      leaseGeneration: 35,
      exitCode: 0,
      criticVerdict: 'approved',
      criticQuorum: { required: true, families: ['llama', 'qwen'] },
      criticNote: 'Critic Quorum 3/3 通过 · Z3 不变量无漂移',
      filesChanged: surgical.filesChanged,
      additions: surgical.additions,
      deletions: surgical.deletions,
      diffLines: surgical.diffLines,
    },
    {
      kind: 'architectural_fix',
      title: '结构级加固 · Architectural Fix',
      summary: '重构双围栏 CAS 提交路径并补齐跨进程句柄隔离测试向量。',
      sha256: deterministicHex64(202),
      revision: 'r35',
      headCommit: BASELINE_HEAD_COMMIT,
      leaseGeneration: 35,
      exitCode: 0,
      criticVerdict: 'approved',
      criticNote: 'AppContainer 回归套件全绿 · 结构边界清晰',
      filesChanged: architectural.filesChanged,
      additions: architectural.additions,
      deletions: architectural.deletions,
      diffLines: architectural.diffLines,
    },
    {
      kind: 'safe_replan_or_reject',
      title: '安全重拟退路 · Safe Replan',
      summary: '冻结外部副作用，生成 REPLAN.md 审计证据包并保留快照回退点。',
      sha256: deterministicHex64(303),
      revision: 'r35',
      headCommit: BASELINE_HEAD_COMMIT,
      leaseGeneration: 35,
      exitCode: 0,
      criticVerdict: 'pending',
      criticNote: '零代码侵入保护分支 · 可随时重新派单',
      filesChanged: replan.filesChanged,
      additions: replan.additions,
      deletions: replan.deletions,
      diffLines: replan.diffLines,
    },
  ];
  return cachedTriptychBranches;
}

/**
 * Parses unified git patch text from real Phase 3 DecisionDeck options into DiffLine[].
 */
export function parseUnifiedPatchToDiffLines(patchText: string, fallbackFile = 'patch.py'): DiffLine[] {
  if (!patchText.trim()) return [];
  const rawLines = patchText.split(/\r?\n/);
  const result: DiffLine[] = [];
  let currentFile = fallbackFile;
  let oldRemaining = 0;
  let newRemaining = 0;
  let oldLine = 1;
  let newLine = 1;
  let idx = 0;

  for (const raw of rawLines) {
    if (raw.startsWith('diff --git ')) {
      oldRemaining = newRemaining = 0;
      continue;
    }
    const inHunk = oldRemaining > 0 || newRemaining > 0;
    if (!inHunk && (raw.startsWith('+++ b/') || raw.startsWith('--- a/'))) {
      currentFile = raw.slice(6).trim() || currentFile;
      continue;
    }
    const hunkMatch = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@/.exec(raw);
    if (hunkMatch) {
      oldLine = Number(hunkMatch[1]);
      oldRemaining = Number(hunkMatch[2] ?? 1);
      newLine = Number(hunkMatch[3]);
      newRemaining = Number(hunkMatch[4] ?? 1);
      result.push({
        index: idx++,
        filePath: currentFile,
        oldLine: null,
        newLine: null,
        kind: 'hunk',
        content: raw,
      });
      continue;
    }
    if (!inHunk) continue;
    if (raw.startsWith('+')) {
      newRemaining--;
      result.push({
        index: idx++,
        filePath: currentFile,
        oldLine: null,
        newLine: newLine++,
        kind: 'add',
        content: raw,
      });
    } else if (raw.startsWith('-')) {
      oldRemaining--;
      result.push({
        index: idx++,
        filePath: currentFile,
        oldLine: oldLine++,
        newLine: null,
        kind: 'del',
        content: raw,
      });
    } else if (raw.startsWith(' ')) {
      oldRemaining--;
      newRemaining--;
      result.push({
        index: idx++,
        filePath: currentFile,
        oldLine: oldLine++,
        newLine: newLine++,
        kind: 'context',
        content: raw,
      });
    }
  }
  return result;
}

const VALID_DRIFT_FIELDS = new Set<DriftedFenceField>([
  'revision',
  'head_commit',
  'lease_generation',
  'source_file',
  'state',
  'attempt_id',
]);

function asRecord(val: unknown): Record<string, unknown> | null {
  return val !== null && typeof val === 'object' && !Array.isArray(val)
    ? (val as Record<string, unknown>)
    : null;
}

function normalizeRevStr(val: unknown, fallback: string): string {
  if (typeof val === 'number' && Number.isFinite(val)) {
    return fallback.startsWith('r') ? `r${val}` : String(val);
  }
  if (typeof val === 'string' && val.trim().length > 0) {
    return val.trim();
  }
  return fallback;
}

/**
 * Parses HTTP 409 Stale Fence responses from Phase 3/3.5 `/v2` decision delivery & relay endpoints.
 */
export function parseStale409Response(
  payload: unknown,
  candidate: Pick<ShadowBranchCandidate, 'revision' | 'headCommit' | 'leaseGeneration'>,
  actualTaskProbe?: Record<string, unknown> | null
): Extract<CommitOutcome, { status: 'STALE_409' }> {
  const response = asRecord(payload) ?? {};
  const obj = { ...response, ...asRecord(response.detail) };
  const expectedObj = asRecord(obj.expected) ?? asRecord(obj.expected_fence) ?? {};
  const actualObj =
    asRecord(obj.actual) ??
    asRecord(obj.actual_fence) ??
    asRecord(obj.current_fence) ??
    asRecord(obj.fence) ??
    {};
  const probeTask = asRecord(actualTaskProbe?.task) ?? actualTaskProbe ?? {};
  const probeDelivery = asRecord(actualTaskProbe?.delivery) ?? {};

  const errorCode = typeof obj.error === 'string' ? obj.error : 'STUDIO_DECISION_STALE';
  const expectedRevision = normalizeRevStr(
    obj.expectedRevision ?? obj.expected_revision ?? expectedObj.revision,
    candidate.revision
  );

  const actualRevision = normalizeRevStr(
    obj.actualRevision ?? obj.actual_revision ?? actualObj.revision ?? probeTask.revision,
    '—',
  );
  const formattedActualRevision = expectedRevision.startsWith('r') && /^\d+$/.test(actualRevision)
    ? 'r' + actualRevision : actualRevision;

  const expectedHead =
    typeof (obj.expectedHead ?? obj.expected_head ?? expectedObj.head_commit) === 'string'
      ? String(obj.expectedHead ?? obj.expected_head ?? expectedObj.head_commit)
      : candidate.headCommit;

  const rawActualHead =
    obj.actualHead ?? obj.actual_head ?? actualObj.head_commit ?? probeTask.head_commit;
  const actualHead =
    typeof rawActualHead === 'string' && rawActualHead.trim().length > 0
      ? rawActualHead.trim()
      : '—';

  const drifted = new Set<DriftedFenceField>();
  const explicitList = obj.driftedFields ?? obj.drifted_fields;
  if (Array.isArray(explicitList)) {
    for (const item of explicitList) {
      if (typeof item === 'string' && VALID_DRIFT_FIELDS.has(item as DriftedFenceField)) {
        drifted.add(item as DriftedFenceField);
      }
    }
  }

  if ((actualRevision !== '—' && expectedRevision !== formattedActualRevision) || errorCode === 'STUDIO_REVISION_CHANGED') {
    drifted.add('revision');
  }
  if ((actualHead !== '—' && expectedHead !== actualHead) || errorCode === 'STUDIO_DECISION_HEAD_UNAVAILABLE') {
    drifted.add('head_commit');
  }

  const actualLeaseGen =
    actualObj.lease_generation ?? obj.actual_lease_generation ?? probeDelivery.generation;
  if (
    (typeof actualLeaseGen === 'number' && actualLeaseGen !== candidate.leaseGeneration) ||
    errorCode === 'AUTONOMY_STEP_LEASE_CONFLICT'
  ) {
    drifted.add('lease_generation');
  }

  const expectedSourceSha = expectedObj.source_sha256 ?? obj.expected_source_sha256;
  const actualSourceSha = actualObj.source_sha256 ?? obj.actual_source_sha256;
  if (
    (typeof expectedSourceSha === 'string' &&
      typeof actualSourceSha === 'string' &&
      expectedSourceSha !== actualSourceSha) ||
    errorCode === 'STUDIO_PROJECT_CHANGED' ||
    errorCode === 'STUDIO_DECISION_SOURCE_UNAVAILABLE'
  ) {
    drifted.add('source_file');
  }

  for (const key of ['state', 'attempt_id'] as const) {
    if (key in actualObj && key in expectedObj && actualObj[key] !== expectedObj[key]) drifted.add(key);
  }

  const reason =
    typeof obj.reason === 'string' && obj.reason.trim().length > 0
      ? obj.reason.trim()
      : typeof obj.message === 'string' && obj.message.trim().length > 0
        ? obj.message.trim()
        : `执行围栏已漂移 (${errorCode})。请重新改测后落锁。`;

  return {
    status: 'STALE_409',
    reason,
    driftedFields: Array.from(drifted),
    expectedRevision,
    actualRevision: formattedActualRevision,
    expectedHead,
    actualHead,
  };
}

function mapSpanNameToStage(name: string): CausalStage {
  const lower = name.toLowerCase();
  if (lower.includes('egress') || lower.includes('proxy')) return 'egress_gate';
  if (lower.includes('router') || lower.includes('metacog') || lower.includes('prewarm')) {
    return 'router';
  }
  if (lower.includes('z3') || lower.includes('policy') || lower.includes('fence')) {
    return 'z3_proof';
  }
  if (lower.includes('wasm') || lower.includes('skill')) return 'wasm_sandbox';
  if (lower.includes('shadow') || lower.includes('branch') || lower.includes('decision')) {
    return 'shadow_worktree';
  }
  if (
    lower.includes('saga') ||
    lower.includes('ledger') ||
    lower.includes('merkle') ||
    lower.includes('knowledge') ||
    lower.includes('sign')
  ) {
    return 'merkle_ledger';
  }
  return 'command';
}

function unixSecondsToIso(sec: unknown): string {
  if (typeof sec === 'number' && Number.isFinite(sec)) {
    const ms = sec > 1e12 ? sec : sec * 1000;
    return new Date(ms).toISOString();
  }
  if (typeof sec === 'string' && sec.trim().length > 0) {
    return sec;
  }
  return '—';
}

function transactionTime(nanoseconds: unknown): string | null {
  if (typeof nanoseconds !== 'string' || !/^\d+$/.test(nanoseconds)) return null;
  const date = new Date(Number(nanoseconds) / 1e6);
  return Number.isFinite(date.getTime()) ? date.toISOString() : null;
}

function buildCourtFlightGraph(): {
  readonly nodes: readonly CausalNode[];
  readonly edges: readonly CausalEdge[];
  readonly walSteps: readonly WalStepRecord[];
  readonly memories: readonly BitemporalMemoryItem[];
} {
  const traceId = '4bf92f3577b34da6a3ce929d0e0e4736';
  const nodes: CausalNode[] = [
    {
      id: 'node-cmd',
      traceId,
      spanId: '00f067aa0ba902b7',
      parentSpanId: null,
      stage: 'command',
      title: 'studio.request · 指令入闸',
      metric: '1.2 ms',
      status: 'ok',
      timestampMs: 1000,
    },
    {
      id: 'node-egress',
      traceId,
      spanId: '00f067aa0ba902b8',
      parentSpanId: '00f067aa0ba902b7',
      stage: 'egress_gate',
      title: 'egress.causal_gate · 出口校验',
      metric: '14.6 ms',
      status: 'ok',
      timestampMs: 1015,
    },
    {
      id: 'node-router',
      traceId,
      spanId: '00f067aa0ba902b9',
      parentSpanId: '00f067aa0ba902b8',
      stage: 'router',
      title: 'metacog.router · BOCPD 路由',
      metric: 'p=0.12',
      status: 'ok',
      timestampMs: 1030,
    },
    {
      id: 'node-z3',
      traceId,
      spanId: '00f067aa0ba902ba',
      parentSpanId: '00f067aa0ba902b9',
      stage: 'z3_proof',
      title: 'policy.z3_fence · 围栏可满足性',
      metric: '3.8 ms · SAT',
      status: 'ok',
      timestampMs: 1038,
    },
    {
      id: 'node-wasm',
      traceId,
      spanId: '00f067aa0ba902bb',
      parentSpanId: '00f067aa0ba902ba',
      stage: 'wasm_sandbox',
      title: 'studio.wasm · 确定性沙箱',
      metric: '5.1 ms',
      status: 'ok',
      timestampMs: 1046,
    },
    {
      id: 'node-shadow-surgical',
      traceId,
      spanId: '00f067aa0ba902bc',
      parentSpanId: '00f067aa0ba902bb',
      stage: 'shadow_worktree',
      title: 'shadow.minimal_surgical',
      metric: '42 ms · PASS',
      status: 'ok',
      timestampMs: 1090,
    },
    {
      id: 'node-shadow-arch',
      traceId,
      spanId: '00f067aa0ba902bd',
      parentSpanId: '00f067aa0ba902bb',
      stage: 'shadow_worktree',
      title: 'shadow.architectural_fix',
      metric: '68 ms · PASS',
      status: 'ok',
      timestampMs: 1116,
    },
    {
      id: 'node-shadow-replan',
      traceId,
      spanId: '00f067aa0ba902be',
      parentSpanId: '00f067aa0ba902bb',
      stage: 'shadow_worktree',
      title: 'shadow.safe_replan',
      metric: '9 ms · HOLD',
      status: 'warn',
      timestampMs: 1058,
    },
    {
      id: 'node-merkle',
      traceId,
      spanId: '00f067aa0ba902bf',
      parentSpanId: '00f067aa0ba902bc',
      stage: 'merkle_ledger',
      title: 'saga.merkle_ledger · 封盘落账',
      metric: 'WAL #64',
      status: 'ok',
      timestampMs: 1140,
    },
  ];

  const edges: CausalEdge[] = [
    { fromId: 'node-cmd', toId: 'node-egress' },
    { fromId: 'node-egress', toId: 'node-router' },
    { fromId: 'node-router', toId: 'node-z3' },
    { fromId: 'node-z3', toId: 'node-wasm' },
    { fromId: 'node-wasm', toId: 'node-shadow-surgical' },
    { fromId: 'node-wasm', toId: 'node-shadow-arch' },
    { fromId: 'node-wasm', toId: 'node-shadow-replan' },
    { fromId: 'node-shadow-surgical', toId: 'node-merkle' },
    { fromId: 'node-shadow-arch', toId: 'node-merkle' },
  ];

  const walSteps: WalStepRecord[] = Array.from({ length: 48 }, (_, i) => {
    const seq = i + 1;
    const stageName = nodes[i % nodes.length]!.title;
    return {
      seq,
      traceId,
      merkleRoot: deterministicHex64(seq),
      idempotencyKey: `wal-cal01-${seq.toString().padStart(4, '0')}`,
      label: stageName,
      durationMs: 2 + ((i * 7) % 34),
      replayedFromWal: i < 6,
      egressFailover: i === 11,
      exitCode: 0,
      tokenCost: (i % 4) * 120,
      timestampIso: new Date(Date.UTC(2026, 10, 28, 3, 50, i)).toISOString(),
      snapshotSummary: `Step #${seq} · ${stageName}`,
    };
  });

  const memories: BitemporalMemoryItem[] = [
    {
      id: 'fact-102',
      canonicalEntity: 'release_fence',
      title: 'release_fence · invariant',
      summary: '落锁提交必须同时满足 revision、head_commit 与 lease_generation 三重围栏一致。',
      validFrom: '2026-11-28T00:00:00.000Z',
      validTo: null,
      supersededBy: null,
    },
    {
      id: 'fact-101',
      canonicalEntity: 'release_fence',
      title: 'release_fence · invariant (superseded)',
      summary: '早期仅校验单字段 revision 版本号。',
      validFrom: '2026-11-20T00:00:00.000Z',
      validTo: '2026-11-28T00:00:00.000Z',
      supersededBy: 'fact-102',
    },
    {
      id: 'fact-103',
      canonicalEntity: 'vram_governor',
      title: 'vram_governor · policy',
      summary: '交互优先级抢占后台 shadow 推理，静息 15s 自动降频至 10fps。',
      validFrom: '2026-11-27T12:00:00.000Z',
      validTo: null,
      supersededBy: null,
    },
  ];

  return {
    nodes: nodes.map((node) => ({
      ...node, timestampMs: Date.UTC(2026, 10, 28, 3, 50) + (node.timestampMs - 1000) * 260,
    })),
    edges, walSteps, memories,
  };
}

function createInitialTelemetry(): TourbillonTelemetry {
  return {
    releaseId: BASELINE_RELEASE_ID,
    leaseGeneration: 35,
    sovereignty: 'cloud',
    activeModel: 'qwen2.5-coder:7b',
    bocpdChangeProb: 0.06,
    bocpdHistory: [0.04, 0.05, 0.06, 0.05, 0.07, 0.06],
    aciThreshold: 0.65,
    vramUsedMb: 3420,
    vramTotalMb: 8192,
    vramTempC: 46,
    vramPinnedHotSet: ['qwen2.5-coder:7b', 'bge-m3'],
    z3P95Ms: 3.8,
    z3LastStatus: 'sat',
    merkleRoot: deterministicHex64(35),
    walSeq: 48,
    isTaskActive: false,
    egress: {
      activeEndpoint: 'primary_proxy',
      rttMs: 18,
      transportFaultFrozen: false,
      lastFailoverMs: null,
      lastFailoverAtIso: null,
    },
  };
}

function createInitialState(): GnomonAppState {
  return {
    theme: 'alabaster',
    xrayOpen: false,
    layoutMode: 'foundry_split',
    muted: false,
    telemetry: {
      ...createInitialTelemetry(),
      releaseId: '—', leaseGeneration: 0, activeModel: '—', bocpdChangeProb: 0,
      bocpdHistory: [], vramUsedMb: 0, vramTotalMb: 0, vramTempC: 0, vramPinnedHotSet: [],
      z3P95Ms: 0, z3LastStatus: 'idle', merkleRoot: '', walSeq: 0,
      egress: { ...createInitialTelemetry().egress, rttMs: 0 },
    },
    walSteps: [],
    walReplaySweepId: 0,
    causalNodes: [],
    causalEdges: [],
    branches: [],
    selectedBranch: null,
    lastCommitOutcome: null,
    formalBlock: null,
    memories: [],
    activeSessionMessages: [],
    connectionStatus: 'offline_local',
  };
}

export interface GnomonStoreHooks {
  readonly onTelemetryUpdate?: (telemetry: TourbillonTelemetry) => void;
  readonly onMutedChange?: (muted: boolean) => void;
  readonly onSound?: (event: HorologySoundEvent) => void;
  readonly getAuthToken?: () => string;
}

export class GnomonStore implements IGnomonStore {
  private state: GnomonAppState = createInitialState();
  private readonly listeners = new Set<() => void>();
  private readonly ringBuffer = new TelemetryRingBuffer(RING_BUFFER_CAPACITY);

  private rafFlushId: number | null = null;
  private stressIntervalId: ReturnType<typeof setInterval> | null = null;
  private pollIntervalId: ReturnType<typeof setInterval> | null = null;
  private connectAbort: AbortController | null = null;
  private command: { id: string; controller: AbortController; traceparent: string } | null = null;
  private readonly frames = frameBudget();

  private baseUrl = '';
  private connected = false;
  private courtMode = false;
  private staleScenarioArmed = false;
  private flightPoll: AbortSignal | undefined;
  private walCursor = 0;
  private activeTraceId: string | null = null;
  private activeProject: string | null = null;
  private decision: { taskId: string; deck: DecisionDeck } | null = null;
  private stressTick = 0;

  constructor(private readonly hooks: GnomonStoreHooks = {}) {}

  readonly getState = (): GnomonAppState => this.state;

  readonly subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  /**
   * Pushes a high-frequency telemetry frame into the circular buffer without synchronous listener churn.
   * Listeners are notified atomically once on the next requestAnimationFrame boundary.
   */
  readonly enqueueTelemetry = (patch: TelemetryFramePatch): void => {
    this.ringBuffer.push(patch);
    this.scheduleRafFlush();
  };

  readonly connect = (baseUrl = ''): void => {
    this.disconnect();
    this.baseUrl = baseUrl.replace(/\/+$/, '');
    this.connected = true;
    this.courtMode = false;
    this.commitState({ ...this.state, connectionStatus: 'reconnecting', movement: undefined });

    if (typeof fetch !== 'function') {
      this.commitState({ ...this.state, connectionStatus: 'offline_local' });
      return;
    }

    const controller = new AbortController();
    this.connectAbort = controller;

    void this.hydrateFromBackend(controller.signal);

    this.pollIntervalId = setInterval(() => {
      if (!this.connected || controller.signal.aborted) return;
      void this.pollFlightRecorder(controller.signal);
    }, 2_500);
  };

  readonly disconnect = (): void => {
    this.connected = false;
    this.stopStressGenerator();
    this.cancelRafFlush();
    this.ringBuffer.clear();

    if (this.pollIntervalId !== null) {
      clearInterval(this.pollIntervalId);
      this.pollIntervalId = null;
    }
    if (this.connectAbort) {
      this.connectAbort.abort();
      this.connectAbort = null;
    }

  };

  readonly setTheme = (theme: GnomonTheme): void => {
    if (this.state.theme === theme) return;
    this.commitState({ ...this.state, theme });
  };

  readonly setXrayOpen = (open: boolean): void => {
    if (this.state.xrayOpen === open || this.state.replay) return;
    this.hooks.onSound?.('iris_shift');
    this.commitState({ ...this.state, xrayOpen: open, traceFocus: open ? this.state.traceFocus : undefined });
  };

  readonly lockReplay = (step: WalStepRecord): void => {
    const live = this.state;
    if (live.replay && walRecordKey(live.replay.step) === walRecordKey(step)) return;
    const graph = live.replay?.step.traceId === step.traceId && live.replay?.causalNodes.length
      ? live.replay : live;
    const sameTrace = !step.traceId || graph.causalNodes[0]?.traceId === step.traceId;
    const replay = {
      step,
      messages: live.activeSessionMessages,
      walSteps: live.walSteps,
      previousXray: live.replay?.previousXray ?? live.xrayOpen,
      causalNodes: sameTrace ? graph.causalNodes : [],
      causalEdges: sameTrace ? graph.causalEdges : [],
    };
    this.hooks.onSound?.('detent');
    this.commitState({ ...live, replay, xrayOpen: true });
    if (!sameTrace && step.traceId) {
      void this.readTrace('trace_id', step.traceId, this.connectAbort?.signal).then((trace) => {
        if (trace && this.state.replay === replay) {
          this.commitState({ ...this.state, replay: { ...replay, ...trace } });
        }
      });
    }
  };

  readonly returnToPresent = (): void => {
    const { replay } = this.state;
    if (!replay) return;
    this.commitState({ ...this.state, replay: undefined, xrayOpen: replay.previousXray });
  };

  readonly focusTrace = async (query: string): Promise<boolean> => {
    const target = query.toLowerCase();
    let trace: GnomonTrace = this.state;
    let node = trace.causalNodes.find((item) =>
      item.id.toLowerCase() === target || item.spanId === target || item.title.toLowerCase() === target ||
      item.title.toLowerCase().split(' · ')[0] === target);
    if (!node && trace.causalNodes[0]?.traceId === target) node = trace.causalNodes[0];
    if (!node && /^(?:[0-9a-f]{16}|[0-9a-f]{32})$/.test(target)) {
      const result = await this.readTrace(target.length === 16 ? 'span_id' : 'trace_id', target, this.connectAbort?.signal);
      if (result) {
        trace = result;
        node = result.causalNodes.find((item) => item.spanId === target) ?? result.causalNodes[0];
      }
    }
    if (!node) return false;
    this.commitState({
      ...this.state, causalNodes: trace.causalNodes, causalEdges: trace.causalEdges,
      xrayOpen: true, replay: undefined, traceFocus: node.id,
    });
    return true;
  };

  readonly inspectMovement = async (): Promise<void> => {
    if (this.courtMode) {
      this.commitState({ ...this.state, movement: {
        gpu: { source: 'nvml', total: 8 * 1024 ** 3, free: 2.7 * 1024 ** 3, temperature: 62,
          pinned: ['qwen2.5-coder:7b', 'bge-m3'], pinned_bytes: 4.3 * 1024 ** 3 },
        preemptions: 4, ood: { passed: 32, groups: 32, sprt: 'superior', decision: 'superior' },
        saga: [{ seq: 64, phase: 'committed', timestamp_ns: '1795838100000000000' }],
      } });
      return;
    }
    if (!this.connected || this.state.connectionStatus !== 'live' || !this.resolveAuthToken()) return;
    const project = this.activeProject;
    const signal = this.connectAbort?.signal;
    const query = project ? '?project=' + encodeURIComponent(project) : '';
    try {
      const response = await this.rawFetch('/api/studio/flight/movement' + query, { signal }, 'application/json');
      const movement = response.ok ? (await response.json()) as MovementReceipt : null;
      if (!this.connected || signal?.aborted || this.activeProject !== project) return;
      if (response.status === 401) {
        this.commitState({ ...this.state, connectionStatus: 'auth_required', movement: undefined });
      } else if (movement) {
        this.commitState({ ...this.state, movement });
      }
    } catch {
      // A transient failure leaves the previous sample visible until the next refresh.
    }
  };

  readonly setLayoutMode = (mode: LayoutMode): void => {
    if (this.state.layoutMode === mode) return;
    this.hooks.onSound?.('iris_shift');
    this.commitState({ ...this.state, layoutMode: mode });
  };

  readonly setMuted = (muted: boolean): void => {
    this.hooks.onMutedChange?.(muted);
    if (this.state.muted === muted) return;
    this.commitState({ ...this.state, muted });
  };

  readonly selectBranch = (kind: ShadowBranchKind | null): void => {
    if (this.state.selectedBranch === kind && this.state.lastCommitOutcome === null) return;
    this.hooks.onSound?.('detent');
    this.commitState({
      ...this.state,
      selectedBranch: kind,
      lastCommitOutcome: null,
    });
  };

  readonly toggleLocalOnly = async (localOnly: boolean): Promise<void> => {
    if (this.state.replay) throw new Error('时序回溯为只读状态。');
    const sovereignty: SovereigntyMode = localOnly ? 'local_only' : 'cloud';
    const activeEndpoint: EgressTelemetry['activeEndpoint'] = localOnly
      ? 'local_ollama'
      : 'primary_proxy';

    this.hooks.onSound?.('detent');
    const nextTelemetry: TourbillonTelemetry = {
      ...this.state.telemetry,
      sovereignty,
      egress: {
        ...this.state.telemetry.egress,
        activeEndpoint,
      },
    };
    this.commitState({
      ...this.state,
      telemetry: nextTelemetry,
    });
    this.hooks.onTelemetryUpdate?.(nextTelemetry);

    // Every chat request carries the selected sovereignty.
  };

  readonly clearCommandHistory = (): void => {
    if (!this.command) this.commitState({ ...this.state, activeSessionMessages: [] });
  };

  readonly cancelCommand = (): void => {
    const active = this.command;
    if (!active || active.controller.signal.aborted) return;
    void this.rawFetch('/api/studio/chat/cancel', {
      method: 'POST', body: { run_id: active.id }, traceparent: active.traceparent,
      signal: AbortSignal.timeout(5000),
    }).catch(() => {});
    active.controller.abort();
  };

  readonly submitCommand = async (prompt: string, options: CommandOptions = {}): Promise<void> => {
    if (this.state.replay) throw new Error('时序回溯为只读状态。');
    const trimmed = prompt.trim();
    if (!trimmed || this.command) return;
    if (!this.courtMode && (!this.resolveAuthToken() || this.state.connectionStatus === 'auth_required')) {
      throw new ApiError(401, 'AUTH_REQUIRED');
    }
    const nowIso = new Date().toISOString();
    const opMsgId = `msg-${randomRunId32().slice(0, 12)}`;
    const operatorMsg = {
      id: opMsgId,
      role: 'operator' as const,
      content: trimmed,
      timestampIso: nowIso,
    };

    const activeTelemetry: TourbillonTelemetry = {
      ...this.state.telemetry,
      isTaskActive: true,
    };

    this.commitState({
      ...this.state,
      telemetry: activeTelemetry,
      formalBlock: null,
      activeSessionMessages: [...this.state.activeSessionMessages, operatorMsg],
    });
    this.hooks.onTelemetryUpdate?.(activeTelemetry);

    if (!this.connected && this.courtMode) {
      const doneTelemetry: TourbillonTelemetry = {
        ...this.state.telemetry,
        isTaskActive: false,
        walSeq: this.state.telemetry.walSeq + 1,
      };
      this.commitState({
        ...this.state,
        telemetry: doneTelemetry,
        activeSessionMessages: [
          ...this.state.activeSessionMessages,
          {
            id: `msg-${randomRunId32().slice(0, 12)}`,
            role: 'apex',
            content: `[LOCAL · ${doneTelemetry.activeModel}] 已离线记录指令：${trimmed}`,
            timestampIso: new Date().toISOString(),
          },
        ],
      });
      this.hooks.onTelemetryUpdate?.(doneTelemetry);
      return;
    }

    const runId = randomRunId32();
    this.activeTraceId = runId;
    const traceparent = `00-${runId}-${randomRunId32().slice(0, 16)}-01`;
    const controller = new AbortController();
    this.command = { id: runId, controller, traceparent };
    const started = performance.now();
    let ttft: number | undefined;
    const replyId = `msg-${runId.slice(0, 12)}`;
    const allowCloud = !options.local && !options.model && this.state.telemetry.sovereignty === 'cloud';
    const privacy = allowCloud ? 'standard' : 'local_only';
    const historyPayload = this.state.activeSessionMessages.slice(-29).map((m) => ({
      role: m.role === 'operator' ? 'user' : 'assistant',
      content: m.content,
      ...(m.turnId ? { turn_id: m.turnId } : {}),
    }));

    try {
      const res = await this.rawFetch(
        '/api/studio/chat/stream',
        {
          method: 'POST',
          traceparent,
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(120000),
            ...(this.connectAbort ? [this.connectAbort.signal] : [])]),
          body: {
            agent_id: 'auto',
            messages: historyPayload,
            run_id: runId,
            preset: 'developer',
            allow_cloud: allowCloud,
            privacy,
            ...(options.model ? { local_model: options.model } : {}),
            ...(import.meta.env.MODE === 'integration' && this.activeProject ? { workspace_id: this.activeProject } : {}),
          },
        },
        'application/x-ndjson'
      );

      const traceHeader = res.headers.get('traceparent');
      const parsedTraceId = traceHeader
        ? /^00-([0-9a-f]{32})-[0-9a-f]{16}-[0-9a-f]{2}$/i.exec(traceHeader)?.[1] ?? null
        : null;
      if (parsedTraceId) {
        this.activeTraceId = parsedTraceId.toLowerCase();
      }

      if (!res.ok) {
        const body = await res.json().catch(() => null);
        const code = asRecord(body)?.error;
        throw new ApiError(res.status, typeof code === 'string' ? code : 'STUDIO_UNAVAILABLE');
      }

      let reply = '';
      await consumeChatStream(res, (event) => {
        if (event.type === 'delta') {
          if (ttft === undefined) {
            ttft = performance.now() - started;
            options.onReceipt?.({ ttft, traceId: this.activeTraceId ?? runId });
          }
          reply += event.text;
          this.frames.schedule('command', () => this.upsertAssistantMessage(replyId, reply, this.activeTraceId ?? undefined));
        } else if (event.type === 'fallback') {
          this.enqueueTelemetry({
            egress: {
              activeEndpoint: event.provider === 'ollama' ? 'local_ollama' : 'backup_clash',
              lastFailoverMs: event.elapsed_ms,
              lastFailoverAtIso: new Date().toISOString(),
            },
          });
        } else if (event.type === 'done') {
          this.frames.cancel('command');
          if (reply) this.upsertAssistantMessage(replyId, reply, this.activeTraceId ?? undefined);
          options.onReceipt?.({ ttft, rate: event.tokens_per_second, traceId: this.activeTraceId ?? runId });
          this.enqueueTelemetry({
            activeModel: event.model,
            isTaskActive: false,
            egress: {
              ...(event.provider === 'ollama' ? { activeEndpoint: 'local_ollama' as const } : {}),
              rttMs: event.elapsed_ms,
            },
          });
          if (event.turn_id) {
            const turnId = event.turn_id;
            this.commitState({
              ...this.state,
              activeSessionMessages: this.state.activeSessionMessages.map((message) =>
                message.id === opMsgId || message.id === replyId ? { ...message, turnId } : message),
            });
          }
        }
      });

      if (this.activeTraceId) {
        void this.fetchTraceCausalGraph(this.activeTraceId, this.connectAbort?.signal);
      }
      void this.pollFlightRecorder(this.connectAbort?.signal);
    } catch (error) {
      this.frames.cancel('command');
      if (error instanceof ApiError) {
        if (error.status === 401) {
          this.commitState({ ...this.state, connectionStatus: 'auth_required', movement: undefined });
        }
        this.handlePotentialFormalBlock(error.code, trimmed, this.activeTraceId ?? 'cal-01');
      }
      this.commitState({
        ...this.state,
        activeSessionMessages: this.state.activeSessionMessages.filter((message) => message.id !== opMsgId && message.id !== replyId),
      });
      throw error;
    } finally {
      this.command = null;
      this.finishCommandActiveFlag();
    }
  };

  readonly prepareDecisionDeck = async (taskId: string, request: Record<string, unknown>): Promise<void> => {
    if (this.state.replay) throw new Error('时序回溯为只读状态。');
    if (!this.connected || !/^tsk_[0-9a-f]{16}$/.test(taskId)) throw new Error('请输入有效的任务编号。');
    const signal = this.connectAbort?.signal;
    const task = await this.requestJson<{ revision: number; project: string }>('/v2/tasks/' + taskId, { signal });
    if (!task || typeof task.revision !== 'number') throw new Error('无法读取任务修订。');

    this.decision = null;
    this.commitState({ ...this.state, branches: [], selectedBranch: null, lastCommitOutcome: null });
    const root = '/v2/admin/antigravity/tasks/' + taskId + '/decisions';
    const response = await this.rawFetch(root, { method: 'POST', body: { ...request, revision: task.revision }, signal });
    const started = await response.json();
    if (!response.ok || !/^[0-9a-f]{32}$/.test(started.id)) {
      throw new Error(started.error ?? '无法启动分支改测。');
    }
    const statusUrl = root + '/' + started.id;
    const deadline = Date.now() + 120_000;
    while (Date.now() < deadline && !signal?.aborted) {
      const deck = await this.requestJson<DecisionDeck>(statusUrl, { signal });
      if (deck?.state === 'ready') {
        const branches = deck.options.map((option): ShadowBranchCandidate => {
          const diffLines = parseUnifiedPatchToDiffLines(option.patch ?? '', option.file);
          return {
            kind: option.kind, title: BRANCH_TITLES[option.kind],
            summary: option.tests ? '改测 ' + option.tests.passed + '/' + option.tests.executed : '',
            sha256: option.sha256 ?? '', revision: 'r' + deck.fence.revision, headCommit: deck.fence.head_commit,
            leaseGeneration: deck.fence.lease_generation, exitCode: option.exit_code ?? 1,
            criticVerdict: option.selectable ? 'approved' : 'rejected', criticNote: '',
            filesChanged: option.files?.length ?? new Set(diffLines.map((line) => line.filePath)).size,
            additions: diffLines.filter((line) => line.kind === 'add').length,
            deletions: diffLines.filter((line) => line.kind === 'del').length,
            diffLines, selectable: Boolean(option.selectable && option.sha256),
            criticQuorum: option.critics,
          };
        });
        this.decision = { taskId, deck };
        this.commitState({
          ...this.state, branches, selectedBranch: branches.find((branch) => branch.selectable)?.kind ?? null,
        });
        this.enqueueTelemetry({ leaseGeneration: deck.fence.lease_generation });
        this.setActiveProject(task.project, signal);
        return;
      }
      if (deck?.state !== 'preparing') throw new Error('分支围栏已失效，请重新改测。');
      await new Promise((resolve) => setTimeout(resolve, 500));
    }
    throw new Error('等待分支改测超时。');
  };

  readonly commitSelectedBranch = async (kind: ShadowBranchKind): Promise<CommitOutcome> => {
    if (this.state.replay) throw new Error('时序回溯为只读状态。');
    const candidate = this.state.branches.find((branch) => branch.kind === kind);
    if (!candidate || candidate.selectable === false) throw new Error('分支不可落锁。');

    let outcome: CommitOutcome;
    if (this.courtMode && this.staleScenarioArmed) {
      outcome = parseStale409Response({
        error: 'STUDIO_DECISION_STALE',
        reason: '执行围栏已漂移，拒绝陈旧落锁。',
        driftedFields: ['revision', 'head_commit', 'lease_generation'],
        actualRevision: 'r36', actualHead: '9f4e21b80a1c',
      }, candidate);
    } else {
      let replanned = false;
      let committedAtIso = new Date().toISOString();
      if (!this.courtMode) {
        const decision = this.decision;
        if (!this.connected || !decision) throw new Error('分支围栏不可用。');
        const response = await this.rawFetch(
          '/v2/admin/antigravity/tasks/' + decision.taskId + '/decisions/' + decision.deck.id + '/select',
          { method: 'POST', body: { kind, sha256: candidate.sha256, fence: decision.deck.fence } },
        );
        const body = await response.json();
        if (response.status === 409) {
          const detail = asRecord(body.detail);
          outcome = body.error === 'STUDIO_DECISION_STALE'
            ? parseStale409Response({ ...body, expected: detail?.expected ?? decision.deck.fence }, candidate)
            : { status: 'REJECTED_409', reason: body.error ?? '服务拒绝落锁。' };
          this.hooks.onSound?.('reject_409');
          this.commitState({ ...this.state, lastCommitOutcome: outcome });
          return outcome;
        }
        if (!response.ok || body.id !== decision.deck.id || body.state !== 'selected') {
          throw new Error('服务未确认原子交付。');
        }
        if (typeof body.committed_at === 'string' && Number.isFinite(Date.parse(body.committed_at))) {
          committedAtIso = new Date(body.committed_at).toISOString();
        }
        replanned = kind === 'safe_replan_or_reject' && body.receipt?.state === 'replan_required';
        if (!replanned && body.receipt?.verifier_status !== 'SUCCESS') throw new Error('交付校验尚未通过。');
      }
      outcome = replanned ? { status: 'REPLANNED', branch: kind } : {
        status: 'COMMITTED', branch: kind, sha256: candidate.sha256,
        stampText: GNOMON_HALLMARKS.commitStampLabel, committedAtIso,
      };
    }
    this.hooks.onSound?.(outcome.status === 'COMMITTED' ? 'shutter_lock'
      : outcome.status === 'REPLANNED' ? 'detent' : 'reject_409');
    this.commitState({ ...this.state, lastCommitOutcome: outcome });
    return outcome;
  };

  readonly __injectCourtScenario = (scenario: CourtScenario): void => {
    if (scenario === 'stress_50hz_stop') {
      this.stopStressGenerator();
      this.flushRingBufferNow();
      const restedTelemetry: TourbillonTelemetry = {
        ...this.state.telemetry,
        isTaskActive: false,
      };
      this.commitState({ ...this.state, telemetry: restedTelemetry });
      this.hooks.onTelemetryUpdate?.(restedTelemetry);
      return;
    }

    if (scenario === 'stress_50hz_start') {
      this.stopStressGenerator();
      this.stressTick = 0;
      const startSeq = this.state.telemetry.walSeq;
      this.stressIntervalId = setInterval(() => {
        this.stressTick++;
        const k = this.stressTick;
        const prob = 0.18 + 0.62 * Math.abs(Math.sin(k * 0.21));
        this.enqueueTelemetry({
          isTaskActive: true,
          bocpdChangeProb: Number(prob.toFixed(4)),
          aciThreshold: 0.65,
          vramUsedMb: 4200 + ((k * 64) % 2400),
          vramTempC: 54 + (k % 12),
          z3P95Ms: Number((2.8 + (k % 9) * 0.9).toFixed(2)),
          z3LastStatus: prob > 0.72 ? 'unsat' : 'sat',
          walSeq: startSeq + k,
          merkleRoot: deterministicHex64(10_000 + k),
          egress: {
            rttMs: 14 + (k % 17),
          },
        });
      }, 20); // 50Hz = 20ms interval
      return;
    }

    this.disconnect();
    this.courtMode = true;
    this.staleScenarioArmed = scenario === 'stale_409';

    const baseGraph = buildCourtFlightGraph();
    const baseTelemetry = createInitialTelemetry();

    switch (scenario) {
      case 'empty_alabaster': {
        const nextTelemetry: TourbillonTelemetry = {
          ...baseTelemetry,
          bocpdChangeProb: 0,
          bocpdHistory: [],
          vramUsedMb: 0,
          z3P95Ms: 0,
          z3LastStatus: 'idle',
          walSeq: 0,
          isTaskActive: false,
        };
        this.commitState({
          theme: 'alabaster',
          xrayOpen: false,
          layoutMode: 'foundry_split',
          muted: this.state.muted,
          telemetry: nextTelemetry,
          walSteps: [],
          walReplaySweepId: 0,
          causalNodes: [],
          causalEdges: [],
          branches: [],
          selectedBranch: null,
          lastCommitOutcome: null,
          formalBlock: null,
          memories: [],
          activeSessionMessages: [],
          connectionStatus: 'offline_local',
        });
        this.hooks.onTelemetryUpdate?.(nextTelemetry);
        return;
      }

      case 'zen_active': {
        const nextTelemetry: TourbillonTelemetry = {
          ...baseTelemetry,
          isTaskActive: true,
          bocpdChangeProb: 0.24,
          bocpdHistory: [0.05, 0.08, 0.12, 0.19, 0.24, 0.21, 0.18, 0.24],
          z3LastStatus: 'sat',
        };
        this.commitState({
          theme: this.state.theme,
          xrayOpen: false,
          layoutMode: 'command_folio',
          muted: this.state.muted,
          telemetry: nextTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: 0,
          causalNodes: baseGraph.nodes,
          causalEdges: baseGraph.edges,
          branches: [],
          selectedBranch: null,
          lastCommitOutcome: null,
          formalBlock: null,
          memories: baseGraph.memories,
          activeSessionMessages: [
            {
              id: 'court-msg-1',
              role: 'operator',
              content: '核验 Phase 3.5 影子工作树三路候选围栏并生成可逆补丁。',
              traceId: '4bf92f3577b34da6a3ce929d0e0e4736',
              timestampIso: '2026-11-28T03:55:00.000Z',
            },
            {
              id: 'court-msg-2',
              role: 'apex',
              content: 'Z3 围栏约束已满足（3.8ms SAT），正在并行锻造三路隔离候选分支。',
              traceId: '4bf92f3577b34da6a3ce929d0e0e4736',
              timestampIso: '2026-11-28T03:55:02.000Z',
            },
          ],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(nextTelemetry);
        return;
      }

      case 'triptych_10k_diff': {
        const branches = getCourtTriptychBranches();
        this.commitState({
          theme: this.state.theme,
          xrayOpen: false,
          layoutMode: 'command_folio',
          muted: this.state.muted,
          telemetry: baseTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: 0,
          causalNodes: baseGraph.nodes,
          causalEdges: baseGraph.edges,
          branches,
          selectedBranch: 'minimal_surgical',
          lastCommitOutcome: null,
          formalBlock: null,
          memories: baseGraph.memories,
          activeSessionMessages: [],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(baseTelemetry);
        return;
      }

      case 'stale_409': {
        const branches = getCourtTriptychBranches();
        const candidate = branches[0]!;
        this.commitState({
          theme: this.state.theme,
          xrayOpen: false,
          layoutMode: 'command_folio',
          muted: this.state.muted,
          telemetry: baseTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: 0,
          causalNodes: baseGraph.nodes,
          causalEdges: baseGraph.edges,
          branches,
          selectedBranch: candidate.kind,
          lastCommitOutcome: null,
          formalBlock: null,
          memories: baseGraph.memories,
          activeSessionMessages: [],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(baseTelemetry);
        return;
      }

      case 'committed_seal': {
        const branches = getCourtTriptychBranches();
        const candidate = branches[0]!;
        const committedOutcome: CommitOutcome = {
          status: 'COMMITTED',
          branch: candidate.kind,
          sha256: candidate.sha256,
          stampText: GNOMON_HALLMARKS.commitStampLabel,
          committedAtIso: '2026-11-28T03:58:00.000Z',
        };
        this.commitState({
          theme: this.state.theme,
          xrayOpen: false,
          layoutMode: 'command_folio',
          muted: this.state.muted,
          telemetry: baseTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: 0,
          causalNodes: baseGraph.nodes,
          causalEdges: baseGraph.edges,
          branches,
          selectedBranch: candidate.kind,
          lastCommitOutcome: committedOutcome,
          formalBlock: null,
          memories: baseGraph.memories,
          activeSessionMessages: [],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(baseTelemetry);
        return;
      }

      case 'xray_flight_recorder': {
        const replayTelemetry: TourbillonTelemetry = {
          ...baseTelemetry,
          bocpdChangeProb: 0.38,
          bocpdHistory: [0.06, 0.09, 0.14, 0.28, 0.44, 0.38, 0.22, 0.19],
          egress: {
            activeEndpoint: 'backup_clash',
            rttMs: 31,
            transportFaultFrozen: false,
            lastFailoverMs: 38,
            lastFailoverAtIso: '2026-11-28T03:50:11.000Z',
          },
        };
        this.commitState({
          theme: this.state.theme,
          xrayOpen: true,
          layoutMode: 'foundry_split',
          muted: this.state.muted,
          telemetry: replayTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: this.state.walReplaySweepId + 1,
          causalNodes: baseGraph.nodes,
          causalEdges: baseGraph.edges,
          branches: getCourtTriptychBranches(),
          selectedBranch: 'minimal_surgical',
          lastCommitOutcome: null,
          formalBlock: null,
          memories: baseGraph.memories,
          activeSessionMessages: [],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(replayTelemetry);
        return;
      }

      case 'formal_unsat_block': {
        const blockedNodes = baseGraph.nodes.map((n) =>
          n.stage === 'z3_proof'
            ? { ...n, status: 'blocked' as const, metric: '4.1 ms · UNSAT' }
            : n
        );
        const unsatTelemetry: TourbillonTelemetry = {
          ...baseTelemetry,
          z3P95Ms: 4.1,
          z3LastStatus: 'unsat',
          bocpdChangeProb: 0.78,
        };
        const formalBlock: FormalBlockReport = {
          id: 'Z3-BLOCK-035',
          engine: 'z3',
          verdict: 'unsat',
          durationMs: 4.1,
          constraintSummary:
            '∀w ∈ ShadowWorktree: write_path(w) ⊆ allowed_paths ∧ ¬touches_protected_pointer(w)',
          counterexample: {
            attemptedPath: 'current.json',
            leaseGeneration: 35,
            expectedFenceRevision: 35,
            observedFenceRevision: 36,
             touchesLivePointer: true,
          },
          blockedPath: 'jjh-runtime-d/studio/current.json',
          traceId: '4bf92f3577b34da6a3ce929d0e0e4736',
        };
        this.commitState({
          theme: this.state.theme,
          xrayOpen: true,
          layoutMode: 'foundry_split',
          muted: this.state.muted,
          telemetry: unsatTelemetry,
          walSteps: baseGraph.walSteps,
          walReplaySweepId: this.state.walReplaySweepId,
          causalNodes: blockedNodes,
          causalEdges: baseGraph.edges,
          branches: [],
          selectedBranch: null,
          lastCommitOutcome: null,
          formalBlock,
          memories: baseGraph.memories,
          activeSessionMessages: [],
          connectionStatus: 'live',
        });
        this.hooks.onTelemetryUpdate?.(unsatTelemetry);
        return;
      }
    }
  };

  private scheduleRafFlush(): void {
    if (this.rafFlushId !== null) return;
    const cb = (): void => {
      this.rafFlushId = null;
      this.flushRingBufferNow();
    };
    if (typeof requestAnimationFrame === 'function') {
      this.rafFlushId = requestAnimationFrame(cb);
    } else {
      this.rafFlushId = setTimeout(cb, 16) as unknown as number;
    }
  }

  private cancelRafFlush(): void {
    if (this.rafFlushId !== null) {
      if (typeof cancelAnimationFrame === 'function') {
        cancelAnimationFrame(this.rafFlushId);
      } else {
        clearTimeout(this.rafFlushId);
      }
      this.rafFlushId = null;
    }
  }

  private flushRingBufferNow(): void {
    const mergedTelemetry = this.ringBuffer.drainInto(this.state.telemetry);
    if (!mergedTelemetry) return;
    this.commitState({
      ...this.state,
      telemetry: mergedTelemetry,
    });
    this.hooks.onTelemetryUpdate?.(mergedTelemetry);
  }

  private stopStressGenerator(): void {
    if (this.stressIntervalId !== null) {
      clearInterval(this.stressIntervalId);
      this.stressIntervalId = null;
    }
  }

  private commitState(next: GnomonAppState): void {
    if (Object.is(this.state, next)) return;
    this.state = next;
    for (const listener of Array.from(this.listeners)) {
      listener();
    }
  }

  private upsertAssistantMessage(id: string, content: string, traceId?: string): void {
    const msgs = this.state.activeSessionMessages;
    const existingIdx = msgs.findIndex((m) => m.id === id);
    const nextMsg = {
      id,
      role: 'apex' as const,
      content,
      ...(traceId ? { traceId } : {}),
      timestampIso:
        existingIdx >= 0 ? msgs[existingIdx]!.timestampIso : new Date().toISOString(),
    };
    const nextList =
      existingIdx >= 0
        ? [...msgs.slice(0, existingIdx), nextMsg, ...msgs.slice(existingIdx + 1)]
        : [...msgs, nextMsg];
    this.commitState({ ...this.state, activeSessionMessages: nextList });
  }

  private finishCommandActiveFlag(): void {
    if (!this.state.telemetry.isTaskActive) return;
    const nextTelemetry: TourbillonTelemetry = {
      ...this.state.telemetry,
      isTaskActive: false,
    };
    this.commitState({ ...this.state, telemetry: nextTelemetry });
    this.hooks.onTelemetryUpdate?.(nextTelemetry);
  }

  private handlePotentialFormalBlock(code: string, blockedInput: string, traceId: string): void {
    const isWasm = code.includes('WASM');
    const isFormal =
      isWasm ||
      code.includes('POLICY') ||
      code.includes('Z3') ||
      code.includes('PRIVACY_CLOUD_BLOCKED') ||
      code.includes('SHADOW_PATH_DENIED');
    if (!isFormal) return;

    this.hooks.onSound?.('z3_ratchet');
    const report: FormalBlockReport = {
      id: `FB-${Date.now().toString(36).toUpperCase()}`,
      engine: isWasm ? 'wasmtime' : 'z3',
      verdict: isWasm ? 'trapped' : 'unsat',
      durationMs: 3.2,
      constraintSummary: `形式化安全门拦截 (${code})`,
      counterexample: {
        errorCode: code,
        sovereignty: this.state.telemetry.sovereignty,
      },
      blockedPath: blockedInput.slice(0, 120),
      traceId,
    };
    this.commitState({
      ...this.state,
      formalBlock: report,
      telemetry: { ...this.state.telemetry, z3LastStatus: 'unsat' },
    });
  }

  private resolveAuthToken(): string {
    const fromHook = this.hooks.getAuthToken?.();
    if (fromHook) return fromHook;
    if (typeof window === 'undefined' || typeof document === 'undefined') {
      return '';
    }
    try {
      const s = window.sessionStorage?.getItem('studio_token') ?? window.sessionStorage?.getItem('jjh_operator_token');
      if (s) return s;
      const l = window.localStorage?.getItem('studio_token') ?? window.localStorage?.getItem('jjh_operator_token');
      if (l) return l;
    } catch {
      // Storage inaccessible
    }
    return '';
  }

  private async rawFetch(
    path: string,
    options: {
      method?: 'GET' | 'POST' | 'PATCH' | 'DELETE';
      body?: unknown;
      signal?: AbortSignal;
      traceparent?: string;
    } = {},
    accept = 'application/json'
  ): Promise<Response> {
    const method = options.method ?? 'GET';
    const headers = new Headers({ Accept: accept });
    if (options.traceparent) headers.set('traceparent', options.traceparent);
    const token = this.resolveAuthToken();
    if (token) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    if (options.body !== undefined) {
      headers.set('Content-Type', 'application/json');
    }

    const url = path.startsWith('http://') || path.startsWith('https://')
      ? path
      : `${this.baseUrl}${path}`;

    return fetch(url, {
      method,
      headers,
      body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
      signal: options.signal ?? this.connectAbort?.signal,
      cache: 'no-store',
      credentials: 'omit',
      redirect: 'error',
    });
  }

  private async requestJson<T>(
    path: string,
    options: {
      method?: 'GET' | 'POST' | 'PATCH' | 'DELETE';
      body?: unknown;
      signal?: AbortSignal;
    } = {}
  ): Promise<T | null> {
    const res = await this.rawFetch(path, options, 'application/json');
    if (!res.ok || res.status === 204) return null;
    const data: unknown = await res.json().catch(() => null);
    return (data as T) ?? null;
  }

  private async hydrateFromBackend(signal: AbortSignal): Promise<void> {
    try {
      const health = await this.requestJson<{ status?: string }>('/healthz', { signal });
      if (signal.aborted || !this.connected) return;

      if (health?.status !== 'ok') {
        this.commitState({ ...this.state, connectionStatus: 'offline_local' });
        return;
      }

      if (!this.resolveAuthToken()) {
        this.commitState({ ...this.state, connectionStatus: 'auth_required' });
        return;
      }

      const session = await this.rawFetch('/api/studio/releases', { signal }, 'application/json');
      if (signal.aborted || !this.connected) return;
      if (session.status === 401 || session.status === 403) {
        this.commitState({ ...this.state, connectionStatus: 'auth_required' });
        return;
      }
      if (!session.ok) throw new ApiError(session.status, 'STUDIO_UNAVAILABLE');
      const releases = (await session.json()) as { release?: string | null };

      type DiagSnapshot = {
        global_ops_authorized?: boolean;
        global_ops?: {
          router?: {
            arms?: Array<{ model?: string; p50_ttft_ms?: number | null }>;
          };
        };
      };

      const [diagnostics, projects] = await Promise.all([
        this.requestJson<DiagSnapshot>('/api/studio/diagnostics', { signal })
          .then(async (diagnostics) => {
            if (diagnostics?.global_ops_authorized !== true || signal.aborted) return diagnostics;
            const global = await this.requestJson<DiagSnapshot>('/api/studio/diagnostics?include_global=1', { signal });
            return global ?? diagnostics;
          })
          .catch(() => null),
        this.requestJson<{ codex?: string[]; antigravity?: string[] }>('/api/studio/projects', {
          signal,
        }).catch(() => null),
      ]);

      if (signal.aborted || !this.connected) return;

      const patch: {
        releaseId?: string;
        activeModel?: string;
        egress?: Partial<EgressTelemetry>;
      } = {};

      if (typeof releases?.release === 'string' && releases.release.length > 0) {
        patch.releaseId = releases.release;
      }

      const topArm = diagnostics?.global_ops?.router?.arms?.[0];
      if (topArm?.model) {
        patch.activeModel = topArm.model;
      }
      if (typeof topArm?.p50_ttft_ms === 'number' && Number.isFinite(topArm.p50_ttft_ms)) {
        patch.egress = { rttMs: Math.round(topArm.p50_ttft_ms) };
      }

      if (Object.keys(patch).length > 0) {
        this.enqueueTelemetry(patch);
      }

      this.setActiveProject(projects?.codex?.[0] ?? projects?.antigravity?.[0] ?? null, signal);
      this.commitState({ ...this.state, connectionStatus: 'live' });
      await this.pollFlightRecorder(signal);
    } catch {
      if (!signal.aborted && this.connected) {
        this.commitState({ ...this.state, connectionStatus: 'offline_local' });
      }
    }
  }

  private setActiveProject(project: string | null, signal?: AbortSignal): void {
    if (this.activeProject !== project) {
      this.activeProject = project;
      this.walCursor = 0;
      this.activeTraceId = null;
      this.commitState({ ...this.state, walSteps: [], causalNodes: [], causalEdges: [], memories: [],
        replay: undefined, traceFocus: undefined, movement: undefined });
    }
    if (project) void this.fetchBitemporalMemories(project, signal);
  }

  private async pollFlightRecorder(signal?: AbortSignal): Promise<void> {
    if (!this.connected || this.state.connectionStatus !== 'live' || !signal || signal.aborted || !this.resolveAuthToken() || this.flightPoll === signal) return;
    this.flightPoll = signal;
    const project = this.activeProject;
    const scope = project ? '&project=' + encodeURIComponent(project) : '';
    try {
      const walData = await this.requestJson<{
        items?: Array<Record<string, unknown>>;
        next?: number;
      }>(`/api/studio/flight/wal?after=${this.walCursor}&limit=100` + scope, { signal });

      if (!walData || signal.aborted || !this.connected || project !== this.activeProject) return;
      if (typeof walData.next === 'number' && walData.next >= this.walCursor) {
        this.walCursor = walData.next;
      }

      const items = walData.items ?? [];
      if (items.length === 0) {
        if (this.activeTraceId && this.state.causalNodes[0]?.traceId !== this.activeTraceId) {
          await this.fetchTraceCausalGraph(this.activeTraceId, signal);
        }
        return;
      }

      const mappedSteps: WalStepRecord[] = [];
      let sawReplay = false;
      let latestTraceId: string | null = null;

      for (const row of items) {
        const walSeq =
          typeof row.wal_seq === 'number'
            ? row.wal_seq
            : typeof row.seq === 'number'
              ? row.seq
              : this.state.telemetry.walSeq + 1;
        const replayed = row.status === 'replayed';
        if (replayed) sawReplay = true;

        const failoverMs = typeof row.failover_ms === 'number' ? row.failover_ms : null;
        const egressFailover = row.route === 'backup' || (failoverMs !== null && failoverMs > 0);
        const traceId = typeof row.trace_id === 'string' ? row.trace_id : null;
        if (traceId) latestTraceId = traceId;

        const tsNs = typeof row.timestamp_ns === 'string' ? Number(row.timestamp_ns) : NaN;
        const tsIso = Number.isFinite(tsNs)
          ? new Date(Math.floor(tsNs / 1e6)).toISOString()
          : new Date().toISOString();

        const name = typeof row.name === 'string' ? row.name : 'wal.step';
        mappedSteps.push({
          seq: walSeq,
          idempotencyKey: typeof row.idempotency_key === 'string' ? row.idempotency_key : null,
          recordId: String(row.seq ?? row.span_id ?? walSeq),
          traceId: traceId ?? undefined,
          merkleRoot: typeof row.merkle_hash === 'string' ? row.merkle_hash : undefined,
          label: name,
          durationMs: typeof row.duration_ms === 'number' ? Math.round(row.duration_ms * 100) / 100 : 1,
          replayedFromWal: replayed,
          egressFailover,
          exitCode: typeof row.exit_code === 'number' ? row.exit_code : 0,
          tokenCost: 0,
          timestampIso: tsIso,
          timestampNs: typeof row.timestamp_ns === 'string' && /^\d+$/.test(row.timestamp_ns) ? row.timestamp_ns : undefined,
          snapshotSummary: `${name} · ${String(row.status ?? 'ok')}`,
        });

        // Push hardware & metacognitive span metrics through the rAF ring buffer
        const vramTotalBytes =
          typeof row.vram_total_bytes === 'number' ? row.vram_total_bytes : undefined;
        const vramFreeBytes =
          typeof row.vram_free_bytes === 'number' ? row.vram_free_bytes : undefined;

        this.enqueueTelemetry({
          walSeq,
          leaseGeneration:
            typeof row.lease_generation === 'number' ? row.lease_generation : undefined,
          bocpdChangeProb:
            typeof row.change_probability === 'number' ? row.change_probability : undefined,
          aciThreshold: typeof row.aci_threshold === 'number' ? row.aci_threshold : undefined,
          vramTotalMb:
            vramTotalBytes !== undefined ? Math.round(vramTotalBytes / (1024 * 1024)) : undefined,
          vramUsedMb:
            vramTotalBytes !== undefined && vramFreeBytes !== undefined
              ? Math.max(0, Math.round((vramTotalBytes - vramFreeBytes) / (1024 * 1024)))
              : undefined,
          vramTempC: typeof row.temperature_c === 'number' ? row.temperature_c : undefined,
          z3P95Ms: typeof row.z3_ms === 'number' ? row.z3_ms : undefined,
          merkleRoot: typeof row.merkle_hash === 'string' ? row.merkle_hash : undefined,
          egress: {
            activeEndpoint:
              row.route === 'ollama'
                ? 'local_ollama'
                : row.route === 'backup'
                  ? 'backup_clash'
                  : row.route === 'primary'
                    ? 'primary_proxy'
                    : undefined,
            transportFaultFrozen:
              row.egress === 'transport_fault' || row.status === 'frozen' ? true
                : row.egress === 'healthy' ? false : undefined,
            lastFailoverMs: failoverMs !== null ? failoverMs : undefined,
            lastFailoverAtIso: failoverMs !== null ? tsIso : undefined,
          },
        });
      }

      const mergedSteps = [...new Map([...this.state.walSteps, ...mappedSteps].map((step) => [walRecordKey(step), step])).values()].slice(-256);
      this.commitState({
        ...this.state,
        walSteps: mergedSteps,
        walReplaySweepId: sawReplay
          ? this.state.walReplaySweepId + 1
          : this.state.walReplaySweepId,
      });

      const traceToQuery = latestTraceId ?? this.activeTraceId;
      if (traceToQuery) {
        this.activeTraceId = traceToQuery;
        await this.fetchTraceCausalGraph(traceToQuery, signal);
      }
    } catch {
      // The next poll resumes from the last accepted cursor.
    } finally {
      if (this.flightPoll === signal) this.flightPoll = undefined;
    }
  }

  private async fetchTraceCausalGraph(traceId: string, signal?: AbortSignal): Promise<void> {
    if (this.state.traceFocus) return;
    const graph = await this.readTrace('trace_id', traceId, signal);
    if (graph && traceId === this.activeTraceId && !this.state.traceFocus) {
      this.commitState({ ...this.state, ...graph });
    }
  }

  private async readTrace(key: 'trace_id' | 'span_id', id: string, signal?: AbortSignal): Promise<GnomonTrace | null> {
    if (!/^(?:[0-9a-f]{16}|[0-9a-f]{32})$/i.test(id) || !this.connected || signal?.aborted) return null;
    const project = this.activeProject;
    const scope = project ? '&project=' + encodeURIComponent(project) : '';
    try {
      const traceData = await this.requestJson<{ items?: Array<Record<string, unknown>> }>(
        '/api/studio/flight/trace?' + key + '=' + encodeURIComponent(id) + '&limit=500' + scope,
        { signal },
      );
      if (!traceData?.items?.length || signal?.aborted || !this.connected || project !== this.activeProject) return null;

      const nodes: CausalNode[] = [];
      const spanIdToNodeId = new Map<string, string>();

      for (let i = 0; i < traceData.items.length; i++) {
        const row = traceData.items[i]!;
        const spanId = typeof row.span_id === 'string' ? row.span_id : `span-${i}`;
        const nodeId = `span-${spanId}`;
        spanIdToNodeId.set(spanId, nodeId);

        const name = typeof row.name === 'string' ? row.name : 'studio.span';
        const dur = typeof row.duration_ms === 'number' ? `${row.duration_ms.toFixed(1)} ms` : '0 ms';
        const rawStatus = String(row.status ?? 'ok');
        const status: CausalNode['status'] =
          rawStatus === 'error' || rawStatus === 'frozen'
            ? 'blocked'
            : rawStatus === 'interrupted' || rawStatus === 'replayed'
              ? 'warn'
              : 'ok';
        const tsNs = typeof row.timestamp_ns === 'string' ? Number(row.timestamp_ns) : NaN;

        nodes.push({
          id: nodeId,
          traceId: typeof row.trace_id === 'string' ? row.trace_id : id,
          spanId,
          parentSpanId: typeof row.parent_span_id === 'string' ? row.parent_span_id : null,
          stage: mapSpanNameToStage(name),
          title: name,
          metric: dur,
          status,
          timestampMs: Number.isFinite(tsNs) ? Math.floor(tsNs / 1e6) : i * 5,
          timestampNs: typeof row.timestamp_ns === 'string' && /^\d+$/.test(row.timestamp_ns) ? row.timestamp_ns : undefined,
          merkleRoot: typeof row.merkle_hash === 'string' ? row.merkle_hash : undefined,
        });
      }

      const edges: CausalEdge[] = [];
      for (const node of nodes) {
        if (node.parentSpanId) {
          const fromId = spanIdToNodeId.get(node.parentSpanId);
          if (fromId && fromId !== node.id) {
            edges.push({ fromId, toId: node.id });
          }
        }
      }

      return { causalNodes: nodes, causalEdges: edges };
    } catch {
      return null;
    }
  }

  private async fetchBitemporalMemories(project: string, signal?: AbortSignal): Promise<void> {
    if (!this.connected || signal?.aborted) return;
    try {
      const res = await this.requestJson<{ items?: Array<Record<string, unknown>> }>(
        `/api/studio/evolution/facts?project=${encodeURIComponent(project)}&history=1`,
        { signal }
      );
      if (!res?.items || signal?.aborted || !this.connected || this.activeProject !== project) return;

      const memories: BitemporalMemoryItem[] = res.items.map((row, idx) => {
        const subject = typeof row.subject === 'string' ? row.subject : 'entity';
        const predicate = typeof row.predicate === 'string' ? row.predicate : 'fact';
        return {
          id: String(row.id ?? idx),
          canonicalEntity: subject,
          title: `${subject} · ${predicate}`,
          summary: typeof row.value === 'string' ? row.value : '',
          validFrom: unixSecondsToIso(row.valid_from),
          validTo: row.valid_to != null ? unixSecondsToIso(row.valid_to) : null,
          supersededBy: row.superseded_by != null ? String(row.superseded_by) : null,
          transactionFrom: transactionTime(row.transaction_from) ?? undefined,
          transactionTo: transactionTime(row.transaction_to),
        };
      });

      if (memories.length > 0 || this.activeProject === project) {
        this.commitState({ ...this.state, memories });
      }
    } catch {
      // Ignore unauthorized / unavailable evolution store
    }
  }
}

export function createGnomonStore(hooks?: GnomonStoreHooks): IGnomonStore {
  return new GnomonStore(hooks);
}
