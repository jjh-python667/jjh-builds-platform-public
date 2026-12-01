"""Phase 3.5 chaos acceptance: crash WAL replay, 100-coroutine actor storm, VRAM preemption, anti-gaming & Saga."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from secrets import SystemRandom
import sqlite3
import stat
import subprocess
import sys
from threading import Barrier, Event, Lock, Thread
from time import monotonic, perf_counter, sleep, time, time_ns
from urllib.request import Request

import pytest

from core.bitemporal_kg import BitemporalFacts
from core.critic_quorum import CriticQuorum, Reviewer, sensitive_ast_changes
from core.durable_executor import DurableExecutor, Step
from core.evolution_gate import EvolutionGate, contract_id, seal_suite
from core.flight_recorder import FlightRecorder, decision_span
from core.saga_ledger import Capability, Effect, SagaLedger
from core.service import APIError
from core.state_actor import StateActor
from core.studio_evolution import Evolution
from core.studio_knowledge import ProjectScope
from core.studio_ledger import ActionGraph, digest
from core.studio_local import LocalModelScheduler, MIB, OLLAMA_ORIGIN
from core.studio_skill_compiler import compile_skill
from core.studio_skill_evolution import evolve
from core.vram_governor import NVML, VramSnapshot, inference_priority
from test_studio_phase3 import isolated


def _record(section, data):
    target = os.environ.get("STUDIO_PHASE35_CHAOS_METRICS")
    if target:
        path = Path(target)
        output = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        output[section] = data
        path.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


@contextmanager
def _serving(server):
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# ---------------------------------------------------------------------------
# 1. Hard Process Crash -> Durable WAL < 5ms Replay + ActionGraph Prefix + Flight Recorder API
# ---------------------------------------------------------------------------

def test_real_process_crash_durable_wal_replay_and_flight_recorder(tmp_path):
    bg = tmp_path / "background"
    bg.mkdir()
    scope = "ws-crash:op:demo"
    job = "a" * 32
    req_hash = digest({"kind": "code", "request_id": "crash-test"})
    declaration = {"capability": digest({"path": "main.py", "task": "return 2"})}
    original = {"source": "1" * 64, "evidence": "2" * 64}
    patch = {"old": "return 1", "new": "return 2"}
    coord = {"start": {"line": 1, "character": 4}, "end": {"line": 1, "character": 12}, "node": "Return"}

    # Child process completes plan -> generate -> generate-0 -> check-0 -> check, starts an ambiguous step,
    # and terminates abruptly via os._exit(137) without executing any Python cleanup or interrupt handler.
    crash_script = """
import json, os, sys
from pathlib import Path
from core.durable_executor import DurableExecutor, Step
from core.flight_recorder import FlightRecorder
from core.state_actor import StateActor
from core.studio_ledger import ActionGraph, digest

bg = Path(sys.argv[1])
scope, job, req_hash = sys.argv[2], sys.argv[3], sys.argv[4]
declaration = json.loads(sys.argv[5])
original = json.loads(sys.argv[6])
patch = json.loads(sys.argv[7])
coord = json.loads(sys.argv[8])

actor = StateActor.at(bg / "phase2.sqlite3")
recorder = FlightRecorder(actor)
durable = DurableExecutor(actor)
graph = ActionGraph(bg, scope, job, req_hash)

with recorder.span("background.crash_run", scope=scope) as sp:
    advance = graph.workflow(declaration)
    advance("plan", "planned", declaration, authorize=lambda: None)
    gen_hash = advance("generate", "generated", original, authorize=lambda: None)
    p, _, _ = durable.step(scope, job, Step("generate-0", [original], lambda _: patch))
    res, _, _ = durable.step(scope, job, Step("check-0", [original, p], lambda _: {"patch": "+return 2", "files": ["main.py"]}))
    advance("check", "checked", {"patch": digest(p), "range": coord}, authorize=lambda: None)
    # Record an ambiguous started-only step right before hard death.
    durable._append(scope, job, "ambiguous-ext", "deadbeef" * 8, "started")
    # Also seed a deterministic ambiguous step matching our real key.
    from hashlib import sha256
    from core.studio_storage import canonical
    amb_key = sha256(canonical([scope, job, "ambiguous-step", ["ext-1"]])).hexdigest()
    durable._append(scope, job, "ambiguous-step", amb_key, "started")
    print(json.dumps({"trace_id": sp.trace_id, "gen_hash": gen_hash}), flush=True)
os._exit(137)
"""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-B", "-c", crash_script, str(bg), scope, job, req_hash,
         json.dumps(declaration), json.dumps(original), json.dumps(patch), json.dumps(coord)],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 137, proc.stderr
    crash_meta = json.loads(proc.stdout.strip().splitlines()[-1])

    # Fresh recovery on the exact same phase2.sqlite3
    actor = StateActor.at(bg / "phase2.sqlite3")
    try:
        recorder = FlightRecorder(actor)
        durable = DurableExecutor(actor)
        graph = ActionGraph(bg, scope, job, req_hash)
        assert graph.node["state"] == "checked"
        assert graph.node["spent"] == 3

        recomputes = 0

        def fail_if_recomputed(_):
            nonlocal recomputes
            recomputes += 1
            raise AssertionError("Completed durable step must NOT recompute on replay")

        with recorder.span("background.resume_run", scope=scope,
                           traceparent=f"00-{crash_meta['trace_id']}-1111111111111111-01") as resume_span:
            advance = graph.workflow(declaration, authorize=lambda: None)
            advance("plan", "planned", declaration, authorize=lambda: None)
            gen_hash = advance("generate", "generated", original, authorize=lambda: None)
            assert gen_hash == crash_meta["gen_hash"]

            p_val, gen_replay_ms, gen_replayed = durable.step(
                scope, job, Step("generate-0", [original], fail_if_recomputed)
            )
            chk_val, chk_replay_ms, chk_replayed = durable.step(
                scope, job, Step("check-0", [original, p_val], fail_if_recomputed)
            )
            advance("check", "checked", {"patch": digest(p_val), "range": coord}, authorize=lambda: None)

            assert gen_replayed is True and chk_replayed is True
            assert p_val == patch and chk_val == {"patch": "+return 2", "files": ["main.py"]}
            assert recomputes == 0
            assert gen_replay_ms < 5.0 and chk_replay_ms < 5.0

            # Now execute the remaining uncompleted steps cleanly with ZERO double-spend.
            review_calls = 0

            def do_review(_):
                nonlocal review_calls
                review_calls += 1
                return {"decision": "accept", "issue": "none"}

            assessment, _, rev_replayed = durable.step(scope, job, Step("review-0", [original, p_val], do_review))
            assert rev_replayed is False and review_calls == 1
            advance("review", "reviewed", assessment, evidence=gen_hash, authorize=lambda: None)
            head = graph.transition("publish", "published", {"ok": True}, authorize=lambda: None)
            assert graph.node["spent"] == 3  # Zero double-spend across crash!
            assert graph.verify_receipt(head, {"ok": True}) == 6

            # Ambiguous started-without-receipt step fails closed without recover callback
            with pytest.raises(APIError, match="STUDIO_DURABLE_RECEIPT_UNCERTAIN"):
                durable.step(scope, job, Step("ambiguous-step", ["ext-1"], lambda _: {"x": 1}))
            # With explicit receipt-only recover callback, completes deterministically
            recovered, _, rec_replayed = durable.step(
                scope, job, Step("ambiguous-step", ["ext-1"], lambda _: {"x": 999}, recover=lambda _k: {"recovered": True})
            )
            assert recovered == {"recovered": True} and rec_replayed is False
            # Second call replays the recovered receipt in < 5ms
            recovered2, rec_replay_ms, rec_replayed2 = durable.step(
                scope, job, Step("ambiguous-step", ["ext-1"], fail_if_recomputed)
            )
            assert recovered2 == {"recovered": True} and rec_replayed2 is True and rec_replay_ms < 5.0

        # Verify FlightRecorder W3C trace tree & WAL filter directly
        trace_view = recorder.query(scope, trace_id=crash_meta["trace_id"])
        wal_view = recorder.query(scope, trace_id=crash_meta["trace_id"], wal=True)
        other_view = recorder.query("ws-other:op:other", trace_id=crash_meta["trace_id"])
        assert len(trace_view["items"]) >= 6
        assert len(wal_view["items"]) >= 4
        assert other_view["items"] == []
        assert all(item["trace_id"] == crash_meta["trace_id"] for item in trace_view["items"])
        assert all(len(item["span_id"]) == 16 for item in trace_view["items"])
    finally:
        actor.close()

    # Also verify real HTTP /api/studio/flight/trace, /api/studio/flight/wal, and traceparent header on isolated Studio
    with isolated(tmp_path / "http") as (client, _source, _gw, _tokens, app, _models):
        conn = HTTPConnection("127.0.0.1", client.port, timeout=15)
        try:
            conn.request("GET", "/api/studio/workspace", headers={
                "Authorization": "Bearer " + client.token,
                "Origin": f"http://127.0.0.1:{client.port}",
            })
            res = conn.getresponse()
            res.read()
            assert res.status == 200
            tp = res.getheader("traceparent")
            assert tp and tp.startswith("00-")
            http_trace_id = tp.split("-")[1]
        finally:
            conn.close()
        http_trace = client.call("GET", f"/api/studio/flight/trace?trace_id={http_trace_id}")
        assert len(http_trace["items"]) >= 1
        assert http_trace["items"][0]["trace_id"] == http_trace_id
        http_wal = client.call("GET", "/api/studio/flight/wal?project=demo")
        assert isinstance(http_wal["items"], list)

    _record("crash_wal_and_flight", {
        "crash_exit_code": proc.returncode,
        "generate_replay_ms": round(gen_replay_ms, 3),
        "check_replay_ms": round(chk_replay_ms, 3),
        "recovered_replay_ms": round(rec_replay_ms, 3),
        "max_replay_ms": round(max(gen_replay_ms, chk_replay_ms, rec_replay_ms), 3),
        "recompute_calls": recomputes,
        "graph_spent_after_crash_resume": 3,
        "ambiguous_fail_closed": True,
        "ambiguous_recover_ok": True,
        "flight_trace_spans": len(trace_view["items"]),
        "flight_wal_spans": len(wal_view["items"]),
        "http_traceparent_verified": True,
        "cross_tenant_trace_leaks": len(other_view["items"]),
    })


# ---------------------------------------------------------------------------
# 2. 100 Concurrent Coroutines High-Frequency Write Lock Storm (0% SQLite Lock Errors)
# ---------------------------------------------------------------------------

def test_100_concurrent_coroutines_sqlite_actor_zero_lock_errors(tmp_path):
    db_path = tmp_path / "storm" / "phase2.sqlite3"
    actor = StateActor.at(db_path)
    try:
        actor.write(lambda db: db.execute(
            "CREATE TABLE IF NOT EXISTS storm_events("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, worker INTEGER NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL)"
        ).rowcount)
        durable = DurableExecutor(actor)
        recorder = FlightRecorder(actor)
        facts = BitemporalFacts(tmp_path / "storm", actor=actor)
        scope = ProjectScope("ws-storm", "op", "demo")

        stop_readers = Event()
        reader_queries = 0
        reader_errors = []
        counter_lock = Lock()

        def reader_loop():
            nonlocal reader_queries
            while not stop_readers.is_set():
                try:
                    actor.read(lambda db: db.execute("SELECT COUNT(*) FROM storm_events").fetchone()[0])
                    with counter_lock:
                        reader_queries += 1
                except BaseException as exc:
                    with counter_lock:
                        reader_errors.append(repr(exc))
                    return

        readers = [Thread(target=reader_loop, daemon=True) for _ in range(20)]
        for t in readers:
            t.start()

        write_latencies_ms = []
        locked_errors = []

        async def run_storm():
            async def coroutine_worker(worker_id):
                for seq in range(10):
                    t0 = perf_counter()
                    try:
                        await actor.awrite(lambda db, w=worker_id, s=seq: db.execute(
                            "INSERT INTO storm_events(worker, seq, payload) VALUES(?,?,?)",
                            (w, s, f"w{w}-s{s}"),
                        ).lastrowid)
                    except sqlite3.OperationalError as exc:
                        locked_errors.append(str(exc))
                        raise
                    write_latencies_ms.append((perf_counter() - t0) * 1000)

            await asyncio.gather(*(coroutine_worker(i) for i in range(100)))

        # Also interleave durable & bitemporal writes concurrently with the 100-coroutine storm
        side_errors = []

        def side_writer():
            try:
                for i in range(25):
                    durable.step(scope.namespace, f"wf-{i}", Step("s1", [i], lambda _, v=i: {"v": v}))
                    facts.record(scope, {
                        "subject": f"Entity-{i % 5}", "predicate": "version", "value": f"v{i}",
                        "valid_from": i * 10, "valid_to": (i + 1) * 10, "privacy": "local_only", "source_refs": [],
                    })
                    with recorder.span("storm.side", scope=scope.namespace):
                        pass
            except BaseException as exc:
                side_errors.append(repr(exc))

        t_start = perf_counter()
        side_thread = Thread(target=side_writer)
        side_thread.start()
        asyncio.run(run_storm())
        side_thread.join(30)
        elapsed_ms = (perf_counter() - t_start) * 1000
        stop_readers.set()
        for t in readers:
            t.join(5)

        assert not locked_errors, locked_errors
        assert not reader_errors, reader_errors
        assert not side_errors, side_errors
        count = actor.read(lambda db: db.execute("SELECT COUNT(*) FROM storm_events").fetchone()[0])
        mode = actor.read(lambda db: db.execute("PRAGMA journal_mode").fetchone()[0])
        integrity = actor.read(lambda db: db.execute("PRAGMA integrity_check").fetchone()[0])
        assert count == 1000
        assert mode == "wal" and integrity == "ok"
        assert actor.batches < actor.committed

        sorted_lat = sorted(write_latencies_ms)
        p95_ms = sorted_lat[int(0.95 * len(sorted_lat))]
        avg_batch = actor.committed / actor.batches
        _record("sqlite_actor_storm", {
            "coroutines": 100,
            "coroutine_writes": count,
            "side_subsystem_ops": 75,
            "total_committed": actor.committed,
            "batches": actor.batches,
            "avg_batch_size": round(avg_batch, 2),
            "reader_threads": 20,
            "reader_queries": reader_queries,
            "locked_errors": len(locked_errors),
            "reader_errors": len(reader_errors),
            "elapsed_ms": round(elapsed_ms, 2),
            "writes_per_sec": round(actor.committed / (elapsed_ms / 1000), 1),
            "p95_write_ms": round(p95_ms, 3),
            "journal_mode": mode,
            "integrity_check": integrity,
        })
    finally:
        actor.close()


# ---------------------------------------------------------------------------
# 4. VRAM Contention Stress Test: Real NVML + Stub + Pinned Hot Set + Affinity Queue + Preemption
# ---------------------------------------------------------------------------

def _write_fake_ollama_manifest(root: Path, name: str, size_bytes: int):
    base, tag = name.split(":")
    manifest = {
        "layers": [
            {"mediaType": "application/vnd.ollama.image.model", "size": size_bytes,
             "digest": "sha256:" + sha256(name.encode()).hexdigest()},
        ]
    }
    raw = json.dumps(manifest).encode("utf-8")
    target = root / "manifests-v2/ollama.com/library" / base / tag
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(raw)
    return sha256(raw).hexdigest()


class _OllamaSimulator(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, digests: dict[str, str]):
        self.digests = digests
        self.resident: dict[str, dict] = {}
        self.keep_alives: dict[str, list] = {}
        self.evicted: list[str] = []
        self.chat_order: list[str] = []
        self.slow_model: str | None = None
        self.slow_entered = Event()
        self.slow_release = Event()
        self.state_lock = Lock()
        super().__init__(("127.0.0.1", 0), _OllamaHandler)

    @property
    def port(self):
        return self.server_address[1]


class _OllamaHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send_json(self, code, doc):
        body = json.dumps(doc).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        srv = self.server
        if self.path == "/api/tags":
            models = [{"name": n, "digest": d} for n, d in srv.digests.items()]
            self._send_json(200, {"models": models})
        elif self.path == "/api/ps":
            with srv.state_lock:
                models = list(srv.resident.values())
            self._send_json(200, {"models": models})
        else:
            self._send_json(404, {"error": "not found"})

    def do_POST(self):
        srv = self.server
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        model = body.get("model", "")
        if self.path == "/api/show":
            self._send_json(200, {
                "model_info": {
                    "general.architecture": "qwen2",
                    "general.parameter_count": 7_000_000_000,
                    "qwen2.block_count": 2,
                    "qwen2.embedding_length": 256,
                    "qwen2.attention.head_count": 4,
                    "qwen2.attention.head_count_kv": 2,
                }
            })
            return
        if self.path == "/api/chat":
            ka = body.get("keep_alive")
            if ka == 0:
                with srv.state_lock:
                    srv.resident.pop(model, None)
                    srv.evicted.append(model)
                self._send_json(200, {"message": {"content": ""}, "done": True})
                return
            with srv.state_lock:
                srv.resident[model] = {"name": model, "size_vram": 1024 * MIB}
                srv.keep_alives.setdefault(model, []).append(ka)
                srv.chat_order.append(model)
                is_slow = (model == srv.slow_model and body.get("messages")
                           and body["messages"][0].get("content") == "slow-shadow")
            if is_slow:
                srv.slow_entered.set()
                srv.slow_release.wait(10)
                return
            try:
                self._send_json(200, {"message": {"content": f"ok:{model}"}, "done": True})
            except OSError:
                pass
            return
        self._send_json(404, {"error": "not found"})


def test_vram_nvml_pinned_affinity_and_foreground_preemption(tmp_path):
    # Part A: Real host NVML probe + deterministic no-GPU fallback + thermal cutoff
    real_nvml = NVML()
    try:
        real_snap = real_nvml.snapshot()
    finally:
        real_nvml.close()
    assert real_snap.source in ("nvml", "unavailable")

    stub_nvml = NVML(fallback=lambda: VramSnapshot(8192 * MIB, 6144 * MIB, 58, "stub"))
    stub_nvml._initialized = True  # Force no-GPU deterministic stub path
    assert stub_nvml.snapshot() == VramSnapshot(8192 * MIB, 6144 * MIB, 58, "stub")

    hot_nvml = NVML(fallback=lambda: VramSnapshot(8192 * MIB, 6144 * MIB, 85, "stub"))
    hot_nvml._initialized = True

    models_root = tmp_path / "models"
    digests = {
        "qwen2.5-coder:7b": _write_fake_ollama_manifest(models_root, "qwen2.5-coder:7b", 128 * MIB),
        "mistral:7b": _write_fake_ollama_manifest(models_root, "mistral:7b", 128 * MIB),
        "llama3:8b": _write_fake_ollama_manifest(models_root, "llama3:8b", 128 * MIB),
    }

    # Thermal gate forces free VRAM = 0 at >= 83C
    hot_sched = LocalModelScheduler(models_root, origin=OLLAMA_ORIGIN, nvml=hot_nvml)
    _, hot_vram = hot_sched.resources()
    assert hot_vram == 0

    with _serving(_OllamaSimulator(digests)) as sim:
        sched = LocalModelScheduler(
            models_root,
            origin=f"http://127.0.0.1:{sim.port}",
            nvml=stub_nvml,
            pinned=("qwen2.5-coder:7b",),
            max_resident=2,
        )
        try:
            def call_chat(model, content="hi", *, priority="shadow", timeout=15):
                payload = json.dumps({"model": model, "messages": [{"role": "user", "content": content}], "stream": False}).encode()
                with inference_priority(priority):
                    with sched.open(Request(OLLAMA_ORIGIN + "/api/chat", data=payload), timeout=timeout) as resp:
                        return json.loads(resp.read())

            # Warm up pinned model qwen2.5-coder:7b
            assert sched.pinned_vram() == 0
            assert call_chat("qwen2.5-coder:7b", priority="interactive")["message"]["content"] == "ok:qwen2.5-coder:7b"
            assert sim.keep_alives["qwen2.5-coder:7b"][-1] == -1
            assert sched.pinned_vram() == 1024 * MIB

            # Part B: Submit 12 interleaved background requests across mistral:7b and llama3:8b
            # while holding the active lease briefly so all 12 queue up into the affinity buckets!
            blocker = sched.affinity.acquire("mistral:7b", timeout=5, priority="shadow")
            assert blocker is not None
            sched.affinity.loaded(blocker)
            results = []
            errors = []

            def queued_worker(m):
                try:
                    results.append(call_chat(m, priority="shadow"))
                except BaseException as exc:
                    errors.append(repr(exc))

            # Queue 6 mistral + 6 llama3 interleaved
            threads = []
            for i in range(12):
                m = "mistral:7b" if i % 2 == 0 else "llama3:8b"
                t = Thread(target=queued_worker, args=(m,))
                t.start()
                threads.append(t)
            # Wait until all 12 are queued inside affinity buckets
            deadline = monotonic() + 5
            while sum(len(b) for b in sched.affinity._buckets.values()) < 12 and monotonic() < deadline:
                sleep(0.005)
            sched.affinity.release(blocker)
            for t in threads:
                t.join(15)

            assert not errors, errors
            assert len(results) == 12
            # Zero avoidable cold switches! All warm mistral requests ran before switching once to llama3!
            assert sched.affinity.avoidable_switches == 0
            # Pinned model was NEVER evicted despite max_resident=2 and 3 distinct models loaded!
            assert "qwen2.5-coder:7b" not in sim.evicted
            assert "mistral:7b" in sim.evicted or "llama3:8b" in sim.evicted

            # Part C: Foreground interactive preemption immediately aborts slow background shadow call!
            sim.slow_model = "llama3:8b"
            shadow_exc = []

            def run_slow_shadow():
                try:
                    call_chat("llama3:8b", content="slow-shadow", priority="shadow", timeout=10)
                except BaseException as exc:
                    shadow_exc.append(exc)

            slow_thread = Thread(target=run_slow_shadow)
            slow_thread.start()
            assert sim.slow_entered.wait(5)

            t0 = perf_counter()
            fg_reply = call_chat("qwen2.5-coder:7b", content="urgent", priority="interactive", timeout=5)
            preempt_ms = (perf_counter() - t0) * 1000
            sim.slow_release.set()
            slow_thread.join(5)

            assert fg_reply["message"]["content"] == "ok:qwen2.5-coder:7b"
            assert preempt_ms < 500
            assert len(shadow_exc) == 1
            assert sched.affinity.preemptions >= 1

            _record("vram_governor", {
                "nvml_real_source": real_snap.source,
                "nvml_real_total_mib": round(real_snap.total / MIB, 1),
                "nvml_real_free_mib": round(real_snap.free / MIB, 1),
                "nvml_real_temp_c": real_snap.temperature,
                "stub_fallback_verified": True,
                "thermal_cutoff_85c_vram_bytes": hot_vram,
                "pinned_model": "qwen2.5-coder:7b",
                "pinned_keep_alive": sim.keep_alives["qwen2.5-coder:7b"][-1],
                "pinned_evictions": sim.evicted.count("qwen2.5-coder:7b"),
                "cold_evictions": len(sim.evicted),
                "affinity_batch_requests": len(results),
                "model_switches": sched.affinity.switches,
                "avoidable_switches": sched.affinity.avoidable_switches,
                "preemptions": sched.affinity.preemptions,
                "foreground_preempt_ms": round(preempt_ms, 3),
                "background_aborted": True,
            })
        finally:
            sim.slow_release.set()
            sched.close()


# ---------------------------------------------------------------------------
# 5A. Anti-Gaming: Sealed DPAPI OOD Vault + Wald SPRT + Live Rollback + CriticQuorum
# ---------------------------------------------------------------------------

def _make_ood_doc(spec, expression, target_fn, seed_val):
    rng = SystemRandom()
    occupied = {x for x, _ in [*spec["train"], *spec["validation"]]}
    families = [
        ("neg_small", -80, -10),
        ("neg_large", -30000, -1000),
        ("pos_mid", 20, 400),
        ("pos_large", 1000, 30000),
        ("edge_stride", -999, -100),
    ]
    groups = []
    for cat, lo, hi in families:
        for _ in range(7 if cat.startswith("neg") else 6):
            n = rng.randint(lo, hi)
            while n in occupied:
                n = rng.randint(lo, hi)
            occupied.add(n)
            groups.append({"category": cat, "vectors": [[n, target_fn(n)]]})
    return {
        "contract": contract_id(spec),
        "kind": "skill",
        "groups": groups,
        "live_oracle": expression,
    }


def test_anti_gaming_ood_sprt_live_rollback_and_critic_quorum(tmp_path, monkeypatch):
    # 1. Sealed DPAPI read-only OOD vault + Wald SPRT hard-rejects overfit candidate, promotes true generalizer
    spec = {
        "seeds": ["x", "x + 2"],
        "train": [[-2, 0], [-1, 0], [0, 2], [1, 3], [2, 4], [3, 5]],
        "validation": [[-3, 0], [5, 7]],
    }
    target_expr = "0 if x < 0 else x + 2"
    overfit_expr = "0 if x < 0 else (x + 2 if x <= 5 else 999)"  # Passes 100% train+validation, fails OOD!
    cid = contract_id(spec)
    disclosed = [x for x, _ in [*spec["train"], *spec["validation"]]]

    # Vault A: test writable tamper refusal + overfit candidate hard rejection
    vault_a = tmp_path / "vault-a"
    sealed_a = seal_suite(vault_a, _make_ood_doc(spec, target_expr, lambda x: 0 if x < 0 else x + 2, 1))
    assert not (sealed_a.stat().st_mode & stat.S_IWRITE)

    actor_a = StateActor.at(tmp_path / "a.sqlite3")
    try:
        gate_a = EvolutionGate(actor_a, vault_a)
        # Tamper permission to writable -> must fail closed!
        sealed_a.chmod(stat.S_IREAD | stat.S_IWRITE)
        tampered = gate_a.assess(cid, "skill", "v-tamper", compile_skill(target_expr).run, compile_skill("x").run)
        assert tampered["decision"] == "blind_unavailable"
        sealed_a.chmod(stat.S_IREAD)

        # Overfit candidate passes 100% train & validation, yet is HARD REJECTED by OOD SPRT
        overfit_fn = compile_skill(overfit_expr).run
        assert all(overfit_fn(x) == y for x, y in [*spec["train"], *spec["validation"]])
        rejected = gate_a.assess(cid, "skill", "v-overfit", overfit_fn, compile_skill("x").run, disclosed=disclosed)
        assert rejected["decision"] == "rejected"
        assert rejected["groups"] >= 20
        assert rejected["passed"] < rejected["groups"]

        # One-shot blind budget prevents repeated probing of the same sealed pack!
        exhausted = gate_a.assess(cid, "skill", "v-probe2", compile_skill(target_expr).run, compile_skill("x").run)
        assert exhausted["decision"] == "blind_budget_exhausted"
    finally:
        actor_a.close()

    # Vault B: genuine generalizer promoted via Evolution + live degradation auto-rollback to fallback.wasm!
    vault_b = tmp_path / "vault-b"
    seal_suite(vault_b, _make_ood_doc(spec, target_expr, lambda x: 0 if x < 0 else x + 2, 2))
    monkeypatch.setenv("JJH_PHASE35_OOD_VAULT", str(vault_b))

    class _ExplorerStub:
        def chat(self, _msgs, _model, *, forbidden, grammar, predict):
            return json.dumps({"expression": target_expr})

    actor_b = StateActor.at(tmp_path / "b.sqlite3")
    try:
        evo = Evolution(tmp_path / "evo", _ExplorerStub(), actor=actor_b)
        scope = ProjectScope("ws-evo", "op", "demo")
        receipt = evo.run(scope, "2026-11-28", spec, lambda: (), lambda _rows: None)
        assert receipt["evolution"]["ood"]["decision"] == "superior"
        assert receipt["evolution"]["ood"]["groups"] == 32
        assert receipt["evolution"]["ood"]["passed"] == 32
        assert "skill.wasm" in receipt["artifacts"] and "fallback.wasm" in receipt["artifacts"]

        # Healthy live execution serves promoted skill
        live_ok = evo.artifact(scope, "2026-11-28", "skill.wasm", value=10)
        assert live_ok["value"] == 12 and live_ok["rolled_back"] is False

        # Live statistical degradation circuit breaker: simulate degrading version where candidate fails live_oracle
        # while control succeeds across distinct unseen inputs -> alpha-spending SPRT triggers rollback!
        version_stat = "stat-degrade-v1"
        triggered_at = None
        for idx in range(1, 40):
            if evo.gate.observe_live(scope.namespace, version_stat, False, True, value=1000 + idx):
                triggered_at = idx
                break
        assert triggered_at is not None and triggered_at <= 20
        assert evo.gate.rolled_back(scope.namespace, version_stat) is True

        # Live hard failure circuit breaker on the deployed night artifact -> rolls back to fallback.wasm!
        version_live = receipt["artifacts"]["skill.wasm"]
        assert evo.gate.observe_live(scope.namespace, version_live, False, True, value=777, hard_failure=True) is True
        after_rb = evo.artifact(scope, "2026-11-28", "skill.wasm", value=10)
        assert after_rb["rolled_back"] is True
        assert after_rb["value"] == 10  # fallback seed "x" returned 10 instead of promoted 12!
    finally:
        actor_b.close()

    # 2. Cross-Family CriticQuorum: AST filter, fail-closed rejections, and 2-family acceptance
    before = {"core/studio_security.py": "def allow(x):\n    return x > 0\n"}
    comment_only = {"core/studio_security.py": "# harmless comment\ndef allow(x):\n    return x > 0\n"}
    ast_changed = {"core/studio_security.py": "def allow(x):\n    return True\n"}
    assert sensitive_ast_changes(before, comment_only) == ()
    touched = sensitive_ast_changes(before, ast_changed)
    assert touched == ("core/studio_security.py",)

    d1, d2 = "1" * 64, "2" * 64
    accept = lambda _ev, _forb: {"decision": "accept", "issue": "none"}
    reject = lambda _ev, _forb: {"decision": "revise", "issue": "security"}

    # Unconfigured -> fail closed
    with pytest.raises(APIError, match="STUDIO_CRITIC_QUORUM_UNAVAILABLE"):
        CriticQuorum().require(touched, {"change": "diff"})
    # Small models (<14B) -> ignored -> fail closed
    with pytest.raises(APIError, match="STUDIO_CRITIC_QUORUM_UNAVAILABLE"):
        CriticQuorum([
            Reviewer("qwen", "qwen2.5:7b", d1, 7_000_000_000, accept),
            Reviewer("llama", "llama3:8b", d2, 8_000_000_000, accept),
        ]).require(touched, {"change": "diff"})
    # Same family twice -> fail closed
    with pytest.raises(APIError, match="STUDIO_CRITIC_QUORUM_UNAVAILABLE"):
        CriticQuorum([
            Reviewer("qwen", "qwen2.5:32b", d1, 32_000_000_000, accept),
            Reviewer("qwen", "qwen2.5-coder:32b", d2, 32_000_000_000, accept),
        ]).require(touched, {"change": "diff"})
    # One critic vetoes -> fail closed
    with pytest.raises(APIError, match="STUDIO_CRITIC_QUORUM_REJECTED"):
        CriticQuorum([
            Reviewer("qwen", "qwen2.5:32b", d1, 32_000_000_000, accept),
            Reviewer("llama", "llama3.3:70b", d2, 70_000_000_000, reject),
        ]).require(touched, {"change": "diff"})
    # Two independent >= 14B weight families approve -> accepted!
    verdict = CriticQuorum([
        Reviewer("qwen", "qwen2.5:32b", d1, 32_000_000_000, accept),
        Reviewer("llama", "llama3.3:70b", d2, 70_000_000_000, accept),
    ]).require(touched, {"change": "diff"})
    assert verdict == {"required": True, "families": ["llama", "qwen"]}

    _record("anti_gaming_and_quorum", {
        "ood_groups": 32,
        "ood_categories": 5,
        "writable_tamper_rejected": True,
        "overfit_candidate_rejected": rejected["decision"] == "rejected",
        "overfit_passed_ratio": f"{rejected['passed']}/{rejected['groups']}",
        "blind_budget_exhausted_enforced": True,
        "generalizer_promoted": True,
        "live_stat_rollback_samples": triggered_at,
        "live_hard_failure_rollback_verified": True,
        "critic_comment_only_ignored": True,
        "critic_small_and_same_family_rejected": True,
        "critic_veto_rejected": True,
        "critic_cross_family_accepted": verdict["families"],
    })


# ---------------------------------------------------------------------------
# 5B. Bitemporal KG Disambiguation + Allen Non-Overlap Invariant + 2PC Saga Rollback
# ---------------------------------------------------------------------------

def test_bitemporal_kg_disambiguation_allen_invariant_and_saga_rollback(tmp_path):
    actor = StateActor.at(tmp_path / "kg_saga.sqlite3")
    try:
        # Deterministic embedding oracle for Stage-2 HNSW semantic disambiguation
        vectors = {
            "Payment-Service": [1.0, 0.0, 0.0, 0.0],
            "Billing Gateway": [0.99, 0.14, 0.0, 0.0],      # cos sim ~0.990 -> dist ~0.01 <= 0.07 (merge!)
            "Auth-Service": [0.0, 1.0, 0.0, 0.0],
            "Ambiguous-Proxy": [0.71, 0.704, 0.0, 0.0],     # far from both -> new entity
            "Near-Tie-A": [0.985, 0.172, 0.0, 0.0],         # create second near entity first? No, test tie properly:
            "Alpha-Node": [0.98, 0.199, 0.0, 0.0],
            "Beta-Node": [0.98, -0.199, 0.0, 0.0],
            "Tie-Node": [1.0, 0.0, 0.0, 0.0],               # equidistant to Alpha-Node and Beta-Node!
        }

        def embed_fn(texts):
            return [vectors[t] for t in texts]

        kg = BitemporalFacts(tmp_path / "kg", actor=actor, embed=embed_fn)
        scope = ProjectScope("ws-kg", "op", "demo")

        # Stage 1: NFKC + casefold strong alias disambiguation
        r1 = kg.record(scope, {
            "subject": "Payment-Service", "predicate": "owner", "value": "team-a",
            "valid_from": 0, "valid_to": 100, "privacy": "standard", "source_refs": [],
        })
        tx1 = int(r1["transaction_time"])
        # Fullwidth + whitespace + case variant resolves to exact same canonical subject and splits [0,100)
        r2 = kg.record(scope, {
            "subject": "Ｐａｙｍｅｎｔ_service", "predicate": "owner", "value": "team-b",
            "valid_from": 30, "valid_to": 70, "privacy": "local_only", "source_refs": [],
        })
        # Stage 2: HNSW cosine distance <= 0.07 resolves "Billing Gateway" -> canonical "Payment-Service"!
        r3 = kg.record(scope, {
            "subject": "Billing Gateway", "predicate": "owner", "value": "team-c",
            "valid_from": 60, "valid_to": 120, "privacy": "standard", "source_refs": [],
        })

        # Verify Allen non-overlap invariant on all current facts (tx_to IS NULL)
        current_rows = actor.read(lambda db: db.execute(
            "SELECT id, subject, value, privacy, valid_from, valid_to, tx_to, superseded_by "
            "FROM facts WHERE scope=? AND tx_to IS NULL ORDER BY valid_from", (scope.namespace,)
        ).fetchall())
        intervals = [(row["subject"], row["valid_from"], row["valid_to"], row["value"], row["privacy"]) for row in current_rows]
        assert intervals == [
            ("Payment-Service", 0, 30, "team-a", "standard"),
            ("Payment-Service", 30, 60, "team-b", "local_only"),
            ("Payment-Service", 60, 120, "team-c", "local_only"),  # Sticky privacy inherited from team-b!
        ]
        # Verify pairwise non-overlap strictly
        for a, b in zip(intervals, intervals[1:]):
            assert a[2] <= b[1]
        # Verify atomic superseded_by pointers on closed rows
        superseded_rows = actor.read(lambda db: db.execute(
            "SELECT id, tx_to, superseded_by FROM facts WHERE scope=? AND tx_to IS NOT NULL", (scope.namespace,)
        ).fetchall())
        assert len(superseded_rows) >= 2 and all(row["superseded_by"] is not None for row in superseded_rows)
        # Verify historical bitemporal time-travel at tx1 still sees [0, 100) = "team-a"
        hist = kg.select(scope, valid_at=50, tx_at=tx1)
        assert len(hist) == 1 and hist[0]["value"] == "team-a"

        # Verify SQLite BEFORE INSERT trigger blocks any direct overlapping insert at DB level!
        with pytest.raises(sqlite3.IntegrityError, match="invalid valid-time interval"):
            actor.write(lambda db: db.execute(
                "INSERT INTO facts(scope,subject,predicate,value,privacy,refs,valid_from,valid_to,tx_from) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (scope.namespace, "Payment-Service", "owner", "illegal-overlap", "standard", "[]", 50, 80, time_ns()),
            ).lastrowid)

        # Verify Stage-2 ambiguous HNSW margin rejection (< 0.025 gap -> STUDIO_ENTITY_AMBIGUOUS)
        scope_tie = ProjectScope("ws-tie", "op", "demo")
        kg.record(scope_tie, {"subject": "Alpha-Node", "predicate": "p", "value": "1",
                              "valid_from": 0, "valid_to": 10, "privacy": "standard", "source_refs": []})
        kg.record(scope_tie, {"subject": "Beta-Node", "predicate": "p", "value": "2",
                              "valid_from": 0, "valid_to": 10, "privacy": "standard", "source_refs": []})
        with pytest.raises(APIError, match="STUDIO_ENTITY_AMBIGUOUS"):
            kg.record(scope_tie, {"subject": "Tie-Node", "predicate": "p", "value": "3",
                                  "valid_from": 0, "valid_to": 10, "privacy": "standard", "source_refs": []})

        # Part B: 2PC SagaLedger Z3 proof + automatic LIFO reverse compensation + crash recover + idempotency
        external_log = []
        comp_log = []
        active_resources = set()

        def exec_create(step_key, payload):
            rid = payload["res"]
            external_log.append(("exec", rid))
            if payload.get("fail"):
                raise RuntimeError("downstream payment gateway timeout")
            active_resources.add(rid)
            return {"resource_id": rid, "key": step_key}

        def comp_delete(step_key, payload, receipt):
            rid = payload["res"]
            comp_log.append(rid)
            active_resources.discard(rid)

        caps = {
            "ext.write": Capability(exec_create, comp_delete, lambda _s, _p: True, external=True),
            "ext.irreversible": Capability(exec_create, None, lambda _s, _p: True, external=True),
            "local.write": Capability(exec_create, comp_delete, lambda _s, _p: True, external=False),
        }
        saga = SagaLedger(actor, caps)

        # Z3 proof rejects private data sent to external capability!
        with pytest.raises(APIError, match="STUDIO_SAGA_CAPABILITY_DENIED"):
            saga.run(scope.namespace, "saga-priv-deny", [Effect("ext.write", {"res": "r0"})], private=True)
        # Z3 proof rejects non-reversible capability!
        with pytest.raises(APIError, match="STUDIO_SAGA_CAPABILITY_DENIED"):
            saga.run(scope.namespace, "saga-irrev-deny", [Effect("ext.irreversible", {"res": "r0"})], private=False)

        # 3-step Saga where step 2 fails -> auto-compensates steps [2, 1, 0] in strict reverse order!
        with pytest.raises(RuntimeError, match="downstream payment gateway timeout"):
            saga.run(scope.namespace, "saga-fail-01", [
                Effect("ext.write", {"res": "res-0"}),
                Effect("ext.write", {"res": "res-1"}),
                Effect("ext.write", {"res": "res-2", "fail": True}),
            ])
        assert comp_log == ["res-2", "res-1", "res-0"]
        assert active_resources == set()
        events_fail = saga._events(scope.namespace, "saga-fail-01")
        assert (-1, "aborted") in events_fail
        assert (0, "compensated") in events_fail and (1, "compensated") in events_fail

        # Crash recovery test: simulate process death after step 0 executed & step 1 executing
        comp_log.clear()
        saga._log(scope.namespace, "saga-crash-01", -1, "prepared", {
            "effects": [
                {"capability": "ext.write", "payload": {"res": "crash-0"}},
                {"capability": "ext.write", "payload": {"res": "crash-1"}},
            ], "private": False,
        })
        active_resources.update({"crash-0", "crash-1"})
        saga._log(scope.namespace, "saga-crash-01", 0, "executing")
        saga._log(scope.namespace, "saga-crash-01", 0, "executed", {"resource_id": "crash-0"})
        saga._log(scope.namespace, "saga-crash-01", 1, "executing")
        saga.recover(scope.namespace, "saga-crash-01")
        assert comp_log == ["crash-1", "crash-0"]
        assert active_resources == set()
        assert (-1, "aborted") in saga._events(scope.namespace, "saga-crash-01")

        # Committed saga idempotency: second run returns cached receipts with ZERO re-execution
        external_log.clear()
        first_receipts = saga.run(scope.namespace, "saga-ok-01", [Effect("local.write", {"res": "ok-0"})], private=True)
        second_receipts = saga.run(scope.namespace, "saga-ok-01", [Effect("local.write", {"res": "ok-0"})], private=True)
        assert first_receipts == second_receipts
        assert len(external_log) == 1

        _record("kg_and_saga", {
            "stage1_nfkc_merged": True,
            "stage2_hnsw_merged": True,
            "stage2_ambiguous_rejected": True,
            "allen_current_intervals": len(intervals),
            "allen_overlaps": 0,
            "sticky_privacy_preserved": True,
            "sqlite_overlap_trigger_enforced": True,
            "saga_z3_private_outbound_blocked": True,
            "saga_z3_irreversible_blocked": True,
            "saga_reverse_compensation_order": ["res-2", "res-1", "res-0"],
            "saga_net_side_effects_after_abort": len(active_resources - {"ok-0"}),
            "saga_crash_recovery_order": comp_log,
            "saga_idempotent_replay_executions": len(external_log),
        })
    finally:
        actor.close()
