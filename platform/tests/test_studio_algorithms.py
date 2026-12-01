"""Comprehensive unit & integration regression tests for Studio T0 algorithms and all P0/P1/P2 audit invariants."""

from __future__ import annotations

from base64 import b64encode
from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
import json
import random
from secrets import token_urlsafe
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep

import pytest

from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.quota_router import QuotaRouter
from core.service import APIError, Platform
from core.studio_diff import MAX_PROMPT_CHARS, SurgicalDiffEngine, build_patch_prompt
from core.studio_http import Studio
from core.studio_memory import BgeM3Embedder, ContextFolder, SemanticMemoryStore, local_hash_embed
from core.studio_models import ModelChannels, OLLAMA_TAGS, PROVIDERS
from core.studio_release import Releases
from core.studio_resilience import HedgedStreamExecutor, trim_seam_overlap
from core.studio_router import MetaRouter, Prewarmer, build_auto_candidates, classify_intent
from core.studio_security import CancelToken, contains_sensitive_content
from core.v24_platform import PlatformV24


class _StubVault:
    def __init__(self, keys=None):
        self.keys = dict(keys or {})

    def read(self):
        return self.keys.copy()

    def set_key(self, provider, key):
        if key:
            self.keys[provider] = key
        else:
            self.keys.pop(provider, None)


def _start_studio_server(tmp_path, api_provider, *, vault_keys=None, tokens=None, projects=()):
    vault = _StubVault(vault_keys or {"deepseek": "sk-" + token_urlsafe(24)})
    app = Studio(
        tmp_path / "studio",
        tmp_path / "secrets",
        models=ModelChannels(vault, open_request=api_provider),
    )
    platform = Platform(tmp_path / "platform")
    op1 = token_urlsafe(32)
    token_map = dict(tokens or {"operator": op1})
    gateway = PlatformV24(platform, tokens=token_map, enable_v40=True)
    quota = QuotaRouter(runtime_dir=tmp_path / "quota", antigravity_home=tmp_path / "ai", codex_session_dirs={})
    server = LocalServer(
        0, platform, token_urlsafe(32), token_urlsafe(32),
        platform_v24=gateway, quota_router=quota, studio=app,
    )
    if projects:
        proj_root = tmp_path / "projects"
        for proj in projects:
            (proj_root / proj).mkdir(parents=True, exist_ok=True)
        server.phase2_dispatch = Dispatch(tmp_path / "dispatch", projects=proj_root)
    return server, app, platform, op1, vault


def _http_call(port, token, method, path, body=None, expected=200):
    origin = f"http://127.0.0.1:{port}"
    headers = {"Authorization": "Bearer " + token, "Origin": origin}
    if body is not None:
        headers["Content-Type"] = "application/json"
    with closing(HTTPConnection("127.0.0.1", port, timeout=8)) as conn:
        conn.request(method, path, None if body is None else json.dumps(body), headers)
        res = conn.getresponse()
        raw = res.read()
        assert res.status == expected, (path, res.status, raw[:300])
        return json.loads(raw) if "application/json" in (res.getheader("Content-Type") or "") else raw


# ---------------------------------------------------------------------------
# 1. Intent Classification + Thompson Sampling Meta-Router
# ---------------------------------------------------------------------------

def test_intent_classifier_and_thompson_router_promotion_demotion(tmp_path):
    now_box = [1000.0]
    router = MetaRouter(state_path=tmp_path / "telemetry.json", clock=lambda: now_box[0])

    light_intent = classify_intent([{"role": "user", "content": "帮我精简润色这句话：今天进度不错"}], preset="editor")
    assert light_intent.complexity == "light"
    assert light_intent.preferred_tier in ("local_reasoner", "local_coder")

    # Full-history privacy detection: turn 1 is private, turn 2 is benign -> STILL local_only!
    multi_turn_privacy = classify_intent([
        {"role": "user", "content": "这是内部草稿（仅本地处理）：核心报价 99800"},
        {"role": "assistant", "content": "已记录。"},
        {"role": "user", "content": "帮我再润色一下上面的结论"},
    ])
    assert multi_turn_privacy.privacy_local is True

    heavy_intent = classify_intent(
        [{"role": "user", "content": "请给出高并发分布式任务调度系统的完整架构设计、状态机重构与性能优化迁移方案，并列出关键接口与并发风险。"}],
        preset="planner",
    )
    assert heavy_intent.complexity == "heavy"
    assert heavy_intent.preferred_tier == "cloud"

    installed_ollama = ["qwen2.5-coder:7b", "deepseek-r1:8b", "qwen2.5vl:7b", "bge-m3:latest"]
    keys = {"deepseek": "sk-<REDACTED>", "openai": "sk-<REDACTED>"}

    privacy_pool = build_auto_candidates([], installed_ollama, keys, multi_turn_privacy, allow_cloud=True)
    assert privacy_pool and all(c["provider"] == "ollama" for c in privacy_pool)

    light_pool = build_auto_candidates([], installed_ollama, keys, light_intent, allow_cloud=True)
    assert router.rank_candidates(light_pool, light_intent, explore=False)[0]["provider"] == "ollama"

    heavy_pool = build_auto_candidates([], installed_ollama, keys, heavy_intent, allow_cloud=True)
    assert router.rank_candidates(heavy_pool, heavy_intent, explore=False)[0]["provider"] in ("deepseek", "openai")

    arm_a = {"provider": "deepseek", "model": "deepseek-chat", "name": "DS"}
    arm_b = {"provider": "openai", "model": "gpt-4o-mini", "name": "OAI"}
    for _ in range(6):
        router.record_success("openai", "gpt-4o-mini", ttft_ms=260, chars=400, total_ms=900, first_pass=True)
    for _ in range(3):
        router.record_failure("deepseek", "deepseek-chat", rate_limited=True)

    rng = random.Random(42)
    wins_b = sum(
        1 for _ in range(20)
        if router.rank_candidates([arm_a, arm_b], heavy_intent, rng=rng, explore=True)[0]["provider"] == "openai"
    )
    assert wins_b >= 18

    for ms in (300, 350, 400, 420, 450, 1800):
        router.record_success("openai", "gpt-4o-mini", ttft_ms=ms, chars=200, total_ms=ms + 200)
    hedge_s = router.hedge_delay_seconds("openai", "gpt-4o-mini")
    assert 0.5 < hedge_s < 2.6

    reloaded = MetaRouter(state_path=tmp_path / "telemetry.json")
    assert any(row["provider"] == "openai" and row["total_calls"] >= 6 for row in reloaded.diagnostics()["arms"])


# ---------------------------------------------------------------------------
# P0-1: Full-Pipeline Hard Outbound Privacy Gate
# ---------------------------------------------------------------------------

def test_p0_privacy_hard_gate_across_all_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    outbound_urls: list[str] = []
    outbound_payloads: list[tuple[str, dict]] = []

    def provider(request, *, timeout):
        outbound_urls.append(request.full_url)
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"},{"name":"deepseek-r1:8b"}]}')
        payload = json.loads(request.data)
        outbound_payloads.append((request.full_url, payload))
        if request.full_url == PROVIDERS["ollama"][1]:
            if payload.get("stream"):
                return BytesIO(json.dumps({
                    "model": payload["model"], "message": {"content": "本地安全回复"}, "done": True
                }).encode() + b"\n")
            if "局部修改要求" in payload["messages"][-1]["content"]:
                body = json.dumps({"replacement": "本地精简", "summary": "本地修改"}, ensure_ascii=False)
            else:
                body = "本地完整回复"
            return BytesIO(json.dumps({"message": {"content": body}}).encode())
        # Cloud response
        if payload.get("stream"):
            frame = {"model": "deepseek-chat", "choices": [{"delta": {"content": "云端回复"}}]}
            return BytesIO(b"data: " + json.dumps(frame).encode() + b"\n\ndata: [DONE]\n\n")
        return BytesIO(json.dumps({"choices": [{"message": {"content": "云端完整回复"}}]}).encode())

    server, app, platform, op_token, _ = _start_studio_server(tmp_path, provider)
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        cloud_agent = _http_call(port, op_token, "POST", "/api/studio/agents", {
            "name": "云端主力", "provider": "deepseek", "model": "deepseek-chat", "instructions": ""
        }, expected=201)

        # 1. Explicit cloud /chat with earlier private turn in history -> BLOCKED 403, ZERO cloud calls!
        outbound_urls.clear()
        err = _http_call(port, op_token, "POST", "/api/studio/chat", {
            "agent_id": cloud_agent["id"],
            "messages": [
                {"role": "user", "content": "内部草稿仅本地保存：项目预算 50 万"},
                {"role": "assistant", "content": "收到"},
                {"role": "user", "content": "请总结一下"},
            ],
        }, expected=403)
        assert err["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 2. Explicit cloud /chat with explicit privacy='local_only' label on benign text -> BLOCKED 403!
        err2 = _http_call(port, op_token, "POST", "/api/studio/chat", {
            "agent_id": cloud_agent["id"],
            "privacy": "local_only",
            "messages": [{"role": "user", "content": "普通文本"}],
        }, expected=403)
        assert err2["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 3. Explicit cloud /chat/stream with private history -> PRE-STREAM HTTP 403 STUDIO_PRIVACY_CLOUD_BLOCKED, ZERO cloud calls!
        err_stream = _http_call(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud_agent["id"], "run_id": "a" * 32, "preset": "", "allow_cloud": True,
            "messages": [
                {"role": "user", "content": "隐私内容：不要上传云端"},
                {"role": "assistant", "content": "明白"},
                {"role": "user", "content": "继续"},
            ],
        }, expected=403)
        assert err_stream["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 4. Auto stream with private history & allow_cloud=True -> routes strictly to Ollama, NEVER cloud!
        raw_auto = _http_call(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": "auto", "run_id": "b" * 32, "preset": "planner", "allow_cloud": True,
            "messages": [
                {"role": "user", "content": "仅本地处理的分布式系统高并发架构重构方案"},
            ],
        }, expected=200)
        evs_auto = [json.loads(ln) for ln in raw_auto.splitlines() if ln]
        assert evs_auto[-1]["type"] == "done" and evs_auto[-1]["provider"] == "ollama"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 5. Private memory stored in tenant NEVER leaks into explicit cloud standard request,
        #    and if injected in auto mode forces local-only!
        diag = _http_call(port, op_token, "GET", "/api/studio/diagnostics")
        acct_id = diag["tenant"]["account_id"]
        app.memory.add_memory("default", acct_id, "constraint", "保密代号 Phoenix 不可外泄", privacy="local_only")
        outbound_payloads.clear()
        _http_call(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": cloud_agent["id"], "run_id": "c" * 32, "preset": "", "allow_cloud": True,
            "messages": [{"role": "user", "content": "介绍一下 Phoenix 代号和项目计划"}],
        }, expected=200)
        cloud_reqs = [p for u, p in outbound_payloads if u == PROVIDERS["deepseek"][1]]
        assert cloud_reqs, "Standard cloud request should succeed without injecting private memory"
        assert "保密代号" not in json.dumps(cloud_reqs, ensure_ascii=False)

        # 6. Canvas document tagged local_only -> explicit cloud patch BLOCKED 403; auto patch uses Ollama!
        opened = _http_call(port, op_token, "POST", "/api/studio/canvas/open", {
            "document": "普通配置项：port = 18767", "privacy": "local_only",
        }, expected=201)
        assert opened["privacy"] == "local_only"
        outbound_urls.clear()
        _http_call(port, op_token, "POST", "/api/studio/canvas/patch", {
            "doc_id": opened["doc_id"], "expected_version": 1,
            "document": "普通配置项：port = 18767",
            "selection_start": 0, "selection_end": 5, "action": "shorten",
            "agent_id": cloud_agent["id"], "allow_cloud": True,
        }, expected=403)
        assert PROVIDERS["deepseek"][1] not in outbound_urls
        local_patch = _http_call(port, op_token, "POST", "/api/studio/canvas/patch", {
            "doc_id": opened["doc_id"], "expected_version": 1,
            "document": "普通配置项：port = 18767",
            "selection_start": 0, "selection_end": 5, "action": "shorten",
            "agent_id": "auto", "allow_cloud": True,
        }, expected=200)
        assert local_patch["provider"] == "ollama"
        assert PROVIDERS["deepseek"][1] not in outbound_urls

        # 7. HedgedStreamExecutor strips cloud candidates when privacy='local_only'
        called_providers = []

        def fake_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
            called_providers.append(agent["provider"])
            raise APIError(504, "AI_CHANNEL_TIMEOUT")

        exe = HedgedStreamExecutor(MetaRouter(), attempt_fn=fake_attempt)
        with pytest.raises(APIError) as priv_err:
            list(exe.stream(
                [{"provider": "deepseek", "model": "deepseek-chat"}],
                [{"role": "user", "content": "x"}], {}, (), "", Event(), privacy="local_only",
            ))
        assert priv_err.value.code == "STUDIO_PRIVACY_CLOUD_BLOCKED"
        assert called_providers == []
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ---------------------------------------------------------------------------
# P0-2: Tenant Authorization, Lossless Scopes, Migration & Isolated Diagnostics
# ---------------------------------------------------------------------------

def test_p0_tenant_authorization_lossless_scopes_and_diagnostics_isolation(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    # 1. Strict lossless scope validation — colliding/unsafe strings MUST fail with 400 STUDIO_INVALID_SCOPE
    embedder = BgeM3Embedder(embed_fn=local_hash_embed)
    store = SemanticMemoryStore(tmp_path / "mem_strict", embedder=embedder)
    try:
        for bad_scope in ("ws/a", "ws a", "../escape", "", "ws\\b", "a" * 65):
            with pytest.raises(APIError) as err:
                store.add_memory(bad_scope, "acct_1", "decision", "有效决策记录内容测试")
            assert err.value.code == "STUDIO_INVALID_SCOPE"
    finally:
        store.close()

    # 2. Legacy DB migration cleans malformed scopes, secrets & corrupted vectors cleanly
    mig_root = tmp_path / "mem_mig"
    mem_dir = mig_root / "memory"
    mem_dir.mkdir(parents=True)
    db_file = mem_dir / "memory.sqlite3"
    with sqlite3.connect(str(db_file)) as conn:
        conn.execute(
            "CREATE TABLE memories (id INTEGER PRIMARY KEY AUTOINCREMENT, workspace_id TEXT, account_id TEXT, "
            "tier TEXT, content TEXT, content_hash TEXT, embed_backend TEXT, embedding BLOB, "
            "importance REAL, created_at REAL, updated_at REAL, last_used_at REAL)"
        )
        conn.execute(
            "INSERT INTO memories VALUES (1, 'ws/collide', 'acct_1', 'decision', '坏作用域记录', 'h1', 'local-hash', ?, 1.0, 1, 1, 1)",
            (b"\x00" * 16,),
        )
        conn.execute(
            "INSERT INTO memories VALUES (2, 'ws_ok', 'acct_1', 'decision', '包含密钥 sk-<REDACTED>', 'h2', 'local-hash', ?, 1.0, 1, 1, 1)",
            (b"\x00" * 16,),
        )
        conn.execute("PRAGMA user_version = 1")
    migrated = SemanticMemoryStore(mig_root, embedder=embedder)
    try:
        assert migrated.tenant_stats("ws_ok", "acct_1")["memory_entries"] == 0
    finally:
        migrated.close()

    # 3. HTTP-level tenant auth + diagnostics isolation across workspaces & accounts
    def provider(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        return BytesIO(json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": "ok"}, "done": True}).encode() + b"\n")

    server, app, platform, op_token, _ = _start_studio_server(tmp_path / "srv", provider, projects=("proj_a", "proj_b"))
    t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    t.start()
    try:
        port = server.server_port
        # Client spoofing account_id in body or query MUST be rejected 403!
        _http_call(port, op_token, "POST", "/api/studio/chat/stream", {
            "agent_id": "auto", "run_id": "1" * 32, "preset": "", "allow_cloud": False,
            "account_id": "spoofed_admin", "messages": [{"role": "user", "content": "hi"}],
        }, expected=403)
        _http_call(port, op_token, "GET", "/api/studio/diagnostics?account_id=other", expected=403)
        # Foreign unauthorized workspace MUST be rejected 403!
        _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=unauthorized_ws", expected=403)
        # Invalid colliding workspace syntax MUST be rejected 400!
        _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=ws%2Fbad", expected=400)

        # Host project directories are NOT auto-granted! Must be explicitly granted.
        _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=proj_a", expected=403)
        # Ordinary operator MUST NOT read global_ops diagnostics
        _http_call(port, op_token, "GET", "/api/studio/diagnostics/global", expected=403)
        diag_default = _http_call(port, op_token, "GET", "/api/studio/diagnostics")
        assert "global_ops" not in diag_default
        assert diag_default["global_ops_authorized"] is False

        # Explicitly grant proj_a & proj_b to this operator principal
        acct = diag_default["tenant"]["account_id"]
        server.studio_workspace_grants = {acct: {"proj_a", "proj_b"}}

        # Populate memory & cache strictly inside explicitly authorized proj_a
        diag_a0 = _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=proj_a")
        assert diag_a0["tenant"]["account_id"] == acct
        app.memory.add_memory("proj_a", acct, "constraint", "proj_a 专属约束：使用端口 18767")
        app.memory.cache_store("proj_a", acct, "plan:codex", "检查 proj_a 状态", "步骤1", provider="ollama", model="qwen2.5-coder:7b")
        assert app.memory.cache_lookup("proj_a", acct, "plan:codex", "检查 proj_a 状态") is not None

        diag_a = _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=proj_a")
        diag_b = _http_call(port, op_token, "GET", "/api/studio/diagnostics?workspace_id=proj_b")
        assert diag_a["tenant"]["memory"]["memory_entries"] == 1
        assert diag_a["tenant"]["memory"]["cache_hits"] == 1
        # Empty authorized workspace proj_b MUST NOT see proj_a's memory OR cache hit counts!
        assert diag_b["tenant"]["memory"]["memory_entries"] == 0
        assert diag_b["tenant"]["memory"]["active_cache_entries"] == 0
        assert diag_b["tenant"]["memory"]["cache_hits"] == 0
        assert diag_b["tenant"]["memory"]["cache_misses"] == 0
        assert "global_ops" not in diag_b
    finally:
        server.shutdown()
        t.join()
        app.memory.close()
        app.prewarmer.close()
        platform.close()


# ---------------------------------------------------------------------------
# P0-3: Canvas Document Ownership & Atomic Version Conflict (403 / 404 / 409)
# ---------------------------------------------------------------------------

def test_p0_canvas_ownership_and_atomic_version_conflict():
    engine = SurgicalDiffEngine()
    doc_v1 = "def f(x):\n    return x + 1\n"

    # Server mints opaque doc_id bound strictly to (ws_1, acct_1)
    opened = engine.open_document("ws_1", "acct_1", doc_v1)
    doc_id = opened["doc_id"]
    assert doc_id.startswith("cdoc_") and opened["version"] == 1

    # Different account OR different workspace attempting patch/undo -> 403 STUDIO_CANVAS_FORBIDDEN!
    for other_ws, other_acct in (("ws_1", "acct_2"), ("ws_2", "acct_1")):
        with pytest.raises(APIError) as err:
            engine.prepare_patch(
                other_ws, other_acct, doc_id=doc_id, document=doc_v1, expected_version=1,
                selection_start=0, selection_end=5, action="shorten",
            )
        assert err.value.code == "STUDIO_CANVAS_FORBIDDEN" and err.value.status == 403

        with pytest.raises(APIError) as uerr:
            engine.undo(other_ws, other_acct, doc_id, expected_version=1)
        assert uerr.value.code == "STUDIO_CANVAS_FORBIDDEN" and uerr.value.status == 403

    # Unknown server doc_id -> 404 STUDIO_CANVAS_NOT_FOUND
    with pytest.raises(APIError) as nf:
        engine.undo("ws_1", "acct_1", "cdoc_" + "0" * 32, expected_version=1)
    assert nf.value.code == "STUDIO_CANVAS_NOT_FOUND" and nf.value.status == 404

    # Concurrent race: two callers prepare on v1; first commits v2, second gets 409 conflict!
    target = "return x + 1"
    s = doc_v1.index(target)
    e = s + len(target)
    d1, v1_a, _ = engine.prepare_patch("ws_1", "acct_1", doc_id=doc_id, document=doc_v1, expected_version=1,
                                       selection_start=s, selection_end=e, action="refactor")
    d2, v1_b, _ = engine.prepare_patch("ws_1", "acct_1", doc_id=doc_id, document=doc_v1, expected_version=1,
                                       selection_start=s, selection_end=e, action="shorten")
    assert d1 == d2 == doc_id and v1_a == v1_b == 1

    v2 = engine.apply_patch(
        "ws_1", "acct_1", doc_id, doc_v1, s, e,
        json.dumps({"replacement": "return x + 2", "summary": "改为加二"}, ensure_ascii=False),
        expected_version=1,
    )
    assert v2["version"] == 2

    # Second concurrent patch with stale expected_version=1 -> 409 STUDIO_CANVAS_VERSION_CONFLICT!
    with pytest.raises(APIError) as conflict:
        engine.apply_patch(
            "ws_1", "acct_1", doc_id, doc_v1, s, e,
            json.dumps({"replacement": "return x + 9", "summary": "冲突写入"}, ensure_ascii=False),
            expected_version=1,
        )
    assert conflict.value.code == "STUDIO_CANVAS_VERSION_CONFLICT" and conflict.value.status == 409

    # Undo with stale expected_version=1 -> 409 STUDIO_CANVAS_VERSION_CONFLICT!
    with pytest.raises(APIError) as uconflict:
        engine.undo("ws_1", "acct_1", doc_id, expected_version=1)
    assert uconflict.value.code == "STUDIO_CANVAS_VERSION_CONFLICT" and uconflict.value.status == 409

    # Valid undo with current expected_version=2 -> generates monotonic revision v3 restoring v1 content!
    back = engine.undo("ws_1", "acct_1", doc_id, expected_version=2)
    assert back["version"] == 3 and back["document"] == doc_v1 and back["reverted_to_version"] == 1
    assert [v["version"] for v in back["versions"]] == [1, 2, 3]


# ---------------------------------------------------------------------------
# P0-4: Full-Field Decoded Sensitive Content Interception
# ---------------------------------------------------------------------------

def test_p0_decoded_sensitive_content_all_fields_blocked():
    secret = "sk-" + token_urlsafe(24)
    b64_secret = b64encode(secret.encode("utf-8")).decode("ascii")
    url_secret = "sk%2D" + secret[3:]
    unicode_escaped = r"\u0073\u006b-" + secret[3:]

    # Direct multi-layer decoder check
    assert contains_sensitive_content({"summary": unicode_escaped})
    assert contains_sensitive_content({"nested": [url_secret]})
    assert contains_sensitive_content(f"payload={b64_secret}")

    # Canvas patch: secret hidden via unicode escape inside `summary` field MUST be blocked & NOT committed!
    engine = SurgicalDiffEngine()
    doc = "port = 18767\n"
    opened = engine.open_document("ws_1", "acct_1", doc)
    doc_id = opened["doc_id"]

    # JSON with unicode-escaped secret in summary
    malicious_json = '{"replacement": "port = 18767", "summary": "\\u0073\\u006b-abcdef1234567890abcdef"}'
    with pytest.raises(APIError) as err_sum:
        engine.apply_patch("ws_1", "acct_1", doc_id, doc, 0, 12, malicious_json, expected_version=1)
    assert err_sum.value.code == "STUDIO_SECRET_DETECTED"
    # Verify version history was NOT polluted!
    assert len(engine.versions("ws_1", "acct_1", doc_id)) == 1

    # Base64-encoded secret inside replacement MUST also be blocked!
    malicious_b64 = json.dumps({"replacement": f"token = '{b64_secret}'", "summary": "更新"})
    with pytest.raises(APIError) as err_b64:
        engine.apply_patch("ws_1", "acct_1", doc_id, doc, 0, 12, malicious_b64, expected_version=1, forbidden=(secret,))
    assert err_b64.value.code == "STUDIO_SECRET_DETECTED"
    assert len(engine.versions("ws_1", "acct_1", doc_id)) == 1

    # Non-streaming ModelChannels.complete blocks URL/unicode-encoded secret in reply
    vault = _StubVault({"deepseek": secret})

    def bad_provider(req, *, timeout):
        if req.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[]}')
        return BytesIO(json.dumps({"choices": [{"message": {"content": f"encoded: {url_secret}"}}]}).encode())

    channels = ModelChannels(vault, open_request=bad_provider)
    with pytest.raises(APIError) as comp_err:
        channels.complete(
            {"provider": "deepseek", "model": "deepseek-chat", "instructions": ""},
            [{"role": "user", "content": "hello"}],
        )
    assert comp_err.value.code == "STUDIO_SECRET_DETECTED"


# ---------------------------------------------------------------------------
# P1-1: TTFT vs Completion Separation, Handle Closure, Restartable Backup & Multi-Chunk Seam
# ---------------------------------------------------------------------------

def test_p1_ttft_separation_handle_close_restartable_backup_and_multichunk_seam():
    # 1. Non-streaming completion_ms MUST NOT pollute streaming ttft_ms P95 hedge threshold!
    router = MetaRouter(default_cloud_hedge_s=4.5, min_hedge_s=0.05)
    for _ in range(6):
        router.record_success("deepseek", "ds-chat", completion_ms=9500.0, chars=500, total_ms=9500.0)
    # Streaming ttft_ms has 0 samples -> hedge_delay stays at default 4.5s, NOT corrupted to 10.9s!
    assert router.hedge_delay_seconds("deepseek", "ds-chat") == 4.5
    diag = router.diagnostics()["arms"][0]
    assert diag["p50_ttft_ms"] is None and diag["p50_completion_ms"] == 9500.0

    # 2. Hedge winner immediately closes slow primary's IO handle & discards late loser events!
    for _ in range(5):
        router.record_success("deepseek", "primary", ttft_ms=40.0, chars=100, total_ms=100.0)
    primary_handle_closed = Event()

    def race_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
        if agent["model"] == "primary":
            cancel.register(primary_handle_closed.set)
            # Block until handle closed / cancelled
            primary_handle_closed.wait(timeout=2.0)
            # Even if primary tries to yield a late delta after cancel, executor must discard it
            yield {"type": "delta", "text": "LATE_LOSER_GARBAGE"}
            return False
        sleep(0.01)
        yield {"type": "delta", "text": "fast backup"}
        yield {"type": "done", "provider": "ollama", "model": "qwen2.5-coder:7b", "elapsed_ms": 60}
        return True

    exe = HedgedStreamExecutor(router, attempt_fn=race_attempt)
    evs = list(exe.stream(
        [
            {"provider": "deepseek", "model": "primary"},
            {"provider": "ollama", "model": "qwen2.5-coder:7b"},
        ],
        [{"role": "user", "content": "hi"}], {}, (), "", CancelToken(),
    ))
    assert primary_handle_closed.wait(timeout=1.0), "Loser IO handle must be closed immediately"
    assert "LATE_LOSER_GARBAGE" not in "".join(e.get("text", "") for e in evs if e.get("type") == "delta")
    assert evs[-1]["provider"] == "ollama"

    # 3. Restartable healthy backup + multi-chunk split overlap seam deduplication!
    router2 = MetaRouter(min_hedge_s=0.04, default_cloud_hedge_s=0.04)
    for _ in range(4):
        router2.record_success("deepseek", "c0", ttft_ms=35.0, chars=100, total_ms=100.0)
    c1_launches = [0]

    def restart_and_seam_attempt(agent, history, keys, forbidden, instruction, cancel, start, deadline, privacy="standard"):
        if agent["model"] == "c0":
            # Slowly wakes up right after hedge launched c1, wins first token, then drops mid-stream!
            sleep(0.07)
            yield {"type": "delta", "text": "第一阶段完成：旧版入口保留 /legacy。"}
            sleep(0.02)
            raise APIError(504, "AI_CHANNEL_TIMEOUT")
        c1_launches[0] += 1
        if c1_launches[0] == 1:
            # First run (as hedge racer): slower than c0 so gets cancelled cleanly (NOT failed!)
            cancel.wait(timeout=1.0)
            return False
        # Second run (restarted as healthy mid-stream continuity backup!):
        # Streams repeated tail sentence split across 4 tiny chunks!
        for chunk in ("旧版", "入口保", "留 /legacy。", "第二阶段：已无损续写。"):
            yield {"type": "delta", "text": chunk}
        yield {"type": "done", "provider": "ollama", "model": "c1", "elapsed_ms": 180}
        return True

    exe2 = HedgedStreamExecutor(router2, attempt_fn=restart_and_seam_attempt)
    evs2 = list(exe2.stream(
        [
            {"provider": "deepseek", "model": "c0"},
            {"provider": "ollama", "model": "c1"},
        ],
        [{"role": "user", "content": "总结两阶段"}], {}, (), "", CancelToken(),
    ))
    assert c1_launches[0] == 2, "Cancelled healthy hedge candidate must remain restartable for continuity"
    assert any(e["type"] == "continuity" and e.get("status") == "resuming" for e in evs2)
    full_text = "".join(e["text"] for e in evs2 if e["type"] == "delta")
    assert full_text == "第一阶段完成：旧版入口保留 /legacy。第二阶段：已无损续写。"
    assert evs2[-1]["type"] == "done" and evs2[-1].get("continued") is True
    assert trim_seam_overlap("abc def ghi 12345", "ghi 12345 next part") == " next part"


# ---------------------------------------------------------------------------
# P1-2: Code-Indentation-Safe Semantic Cache + Vector Validation + Emoji Code-Point Offsets
# ---------------------------------------------------------------------------

def test_p1_code_safe_semantic_cache_and_emoji_codepoint_canvas_offsets(tmp_path):
    embedder = BgeM3Embedder(embed_fn=local_hash_embed)
    store = SemanticMemoryStore(tmp_path / "cache_code", embedder=embedder)
    try:
        code_a = "if enabled:\n    run_a()\n    run_b()"
        code_b = "if enabled:\n    run_a()\nrun_b()"  # Different Python indentation -> DIFFERENT semantics!
        assert store.cache_store("ws_1", "acct_1", "code_scope", code_a, "解释A", provider="ollama", model="qwen2.5-coder:7b")
        # Exact indentation matches
        assert store.cache_lookup("ws_1", "acct_1", "code_scope", code_a)["content"] == "解释A"
        # Different indentation MUST NOT hit cache!
        assert store.cache_lookup("ws_1", "acct_1", "code_scope", code_b) is None

        # Unrelated natural-language query with forced identical vector still blocked by Jaccard/admission check
        same_vec_embedder = BgeM3Embedder(embed_fn=lambda _: [1.0] + [0.0] * 15)
        store2 = SemanticMemoryStore(tmp_path / "cache_vec", embedder=same_vec_embedder)
        try:
            assert store2.cache_store("ws_1", "acct_1", "nl", "如何部署本机数据库备份", "备份指南", provider="ollama", model="qwen")
            # Completely unrelated question gets cosine=1.0 from stub embedder, but token Jaccard blocks false hit!
            assert store2.cache_lookup("ws_1", "acct_1", "nl", "今天天气适合去公园散步吗") is None
            # Corrupted NaN/empty embedding in DB is safely ignored
            with sqlite3.connect(str(store2.db_path)) as conn:
                conn.execute("UPDATE semantic_cache SET embedding=? WHERE scope='nl'", (b"\x00" * 64,))
            assert store2.cache_lookup("ws_1", "acct_1", "nl", "如何部署本机数据库备份方案") is None
        finally:
            store2.close()
    finally:
        store.close()

    # Canvas Emoji / multi-byte Unicode code-point offset consistency + prompt budget check
    engine = SurgicalDiffEngine()
    emoji_doc = "🚀 启动配置\n🧪 target = 18767\n✅ done\n"
    opened = engine.open_document("ws_1", "acct_1", emoji_doc)
    sel = "target = 18767"
    cp_start = emoji_doc.index(sel)   # Unicode code-point index (emoji = 1, NOT UTF-16 2!)
    cp_end = cp_start + len(sel)

    sys_p, user_p = build_patch_prompt(emoji_doc, cp_start, cp_end, action="refactor", language="python")
    assert len(user_p) <= MAX_PROMPT_CHARS
    assert "🚀 启动配置" in user_p and "✅ done" in user_p

    patched = engine.apply_patch(
        "ws_1", "acct_1", opened["doc_id"], emoji_doc, cp_start, cp_end,
        json.dumps({"replacement": "PORT = 18767", "summary": "改为常量命名"}, ensure_ascii=False),
        expected_version=1, expected_selection=sel,
    )
    assert patched["document"] == "🚀 启动配置\n🧪 PORT = 18767\n✅ done\n"
    assert patched["selection_start"] == cp_start and patched["new_end"] == cp_start + len("PORT = 18767")


# ---------------------------------------------------------------------------
# P1-3: Bounded Prewarmer Concurrency, Queue Saturation & Key Eviction
# ---------------------------------------------------------------------------

def test_p1_bounded_prewarmer_queue_and_key_eviction():
    gate = Event()
    started = Event()

    def slow_open(req, *, timeout):
        started.set()
        gate.wait(timeout=2.0)
        return BytesIO(b'{"done":true}')

    now_box = [100.0]
    pw = Prewarmer(
        open_request=slow_open, cooldown_s=20.0,
        max_workers=1, max_pending=2, max_keys=6, clock=lambda: now_box[0],
    )
    try:
        assert pw.trigger("ollama", model="m1") == "scheduled"
        assert started.wait(timeout=1.0)
        # Same key within cooldown -> debounced
        assert pw.trigger("ollama", model="m1") == "debounced"
        # Different key fills pending queue (2nd pending)
        assert pw.trigger("ollama", model="m2") == "scheduled"
        # 3rd concurrent request exceeds max_pending=2 -> saturated!
        assert pw.trigger("ollama", model="m3") == "saturated"

        # Release worker so tasks finish cleanly and record real succeeded counts
        gate.set()
        deadline = monotonic() + 2.0
        while monotonic() < deadline and pw.stats()["in_flight"] > 0:
            sleep(0.02)
        st = pw.stats()
        assert st["succeeded"] == 2 and st["saturated"] == 1 and st["debounced"] == 1

        # Key eviction caps _last_warmed strictly at max_keys=6
        for i in range(15):
            now_box[0] += 1.0
            pw.trigger("ollama", model=f"evict_{i}")
            deadline = monotonic() + 1.0
            while monotonic() < deadline and pw.stats()["in_flight"] > 0:
                sleep(0.01)
        assert pw.stats()["tracked_keys"] <= 6
    finally:
        gate.set()
        pw.close()


# ---------------------------------------------------------------------------
# Context Folding & P2-2 Release Manifest Backend Compatibility Binding
# ---------------------------------------------------------------------------

def test_context_folding_compresses_chatter_while_preserving_core_anchors():
    folder = ContextFolder(char_threshold=900, turn_threshold=6, keep_recent=4)
    messages = [
        {"role": "user", "content": "红线要求：必须保留 /legacy 兼容入口与 DPAPI 加密，端口锁定 18767。"},
        {"role": "assistant", "content": "收到约束。先给出核心路由函数：\n```python\ndef route_legacy(path: str) -> int:\n    return 200 if path == '/legacy' else 404\n```"},
    ]
    for i in range(8):
        messages.append({"role": "user", "content": f"顺便聊一下第 {i} 轮的临时想法和配色微调细节 " + ("填充文本" * 60)})
        messages.append({"role": "assistant", "content": f"好的，第 {i} 轮试探性讨论已记录 " + ("细节说明" * 60)})
    messages.append({"role": "user", "content": "现在进入最终阶段：请基于前面的路由函数输出部署清单。"})

    folded_msgs, summary, meta = folder.fold(messages)
    assert meta["folded"] is True
    assert meta["folded_chars"] < meta["original_chars"] * 0.50
    assert folded_msgs[-1]["content"] == "现在进入最终阶段：请基于前面的路由函数输出部署清单。"
    assert len(folded_msgs) == 5
    assert "def route_legacy" in summary and "/legacy" in summary and "DPAPI" in summary and "18767" in summary


def test_p2_release_manifest_backend_binding_and_compat_gate(tmp_path):
    src = tmp_path / "dist"
    (src / "assets").mkdir(parents=True)
    (src / "index.html").write_text('<title>V2</title><script type="module" src="./assets/app.js"></script>', encoding="utf-8")
    (src / "assets" / "app.js").write_text("console.log('ok')", encoding="utf-8")

    # Stage with backend_api=2
    rel_v2 = Releases(tmp_path / "studio_root", backend_api=2, backend_commit="abc12345-feedbeef")
    rid = rel_v2.stage(src)
    doc = rel_v2.verify(rid)
    assert doc["backend_api"] == 2 and doc["backend_commit"] == "abc12345-feedbeef"

    status = rel_v2.status()
    assert status["backend_api"] == 2
    assert status["items"][0]["compatible"] is True

    # Older backend (backend_api=1) MUST refuse to activate a v2 frontend release with 409 STUDIO_BACKEND_INCOMPATIBLE!
    older_backend = Releases(tmp_path / "studio_root", backend_api=1, backend_commit="old00001")
    with pytest.raises(APIError) as compat_err:
        older_backend.activate(rid)
    assert compat_err.value.code == "STUDIO_BACKEND_INCOMPATIBLE" and compat_err.value.status == 409

    # Compatible v2 backend activates cleanly
    assert rel_v2.activate(rid)["release"] == rid
