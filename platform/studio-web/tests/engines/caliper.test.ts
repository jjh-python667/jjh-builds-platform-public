import { describe, expect, it } from "vitest";
import { findDiffFile, lockedOffset, nextHunk, parseCaliperCommand, replayContext } from "../../src/engines/caliper";
import { buildDossier } from "../../src/engines/dossier";
import { createVirtualDiffEngine } from "../../src/engines/virtualDiffEngine";
import { generate10kMultiFileDiff, GnomonStore } from "../../src/store/gnomonStore";

describe("Phase 4C instruments", () => {
  it("parses strict WAL sequences, file paths, spans and sovereignty", () => {
    expect(parseCaliperCommand(" #023 ")).toEqual({ kind: "replay", seq: 23 });
    expect(parseCaliperCommand("@ core/tool.py")).toEqual({ kind: "file", query: "core/tool.py" });
    expect(parseCaliperCommand("!relay.sign")).toEqual({ kind: "trace", query: "relay.sign" });
    expect(parseCaliperCommand(" local ")).toEqual({ kind: "sovereignty", local: true });
    expect(parseCaliperCommand("CLOUD")).toEqual({ kind: "sovereignty", local: false });
    for (const bad of ["#0", "#-1", "#1.2", "#9007199254740992", "@ ", "! ", "local extra"]) {
      expect(parseCaliperCommand(bad)).toBeNull();
    }
  });

  it("slices both 10k lanes, resolves file starts and jumps between hunks", () => {
    const left = generate10kMultiFileDiff("minimal_surgical").diffLines;
    const right = generate10kMultiFileDiff("architectural_fix").diffLines;
    const engine = createVirtualDiffEngine();
    const top = 125_000;
    const a = engine.computeSlice(left, top, 200, 20);
    const b = engine.computeSlice(right, lockedOffset(top, 199_800, 199_800), 200, 20);
    expect(a.startIndex).toBe(b.startIndex);
    expect(a.visibleLines).toHaveLength(b.visibleLines.length);
    expect(a.visibleLines.length).toBeLessThan(30);
    expect(a.visibleLines[0].content).not.toBe(b.visibleLines[0].content);
    expect(findDiffFile(left, "CORE\\flight_recorder.py")).toBeGreaterThan(0);
    expect(findDiffFile(left, "flight_recorder.py")).toBe(findDiffFile(left, "core/flight_recorder.py"));
    expect(nextHunk(left, 0, 1)).toBe(125);
    expect(nextHunk(left, 125, -1)).toBe(0);
    expect(nextHunk(left, 0, -1)).toBeNull();
    expect(lockedOffset(top, 250_000, 100_000)).toBe(50_000);
    expect(lockedOffset(50, 0, 100)).toBe(0);
  });

  it("pins the historical frame, removes future context and returns to the previous view", async () => {
    const store = new GnomonStore();
    store.__injectCourtScenario("zen_active");
    const start = store.getState();
    store.lockReplay(start.walSteps[22]);
    const locked = store.getState();
    expect(locked.replay?.step.seq).toBe(23);
    expect(locked.xrayOpen).toBe(true);
    const history = replayContext(locked.replay!);
    expect(history.reached.size).toBeLessThan(start.causalNodes.length);
    expect(history.reached.size).toBeGreaterThan(0);
    expect(history.steps.at(-1)?.seq).toBe(23);
    expect(history.merkleRoot).toBe(start.walSteps[22].merkleRoot);
    expect(history.messages).toHaveLength(0);
    const frame = locked.replay!;
    const exact = "1795837800000000100";
    const next = "1795837800000000200";
    const at = Date.parse(frame.step.timestampIso);
    const step = { ...frame.step, timestampNs: exact };
    const sameMillisecond = replayContext({
      ...frame,
      step,
      walSteps: [step, { ...step, seq: 24, timestampNs: next }],
      causalNodes: [
        { ...frame.causalNodes[0], timestampMs: at, timestampNs: exact },
        { ...frame.causalNodes[1], timestampMs: at, timestampNs: next },
      ],
    });
    expect(sameMillisecond.steps.map(({ seq }) => seq)).toEqual([23]);
    expect([...sameMillisecond.reached]).toEqual([frame.causalNodes[0].id]);
    await expect(store.toggleLocalOnly(true)).rejects.toThrow("只读");
    store.lockReplay(start.walSteps[25]);
    expect(store.getState().replay?.step.seq).toBe(26);
    store.returnToPresent();
    expect(store.getState().replay).toBeUndefined();
    expect(store.getState().xrayOpen).toBe(start.xrayOpen);
  });

  it("exports a self-contained printable dossier and escapes external strings", () => {
    const store = new GnomonStore();
    store.__injectCourtScenario("committed_seal");
    const state = store.getState();
    const html = buildDossier({
      ...state,
      telemetry: { ...state.telemetry, releaseId: '<img src=x onerror="alert(1)">' },
    }, "2026-11-28T12:34:56.789Z");
    for (const section of ["merkle", "wal", "verdicts", "shutter", "diff"]) {
      expect(html).toContain('id="' + section + '"');
    }
    expect(html).toContain("EDITION B");
    expect(html).toContain("工匠 · 落锁");
    expect(html).toContain("@media print");
    expect(html).toContain("&lt;img");
    expect(html).not.toContain("<img");
    expect(html).not.toContain("<script");
    store.lockReplay(state.walSteps[22]);
    const replay = buildDossier(store.getState(), "2026-11-28T12:34:56.789Z");
    expect(replay).toContain("CHRONOS / WAL #23");
    expect(replay).not.toContain("工匠 · 落锁");
    expect(replay).not.toContain("wal-cal01-0024");
  });
});
