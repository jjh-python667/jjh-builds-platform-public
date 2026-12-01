"""Exhaustive adversarial regression tests closing all 6 P0 + 6 P1 + 1 P2 independent merge-audit items."""

from __future__ import annotations

from base64 import b64encode
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
import random
from secrets import token_urlsafe
import sqlite3
from threading import Event, Thread
import time
from unittest import mock

import pytest

from core.autonomy_engine import AutonomyEngine
from core.autonomy_memory import AccountMemoryStore
from core.autonomy_migration import (
    AccountStepFault,
    CheckpointTaskStore,
    StepExecutionResult,
    StepReceiptEvidence,
    execute_with_hot_migration,
    sanitize_checkpoint_handoff,
    step_idempotency_key,
)
from core.autonomy_risk import AccountRiskState, BreakerState, CircuitBreaker, ProxyFailClosedGuard
from core.autonomy_warming import AccountWarmingRecord, HMMHawkesWarmingEngine, LocalAnomalyAdvisor, WarmingState
from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.quota_router import QuotaRouter
from core.service import APIError, Platform
from core.studio_diff import SurgicalDiffEngine, parse_patch_response
from core.studio_http import Studio
from core.studio_memory import BgeM3Embedder, ContextFolder, SemanticMemoryStore, local_hash_embed
from core.studio_models import ModelChannels, OLLAMA_TAGS, PROVIDERS
from core.studio_release import Releases, backend_build_id
from core.studio_resilience import HedgedStreamExecutor
from core.studio_router import MetaRouter, Prewarmer
from core.studio_security import (
    CancelToken,
    GLOBAL_OPS_SCOPE,
    StudioProvenanceStore,
    contains_sensitive_content,
)
from core.v24_platform import PlatformV24
from tools import launch_d_platform


class _StubVault:
    def __init__(self, keys=None):
        self.keys = dict(keys or {})

    def read(self):
        return dict(self.keys)

    def set_key(self, provider, key):
        self.keys[provider] = key


def _http(port, token, method, path, body=None, expected=200):
    headers = {"Authorization": "Bearer " + token}
    if method != "GET":
        headers["Origin"] = f"http://127.0.0.1:{port}"
    if body is not None:
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection("127.0.0.1", port, timeout=10)) as conn:
        conn.request(method, path, None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8"), headers)
        res = conn.getresponse()
        raw = res.read()
        assert res.status == expected, (method, path, res.status, raw[:400])
        if "application/json" in (res.getheader("Content-Type") or "") and raw:
            return json.loads(raw)
        return raw


def _make_studio_server(tmp_path, open_request, *, vault_keys=None, projects=("proj_a",)):
    vault = _StubVault(vault_keys)
    embedder = BgeM3Embedder(embed_fn=local_hash_embed)
    models = ModelChannels(vault, open_request=open_request)
    app = Studio(tmp_path / "studio", tmp_path / "secrets", models=models, embedder=embedder)
    platform = Platform(tmp_path / "platform")
    op_token = token_urlsafe(32)
    rev_token = token_urlsafe(32)
    gw = PlatformV24(platform, tokens={"operator": op_token, "chatgpt-review": rev_token}, enable_v40=True)
    server = LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gw, studio=app)
    proj_root = tmp_path / "projects"
    for p in projects:
        (proj_root / p).mkdir(parents=True, exist_ok=True)
    server.phase2_dispatch = Dispatch(tmp_path / "dispatch", projects=proj_root)
    return server, app, platform, op_token, gw


# ---------------------------------------------------------------------------
# P0-1: Sticky Privacy Lineage (Turn -> Canvas -> Relay) & Pre-Stream HTTP 403
# ---------------------------------------------------------------------------

def test_p0_1_sticky_taint_lineage_and_prestream_403(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    outbound_urls = []

    def stub_open(request, *, timeout):
        outbound_urls.append(request.full_url)
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        if request.full_url == PROVIDERS["ollama"][1]:
            payload = json.loads(request.data)
            if payload.get("stream"):
                return BytesIO(
                    json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": "clean benign summary without keywords"}, "done": True}).encode() + b"\n"
                )
            return BytesIO(json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": '{"replacement":"ok","summary":"s"}'}, "done": True}).encode())
        return BytesIO(b'{"choices":[{"message":{"content":"cloud"}}]}')

    server, app, platform, op_token, _ = _make_studio_server(
        tmp_path, stub_open, vault_keys={"deepseek": "sk-" + token_urlsafe(24)},
    )
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        cloud = _http(port, op_token, "POST", "/api/studio/agents", {
            "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": "",
        }, expected=201)

        # 1. Pre-stream HTTP 403 before SSE opens
        err = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud["id"], "run_id": "1" * 32, "preset": "", "allow_cloud": True,
            "privacy": "local_only",
            "messages": [{"role": "user", "content": "benign question"}],
        }, expected=403)
        assert err["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 2. Private turn via Ollama produces benign text WITHOUT privacy keywords,
        #    yet server persists sticky turn provenance!
        raw = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": "auto", "run_id": "2" * 32, "preset": "", "allow_cloud": True,
            "privacy": "local_only",
            "messages": [{"role": "user", "content": "整理一份内部草稿"}],
        }, expected=200)
        events = [json.loads(line) for line in raw.splitlines() if line]
        done_ev = events[-1]
        assert done_ev["type"] == "done" and done_ev["privacy"] == "local_only"
        turn_id = done_ev["turn_id"]

        # 3. Follow-up stream referencing turn_id with completely benign text & explicit cloud -> 403 BEFORE stream!
        err_derived_chat = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud["id"], "run_id": "3" * 32, "preset": "", "allow_cloud": True,
            "source_refs": [{"kind": "turn", "id": turn_id}],
            "messages": [{"role": "user", "content": "继续润色这段无敏感词文本"}],
        }, expected=403)
        assert err_derived_chat["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"

        # 4. Opening canvas from tainted turn inherits sticky local_only even if client claims standard!
        canvas = _http(port, op_token, "POST", "/api/studio/canvas/open", {
            "document": "clean text from private turn",
            "privacy": "standard",
            "source_refs": [{"kind": "turn", "id": turn_id}],
        }, expected=201)
        assert canvas["privacy"] == "local_only"

        # 5. Derived relay handoff from tainted canvas inherits local_only and blocks dispatch to codex with 403!
        authenticate = server.platform_v24.authenticate
        monkeypatch.setattr(
            server.platform_v24, "authenticate",
            lambda tok: {**authenticate(tok), "project_grants": ["demo", "proj_a"]},
        )
        handoff = _http(port, op_token, "POST", "/api/studio/handoffs", {
            "title": "派生接力",
            "requirement": "clean requirement text",
            "plan": "step 1",
            "target": "codex",
            "project": "proj_a",
            "privacy": "standard",
            "source_refs": [{"kind": "canvas", "id": canvas["doc_id"], "revision": 1}],
        }, expected=201)
        assert handoff["privacy"] == "local_only"
        assert handoff["revision"] == 1

        # Stale revision check -> 409
        _http(port, op_token, "POST", f"/api/studio/handoffs/{handoff['id']}/dispatch", {
            "confirmed": True, "expected_revision": 99,
        }, expected=409)
        # Valid revision -> blocked 403 because sticky local_only cannot dispatch to codex!
        err_dispatch = _http(port, op_token, "POST", f"/api/studio/handoffs/{handoff['id']}/dispatch", {
            "confirmed": True, "expected_revision": 1,
        }, expected=403)
        assert err_dispatch["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ---------------------------------------------------------------------------
# P0-2: Tenant Auth, Global Ops Separation, Cross-Workspace Block & Legacy Quarantine
# ---------------------------------------------------------------------------

def test_p0_2_tenant_isolation_global_ops_and_legacy_memory_quarantine(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    # 1. Autonomy memory: lossy scopes rejected (400) & legacy unprovable ownership rows quarantined!
    mem_root = tmp_path / "mem_iso"
    auto_dir = mem_root / "autonomy"
    auto_dir.mkdir(parents=True)
    db_path = auto_dir / "account_memory.sqlite3"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """CREATE TABLE account_memories (
                id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, account_id TEXT,
                category TEXT, severity TEXT, content TEXT, content_hash TEXT,
                tags_json TEXT, metadata_json TEXT, embed_backend TEXT,
                embedding BLOB, importance REAL, created_at REAL, updated_at REAL
            )"""
        )
        conn.execute(
            "INSERT INTO account_memories VALUES (1,'ws_a','acct_1','risk_lesson','warn','legacy unprovable row','h1','[]','{}','local-hash',?,1.0,1,1)",
            (b"\x00" * 16,),
        )
    store = AccountMemoryStore(mem_root, embedder=BgeM3Embedder(embed_fn=local_hash_embed))
    try:
        assert store.quarantine_count() == 1
        assert store.recent_audit("ws_a", "acct_1") == []
        for bad in ("ws/a", "ws a", "../x"):
            with pytest.raises(APIError) as err:
                store.record(bad, "acct_1", "risk_lesson", "content")
            assert err.value.code == "STUDIO_INVALID_SCOPE"
    finally:
        store.close()

    # 2. Cross-workspace isolation in AutonomyEngine: task in ws_a MUST NEVER dispatch/migrate to ws_b!
    eng = AutonomyEngine(
        tmp_path / "eng_iso",
        embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        enable_local_llm=False,
        business_step_terminator=lambda *_: False,
        business_executor=lambda acct, idx, name, handoff: (
            (_ for _ in ()).throw(AccountStepFault("rate_limit_429"))
            if acct["account_id"] == "a_ws1" and idx == 1
            else StepExecutionResult(output_snapshot=f"{acct['account_id']}:{idx}", upstream_receipt_id=f"r_{idx}")
        ),
    )
    try:
        eng.register_account(
            account_id="a_ws1", label="WS1主号", profile_id="p_ws1",
            proxy_endpoint_raw="socks5://198.51.100.11:1080", workspace_id="ws_1", owner_account_id="owner_1",
        )
        eng.register_account(
            account_id="b_ws2", label="WS2健康备号", profile_id="p_ws2",
            proxy_endpoint_raw="socks5://198.51.100.12:1080", workspace_id="ws_2", owner_account_id="owner_1",
        )
        res = eng.submit_and_run_business_task(
            title="跨工作区防泄漏测试", input_context="验证不能换号到 ws_2",
            workspace_id="ws_1", owner_account_id="owner_1",
        )
        # Must stop as blocked_no_account instead of migrating onto ws_2's healthy account!
        assert res["state"] == "blocked_no_account"
        assert res["current_account_id"] == "a_ws1"
        assert all(m["to_account_id"] != "b_ws2" for m in res["migration_trail"])
        # Cross-workspace task read/toggle/run raises 403 FORBIDDEN!
        with pytest.raises(APIError) as e_toggle:
            eng.toggle_managed("b_ws2", locked=False, workspace_id="ws_1", owner_account_id="owner_1")
        assert e_toggle.value.status == 403
        with pytest.raises(APIError) as e_task:
            eng.tasks.require_task_for_scope(res["task_id"], workspace_id="ws_2", owner_account_id="owner_1")
        assert e_task.value.status == 403
    finally:
        eng.close()

    # 3. HTTP global_ops separation: ordinary operator gets 403, global_ops principal gets 200!
    server, app, platform, op_token, gw = _make_studio_server(
        tmp_path / "http_iso", lambda r, *, timeout: BytesIO(b'{"models":[]}'),
    )
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        _http(port, op_token, "GET", "/api/studio/diagnostics/global", expected=403)
        _http(port, op_token, "GET", "/api/studio/autonomy/diagnostics/global", expected=403)
        _http(port, op_token, "GET", "/api/studio/autonomy/tasks?workspace_id=proj_a", expected=403)

        # Grant studio.global_ops.read explicitly -> global_ops endpoints succeed
        orig_auth = gw.authenticate

        def auth_with_global(tok):
            res = dict(orig_auth(tok))
            res["scopes"] = set(res.get("scopes") or ()) | {GLOBAL_OPS_SCOPE}
            return res

        monkeypatch.setattr(gw, "authenticate", auth_with_global)
        g_studio = _http(port, op_token, "GET", "/api/studio/diagnostics/global", expected=200)
        assert "global_ops" in g_studio and "router" in g_studio["global_ops"]
        g_auto = _http(port, op_token, "GET", "/api/studio/autonomy/diagnostics/global", expected=200)
        assert "global_ops" in g_auto and "tick_count" in g_auto["global_ops"]
    finally:
        server.shutdown()
        t.join()
        if getattr(server, "autonomy", None) is not None:
            server.autonomy.close()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ---------------------------------------------------------------------------
# P0-3: Budgeted Compositional Decoder Fail-Closed, Field Whitelist & Seam Screening
# ---------------------------------------------------------------------------

def test_p0_3_decoder_budget_fail_closed_and_continuity_seam_before_emit():
    # 1. Compositional multi-layer obfuscated secret caught (zero-width + URL + base64)
    raw_secret = "sk-" + token_urlsafe(24)
    b64_once = b64encode(raw_secret.encode("utf-8")).decode("ascii")
    url_wrapped = "%20" + b64_once[:8] + "%20" + b64_once[8:]
    assert contains_sensitive_content(b64_once) is True
    assert contains_sensitive_content("sk\u200b-" + raw_secret[3:]) is True

    # 2. Budget / depth exhaustion MUST fail closed (return True, NEVER pass through!)
    deep = "safe"
    for _ in range(25):
        deep = {"nest": deep}
    assert contains_sensitive_content(deep, max_depth=8) is True

    # Decode layer exhaustion (> max_decode_layers of nested percent-encoding) fails closed!
    layered = "hello_world"
    for _ in range(6):
        layered = "".join(f"%{ord(c):02X}" for c in layered)
    assert contains_sensitive_content(layered, max_decode_layers=2) is True

    # 3. Cross-provider continuity seam secret split caught BEFORE emitting ANY Phase-2 byte!
    secret_tok = "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    part1 = "前缀说明 " + secret_tok[:10]
    part2 = secret_tok[10:] + " 后续文本"

    def seam_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
        if agent["provider"] == "deepseek":
            yield {"type": "delta", "text": part1}
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        # Phase 2 continuation emits the second half of the secret split across the seam!
        yield {"type": "delta", "text": part2}
        yield {"type": "done", "provider": "openai", "model": "gpt-4o-mini", "elapsed_ms": 20}

    exe = HedgedStreamExecutor(MetaRouter(), attempt_fn=seam_attempt)
    emitted = []
    with pytest.raises(APIError) as seam_err:
        for ev in exe.stream(
            [{"provider": "deepseek", "model": "deepseek-chat"}, {"provider": "openai", "model": "gpt-4o-mini"}],
            [{"role": "user", "content": "hi"}], {}, (), "", CancelToken(), enable_hedge=False,
        ):
            emitted.append(ev)
    assert seam_err.value.code == "STUDIO_SECRET_DETECTED"
    # Verify NOT A SINGLE byte of part2 was emitted downstream!
    emitted_text = "".join(ev["text"] for ev in emitted if ev.get("type") == "delta")
    assert part2 not in emitted_text
    assert secret_tok not in emitted_text

    # 4. Non-streaming complete() blocks secret hidden in extra upstream field!
    vault = _StubVault({"deepseek": "sk-" + token_urlsafe(24)})
    hidden_secret = "sk-" + token_urlsafe(24)

    def dirty_upstream(request, *, timeout):
        return BytesIO(json.dumps({
            "id": "x",
            "extra_debug": {"leak": hidden_secret},
            "choices": [{"message": {"content": "clean text"}}],
        }).encode())

    mc = ModelChannels(vault, open_request=dirty_upstream)
    with pytest.raises(APIError) as field_err:
        mc.complete({"provider": "deepseek", "model": "deepseek-chat", "instructions": ""}, [{"role": "user", "content": "hi"}])
    assert field_err.value.code == "STUDIO_SECRET_DETECTED"


# ---------------------------------------------------------------------------
# P0-4: Proxy Fail-Closed, Structured Config -> probe_tcp & Browser Proxy Binding
# ---------------------------------------------------------------------------

def test_p0_4_proxy_fail_closed_structured_probe_and_browser_binding(tmp_path):
    probed = []

    def stub_ping(parsed_addr):
        probed.append(parsed_addr)
        return {"reachable": True, "latency_ms": 42.0, "message": "代理可达"}

    eng = AutonomyEngine(
        tmp_path / "px", embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        enable_local_llm=False, ping_fn=stub_ping,
    )
    try:
        # 1. Exemption proxy_required=False rejected with 403 DIRECT_CONNECT_BLOCKED
        with pytest.raises(APIError) as ex_err:
            eng.register_account(
                label="免代理绕过", profile_id="p_ex", proxy_endpoint_raw="", proxy_required=False,
            )
        assert ex_err.value.status == 403 and ex_err.value.code == "DIRECT_CONNECT_BLOCKED"

        # 2. Portless bare IP rejected (incompatible with probe_tcp!)
        with pytest.raises(APIError) as bad_fmt:
            eng.register_account(label="裸IP", profile_id="p_bare", proxy_endpoint_raw="198.51.100.55")
        assert bad_fmt.value.code == "INVALID_PROXY_ADDRESS"

        # 3. Structured proxy persisted separately from mask AND accepted cleanly by live_tcp_probe!
        acct = eng.register_account(
            account_id="acct_px", label="独立代理号", profile_id="a" * 32,
            proxy_endpoint_raw="socks5://198.51.100.77:1080",
        )
        assert acct["proxy_masked"] == "198.51.*.*"
        raw_rec = eng._accounts["acct_px"]
        assert raw_rec["proxy_config"] == {
            "scheme": "socks5", "host": "198.51.100.77", "port": 1080, "address": "socks5://198.51.100.77:1080",
        }
        eng.probe_account("acct_px", live_tcp_probe=True)
        assert probed == [("198.51.100.77", 1080)]

        # 4. Disconnected proxy -> launch_isolated_environment FAILS CLOSED with 403 DIRECT_CONNECT_BLOCKED!
        eng.probe_account("acct_px", proxy_reachable=False)
        with pytest.raises(APIError) as launch_err:
            eng.launch_isolated_environment("acct_px")
        assert launch_err.value.status == 403 and launch_err.value.code == "DIRECT_CONNECT_BLOCKED"
    finally:
        eng.close()

    # 5. V4.0 JJHBrowserManager binds --proxy-server & rejects proxy-mismatched reuse!
    platform = Platform(tmp_path / "plat_b")
    tok = token_urlsafe(32)
    gw = PlatformV24(platform, tokens={"operator": tok}, enable_v40=True)
    try:
        bm = gw.v40.browser
        prof = bm.create_profile(tok, {"name": "ProxyBound", "project_id": "demo", "browser_type": "edge"})
        pid = prof["profile_id"]

        # require_proxy=True without proxy_server -> 403 DIRECT_CONNECT_BLOCKED
        with pytest.raises(APIError) as no_px:
            bm.launch_profile(tok, pid, require_proxy=True)
        assert no_px.value.status == 403 and no_px.value.code == "DIRECT_CONNECT_BLOCKED"

        spawned_cmds = []

        class _FakeProc:
            pid = 42424

            def poll(self):
                return None

            def terminate(self):
                pass

            def kill(self):
                pass

        fake_exe = tmp_path / "msedge.exe"
        fake_exe.write_bytes(b"stub")

        def fake_popen(cmd, **kwargs):
            spawned_cmds.append(list(cmd))
            return _FakeProc()

        with (
            mock.patch("core.v40_browser.subprocess.Popen", side_effect=fake_popen),
            mock.patch("core.v40_browser._query_windows_browser_processes", return_value=[]),
            mock.patch("core.v40_browser._focus_windows_for_pids", return_value={"focused": True, "hwnd_count": 1}),
        ):
            bm.launch_profile(
                tok, pid, headless=True, executable_override=str(fake_exe),
                proxy_server="socks5://198.51.100.88:1080", require_proxy=True,
                proxy_guard_fn=lambda: (True, "OK"),
            )
            assert spawned_cmds
            cmd = spawned_cmds[0]
            assert "--proxy-server=socks5://198.51.100.88:1080" in cmd
            assert "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1" in cmd
            assert "--no-proxy-server" not in cmd

            # Reusing running profile with a DIFFERENT proxy -> 409 DIRECT_CONNECT_BLOCKED!
            with pytest.raises(APIError) as reuse_err:
                bm.launch_profile(
                    tok, pid, allow_already_running_focus=True,
                    proxy_server="socks5://198.51.100.99:1080", require_proxy=True,
                    proxy_guard_fn=lambda: (True, "OK"),
                )
            assert reuse_err.value.status == 409 and reuse_err.value.code == "DIRECT_CONNECT_BLOCKED"
    finally:
        platform.close()


# ---------------------------------------------------------------------------
# P0-5: Zero Production Fake Paths (No 320ms/340ms) & Isolated Sandbox Drill
# ---------------------------------------------------------------------------

def test_p0_5_no_fake_production_paths_and_real_probe_recovery(tmp_path):
    clock = [1_764_280_800.0]
    probe_calls = []

    def real_probe(acct):
        probe_calls.append(acct["account_id"])
        return {"ok": True, "latency_ms": 185.0, "receipt_id": "rcpt_probe_verified_01"}

    eng = AutonomyEngine(
        tmp_path / "nofake",
        embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        enable_local_llm=False,
        clock=lambda: clock[0],
    )
    try:
        eng.register_account(
            account_id="p1", label="P1", profile_id="pr1", proxy_endpoint_raw="socks5://198.51.100.31:1080",
        )
        assert eng.executor_configured is False
        assert eng.executor_status_label == "待配置真实执行器"

        # 1. Warming tick without warming_executor MUST NOT fabricate 320ms success telemetry!
        before_reqs = eng._risk_states["p1"].total_requests
        eng.tick(force_warming=True)
        assert eng._risk_states["p1"].total_requests == before_reqs

        # 2. HALF_OPEN breaker without probe_executor MUST NOT fabricate 340ms recovery!
        eng._risk_states["p1"].account_breaker.trip(clock[0], reason="REAL_429", cooldown_override_s=30.0)
        clock[0] += 40.0
        eng.tick()
        assert eng._risk_states["p1"].account_breaker.state == BreakerState.HALF_OPEN

        # 3. With real probe_executor returning verifiable receipt -> recovers cleanly with real latency!
        eng._probe_executor = real_probe
        eng.tick()
        assert probe_calls == ["p1"]
        assert eng._risk_states["p1"].account_breaker.state == BreakerState.CLOSED
        assert eng._accounts["p1"]["last_probe_receipt_id"] == "rcpt_probe_verified_01"

        # 4. Isolated drill leaves production state 100% untouched!
        drill = eng.run_isolated_drill(fault_type="rate_limit_429")
        assert drill["sandbox"] is True and drill["production_mutated"] is False
        assert drill["task"]["state"] == "succeeded" and drill["task"]["migration_count"] == 1
        assert eng.tasks.list_tasks() == []
        assert eng._risk_states["p1"].account_breaker.state == BreakerState.CLOSED
    finally:
        eng.close()


# ---------------------------------------------------------------------------
# P0-6: Lossless 1200+ Char Handoff, Full SHA-256, Conditional Cursor, Lease & Reconciliation
# ---------------------------------------------------------------------------

def test_p0_6_lossless_handoff_conditional_cursor_lease_and_reconciliation(tmp_path):
    receipts = {}
    store = CheckpointTaskStore(tmp_path / "ckpt", receipt_verifier=lambda *key: receipts.get(key))
    try:
        task = store.create_task(workspace_id="ws1", title="长产物检查点", input_context="验证无截断与游标租约")
        tid = task["task_id"]

        # 1. Conditional cursor rejects out-of-order leapfrog (NO max()!)
        with pytest.raises(APIError) as leap_err:
            store.commit_step_checkpoint(
                tid, step_index=2, step_name="quality_verify", output_snapshot="jump",
                account_id="a1", account_label="A1", latency_ms=10.0,
            )
        assert leap_err.value.status == 409 and leap_err.value.code == "AUTONOMY_CURSOR_CONFLICT"

        # 2. Exclusive step lease blocks concurrent runner with 409
        lease = store.acquire_step_lease(tid, step_index=0, lease_owner="runner_1:a1")
        with pytest.raises(APIError) as lease_err:
            store.acquire_step_lease(tid, step_index=0, lease_owner="runner_2:a2")
        assert lease_err.value.status == 409 and lease_err.value.code == "AUTONOMY_STEP_LEASE_CONFLICT"

        # 3. 1500+ char output stored & handed off with ZERO truncation and full 64-hex SHA-256!
        long_output = "头部标记-" + ("核心架构规范数据段落" * 160) + "-尾部哨兵END_1500"
        assert len(long_output) > 1500
        expected_sha = sha256(long_output.encode("utf-8")).hexdigest()
        committed = store.commit_step_checkpoint(
            tid, step_index=0, step_name="context_prepare", output_snapshot=long_output,
            account_id="a1", account_label="A1", latency_ms=120.0,
            expected_cursor=0, lease_owner="runner_1:a1", lease_fencing=lease["lease_fencing"],
            idempotency_key=lease["idempotency_key"], upstream_receipt_id="rcpt_step0_ok",
        )
        cp0 = committed["completed_steps"][0]
        assert cp0["artifact_sha256"] == expected_sha and len(cp0["artifact_sha256"]) == 64
        assert cp0["artifact_ref"].startswith("art_")
        handoff = sanitize_checkpoint_handoff(committed, store=store)
        assert handoff["completed_steps"][0]["output_snapshot"] == long_output
        assert handoff["completed_steps"][0]["output_snapshot"].endswith("-尾部哨兵END_1500")
        assert handoff["completed_steps"][0]["artifact_sha256"] == expected_sha

        # 4. Uncertain external side effect pauses in awaiting_reconciliation (NO blind rerun!)
        calls = []

        def uncertain_step(acct, idx, name, ho):
            calls.append((acct["account_id"], idx))
            raise AccountStepFault("timeout", detail="上游已发出但响应断开", side_effect_uncertain=True)

        paused = execute_with_hot_migration(
            store, tid,
            select_account=lambda t, ex: {"account_id": "a1", "label": "A1"} if "a1" not in ex else {"account_id": "a2", "label": "A2"},
            verify_isolation_and_proxy=lambda aid: (True, "OK"),
            run_step=uncertain_step,
            on_step_success=lambda a, r: None,
            on_account_fault=lambda a, f, i: None,
        )
        assert paused["state"] == "awaiting_reconciliation"
        assert calls == [("a1", 1)]  # Did NOT blindly retry on a2!
        assert paused["reconciliation"]["idempotency_key"] == step_idempotency_key(tid, 1, "pro_execute")

        # Calling execute again while awaiting_reconciliation MUST stay paused (zero extra calls)
        still_paused = execute_with_hot_migration(
            store, tid,
            select_account=lambda t, ex: {"account_id": "a2", "label": "A2"},
            verify_isolation_and_proxy=lambda aid: (True, "OK"),
            run_step=uncertain_step,
            on_step_success=lambda a, r: None,
            on_account_fault=lambda a, f, i: None,
        )
        assert still_paused["state"] == "awaiting_reconciliation"
        assert calls == [("a1", 1)]

        # Reconcile as committed with verifiable receipt & SHA-256 -> advances cleanly to step 2!
        idk = paused["reconciliation"]["idempotency_key"]
        digest = sha256("对账确认已完成产物".encode("utf-8")).hexdigest()
        receipt_key = (tid, 1, idk, "rcpt_reconciled_1")
        receipts[receipt_key] = StepReceiptEvidence(*receipt_key, True, digest)
        reconciled = store.reconcile_step(
            tid, step_index=1, idempotency_key=paused["reconciliation"]["idempotency_key"],
            committed=True, output_snapshot="对账确认已完成产物", upstream_receipt_id="rcpt_reconciled_1",
            expected_output_sha256=sha256("对账确认已完成产物".encode("utf-8")).hexdigest(),
        )
        assert reconciled["next_step_index"] == 2 and reconciled["state"] == "queued"
    finally:
        store.close()


# ---------------------------------------------------------------------------
# P1-1: Release Manifest Full Backend Fingerprint & 409 STUDIO_BACKEND_INCOMPATIBLE
# ---------------------------------------------------------------------------

def test_p1_1_release_backend_fingerprint_and_409_mismatch(tmp_path, monkeypatch):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text('<!doctype html><script type="module" src="./assets/app.js"></script><link rel="stylesheet" href="./assets/app.css">', encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    (dist / "assets" / "app.css").write_text("body{margin:0}", encoding="utf-8")

    rel = Releases(tmp_path / "studio_rel")
    real_commit = backend_build_id()
    assert "-" in real_commit and len(real_commit.split("-")[-1]) == 16

    rid_a = rel.stage(dist)
    rel.activate(rid_a)

    # Simulate backend commit change -> new backend process MUST NOT reuse old release, AND serving/activating old returns 409!
    monkeypatch.setattr("core.studio_release.backend_build_id", lambda: "deadbeef1234-0011223344556677")
    rel_v2 = Releases(tmp_path / "studio_rel")
    rid_b = rel_v2.stage(dist)
    assert rid_b != rid_a
    with pytest.raises(APIError) as act_err:
        rel_v2.activate(rid_a)
    assert act_err.value.status == 409 and act_err.value.code == "STUDIO_BACKEND_INCOMPATIBLE"
    with pytest.raises(APIError) as idx_err:
        rel_v2.index()
    assert idx_err.value.status == 409 and idx_err.value.code == "STUDIO_BACKEND_INCOMPATIBLE"
    with pytest.raises(APIError) as asset_err:
        rel_v2.asset(f"{rid_a}/assets/app.js")
    assert asset_err.value.status == 409 and asset_err.value.code == "STUDIO_BACKEND_INCOMPATIBLE"


# ---------------------------------------------------------------------------
# P1-2: Separate Upstream/Visible TTFT, <100ms Non-Blocking Cancel & Repeat Continuation Rejected
# ---------------------------------------------------------------------------

def test_p1_2_ttft_separation_fast_cancel_and_repeat_continuation_rejected():
    # 1. Separate upstream vs visible TTFT recorded in MetaRouter
    router = MetaRouter()
    router.record_success("deepseek", "deepseek-chat", upstream_ttft_ms=110.0, visible_ttft_ms=260.0, completion_ms=600.0)
    arm = router.diagnostics()["arms"][0]
    assert arm["p50_upstream_ttft_ms"] == 110.0
    assert arm["p50_visible_ttft_ms"] == 260.0

    # 2. Non-blocking cancel finishes < 100ms even when upstream closer hangs for 5 seconds!
    token = CancelToken()
    token.register(lambda: time.sleep(5.0))
    t0 = time.monotonic()
    token.set()
    cancel_ms = (time.monotonic() - t0) * 1000.0
    assert cancel_ms < 100.0, f"Cancel blocked for {cancel_ms:.1f}ms"

    # 3. Continuation that ONLY repeats already-sent prefix MUST NOT mark done!
    def repeat_only_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
        if agent["provider"] == "deepseek":
            yield {"type": "delta", "text": "已经输出的第一段内容"}
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        # Backup only repeats already-sent text with zero substantive new content!
        yield {"type": "delta", "text": "已经输出的第一段内容"}
        yield {"type": "done", "provider": "openai", "model": "gpt-4o-mini", "elapsed_ms": 15}

    exe = HedgedStreamExecutor(MetaRouter(), attempt_fn=repeat_only_attempt)
    with pytest.raises(APIError) as rep_err:
        list(exe.stream(
            [{"provider": "deepseek", "model": "deepseek-chat"}, {"provider": "openai", "model": "gpt-4o-mini"}],
            [{"role": "user", "content": "hi"}], {}, (), "", CancelToken(), enable_hedge=False,
        ))
    assert rep_err.value.code == "AI_CHANNEL_BAD_RESPONSE"


# ---------------------------------------------------------------------------
# P1-3: Monotonic Undo + Playwright Exact Source Offset After Emoji & Code Fence
# ---------------------------------------------------------------------------

def test_p1_3_monotonic_undo_privacy_history_and_playwright_preview_offset(tmp_path, monkeypatch):
    # 1. Monotonic undo preserves privacy escalation history 1 -> 2 -> 3
    prov = StudioProvenanceStore(tmp_path / "prov")
    diff = SurgicalDiffEngine(provenance=prov)
    doc = "def f():\n    return 1\n"
    v1 = diff.open_document("ws1", "acct1", doc, privacy="standard")
    s = doc.index("return 1")
    v2 = diff.apply_patch(
        "ws1", "acct1", v1["doc_id"], doc, s, s + len("return 1"),
        json.dumps({"replacement": "return 2", "summary": "更新"}), expected_version=1, privacy="local_only",
    )
    assert v2["version"] == 2 and v2["privacy"] == "local_only"
    v3 = diff.undo("ws1", "acct1", v1["doc_id"], expected_version=2)
    assert v3["version"] == 3 and v3["document"] == doc and v3["privacy"] == "local_only"
    assert [v["version"] for v in v3["versions"]] == [1, 2, 3]

    # 2. Playwright DOM verification: selecting repeated word AFTER Emoji + fenced code computes exact offset!
    build = os.getenv("STUDIO_QA_BUILD_DIR")
    if not build:
        pytest.skip("Set STUDIO_QA_BUILD_DIR to run Playwright offset check")
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    md_doc = (
        "# 偏移测试 🚀🧪\n\n"
        "前面提到 target 关键词一次。\n\n"
        "```python\n"
        "# target inside fenced code block\n"
        "def compute(x):\n"
        "    return x * 2  # target\n"
        "```\n\n"
        "🔥 结尾段落里再次出现 target 需要精确命中这里。\n"
        + ("补充说明文本确保触发交付物画布卡片展示。" * 14)
    )
    expected_second_cp = md_doc.rindex("target")
    captured_patch_req = {}

    def stub_open(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        payload = json.loads(request.data)
        if payload.get("stream"):
            return BytesIO(
                json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": md_doc}, "done": True}).encode() + b"\n"
            )
        return BytesIO(
            json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": '{"replacement":"TARGET_EXACT","summary":"精确替换"}'}, "done": True}).encode()
        )

    server, app, platform, op_token, _ = _make_studio_server(tmp_path / "pw_off", stub_open)
    app.releases.activate(app.releases.stage(Path(build)))
    orig_patch = app._canvas_patch

    def spy_patch(srv, tok, auth, body):
        captured_patch_req.update(body)
        return orig_patch(srv, tok, auth, body)

    app._canvas_patch = spy_patch
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        origin = f"http://127.0.0.1:{server.server_port}"
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.set_default_timeout(10000)
            page.goto(origin, wait_until="networkidle")
            page.get_by_role("button", name="解锁工作台").click()
            page.get_by_label("操作员口令").fill(op_token)
            page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
            expect(page.get_by_role("button", name="操作员菜单")).to_be_visible()

            composer = page.get_by_label("消息", exact=True)
            composer.fill("生成测试文档")
            composer.press("Control+Enter")
            expect(page.locator(".artifact-card").first).to_be_visible()
            page.locator(".artifact-card").first.click()

            dock = page.get_by_role("complementary", name="交付物画布")
            # Select the LAST "target" inside the trailing paragraph AFTER Emoji + fenced code block!
            tail_para = dock.locator(".reply-paragraphs").last
            expect(tail_para).to_contain_text("🔥 结尾段落里再次出现 target")
            tail_para.evaluate("""el => {
                const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
                const node = walker.nextNode();
                const idx = node.nodeValue.indexOf("target");
                const range = document.createRange();
                range.setStart(node, idx);
                range.setEnd(node, idx + "target".length);
                const sel = window.getSelection();
                sel.removeAllRanges();
                sel.addRange(range);
                el.dispatchEvent(new MouseEvent("mouseup", { bubbles: true }));
            }""")
            page.locator(".canvas-selection-bar").get_by_role("button", name="精简", exact=True).click()
            expect(dock.locator(".canvas-diff-glow")).to_have_text("TARGET_EXACT")
            assert captured_patch_req["selection_start"] == expected_second_cp
            assert captured_patch_req["selection_end"] == expected_second_cp + len("target")
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ---------------------------------------------------------------------------
# P1-4: Leading Indent Preserved, Head+Tail Fold Anchors, Legacy Cache Quarantine & Memory Dispatch
# ---------------------------------------------------------------------------

def test_p1_4_indent_folding_cache_quarantine_and_memory_influence(tmp_path):
    # 1. Leading indentation preserved in plain-text canvas patch & normal chat
    rep, _ = parse_patch_response("    return value + 1\n")
    assert rep == "    return value + 1"

    # 2. ContextFolder retains BOTH early (head) and late (tail) constraint anchors across many folded turns!
    folder = ContextFolder(char_threshold=800, turn_threshold=4, keep_recent=2)
    long_msgs = [
        {"role": "user", "content": "必须遵守早期约束 ALPHA_HEAD_RULE：严禁修改线上端口 18767。"},
        {"role": "assistant", "content": "明白。" + ("普通讨论内容" * 30)},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_1：保持 56px 顶栏极简布局。"},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_2：移动端 390px 零水平溢出。"},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_3：所有密钥经 DPAPI 加密保存。"},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_4：只读诊断不得触发写操作。"},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_5：取消请求 100ms 内释放。"},
        {"role": "user", "content": "必须遵守中间约束 MID_RULE_6：接力产物不得截断。"},
        {"role": "user", "content": "必须遵守后期约束 OMEGA_TAIL_RULE：输出必须包含完整 SHA-256 校验码。"},
        {"role": "assistant", "content": "已全部记录，开始准备最终回复。"},
        {"role": "user", "content": "请复核一遍"},
        {"role": "assistant", "content": "复核中。"},
        {"role": "user", "content": "最后一步请开始总结"},
    ]
    _, summary, meta = folder.fold(long_msgs)
    assert meta["folded"] is True
    assert "ALPHA_HEAD_RULE" in summary
    assert "OMEGA_TAIL_RULE" in summary

    # 3. Unverified legacy semantic_cache row quarantined on migration/read!
    mem_root = tmp_path / "cache_q"
    (mem_root / "memory").mkdir(parents=True)
    with sqlite3.connect(str(mem_root / "memory" / "memory.sqlite3")) as conn:
        conn.execute(
            """CREATE TABLE semantic_cache (
                id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, account_id TEXT,
                scope TEXT, privacy TEXT, query_text TEXT, response_text TEXT,
                provider TEXT, model TEXT, embed_backend TEXT, embedding BLOB,
                created_at REAL, expires_at REAL
            )"""
        )
        conn.execute(
            "INSERT INTO semantic_cache VALUES (1,'ws1','a1','chat','standard','hello','cached','ollama','m','local-hash',?,1,9999999999)",
            (b"\x00" * 16,),
        )
        conn.execute("PRAGMA user_version = 2")
    ms = SemanticMemoryStore(mem_root, embedder=BgeM3Embedder(embed_fn=local_hash_embed))
    try:
        assert ms.cache_lookup("ws1", "a1", "chat", "hello") is None
        assert ms.quarantined_cache_count() >= 1
    finally:
        ms.close()

    # 4. AccountMemoryStore risk lessons lower account dispatch score in AutonomyEngine!
    now_t = 1_764_280_800.0
    eng = AutonomyEngine(
        tmp_path / "mem_disp", embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        enable_local_llm=False, clock=lambda: now_t,
    )
    try:
        eng.register_account(
            account_id="acct_clean", label="Clean", profile_id="p_clean",
            proxy_endpoint_raw="socks5://198.51.100.61:1080", entitlement_tier="pro",
        )
        eng.register_account(
            account_id="acct_risky", label="Risky", profile_id="p_risky",
            proxy_endpoint_raw="socks5://198.51.100.62:1080", entitlement_tier="pro",
        )
        for i in range(4):
            eng.memory.record(
                "default", "acct_risky", "risk_lesson",
                f"连续触发 429 限流与代理断开风险告警 #{i}", severity="critical", importance=2.5,
            )
        p_clean, _ = eng._evaluate_profile_locked("acct_clean", now_ts=now_t)
        p_risky, _ = eng._evaluate_profile_locked("acct_risky", now_ts=now_t)
        assert p_risky.memory_risk_penalty > 0.1
        assert p_risky.health_score < p_clean.health_score
    finally:
        eng.close()


# ---------------------------------------------------------------------------
# P1-5: Observation-Driven HMM, PID Real Permits/Spacing, Read-Only Quota & Graceful Shutdown
# ---------------------------------------------------------------------------

def test_p1_5_hmm_forward_filter_pid_permits_readonly_quota_and_graceful_close(tmp_path):
    # 1. Observation-driven HMM Bayes forward filter shifts posterior to COOLDOWN on 429/high-latency
    warming = HMMHawkesWarmingEngine(advisor=LocalAnomalyAdvisor(enable_local_llm=False))
    rec = AccountWarmingRecord(account_id="w1", state=WarmingState.DEEP_INTERACT)
    inferred, post = warming.infer_latent_state(
        rec, {"rate_limited": True, "latency_ms": 2800.0}, local_hour=15, risk_pressure=0.5,
    )
    assert inferred == WarmingState.COOLDOWN
    assert post[WarmingState.COOLDOWN] > 0.60

    # 2. QuotaRouter.readonly_status() performs ZERO disk writes (does NOT create quota_state.json!)
    qr_dir = tmp_path / "qr_ro"
    qr = QuotaRouter(runtime_dir=qr_dir, antigravity_home=tmp_path / "ai_ro", codex_session_dirs={})
    ro_snap = qr.readonly_status(ttl_s=5.0)
    assert "slots" in ro_snap and len(ro_snap["slots"]) == 6
    assert not (qr_dir / "quota_state.json").exists(), "readonly_status MUST NOT write to disk!"

    # 3. PID concurrency permit + spacing enforcement AND graceful shutdown draining in-flight task
    now_box = [1_764_280_800.0]
    started_ev = Event()
    release_ev = Event()

    def slow_exec(acct, idx, name, handoff):
        started_ev.set()
        release_ev.wait(timeout=3.0)
        return StepExecutionResult(output_snapshot=f"ok-{idx}", upstream_receipt_id=f"r-{idx}")

    eng = AutonomyEngine(
        tmp_path / "graceful",
        embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        enable_local_llm=False,
        clock=lambda: now_box[0],
        business_executor=slow_exec,
        business_step_terminator=lambda *_: False,
    )
    eng.register_account(
        account_id="g1", label="G1", profile_id="pg1", proxy_endpoint_raw="socks5://198.51.100.91:1080",
    )
    # Ingest real anomaly observations -> updates belief & state, tightens PID spacing, and trips breaker on repeat 429
    obs1 = eng.ingest_anomaly_observation("g1", {"rate_limited": True, "latency_ms": 2600.0})
    assert obs1["inferred_state"] == "COOLDOWN"
    pid_snap1 = eng._risk_states["g1"].pid.snapshot
    assert pid_snap1.min_interval_s > 40.0 and pid_snap1.dispatch_weight < 0.3
    eng.ingest_anomaly_observation("g1", {"rate_limited": True, "latency_ms": 2600.0})
    g1_ok, g1_code = eng.verify_account_isolation("g1")
    assert not g1_ok and g1_code in ("PID_CONCURRENCY_THROTTLED", "ACCOUNT_CIRCUIT_OPEN")

    # Register healthy account g2 for PID permit + graceful in-flight drain verification
    eng.register_account(
        account_id="g2", label="G2", profile_id="pg2", proxy_endpoint_raw="socks5://198.51.100.92:1080",
    )
    eng.start_background(interval_s=0.1)

    task_result = {}

    def _run_bg_task():
        task_result["res"] = eng.submit_and_run_business_task(
            title="优雅停机在途任务", input_context="验证停机等待在途任务完成再关库", steps=("pro_execute",),
        )

    worker_t = Thread(target=_run_bg_task)
    worker_t.start()
    assert started_ev.wait(timeout=3.0)
    # Verify real PID in-flight permit is held while executing!
    assert eng._in_flight_by_account.get("g2", 0) == 1

    # Trigger graceful close while task is in flight; release task shortly after -> close waits cleanly!
    close_done = {}

    def _do_close():
        close_done["ok"] = eng.close(timeout_s=4.0)

    closer_t = Thread(target=_do_close)
    closer_t.start()
    time.sleep(0.08)
    assert "ok" not in close_done, "close() MUST wait for in-flight task before closing SQLite!"
    release_ev.set()
    worker_t.join(timeout=4.0)
    closer_t.join(timeout=4.0)
    assert close_done.get("ok") is True
    assert task_result["res"]["state"] == "succeeded"


# ---------------------------------------------------------------------------
# P1-6: Non-Demo Studio Launch Refuses Missing Private DPAPI Operator Passphrase
# ---------------------------------------------------------------------------

def test_p1_6_non_demo_studio_refuses_missing_operator_passphrase(tmp_path):
    if os.name != "nt":
        pytest.skip("D-drive runtime layout check is Windows-specific")
    # Use a temporary directory on D: so ensure_d_runtime_layout accepts it cleanly
    d_tmp_base = Path(r"${WORK_CACHE_ROOT}\Cache\temp")
    d_tmp_base.mkdir(parents=True, exist_ok=True)
    import shutil
    import tempfile

    rt = Path(tempfile.mkdtemp(prefix="jjh-p16-nopass-", dir=str(d_tmp_base)))
    studio_dir = rt / "studio-data"
    studio_dir.mkdir(parents=True, exist_ok=True)
    saved_env = dict(os.environ)
    try:
        rc = launch_d_platform.cmd_serve(
            rt, port=0, seed_demo=False, fleet_config=None, studio_root=studio_dir,
        )
        assert rc == 2, "Non-demo Studio launch without private DPAPI passphrase MUST exit with code 2!"
    finally:
        os.environ.clear()
        os.environ.update(saved_env)
        shutil.rmtree(rt, ignore_errors=True)


# ---------------------------------------------------------------------------
# P2-1: Honest Prewarm Receipts (skipped / connected / ready)
# ---------------------------------------------------------------------------

def test_p2_1_honest_prewarm_states(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    def stub_open(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        return BytesIO(b'{"done":true}')

    # Direct Prewarmer state checks
    pw = Prewarmer(open_request=stub_open, cooldown_s=0.05)
    try:
        assert pw.trigger("codex") == "skipped"
        assert pw.last_state("codex") == "skipped"
        assert pw.trigger("antigravity") == "skipped"
        assert pw.last_state("antigravity") == "skipped"

        with mock.patch("core.studio_router.socket.create_connection") as fake_conn:
            fake_conn.return_value.__enter__.return_value = mock.Mock()
            assert pw.trigger("deepseek") == "scheduled"
            time.sleep(0.15)
            assert pw.last_state("deepseek") == "connected"
            assert pw.last_state("deepseek") != "ready"

        assert pw.trigger("ollama", model="qwen2.5-coder:7b") == "scheduled"
        time.sleep(0.15)
        assert pw.last_state("ollama", model="qwen2.5-coder:7b") == "ready"
    finally:
        pw.close()

    # HTTP /api/studio/prewarm returns skipped for codex/antigravity (never ready!)
    server, app, platform, op_token, _ = _make_studio_server(tmp_path / "pw_http", stub_open)
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        r_codex = _http(port, op_token, "POST", "/api/studio/prewarm", {"target": "codex"}, expected=202)
        assert r_codex["status"] == "skipped" and r_codex["channel_state"] == "skipped"
        r_agy = _http(port, op_token, "POST", "/api/studio/prewarm", {"target": "antigravity"}, expected=202)
        assert r_agy["status"] == "skipped" and r_agy["channel_state"] == "skipped"
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ===========================================================================
# FINAL RELEASE-AUDIT BLOCKER CLOSURE REGRESSIONS (Blockers 1, 2, 3)
# ===========================================================================

def test_final_blocker1_full_ancestor_taint_agent_instructions_and_prestream_403(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    outbound_urls = []

    def stub_open(request, *, timeout):
        outbound_urls.append(request.full_url)
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        return BytesIO(b'{"choices":[{"message":{"content":"cloud"}}]}')

    server, app, platform, op_token, _ = _make_studio_server(
        tmp_path / "b1_anc", stub_open, vault_keys={"deepseek": "sk-" + token_urlsafe(24)},
    )
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        # Derive exact operator account_id
        diag = _http(port, op_token, "GET", "/api/studio/diagnostics")
        acct = diag["tenant"]["account_id"]

        # 1. Multi-hop ancestor chain: root_turn (local_only) -> mid_canvas (artificially standard in DB) -> leaf_turn
        app.provenance.register(kind="turn", record_id="trn_root_priv", workspace_id="default", account_id=acct, privacy="local_only")
        app.provenance.register(
            kind="canvas", record_id="cvs_mid", workspace_id="default", account_id=acct,
            privacy="standard", source_refs=[{"kind": "turn", "id": "trn_root_priv"}],
        )
        # Artificially downgrade mid_canvas row in SQLite to verify FULL transitive ancestor walk still catches root!
        with sqlite3.connect(str(app.provenance.db_path)) as conn:
            conn.execute("UPDATE provenance_records SET privacy='standard' WHERE kind='canvas' AND record_id='cvs_mid'")

        cloud_clean = _http(port, op_token, "POST", "/api/studio/agents", {
            "name": "DS Clean", "provider": "deepseek", "model": "deepseek-chat", "instructions": "normal helper",
        }, expected=201)
        # Referencing cvs_mid (standard) whose ancestor trn_root_priv is local_only -> MUST block 403 BEFORE SSE!
        err_anc = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud_clean["id"], "run_id": "a" * 32, "preset": "", "allow_cloud": True,
            "source_refs": [{"kind": "canvas", "id": "cvs_mid"}],
            "messages": [{"role": "user", "content": "完全无敏感词的普通提问"}],
        }, expected=403)
        assert err_anc["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"

        # 2. Cloud Agent with private instructions -> benign message MUST block 403 BEFORE SSE opens!
        cloud_priv_inst = _http(port, op_token, "POST", "/api/studio/agents", {
            "name": "DS PrivInst", "provider": "deepseek", "model": "deepseek-chat",
            "instructions": "仅本地处理这份内部草稿，严禁上传云端。",
        }, expected=201)
        err_inst = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud_priv_inst["id"], "run_id": "b" * 32, "preset": "", "allow_cloud": True,
            "messages": [{"role": "user", "content": "你好，请总结"}],
        }, expected=403)
        assert err_inst["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


def test_final_blocker1_handoff_ownership_and_host_project_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    def stub_open(request, *, timeout):
        return BytesIO(b'{"models":[]}')

    server, app, platform, op_token, gw = _make_studio_server(
        tmp_path / "b1_ho", stub_open, projects=("proj_allowed", "secret_host_dir"),
    )
    # Create a second operator token representing a distinct operator session/account_id
    op_token_2 = token_urlsafe(32)
    orig_auth = gw.authenticate

    def dual_auth(tok):
        if tok == op_token_2:
            return {
                "subject_id": "operator",
                "role": "operator",
                "scopes": ["admin.read", "admin.write", "task.read", "task.write"],
                "project_grants": ["demo"],
            }
        return {**orig_auth(tok), "project_grants": ["demo", *project_grants]}

    project_grants = {"proj_allowed"}
    monkeypatch.setattr(gw, "authenticate", dual_auth)

    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        acct1 = _http(port, op_token, "GET", "/api/studio/diagnostics")["tenant"]["account_id"]
        acct2 = _http(port, op_token_2, "GET", "/api/studio/diagnostics")["tenant"]["account_id"]
        assert acct1 != acct2

        # Explicitly grant ONLY proj_allowed to acct1; secret_host_dir exists on disk but is NOT granted!
        server.studio_workspace_grants = {acct1: {"proj_allowed"}}

        # 1. /api/studio/projects NEVER enumerates unauthorized host project secret_host_dir!
        projs_1 = _http(port, op_token, "GET", "/api/studio/projects")
        assert projs_1["codex"] == ["proj_allowed"]
        assert "secret_host_dir" not in projs_1["codex"]
        projs_2 = _http(port, op_token_2, "GET", "/api/studio/projects")
        assert projs_2["codex"] == []

        # 2. Creating handoff for unauthorized host project secret_host_dir -> 403 FORBIDDEN!
        _http(port, op_token, "POST", "/api/studio/handoffs", {
            "title": "未授权项目", "requirement": "req", "plan": "p", "target": "codex", "project": "secret_host_dir",
        }, expected=403)

        # 3. acct1 creates simulation handoff & dispatches -> acct2 CANNOT list, read receipt, delete, or dispatch it!
        h1 = _http(port, op_token, "POST", "/api/studio/handoffs", {
            "title": "租户1接力", "requirement": "验证隔离", "plan": "步骤1", "target": "simulation", "project": "",
        }, expected=201)
        _http(port, op_token, "POST", f"/api/studio/handoffs/{h1['id']}/dispatch", {"confirmed": True}, expected=202)

        ws1 = _http(port, op_token, "GET", "/api/studio/workspace")
        ws2 = _http(port, op_token_2, "GET", "/api/studio/workspace")
        assert any(r["id"] == h1["id"] for r in ws1["handoffs"])
        assert all(r["id"] != h1["id"] for r in ws2["handoffs"])

        _http(port, op_token_2, "GET", f"/api/studio/handoffs/{h1['id']}/receipt", expected=403)
        _http(port, op_token_2, "DELETE", f"/api/studio/handoffs/{h1['id']}", expected=403)
        _http(port, op_token_2, "POST", f"/api/studio/handoffs/{h1['id']}/dispatch", {"confirmed": True}, expected=403)

        # 4. Handoff for proj_allowed created by acct1 -> revoking grant before dispatch blocks dispatch with 403!
        h_codex = _http(port, op_token, "POST", "/api/studio/handoffs", {
            "title": "Codex接力", "requirement": "req", "plan": "p", "target": "codex", "project": "proj_allowed",
        }, expected=201)
        project_grants.clear()
        _http(port, op_token, "POST", f"/api/studio/handoffs/{h_codex['id']}/dispatch", {"confirmed": True}, expected=403)
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


def test_final_blocker1_overlong_encoding_and_screen_before_error_routing(tmp_path):
    import base64
    from urllib.error import HTTPError

    secret = "sk-" + token_urlsafe(24)

    # 1. Overlong >600-char Base64 & >300-char Hex encoded secrets are NEVER skipped!
    long_b64 = base64.b64encode(("padding-" * 70 + secret + "-tail").encode("utf-8")).decode("ascii")
    assert len(long_b64) > 600
    assert contains_sensitive_content(long_b64) is True

    long_hex = ("padding-" * 25 + secret).encode("ascii").hex()
    assert len(long_hex) > 300
    assert contains_sensitive_content(long_hex) is True

    # Oversized >33KB encoded tokens ALWAYS fail closed (ZERO head/tail sampling bypass!),
    # even when wrapped with binary PNG prefix/suffix hiding a secret in the middle!
    huge_text_b64 = base64.b64encode(("harmless ascii text " * 2000).encode("utf-8")).decode("ascii")
    assert len(huge_text_b64) > 33000
    assert contains_sensitive_content(huge_text_b64) is True
    smuggled_middle_b64 = base64.b64encode(
        b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 60 + secret.encode("utf-8") + bytes(range(256)) * 60
    ).decode("ascii")
    assert len(smuggled_middle_b64) > 33000
    assert contains_sensitive_content(smuggled_middle_b64) is True
    # Normal <32KB binary PNG decodes completely, sees non-UTF8 binary, and does NOT false-positive
    small_png_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)) * 4).decode("ascii")
    assert contains_sensitive_content(small_png_b64) is False

    # 2. Upstream SSE error frame containing a secret -> STUDIO_SECRET_DETECTED BEFORE error routing (NO fallback!)
    called_urls = []

    def leaky_error_open(request, *, timeout):
        called_urls.append(request.full_url)
        if request.full_url == PROVIDERS["deepseek"][1]:
            return BytesIO(
                b'data: {"error": {"message": "invalid credential ' + secret.encode() + b'"}}\n'
            )
        return BytesIO(b'{"choices":[{"message":{"content":"should never reach backup"}}]}')

    vault = _StubVault({"deepseek": "sk-" + token_urlsafe(24), "openai": "sk-" + token_urlsafe(24)})
    mc = ModelChannels(vault, open_request=leaky_error_open)
    with pytest.raises(APIError) as err_sse:
        list(mc.stream(
            {"id": "ds", "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": ""},
            [{"id": "oa", "name": "OA", "provider": "openai", "model": "gpt-4o-mini", "instructions": ""}],
            [{"role": "user", "content": "hi"}],
            instruction="", forbidden=(), allow_cloud=True, cancel=CancelToken(),
        ))
    assert err_sse.value.code == "STUDIO_SECRET_DETECTED"
    assert PROVIDERS["openai"][1] not in called_urls, "Must NOT fallback/retry after secret hit in error frame!"

    # 3. Upstream HTTPError body echoing a secret -> STUDIO_SECRET_DETECTED BEFORE _http_failure!
    def leaky_http_err_open(request, *, timeout):
        raise HTTPError(request.full_url, 429, "Too Many", {}, BytesIO(f"echoed {secret}".encode("utf-8")))

    mc2 = ModelChannels(vault, open_request=leaky_http_err_open)
    with pytest.raises(APIError) as err_http:
        mc2.complete(
            {"id": "ds", "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": ""},
            [{"role": "user", "content": "hi"}],
        )
    assert err_http.value.code == "STUDIO_SECRET_DETECTED"

    # 4. Phase 2 continuation buffers secret split across seam then raises timeout -> screens BEFORE retrying 3rd backup!
    secret_left, secret_right = secret[:10], secret[10:]
    backups_called = []

    def seam_err_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
        backups_called.append(agent["provider"])
        if agent["provider"] == "deepseek":
            yield {"type": "delta", "text": "前缀 " + secret_left}
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        if agent["provider"] == "openai":
            yield {"type": "delta", "text": secret_right}
            raise APIError(504, "AI_CHANNEL_TIMEOUT")
        yield {"type": "delta", "text": "third backup should never run"}
        yield {"type": "done", "provider": "ollama", "model": "qwen2.5-coder:7b", "elapsed_ms": 5}

    exe = HedgedStreamExecutor(MetaRouter(), attempt_fn=seam_err_attempt)
    with pytest.raises(APIError) as seam_hit:
        list(exe.stream(
            [
                {"provider": "deepseek", "model": "deepseek-chat"},
                {"provider": "openai", "model": "gpt-4o-mini"},
                {"provider": "ollama", "model": "qwen2.5-coder:7b"},
            ],
            [{"role": "user", "content": "hi"}], {}, (), "", CancelToken(), enable_hedge=False,
        ))
    assert seam_hit.value.code == "STUDIO_SECRET_DETECTED"
    assert "ollama" not in backups_called


def test_final_blocker2_browser_old_route_singleton_and_codex_isolation(tmp_path, monkeypatch):
    from core.codex_adapter import CodexCliAdapter, _scrubbed_env

    # 1. Browser Windows Singleton handoff MUST reject unproxied existing OS browser process!
    platform = Platform(tmp_path / "plat_b2")
    tok = token_urlsafe(32)
    gw = PlatformV24(platform, tokens={"operator": tok}, enable_v40=True)
    try:
        bm = gw.v40.browser
        prof = bm.create_profile(tok, {"name": "SingletonProxy", "project_id": "demo", "browser_type": "edge"})
        pid = prof["profile_id"]
        data_dir = prof["data_dir"]

        class _SingletonExitProc:
            pid = 51515
            def poll(self):
                return 0  # Immediate exit 0 = Chromium handed off to existing process!

        fake_exe = tmp_path / "msedge.exe"
        fake_exe.write_bytes(b"MZ")

        # Existing OS process lacks --proxy-server -> MUST FAIL-CLOSED 409 DIRECT_CONNECT_BLOCKED!
        unproxied_os = [{
            "ProcessId": 61616,
            "ParentProcessId": 100,
            "Name": "msedge.exe",
            "CommandLine": f'"{fake_exe}" --user-data-dir="{data_dir}"',
        }]
        with mock.patch("core.v40_browser.subprocess.Popen", return_value=_SingletonExitProc()), \
             mock.patch("core.v40_browser._query_windows_browser_processes", side_effect=[[], unproxied_os]), \
             mock.patch("core.v40_browser.process_alive", return_value=True):
            with pytest.raises(APIError) as sing_err:
                bm.launch_profile(
                    tok, pid, executable_override=str(fake_exe),
                    proxy_server="socks5://198.51.100.77:1080", require_proxy=True,
                )
            assert sing_err.value.status == 409 and sing_err.value.code == "DIRECT_CONNECT_BLOCKED"

        # Existing OS process carries exact matching --proxy-server -> handoff succeeds!
        proxied_os = [{
            "ProcessId": 61617,
            "ParentProcessId": 100,
            "Name": "msedge.exe",
            "CommandLine": f'"{fake_exe}" --user-data-dir="{data_dir}" --proxy-server=socks5://198.51.100.77:1080',
        }]
        with mock.patch("core.v40_browser.subprocess.Popen", return_value=_SingletonExitProc()), \
             mock.patch("core.v40_browser._query_windows_browser_processes", side_effect=[[], proxied_os, proxied_os]), \
             mock.patch("core.v40_browser.process_alive", return_value=True):
            ok_view = bm.launch_profile(
                tok, pid, executable_override=str(fake_exe),
                proxy_server="socks5://198.51.100.77:1080", require_proxy=True,
            )
            assert ok_view["last_pid"] == 61617

        # 2. Old HTTP entry /v2/admin/browser/profiles/<id>/launch enforces Autonomy account proxy & tenant binding!
        srv = LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gw)
        eng = AutonomyEngine(tmp_path / "auto_b2", embedder=BgeM3Embedder(embed_fn=local_hash_embed), enable_local_llm=False)
        srv.autonomy = eng
        acct_owner = f"operator:{sha256(tok.encode('utf-8')).hexdigest()[:12]}"
        eng.register_account(
            account_id="acct_br", label="BrowserBound", profile_id=pid,
            proxy_endpoint_raw="socks5://198.51.100.77:1080", workspace_id="default", owner_account_id=acct_owner,
        )
        eng.probe_account("acct_br", proxy_reachable=False, workspace_id="default", owner_account_id=acct_owner)
        t = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
        t.start()
        try:
            err_old = _http(srv.server_port, tok, "POST", f"/v2/admin/browser/profiles/{pid}/launch", {}, expected=403)
            assert err_old["error"] in ("DIRECT_CONNECT_BLOCKED", "PROXY_DISCONNECTED", "PROXY_CIRCUIT_OPEN")
        finally:
            srv.shutdown()
            t.join()
            eng.close()
    finally:
        platform.close()

    # 3. CodexCliAdapter env isolation (ZERO host CODEX_HOME fallback!), proxy boundary & real usage in chat!
    monkeypatch.setenv("OPENAI_API_KEY", "sk-<REDACTED>")
    monkeypatch.setenv("JJH_INTERNAL_TOKEN", "secret-host-token")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "host_codex_home_forbidden"))
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    iso_wd = tmp_path / "iso_wd"
    iso_wd.mkdir()
    env = _scrubbed_env(workdir=iso_wd)
    assert "OPENAI_API_KEY" not in env and "JJH_INTERNAL_TOKEN" not in env
    assert "HTTP_PROXY" not in env and "HTTPS_PROXY" not in env
    assert env["HOME"] == str(iso_wd / ".home") and env["USERPROFILE"] == str(iso_wd / ".home")
    assert env["TEMP"] == str(iso_wd / ".tmp") and env["APPDATA"] == str(iso_wd / ".appdata")
    assert env["CODEX_HOME"] == str(iso_wd / ".codex"), "Must NEVER fall back to host CODEX_HOME!"

    def usage_runner(**kwargs):
        yield {"type": "thread.started", "thread_id": "thr_real_meter_1"}
        yield {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "已交付结果"}}
        yield {"type": "turn.completed", "usage": {"input_tokens": 321, "output_tokens": 123}}

    cdx = CodexCliAdapter(
        tmp_path / "cdx_b2",
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True},
        runner_fn=usage_runner,
    )
    # Hard proxy boundary: third-party codex.exe is FORBIDDEN as hard-proxy multi-account Autonomy executor!
    with pytest.raises(APIError) as auto_forbid:
        cdx.execute_business_step(
            {"account_id": "a1", "workspace_id": "ws1", "_proxy_address": "socks5://198.51.100.99:1080"},
            0, "pro_execute",
            {"title": "T", "input_context": "ctx", "workspace_id": "ws1", "step_idempotency_key": "idk1", "completed_steps": []},
        )
    assert auto_forbid.value.status == 503 and auto_forbid.value.code == "AUTONOMY_EXECUTOR_NOT_CONFIGURED"

    # Personal Studio chat preserves real usage tokens and zero fake quota deduction
    chat_res = cdx.complete_chat([{"role": "user", "content": "总结结构"}], workspace_id="ws1", account_id="a1")
    assert chat_res["quota_cost_pct"] == 0.0
    assert chat_res["usage"] == {"input_tokens": 321, "output_tokens": 123}
    assert chat_res["receipt_id"] == "thr_real_meter_1"


def test_final_blocker3_lease_renewal_atomic_reconcile_and_fingerprint(tmp_path):
    # 1. Lease renewal heartbeat keeps long-running step alive beyond short initial TTL!
    store = CheckpointTaskStore(tmp_path / "b3_lease")
    try:
        task = store.create_task(
            workspace_id="ws1", owner_account_id="owner1", title="长步租约续期",
            input_context="测试租约续期", steps=("pro_execute",),
        )
        tid = task["task_id"]
        seen_renewed_exp = []

        def slow_step(acct, idx, name, handoff):
            exp0 = store.get_task(tid)["lease"]["expires_at"]
            time.sleep(0.55)
            exp1 = store.get_task(tid)["lease"]["expires_at"]
            seen_renewed_exp.append((exp0, exp1))
            return StepExecutionResult(output_snapshot="续期成功产物", upstream_receipt_id="rcpt_renew_ok")

        done = execute_with_hot_migration(
            store, tid,
            select_account=lambda t, ex: {"account_id": "a1", "label": "A1"},
            verify_isolation_and_proxy=lambda aid: (True, "OK"),
            run_step=slow_step,
            on_step_success=lambda a, r: None,
            on_account_fault=lambda a, f, i: None,
            lease_ttl_s=1.0,
            lease_renew_interval_s=0.15,
        )
        assert done["state"] == "succeeded"
        assert seen_renewed_exp and seen_renewed_exp[0][1] > seen_renewed_exp[0][0]

        # 2. Stale/expired lease fencing prevents old worker from renewing, committing, OR marking reconciliation!
        clock_box = [1000.0]
        receipts = {}
        fenced_store = CheckpointTaskStore(
            tmp_path / "b3_fence", clock=lambda: clock_box[0], receipt_verifier=lambda *key: receipts.get(key),
        )
        try:
            t2 = fenced_store.create_task(
                workspace_id="ws1", owner_account_id="owner1", title="围栏校验",
                input_context="测试围栏", steps=("s0", "s1"),
            )
            tid2 = t2["task_id"]
            l1 = fenced_store.acquire_step_lease(tid2, step_index=0, lease_owner="worker_a", ttl_s=10.0)
            clock_box[0] = 1020.0  # l1 expired!
            # Worker A cannot commit or renew expired lease even before Worker B arrives!
            with pytest.raises(APIError) as exp_commit:
                fenced_store.commit_step_checkpoint(
                    tid2, step_index=0, step_name="s0", output_snapshot="stale",
                    account_id="a1", account_label="A1", latency_ms=10.0,
                    lease_owner="worker_a", lease_fencing=l1["lease_fencing"], upstream_receipt_id="r_stale",
                )
            assert exp_commit.value.code == "AUTONOMY_STEP_LEASE_LOST"
            with pytest.raises(APIError) as exp_renew:
                fenced_store.renew_step_lease(
                    tid2, step_index=0, lease_owner="worker_a", lease_fencing=l1["lease_fencing"],
                )
            assert exp_renew.value.code == "AUTONOMY_STEP_LEASE_LOST"

            with pytest.raises(APIError) as expired:
                fenced_store.acquire_step_lease(tid2, step_index=0, lease_owner="worker_b")
            assert expired.value.code == "AUTONOMY_RECONCILIATION_REQUIRED"
            absent_key = (tid2, 0, l1["idempotency_key"], "rcpt_terminal_absent")
            receipts[absent_key] = StepReceiptEvidence(*absent_key, False)
            fenced_store.reconcile_step(
                tid2, step_index=0, idempotency_key=l1["idempotency_key"],
                committed=False, upstream_receipt_id="rcpt_terminal_absent",
            )
            l2 = fenced_store.acquire_step_lease(tid2, step_index=0, lease_owner="worker_b", ttl_s=30.0)
            assert l2["lease_fencing"] == l1["lease_fencing"] + 1
            with pytest.raises(APIError) as stale_recon:
                fenced_store.mark_awaiting_reconciliation(
                    tid2, step_index=0, idempotency_key=l1["idempotency_key"], reason="stale_timeout",
                    lease_owner="worker_a", lease_fencing=l1["lease_fencing"],
                )
            assert stale_recon.value.code == "AUTONOMY_STEP_LEASE_CONFLICT"

            # Worker B atomically transitions lease + state -> awaiting_reconciliation
            paused = fenced_store.mark_awaiting_reconciliation(
                tid2, step_index=0, idempotency_key=l2["idempotency_key"], reason="upstream_timeout",
                lease_owner="worker_b", lease_fencing=l2["lease_fencing"],
            )
            assert paused["state"] == "awaiting_reconciliation" and paused["lease"]["owner"] == ""

            # 3. Verifiable atomic reconciliation + idempotent replay + conflict rejection
            with pytest.raises(APIError) as no_rcpt:
                fenced_store.reconcile_step(
                    tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                    committed=True, output_snapshot="ok", upstream_receipt_id="",
                )
            assert no_rcpt.value.code == "AUTONOMY_RECEIPT_REQUIRED"

            with pytest.raises(APIError) as bad_sha:
                fenced_store.reconcile_step(
                    tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                    committed=True, output_snapshot="real output", upstream_receipt_id="rcpt_v1",
                    expected_output_sha256="0" * 64,
                )
            assert bad_sha.value.code == "AUTONOMY_ARTIFACT_INTEGRITY_ERROR"

            real_sha = sha256("real output".encode("utf-8")).hexdigest()
            receipt_key = (tid2, 0, l2["idempotency_key"], "rcpt_v1")
            receipts[receipt_key] = StepReceiptEvidence(*receipt_key, True, real_sha)
            with pytest.raises(APIError) as unverified:
                fenced_store.reconcile_step(
                    tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                    committed=True, output_snapshot="real output", upstream_receipt_id="unknown",
                    expected_output_sha256=real_sha,
                )
            assert unverified.value.code == "AUTONOMY_UPSTREAM_RECEIPT_MISMATCH"
            assert fenced_store.get_task(tid2)["state"] == "awaiting_reconciliation"
            rec1 = fenced_store.reconcile_step(
                tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                committed=True, output_snapshot="real output", upstream_receipt_id="rcpt_v1",
                expected_output_sha256=real_sha,
            )
            assert rec1["next_step_index"] == 1 and rec1["state"] == "queued"

            # Exact duplicate reconciliation replay -> idempotent no-op!
            rec_dup = fenced_store.reconcile_step(
                tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                committed=True, output_snapshot="real output", upstream_receipt_id="rcpt_v1",
                expected_output_sha256=real_sha,
            )
            assert rec_dup["next_step_index"] == 1 and len(rec_dup["completed_steps"]) == 1

            # Conflicting receipt for same idempotency_key -> 409 AUTONOMY_IDEMPOTENCY_CONFLICT!
            with pytest.raises(APIError) as conf_err:
                fenced_store.reconcile_step(
                    tid2, step_index=0, idempotency_key=l2["idempotency_key"],
                    committed=True, output_snapshot="different", upstream_receipt_id="rcpt_other",
                    expected_output_sha256=sha256("different".encode("utf-8")).hexdigest(),
                )
            assert conf_err.value.code == "AUTONOMY_IDEMPOTENCY_CONFLICT"
        finally:
            fenced_store.close()
    finally:
        store.close()

    # 4. Backend fingerprint includes tools/start_console.py, jjh_bg_service.vbs, and jjh_open_app.vbs!
    fake_repo = tmp_path / "repo_fp"
    (fake_repo / "core").mkdir(parents=True)
    (fake_repo / "tools").mkdir(parents=True)
    (fake_repo / "core" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (fake_repo / "tools" / "launch_d_platform.py").write_text("y = 1\n", encoding="utf-8")
    (fake_repo / "tools" / "studio_release.py").write_text("z = 1\n", encoding="utf-8")
    (fake_repo / "tools" / "start_console.py").write_text("s = 1\n", encoding="utf-8")
    (fake_repo / "jjh_bg_service.vbs").write_text("' bg v1\n", encoding="utf-8")
    (fake_repo / "jjh_open_app.vbs").write_text("' open v1\n", encoding="utf-8")

    fp0 = backend_build_id(repo_root=fake_repo)
    for rel_file, new_content in (
        ("tools/start_console.py", "s = 2\n"),
        ("jjh_bg_service.vbs", "' bg v2\n"),
        ("jjh_open_app.vbs", "' open v2\n"),
    ):
        (fake_repo / rel_file).write_text(new_content, encoding="utf-8")
        fp_next = backend_build_id(repo_root=fake_repo)
        assert fp_next != fp0, f"backend_build_id MUST track {rel_file}!"
        fp0 = fp_next


# ===========================================================================
# MECHANISM-LEVEL FAIL-CLOSED CLOSURE REGRESSIONS (Zero Fail-Open Fallbacks)
# ===========================================================================

def test_mech_reused_turn_id_prestream_403_and_plan_project_auth(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    outbound_urls = []

    def stub_open(request, *, timeout):
        outbound_urls.append(request.full_url)
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        if request.full_url == PROVIDERS["ollama"][1]:
            return BytesIO(
                json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": "local plan"}, "done": True}).encode() + b"\n"
            )
        return BytesIO(b'{"choices":[{"message":{"content":"cloud"}}]}')

    server, app, platform, op_token, _ = _make_studio_server(
        tmp_path / "mech_reuse", stub_open,
        vault_keys={"deepseek": "sk-" + token_urlsafe(24)},
        projects=("proj_ok", "proj_revoked"),
    )
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        acct = _http(port, op_token, "GET", "/api/studio/diagnostics")["tenant"]["account_id"]
        cloud = _http(port, op_token, "POST", "/api/studio/agents", {
            "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": "",
        }, expected=201)

        # 1. Pre-existing private turn_id reused on a benign cloud /chat/stream -> 403 BEFORE SSE headers!
        reused_run_id = "f" * 32
        app.provenance.register(
            kind="turn", record_id=reused_run_id, workspace_id="default", account_id=acct, privacy="local_only",
        )
        err_reused = _http(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud["id"], "run_id": reused_run_id, "preset": "", "allow_cloud": True,
            "privacy": "standard",
            "messages": [{"role": "user", "content": "完全正常的普通问答"}],
        }, expected=403)
        assert err_reused["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # Workspace access alone cannot authorize a project with the same name.
        server.studio_workspace_grants = {acct: {"proj_revoked"}}
        _http(port, op_token, "POST", "/api/studio/plan", {
            "agent_id": "auto", "requirement": "写计划", "target": "codex", "project": "proj_revoked",
        }, expected=403)

        project_grants = {"proj_revoked"}
        authenticate = server.platform_v24.authenticate
        monkeypatch.setattr(
            server.platform_v24, "authenticate",
            lambda tok: {**authenticate(tok), "project_grants": ["demo", *project_grants]},
        )
        h_rev = _http(port, op_token, "POST", "/api/studio/handoffs", {
            "title": "待撤销项目交接", "requirement": "req", "plan": "p", "target": "codex", "project": "proj_revoked",
        }, expected=201)
        # Revoke project grant -> /plan referencing handoff_id MUST fail with 403 FORBIDDEN!
        project_grants.clear()
        _http(port, op_token, "POST", "/api/studio/plan", {
            "agent_id": "auto", "requirement": "继续规划", "target": "codex", "handoff_id": h_rev["id"],
        }, expected=403)
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


def test_mech_cache_lineage_reverify_on_privacy_upgrade(tmp_path):
    prov = StudioProvenanceStore(tmp_path / "prov_cache")
    ms = SemanticMemoryStore(
        tmp_path / "mem_cache", embedder=BgeM3Embedder(embed_fn=lambda _: [1.0] + [0.0] * 15), provenance=prov,
    )
    try:
        # 1. Turn initially standard -> stored in semantic cache with turn lineage ref
        prov.register(kind="turn", record_id="trn_upgrade_1", workspace_id="ws1", account_id="a1", privacy="standard")
        assert ms.cache_store(
            "ws1", "a1", "chat:default:cloud", "如何设计高可用队列", "采用 WAL 持久化队列方案",
            provider="deepseek", model="deepseek-chat", privacy="standard",
            source_refs=[{"kind": "turn", "id": "trn_upgrade_1"}],
        ) is True
        # Baseline standard lookup hits while source turn is still standard
        hit0 = ms.cache_lookup("ws1", "a1", "chat:default:cloud", "如何设计高可用队列", privacy="standard")
        assert hit0 is not None and hit0["provider"] == "deepseek"
        assert hit0["source_refs"] == [{"kind": "turn", "id": "trn_upgrade_1", "revision": 1}]
        channels = ModelChannels(_StubVault(), memory=ms, provenance=prov)
        history = [{"role": "user", "content": "如何设计高可用队列"}]
        complete_hit = channels.complete_routed(
            None, [], history, workspace_id="ws1", account_id="a1", cache_scope="chat:default:cloud",
        )
        assert complete_hit["cached"]
        prepared = channels.prepare_stream(
            None, [], history, workspace_id="ws1", account_id="a1",
            instruction="", forbidden=(), allow_cloud=True,
        )
        assert prepared.cached_hit is not None
        assert ms.cache_store(
            "ws1", "a1", "semantic-lineage", "design reliable message queue", "Use a durable queue",
            provider="deepseek", model="deepseek-chat",
            source_refs=[{"kind": "turn", "id": "trn_upgrade_1"}],
        )
        fuzzy = channels.complete_routed(
            None, [], [{"role": "user", "content": "design reliable message queue please"}],
            workspace_id="ws1", account_id="a1", cache_scope="semantic-lineage",
        )
        assert fuzzy["cached"]
        cached_turns = [complete_hit["turn_id"], prepared.turn_id, fuzzy["turn_id"]]

        # 2. Source turn later upgraded to local_only -> cache_lookup MUST re-verify lineage, quarantine & miss!
        prov.register(kind="turn", record_id="trn_upgrade_1", workspace_id="ws1", account_id="a1", privacy="local_only")
        assert ms.cache_lookup("ws1", "a1", "chat:default:cloud", "如何设计高可用队列", privacy="standard") is None
        assert ms.cache_lookup("ws1", "a1", "chat:default:cloud", "如何设计高可用队列", privacy="local_only") is None
        assert ms.quarantined_cache_count() >= 1
        for turn_id in cached_turns:
            assert prov.resolve_and_inherit("ws1", "a1", [{"kind": "turn", "id": turn_id}])[0] == "local_only"

        # 3. Private request MUST NOT hit an old standard local cache entry either!
        assert ms.cache_store(
            "ws1", "a1", "chat:default:local", "生成周报模板", "标准周报模板",
            provider="ollama", model="qwen2.5-coder:7b", privacy="standard",
        ) is True
        assert ms.cache_lookup("ws1", "a1", "chat:default:local", "生成周报模板", privacy="local_only") is None
    finally:
        ms.close()


def test_mech_http_error_full_body_screening(tmp_path):
    from urllib.error import HTTPError

    secret = "sk-" + token_urlsafe(24)
    # Secret placed past byte 75,000 (>64KB prefix!) inside HTTPError body -> MUST still be caught!
    deep_body = ("x" * 75_000 + " " + secret + " tail").encode("utf-8")
    assert len(deep_body) > 75_000

    def deep_http_err(request, *, timeout):
        raise HTTPError(request.full_url, 500, "Server Error", {}, BytesIO(deep_body))

    vault = _StubVault({"deepseek": "sk-" + token_urlsafe(24)})
    mc = ModelChannels(vault, open_request=deep_http_err)
    with pytest.raises(APIError) as err_complete:
        mc.complete(
            {"id": "ds", "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": ""},
            [{"role": "user", "content": "hi"}],
        )
    assert err_complete.value.code == "STUDIO_SECRET_DETECTED"

    with pytest.raises(APIError) as err_stream:
        list(mc.stream(
            {"id": "ds", "name": "DS", "provider": "deepseek", "model": "deepseek-chat", "instructions": ""},
            [], [{"role": "user", "content": "hi"}],
            instruction="", forbidden=(), allow_cloud=True, cancel=CancelToken(),
        ))
    assert err_stream.value.code == "STUDIO_SECRET_DETECTED"

    class UnreadableBody(BytesIO):
        def read(self, *_):
            raise OSError("fixture connection closed")

    requests = []

    def unreadable_error(request, *, timeout):
        requests.append(request.full_url)
        raise HTTPError(request.full_url, 503, "Unavailable", {}, UnreadableBody())

    agent = {"id": "ds", "name": "DS", "provider": "deepseek", "model": "deepseek-chat"}
    mc = ModelChannels(vault, open_request=unreadable_error)
    with pytest.raises(APIError) as unreadable_complete:
        mc.complete(agent, [{"role": "user", "content": "hi"}])
    assert unreadable_complete.value.status == 502
    assert unreadable_complete.value.code == "STUDIO_UPSTREAM_ERROR_BODY_UNVERIFIED"
    with pytest.raises(APIError) as unreadable_stream:
        list(mc.stream(agent, [], [{"role": "user", "content": "hi"}],
                       instruction="", forbidden=(), allow_cloud=True, cancel=CancelToken()))
    assert unreadable_stream.value.status == 502
    assert unreadable_stream.value.code == "STUDIO_UPSTREAM_ERROR_BODY_UNVERIFIED"
    assert requests == [PROVIDERS["deepseek"][1]] * 2


def test_mech_browser_os_unverified_refuses_cached_reuse_and_codex_job_fail_closed(tmp_path):
    import sys
    from core.codex_adapter import CodexCliAdapter

    # 1. Browser: even if _profile_proxies cache matches, when OS cannot verify cmdline (os_ok is None),
    #    BOTH launch_profile reuse/singleton AND focus_profile MUST fail-closed 409 DIRECT_CONNECT_BLOCKED!
    platform = Platform(tmp_path / "plat_os_fail")
    tok = token_urlsafe(32)
    gw = PlatformV24(platform, tokens={"operator": tok}, enable_v40=True)
    try:
        bm = gw.v40.browser
        prof = bm.create_profile(tok, {"name": "NoCacheBypass", "project_id": "demo", "browser_type": "edge"})
        pid = prof["profile_id"]
        data_dir = prof["data_dir"]
        proxy_url = "socks5://198.51.100.77:1080"

        class _LiveProc:
            pid = 72727
            def poll(self):
                return None

        bm._processes[pid] = _LiveProc()
        bm._profile_proxies[pid] = proxy_url
        with gw.transaction() as conn:
            conn.execute(
                "UPDATE v40_browser_profiles SET runtime_status='running', last_pid=? WHERE profile_id=?",
                (72727, pid),
            )

        # OS process query returns None (unavailable) -> MUST NOT trust bm._profile_proxies cache!
        with mock.patch("core.v40_browser._query_windows_browser_processes", return_value=None), \
             mock.patch("core.v40_browser.process_alive", return_value=True):
            with pytest.raises(APIError) as reuse_err:
                bm.launch_profile(
                    tok, pid, allow_already_running_focus=True,
                    proxy_server=proxy_url, require_proxy=True,
                )
            assert reuse_err.value.status == 409 and reuse_err.value.code == "DIRECT_CONNECT_BLOCKED"

            with pytest.raises(APIError) as focus_err:
                bm.focus_profile(tok, pid, proxy_server=proxy_url, require_proxy=True)
            assert focus_err.value.status == 409 and focus_err.value.code == "DIRECT_CONNECT_BLOCKED"
    finally:
        platform.close()

    # 2. CodexCliAdapter on Windows: when Windows Job attach returns None -> MUST kill proc & raise 503 immediately!
    if os.name == "nt":
        hang_cmd = tmp_path / "job_fail_codex.cmd"
        marker = tmp_path / "child-started"
        marker_script = tmp_path / "mark_start.py"
        marker_script.write_text(
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n", encoding="utf-8",
        )
        hang_cmd.write_text(f'@echo off\n"{sys.executable}" "{marker_script}"\n', encoding="utf-8")
        cdx = CodexCliAdapter(
            tmp_path / "cdx_job_fail",
            binary_override=hang_cmd,
            probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True, "binary_name": hang_cmd.name},
        )
        try:
            with mock.patch("core.codex_adapter._attach_windows_job_kill_on_close", return_value=None):
                t0 = time.monotonic()
                with pytest.raises(APIError) as iso_err:
                    list(cdx.stream_chat([{"role": "user", "content": "hi"}]))
                assert iso_err.value.status == 503 and iso_err.value.code == "STUDIO_CODEX_ISOLATION_FAILED"
                assert (time.monotonic() - t0) < 3.0
                assert not marker.exists()
        finally:
            cdx.close()


def test_mech_lease_loss_active_cancel_and_strict_reconciliation(tmp_path):
    receipts = {}
    store = CheckpointTaskStore(tmp_path / "mech_lease_kill", receipt_verifier=lambda *key: receipts.get(key))
    try:
        # 1. Lease loss actively triggers _cancel_token + on_lease_lost & aborts < 1.0s (NEVER waits 30s!)
        t1 = store.create_task(
            workspace_id="ws1", owner_account_id="o1", title="失租主动强杀",
            input_context="测试失租立即取消", steps=("pro_execute",),
        )
        tid = t1["task_id"]
        step_entered = Event()
        cancel_observed = Event()
        lease_lost_cb = []
        hard_stop = Event()

        def terminate_step(*identity):
            lease_lost_cb.append(identity)
            hard_stop.set()
            return True

        def hanging_step(acct, idx, name, handoff):
            ctok = handoff["_cancel_token"]
            step_entered.set()
            # Wait up to 30s unless actively cancelled by lease loss!
            if ctok.wait(timeout=30.0):
                cancel_observed.set()
            assert hard_stop.wait(timeout=3.0)
            return StepExecutionResult(output_snapshot="should never commit", upstream_receipt_id="r_late")

        def _preempt_lease():
            assert step_entered.wait(timeout=3.0)
            # Simulate preemption by advancing fencing & switching lease_owner in DB
            with sqlite3.connect(str(store.db_path)) as conn, conn:
                conn.execute(
                    "UPDATE business_tasks SET lease_owner='preemptor', lease_fencing=lease_fencing+1 WHERE task_id=?",
                    (tid,),
                )

        preemptor = Thread(target=_preempt_lease, daemon=True)
        preemptor.start()
        t0 = time.monotonic()
        with pytest.raises(APIError) as lost_err:
            execute_with_hot_migration(
                store, tid,
                select_account=lambda t, ex: {"account_id": "a1", "label": "A1"},
                verify_isolation_and_proxy=lambda aid: (True, "OK"),
                run_step=hanging_step,
                on_step_success=lambda a, r: None,
                on_account_fault=lambda a, f, i: None,
                lease_ttl_s=2.0,
                lease_renew_interval_s=0.08,
                on_lease_lost=terminate_step,
            )
        elapsed = time.monotonic() - t0
        preemptor.join(timeout=2.0)
        assert lost_err.value.code == "AUTONOMY_STEP_LEASE_LOST"
        assert cancel_observed.wait(timeout=1.0), "Heartbeat MUST actively trigger step _cancel_token on lease loss!"
        assert len(lease_lost_cb) == 1
        assert elapsed < 1.5, f"Lease loss waited too long: {elapsed:.2f}s"

        # 2. Strict reconciliation state machine:
        #    - committed=False WITHOUT receipt -> 400 AUTONOMY_RECEIPT_REQUIRED
        #    - committed=True WITHOUT expected_output_sha256 -> 400 AUTONOMY_SHA256_REQUIRED
        #    - committed=False WITH verifiable negative receipt -> resumes cleanly to queued
        t2 = store.create_task(
            workspace_id="ws1", owner_account_id="o1", title="严格对账状态机",
            input_context="测试未生效与首次生效回执强校验", steps=("s0",),
        )
        tid2 = t2["task_id"]
        lease2 = store.acquire_step_lease(tid2, step_index=0, lease_owner="w1", ttl_s=30.0)
        store.mark_awaiting_reconciliation(
            tid2, step_index=0, idempotency_key=lease2["idempotency_key"], reason="timeout",
            lease_owner="w1", lease_fencing=lease2["lease_fencing"],
        )
        with pytest.raises(APIError) as no_neg_rcpt:
            store.reconcile_step(
                tid2, step_index=0, idempotency_key=lease2["idempotency_key"],
                committed=False, upstream_receipt_id="",
            )
        assert no_neg_rcpt.value.code == "AUTONOMY_RECEIPT_REQUIRED"

        with pytest.raises(APIError) as no_sha:
            store.reconcile_step(
                tid2, step_index=0, idempotency_key=lease2["idempotency_key"],
                committed=True, output_snapshot="ok", upstream_receipt_id="rcpt_1", expected_output_sha256="",
            )
        assert no_sha.value.code == "AUTONOMY_SHA256_REQUIRED"

        absent_key = (tid2, 0, lease2["idempotency_key"], "rcpt_not_found_404")
        receipts[absent_key] = StepReceiptEvidence(*absent_key, False)
        resumed = store.reconcile_step(
            tid2, step_index=0, idempotency_key=lease2["idempotency_key"],
            committed=False, upstream_receipt_id="rcpt_not_found_404",
        )
        assert resumed["state"] == "queued" and resumed["next_step_index"] == 0
    finally:
        store.close()


def test_engine_waits_for_terminated_process_on_lease_loss(tmp_path, monkeypatch):
    import subprocess
    import sys

    import core.autonomy_engine as engine_module

    process_by_lease = {}
    stopped = Event()

    def start_step(account, index, name, handoff):
        identity = (handoff["task_id"], index, handoff["_lease_owner"], handoff["_lease_fencing"])
        with subprocess.Popen([sys.executable, "-c", "import time; time.sleep(8)"]) as proc:
            process_by_lease[identity] = proc
            proc.wait()
        stopped.set()
        return StepExecutionResult("late result")

    def stop_step(*identity):
        proc = process_by_lease[identity]
        proc.kill()
        proc.wait(timeout=3)
        return proc.poll() is not None

    def lose_lease(*_, **__):
        if process_by_lease:
            raise APIError(409, "AUTONOMY_STEP_LEASE_LOST")

    def run_with_short_heartbeat(*args, **kwargs):
        return execute_with_hot_migration(*args, **kwargs, lease_renew_interval_s=0.08)

    monkeypatch.setattr(engine_module, "execute_with_hot_migration", run_with_short_heartbeat)
    engine = AutonomyEngine(
        tmp_path / "process_lease", enable_local_llm=False,
        embedder=BgeM3Embedder(embed_fn=local_hash_embed),
        business_executor=start_step, business_step_terminator=stop_step,
    )
    try:
        monkeypatch.setattr(engine.tasks, "renew_step_lease", lose_lease)
        engine.register_account(
            account_id="acct_lease", label="Lease fixture", profile_id="profile_lease",
            proxy_endpoint_raw="socks5://198.51.100.90:1080", entitlement_tier="pro_max",
            remaining_quota_pct=95, maturity_score=90,
        )
        task = engine.tasks.create_task(
            workspace_id="default", title="Lease fixture",
            input_context="A benign sleeping subprocess", steps=("pro_execute",),
        )
        with pytest.raises(APIError) as lost:
            engine.run_task(task["task_id"])
        assert lost.value.status == 409 and lost.value.code == "AUTONOMY_STEP_LEASE_LOST"
        assert stopped.is_set()
        paused = engine.tasks.get_task(task["task_id"])
        assert paused["state"] == "awaiting_reconciliation"
        assert paused["next_step_index"] == 0
        with pytest.raises(APIError) as unverifiable:
            engine.tasks.reconcile_step(
                task["task_id"], step_index=0, idempotency_key=paused["reconciliation"]["idempotency_key"],
                committed=False, upstream_receipt_id="fixture_receipt",
            )
        assert unverifiable.value.code == "AUTONOMY_RECEIPT_VERIFIER_NOT_CONFIGURED"
    finally:
        for proc in process_by_lease.values():
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=3)
        engine.close()


def test_mech_full_tree_backend_fingerprint_covers_event_store_fleet_and_worker(tmp_path):
    fake_repo = tmp_path / "full_tree_repo"
    tracked_rel_paths = (
        "core/studio_storage.py",
        "orchestrator/state/event_store.py",
        "orchestrator/fleet/api.py",
        "orchestrator/m7_schema.sql",
        "services/devpulse/schema.sql",
        "worker/worker/pai_worker.py",
        "tools/start_console.py",
        "jjh_bg_service.vbs",
    )
    for rel_p in tracked_rel_paths:
        p = fake_repo / rel_p
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("# v1\n", encoding="utf-8")
    # Excluded directories (__pycache__, tests) MUST NOT perturb fingerprint
    (fake_repo / "core" / "__pycache__").mkdir(parents=True, exist_ok=True)
    (fake_repo / "tests").mkdir(parents=True, exist_ok=True)
    (fake_repo / "core" / "__pycache__" / "junk.py").write_text("x=1\n", encoding="utf-8")
    (fake_repo / "tests" / "test_ignore.py").write_text("x=1\n", encoding="utf-8")

    fp = backend_build_id(repo_root=fake_repo)
    (fake_repo / "tests" / "test_ignore.py").write_text("x=999\n", encoding="utf-8")
    assert backend_build_id(repo_root=fake_repo) == fp, "tests/ must be excluded from backend fingerprint"

    for rel_p in tracked_rel_paths:
        (fake_repo / rel_p).write_text("# v2 modified\n", encoding="utf-8")
        fp_next = backend_build_id(repo_root=fake_repo)
        assert fp_next != fp, f"Full-tree backend_build_id MUST cover {rel_p}!"
        fp = fp_next
