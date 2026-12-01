import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { GNOMON_HALLMARKS } from '../../src/contracts/gnomon';
import { createGnomonEngineBundle } from '../../src/engines';
import { GnomonStore, parseStale409Response, parseUnifiedPatchToDiffLines } from '../../src/store/gnomonStore';

describe('GnomonStore & EngineBundle', () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  it('keeps a reachable guest session signed out and does not post its draft', async () => {
    const fetchMock = vi.fn(async () => Response.json({ status: 'ok' }));
    vi.stubGlobal('fetch', fetchMock);
    const store = new GnomonStore();
    try {
      store.connect();
      await vi.advanceTimersByTimeAsync(0);
      expect(store.getState().connectionStatus).toBe('auth_required');
      await expect(store.submitCommand('你好')).rejects.toMatchObject({ status: 401, code: 'AUTH_REQUIRED' });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      expect(store.getState().activeSessionMessages).toEqual([]);
    } finally {
      store.disconnect();
    }
  });

  it('requests global diagnostics only when the session explicitly has global ops access', async () => {
    const endpoint = '/api/studio/diagnostics';

    for (const authorized of [false, true]) {
      const diagnosticsRequests: string[] = [];
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
        const path = String(input);
        if (path === '/healthz') return Response.json({ status: 'ok' });
        if (path.startsWith(endpoint)) diagnosticsRequests.push(path);
        if (path === endpoint) return Response.json({ global_ops_authorized: authorized });
        return Response.json({});
      }));

      const store = new GnomonStore({ getAuthToken: () => 'operator-test-token' });
      try {
        store.connect();
        await vi.advanceTimersByTimeAsync(0);
        expect(diagnosticsRequests).toEqual(authorized ? [endpoint, endpoint + '?include_global=1'] : [endpoint]);
      } finally {
        store.disconnect();
      }
    }
  });

  it('coalesces 50Hz and overflow telemetry bursts into a single atomic rAF notification without dropping BOCPD history', () => {
    let rafQueue: Array<FrameRequestCallback> = [];
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      rafQueue.push(cb);
      return rafQueue.length;
    });
    vi.stubGlobal('cancelAnimationFrame', () => {
      rafQueue = [];
    });

    const store = new GnomonStore();
    let notifications = 0;
    const unsub = store.subscribe(() => {
      notifications++;
    });

    // Push 600 frames synchronously (> 512 ring buffer capacity) before a single rAF tick
    for (let i = 1; i <= 600; i++) {
      store.enqueueTelemetry({
        walSeq: 1000 + i,
        bocpdChangeProb: (i % 100) / 100,
        vramUsedMb: 3000 + i,
        merkleRoot: i.toString(16).padStart(64, '0'),
      });
    }

    store.enqueueTelemetry({ egress: { activeEndpoint: 'local_ollama', rttMs: 8 } });
    store.enqueueTelemetry({ egress: { activeEndpoint: undefined, rttMs: 9 } });

    // Zero synchronous React main-thread thrashing during burst
    expect(notifications).toBe(0);
    expect(rafQueue).toHaveLength(1);

    // Flush the single rAF boundary -> strictly 1 atomic subscriber notification
    const pending = [...rafQueue];
    rafQueue = [];
    pending.forEach((cb) => cb(16.67));

    expect(notifications).toBe(1);
    const snap = store.getState();
    expect(snap.telemetry.walSeq).toBe(1600);
    expect(snap.telemetry.egress).toMatchObject({ activeEndpoint: 'local_ollama', rttMs: 9 });
    expect(snap.telemetry.vramUsedMb).toBe(3600);
    expect(snap.telemetry.merkleRoot).toBe((600).toString(16).padStart(64, '0'));
    expect(snap.telemetry.bocpdHistory).toHaveLength(64);
    expect(snap.telemetry.bocpdHistory[63]).toBeCloseTo(0, 5); // 600 % 100 === 0

    // Verify 50Hz stress generator (`stress_50hz_start` / `stress_50hz_stop`) coalescing
    notifications = 0;
    store.__injectCourtScenario('stress_50hz_start');

    // Advance 100ms (5 x 20ms 50Hz ticks) before flushing rAF -> still 0 notifications until rAF
    vi.advanceTimersByTime(100);
    expect(notifications).toBe(0);
    expect(rafQueue).toHaveLength(1);

    const frameBatch = [...rafQueue];
    rafQueue = [];
    frameBatch.forEach((cb) => cb(116.67));
    expect(notifications).toBe(1);
    expect(store.getState().telemetry.isTaskActive).toBe(true);

    store.__injectCourtScenario('stress_50hz_stop');
    expect(store.getState().telemetry.isTaskActive).toBe(false);

    unsub();
    store.disconnect();
  });

  it('keeps file boundaries and excludes Git metadata from a multi-file patch', () => {
    const patch = [
      'diff --git a/a.py b/a.py', 'index 111..222 100644', '--- a/a.py', '+++ b/a.py',
      '@@ -7 +7 @@', '-old', '+new', '\\ No newline at end of file',
      'diff --git a/b.py b/b.py', 'new file mode 100644', '--- /dev/null', '+++ b/b.py',
      '@@ -0,0 +1 @@', '+++ b/part of an added line',
    ].join('\n');
    expect(parseUnifiedPatchToDiffLines(patch).map(({ filePath, kind }) => [filePath, kind])).toEqual([
      ['a.py', 'hunk'], ['a.py', 'del'], ['a.py', 'add'], ['b.py', 'hunk'], ['b.py', 'add'],
    ]);
  });

  it('parses HTTP 409 stale fences accurately and executes atomic /v2 branch commits', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    const store = new GnomonStore();
    const taskId = 'tsk_1234567890abcdef';
    const deckId = 'a'.repeat(32);
    const sha256 = 'deadbeef'.repeat(8);
    const fence = {
      revision: 35, head_commit: 'c210f20a1c46', lease_generation: 35,
      source_sha256: 'aaa', state: 'queued', attempt_id: null,
    };

    // Use the same envelope and complete fence as the Phase 3.5 HTTP API.
    fetchMock.mockImplementation(async (input: RequestInfo | URL, init: RequestInit) => {
      const url = String(input);
      if (url.endsWith('/healthz')) {
        return new Response(JSON.stringify({ status: 'ok' }), {
          status: 200,
          headers: { 'Content-Type': 'application/json' },
        });
      }
      if (url.endsWith('/v2/tasks/' + taskId)) return Response.json({ revision: 35, project: 'demo' });
      if (url.endsWith('/decisions')) return Response.json({ id: deckId }, { status: 202 });
      if (url.endsWith('/decisions/' + deckId)) return Response.json({
        id: deckId, state: 'ready', fence,
        options: ['minimal_surgical', 'architectural_fix'].map((kind) => ({ kind, sha256, selectable: true })),
      });
      if (url.endsWith('/select')) {
        expect(JSON.parse(String(init.body)).fence).toEqual(fence);
        return new Response(
          JSON.stringify({
            error: 'STUDIO_DECISION_STALE',
            reason: 'Task revision and HEAD advanced concurrently',
            expected: {
              revision: 35,
              head_commit: 'c210f20a1c46',
              lease_generation: 35,
              source_sha256: 'aaa',
            },
            actual: {
              revision: 37,
              head_commit: '88ff00112233',
              lease_generation: 36,
              source_sha256: 'bbb',
            },
          }),
          { status: 409, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return new Response(JSON.stringify({ items: [] }), {
        status: 200,
        headers: { 'Content-Type': 'application/json' },
      });
    });

    store.connect('http://127.0.0.1:49160');
    await store.prepareDecisionDeck(taskId, {});
    const staleOutcome = await store.commitSelectedBranch('minimal_surgical');
    expect(staleOutcome.status).toBe('STALE_409');
    if (staleOutcome.status === 'STALE_409') {
      expect(staleOutcome.expectedRevision).toBe('r35');
      expect(staleOutcome.actualRevision).toBe('r37');
      expect(staleOutcome.expectedHead).toBe('c210f20a1c46');
      expect(staleOutcome.actualHead).toBe('88ff00112233');
      expect(staleOutcome.driftedFields).toEqual(
        expect.arrayContaining(['revision', 'head_commit', 'lease_generation', 'source_file'])
      );
    }

    // Now test HTTP 200 atomic COMMITTED seal
    fetchMock.mockImplementationOnce(async () => {
      return new Response(
        JSON.stringify({
          state: 'selected',
          id: deckId,
          receipt: { verifier_status: 'SUCCESS' },
        }),
        { status: 200, headers: { 'Content-Type': 'application/json' } }
      );
    });

    const committed = await store.commitSelectedBranch('architectural_fix');
    expect(committed).toEqual({
      status: 'COMMITTED',
      branch: 'architectural_fix',
      sha256: 'deadbeef'.repeat(8),
      stampText: GNOMON_HALLMARKS.commitStampLabel,
      committedAtIso: expect.any(String),
    });

    fetchMock.mockRejectedValueOnce(new TypeError('network disconnected'));
    await expect(store.commitSelectedBranch('minimal_surgical')).rejects.toThrow('network disconnected');

    // Also verify the Phase 3 error-code decoder with its available task evidence
    const bareParsed = parseStale409Response(
      { error: 'AUTONOMY_STEP_LEASE_CONFLICT' },
      { revision: 'r35', headCommit: 'c210f20a1c46', leaseGeneration: 35 },
      { task: { revision: 36 }, delivery: { generation: 38 } }
    );
    expect(bareParsed.driftedFields).toContain('revision');
    expect(bareParsed.driftedFields).toContain('lease_generation');
    expect(bareParsed.actualRevision).toBe('r36');

    store.disconnect();
  });

  it('hydrates Phase 3.5 Flight Recorder WAL, W3C Causal DAG, Bitemporal Memory, Sovereignty routing, and NDJSON chat stream', async () => {
    const traceId = 'abcdef0123456789abcdef0123456789';
    let rafCallbacks: FrameRequestCallback[] = [];
    vi.stubGlobal('requestAnimationFrame', (cb: FrameRequestCallback) => {
      rafCallbacks.push(cb);
      return rafCallbacks.length;
    });
    vi.stubGlobal('cancelAnimationFrame', () => {
      rafCallbacks = [];
    });

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith('/healthz')) {
        return new Response(JSON.stringify({ status: 'ok' }), { status: 200 });
      }
      if (url.endsWith('/api/studio/releases')) {
        return new Response(
          JSON.stringify({ release: '2818dc4aeb4b5a9aec615d06f983385d', items: [] }),
          { status: 200 }
        );
      }
      if (url.includes('/api/studio/diagnostics')) {
        return new Response(
          JSON.stringify({
            global_ops: {
              router: { arms: [{ model: 'deepseek-reasoner', p50_ttft_ms: 24 }] },
            },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith('/api/studio/projects')) {
        return new Response(JSON.stringify({ codex: ['apex-core'], antigravity: [] }), {
          status: 200,
        });
      }
      if (url.endsWith('/api/studio/workspace')) {
        return new Response(
          JSON.stringify({
            revision: 5,
            agents: [],
            handoffs: [
              {
                id: 'h1',
                target: 'antigravity',
                state: 'submitted',
                reference: 'tsk_1234567890abcdef',
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes('/api/studio/evolution/facts')) {
        return new Response(
          JSON.stringify({
            items: [
              {
                id: 7,
                subject: 'vram_governor',
                predicate: 'policy',
                value: 'Interactive preempts shadow',
                valid_from: 1764288000,
                valid_to: null,
                superseded_by: null,
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes('/api/studio/flight/wal')) {
        return new Response(
          JSON.stringify({
            next: 12,
            items: [
              {
                seq: 12,
                wal_seq: 99,
                trace_id: traceId,
                span_id: '1111111111111111',
                name: 'relay.fence',
                duration_ms: 4.2,
                status: 'replayed',
                route: 'backup',
                failover_ms: 33,
                change_probability: 0.42,
                aci_threshold: 0.68,
                vram_total_bytes: 8589934592,
                vram_free_bytes: 4294967296,
                temperature_c: 55,
                z3_ms: 3.1,
                merkle_hash: 'f'.repeat(64),
                timestamp_ns: '1764288000000000000',
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.includes('/api/studio/flight/trace')) {
        return new Response(
          JSON.stringify({
            items: [
              {
                trace_id: traceId,
                span_id: '1111111111111111',
                parent_span_id: null,
                name: 'studio.request',
                duration_ms: 1.5,
                status: 'ok',
                timestamp_ns: '1764288000000000000',
              },
              {
                trace_id: traceId,
                span_id: '2222222222222222',
                parent_span_id: '1111111111111111',
                name: 'policy.z3_gate',
                duration_ms: 2.9,
                status: 'ok',
                timestamp_ns: '1764288000002000000',
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith('/api/studio/prewarm')) {
        return new Response(JSON.stringify({ status: 'ready', target: 'ollama' }), { status: 202 });
      }
      if (url.endsWith('/api/studio/ollama/models')) {
        return new Response(
          JSON.stringify({ items: [{ name: 'qwen2.5-coder:14b' }] }),
          { status: 200 }
        );
      }
      if (url.endsWith('/api/studio/chat/stream')) {
        const ndjson = [
          JSON.stringify({ type: 'started' }),
          JSON.stringify({ type: 'delta', text: '校准完成 · ' }),
          JSON.stringify({ type: 'delta', text: '圭表落锁' }),
          JSON.stringify({ type: 'done', provider: 'ollama', model: 'qwen2.5-coder:14b', elapsed_ms: 19 }),
          '',
        ].join('\n');
        return new Response(ndjson, {
          status: 200,
          headers: {
            'Content-Type': 'application/x-ndjson',
            traceparent: `00-${traceId}-1111111111111111-01`,
          },
        });
      }
      return new Response('{}', { status: 200 });
    });

    vi.stubGlobal('fetch', fetchMock);

    const bundle = createGnomonEngineBundle({ getAuthToken: () => 'tok_test_operator' });
    const { store } = bundle;

    // Verify unbound method safety & referential snapshot stability for React 19 useSyncExternalStore
    const { getState, subscribe } = store;
    const unsub = subscribe(() => {});
    expect(getState()).toBe(getState());

    store.connect('http://127.0.0.1:49160');
    await vi.advanceTimersByTimeAsync(10);
    const pendingRaf = [...rafCallbacks];
    rafCallbacks = [];
    pendingRaf.forEach((cb) => cb(16.67));

    expect(getState().connectionStatus).toBe('live');
    expect(getState().memories[0]?.canonicalEntity).toBe('vram_governor');
    expect(getState().walReplaySweepId).toBeGreaterThanOrEqual(1);
    expect(getState().telemetry.walSeq).toBe(99);
    expect(getState().telemetry.vramUsedMb).toBe(4096);
    expect(getState().causalNodes).toHaveLength(2);
    expect(getState().causalEdges).toEqual([
      { fromId: 'span-1111111111111111', toId: 'span-2222222222222222' },
    ]);

    await store.toggleLocalOnly(true);
    pendingRaf.length = 0;
    const afterToggleRaf = [...rafCallbacks];
    rafCallbacks = [];
    afterToggleRaf.forEach((cb) => cb(33.34));
    expect(getState().telemetry.sovereignty).toBe('local_only');
    expect(getState().telemetry.egress.activeEndpoint).toBe('local_ollama');

    await store.submitCommand('执行影子工作树形式化校验');
    expect(fetchMock).toHaveBeenCalledWith(
      expect.stringContaining('/chat/stream'),
      expect.objectContaining({ body: expect.stringContaining('"privacy":"local_only"') }),
    );
    const msgs = getState().activeSessionMessages;
    expect(msgs).toHaveLength(2);
    expect(msgs[1]?.role).toBe('apex');
    expect(msgs[1]?.content).toBe('校准完成 · 圭表落锁');

    unsub();
    store.disconnect();
  });

  it('reproduces all Court Scenarios cleanly including 10k multi-file diff, formal UNSAT block, and X-Ray flight recorder', async () => {
    const bundle = createGnomonEngineBundle();
    const { store } = bundle;

    store.__injectCourtScenario('empty_alabaster');
    expect(store.getState().theme).toBe('alabaster');
    expect(store.getState().branches).toHaveLength(0);

    store.__injectCourtScenario('zen_active');
    expect(store.getState().telemetry.isTaskActive).toBe(true);
    expect(store.getState().activeSessionMessages.length).toBeGreaterThan(0);

    store.__injectCourtScenario('triptych_10k_diff');
    expect(store.getState().branches).toHaveLength(3);
    expect(store.getState().branches[0]!.diffLines).toHaveLength(10_000);
    expect(store.getState().branches[0]!.filesChanged).toBe(5);

    store.__injectCourtScenario('stale_409');
    expect(store.getState().lastCommitOutcome).toBeNull();
    expect(await store.commitSelectedBranch('minimal_surgical')).toMatchObject({ status: 'STALE_409' });

    store.__injectCourtScenario('committed_seal');
    const sealOutcome = store.getState().lastCommitOutcome;
    expect(sealOutcome?.status).toBe('COMMITTED');
    if (sealOutcome?.status === 'COMMITTED') {
      expect(sealOutcome.stampText).toBe(GNOMON_HALLMARKS.commitStampLabel);
    }

    store.__injectCourtScenario('xray_flight_recorder');
    expect(store.getState().xrayOpen).toBe(true);
    expect(store.getState().causalNodes.length).toBeGreaterThanOrEqual(7);

    store.__injectCourtScenario('formal_unsat_block');
    expect(store.getState().formalBlock?.engine).toBe('z3');
    expect(store.getState().formalBlock?.verdict).toBe('unsat');

    store.disconnect();
  });

  it('uses each authenticated WAL cursor once and stops polling after disconnect', async () => {
    const cursors: string[] = [];
    vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL) => {
      const url = new URL(String(input));
      if (url.pathname === '/healthz') return Response.json({ status: 'ok' });
      if (url.pathname === '/api/studio/flight/wal') {
        const after = url.searchParams.get('after')!;
        cursors.push(after);
        return after === '0'
          ? Response.json({ next: 16, items: [{ seq: 16, wal_seq: 3, name: 'wal.complete' }] })
          : Response.json({ next: 16, items: [] });
      }
      return Response.json({});
    }));
    const store = new GnomonStore({ getAuthToken: () => 'test-operator' });
    store.connect('http://127.0.0.1:49160');
    await vi.advanceTimersByTimeAsync(2501);
    expect(cursors).toEqual(['0', '16']);
    expect(store.getState().walSteps).toHaveLength(1);
    store.disconnect();
    await vi.advanceTimersByTimeAsync(3000);
    expect(cursors).toEqual(['0', '16']);
  });
});
