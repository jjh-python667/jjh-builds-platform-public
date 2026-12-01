"""Unit and integration tests for local Codex CLI auto-discovery, probing, concurrency, timeout/cancel, and privacy isolation."""

from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sys
from threading import Event, Thread
import time

import pytest

from core.autonomy_engine import AutonomyEngine
from core.autonomy_migration import AccountStepFault
from core.codex_adapter import CodexCliAdapter, discover_codex_binary
from core.http_api import LocalServer
from core.service import APIError, Platform
from core.studio_http import Studio
from core.studio_memory import BgeM3Embedder, local_hash_embed
from core.studio_models import ModelChannels, OLLAMA_TAGS
from core.studio_security import CancelToken
from core.v24_platform import PlatformV24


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


def test_codex_binary_discovery_and_sanitized_probe(tmp_path):
    # 1. Npm-global shim resolves to native vendored codex.exe
    fake_npm = tmp_path / "npm-global"
    fake_npm.mkdir()
    shim = fake_npm / "codex.cmd"
    shim.write_text("@echo off\n", encoding="utf-8")
    vendored = (
        fake_npm / "node_modules" / "@openai" / "codex" / "node_modules"
        / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe"
    )
    vendored.parent.mkdir(parents=True)
    vendored.write_bytes(b"MZ")

    resolved = discover_codex_binary(shim)
    assert resolved == vendored.resolve()

    # 2. Live discovery & sanitized probe on this host (no credentials, no full host paths exposed)
    live_bin = discover_codex_binary()
    adapter = CodexCliAdapter(tmp_path / "scratch")
    live_probe = adapter.probe(force=True)
    assert set(live_probe) >= {"installed", "logged_in", "available", "version", "auth_mode", "binary_name", "status_label"}
    serialized = json.dumps(live_probe, ensure_ascii=False)
    assert "${USERS_DIR}\\" not in serialized and "${DEVTOOLS_ROOT}\\" not in serialized
    assert "sk-" not in serialized
    if live_bin is not None:
        assert live_probe["installed"] is True
        assert live_probe["binary_name"] == live_bin.name

    # 3. Probe respects unavailable / logged-out state cleanly
    logged_out = CodexCliAdapter(
        tmp_path / "s2",
        probe_fn=lambda _: {"installed": True, "logged_in": False, "available": False, "version": "codex-cli 0.172.0"},
    )
    st = logged_out.probe(force=True)
    assert st["installed"] is True and st["logged_in"] is False and st["available"] is False
    assert st["status_label"] == "未登录"


def test_codex_adapter_privacy_gate_and_secret_screening(tmp_path):
    spawned = []

    def spy_runner(**kwargs):
        spawned.append(kwargs)
        yield {"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "ok"}}
        yield {"type": "turn.completed"}

    adapter = CodexCliAdapter(
        tmp_path / "priv",
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True, "version": "codex-cli 0.172.0", "auth_mode": "chatgpt"},
        runner_fn=spy_runner,
    )

    # 1. local_only / private / allow_cloud=False / privacy keywords MUST block BEFORE spawning!
    for kwargs in (
        {"privacy": "local_only", "allow_cloud": True, "history": [{"role": "user", "content": "hello"}]},
        {"privacy": "standard", "allow_cloud": False, "history": [{"role": "user", "content": "hello"}]},
        {"privacy": "standard", "allow_cloud": True, "history": [{"role": "user", "content": "仅本地处理的保密文档"}]},
    ):
        with pytest.raises(APIError) as err:
            adapter.complete_chat(**kwargs)
        assert err.value.status == 403 and err.value.code == "STUDIO_PRIVACY_CLOUD_BLOCKED"
    assert spawned == [], "Privacy gate must block before spawning Codex CLI!"

    # 2. Secret in prompt blocked 400 BEFORE spawning
    secret_key = "sk-" + token_urlsafe(24)
    with pytest.raises(APIError) as sec_in:
        adapter.complete_chat([{"role": "user", "content": f"使用密钥 {secret_key}"}])
    assert sec_in.value.status == 400 and sec_in.value.code == "STUDIO_SECRET_DETECTED"
    assert spawned == []

    # 3. Secret leaked in Codex CLI output blocked 502!
    def leaky_runner(**kwargs):
        yield {"type": "item.completed", "item": {"id": "m2", "type": "agent_message", "text": f"token={secret_key}"}}
        yield {"type": "turn.completed"}

    leaky = CodexCliAdapter(
        tmp_path / "leak",
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True},
        runner_fn=leaky_runner,
    )
    with pytest.raises(APIError) as sec_out:
        leaky.complete_chat([{"role": "user", "content": "hello"}])
    assert sec_out.value.status == 502 and sec_out.value.code == "STUDIO_SECRET_DETECTED"


def test_codex_adapter_concurrency_timeout_and_nonblocking_cancel(tmp_path):
    entered = Event()
    release = Event()

    def blocking_runner(**kwargs):
        entered.set()
        cancel = kwargs["cancel"]
        deadline = kwargs["deadline"]
        while not release.is_set():
            if cancel is not None and cancel.is_set():
                return
            if time.monotonic() > deadline:
                raise APIError(504, "AI_CHANNEL_TIMEOUT")
            time.sleep(0.01)
        yield {"type": "item.completed", "item": {"id": "m_ok", "type": "agent_message", "text": "completed"}}
        yield {"type": "turn.completed"}

    adapter = CodexCliAdapter(
        tmp_path / "conc",
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True},
        runner_fn=blocking_runner,
        max_concurrent=1,
        chat_timeout_s=5.0,
    )

    # 1. Concurrency bound: 2nd concurrent call immediately rejected with 429 STUDIO_MODELS_BUSY
    cancel1 = CancelToken()
    res1 = {}

    def run_first():
        try:
            res1["out"] = adapter.complete_chat([{"role": "user", "content": "task 1"}], cancel=cancel1)
        except Exception as exc:
            res1["err"] = exc

    t1 = Thread(target=run_first)
    t1.start()
    assert entered.wait(timeout=2.0)

    with pytest.raises(APIError) as busy_err:
        adapter.complete_chat([{"role": "user", "content": "task 2"}])
    assert busy_err.value.status == 429 and busy_err.value.code == "STUDIO_MODELS_BUSY"

    # Cancel first call -> completes fast and releases slot!
    t0 = time.monotonic()
    cancel1.set()
    t1.join(timeout=2.0)
    assert (time.monotonic() - t0) * 1000.0 < 300.0

    # 2. Hard timeout triggers 504 AI_CHANNEL_TIMEOUT (and uncertain AccountStepFault in business step!)
    timeout_adapter = CodexCliAdapter(
        tmp_path / "to",
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True},
        runner_fn=blocking_runner,
        max_concurrent=1,
        chat_timeout_s=0.12,
    )
    with pytest.raises(APIError) as to_err:
        timeout_adapter.complete_chat([{"role": "user", "content": "slow task"}])
    assert to_err.value.status == 504 and to_err.value.code == "AI_CHANNEL_TIMEOUT"

    # Hard proxy boundary: execute_business_step strictly refuses user-space codex.exe with 503!
    with pytest.raises(APIError) as step_forbid:
        timeout_adapter.execute_business_step(
            {"account_id": "a1", "workspace_id": "ws1", "_proxy_address": "socks5://198.51.100.88:1080"},
            0,
            "pro_execute",
            {"title": "T", "input_context": "ctx", "workspace_id": "ws1", "step_idempotency_key": "idk_1", "completed_steps": []},
        )
    assert step_forbid.value.status == 503 and step_forbid.value.code == "AUTONOMY_EXECUTOR_NOT_CONFIGURED"

    # 3. Real OS child-process cancellation test (kills real hanging subprocess immediately!)
    hang_script = tmp_path / "fake_codex_hang.cmd" if os.name == "nt" else tmp_path / "fake_codex_hang.sh"
    if os.name == "nt":
        hang_script.write_text(f'@echo off\n"{sys.executable}" -c "import time; time.sleep(30)"\n', encoding="utf-8")
    else:
        hang_script.write_text(f'#!/bin/sh\nexec "{sys.executable}" -c "import time; time.sleep(30)"\n', encoding="utf-8")
        hang_script.chmod(0o755)

    real_proc_adapter = CodexCliAdapter(
        tmp_path / "real_cancel",
        binary_override=hang_script,
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True, "binary_name": hang_script.name},
        chat_timeout_s=15.0,
    )
    ctok = CancelToken()
    done_ev = Event()

    def _run_real_hang():
        try:
            list(real_proc_adapter.stream_chat([{"role": "user", "content": "hang"}], cancel=ctok))
        finally:
            done_ev.set()

    ht = Thread(target=_run_real_hang)
    ht.start()
    time.sleep(0.25)
    t_cancel = time.monotonic()
    ctok.set()
    assert done_ev.wait(timeout=2.0)
    assert (time.monotonic() - t_cancel) < 1.0
    real_proc_adapter.close()


def test_codex_wired_into_studio_and_autonomy_auto_activation(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)

    available_flag = {"ready": True}
    seen_scopes = []

    def fake_codex_runner(**kwargs):
        seen_scopes.append((kwargs["workspace_id"], kwargs["account_id"]))
        yield {"type": "thread.started", "thread_id": "thr_codex_verified_99"}
        yield {"type": "item.completed", "item": {"id": "msg_1", "type": "agent_message", "text": "Codex CLI 真实执行结果"}}
        yield {"type": "turn.completed"}

    codex = CodexCliAdapter(
        tmp_path / "cdx_scratch",
        probe_fn=lambda _: {
            "installed": True,
            "logged_in": available_flag["ready"],
            "available": available_flag["ready"],
            "version": "codex-cli 0.172.0",
            "auth_mode": "chatgpt" if available_flag["ready"] else "",
            "binary_name": "codex.exe",
        },
        runner_fn=fake_codex_runner,
    )

    def stub_http(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"}]}')
        return BytesIO(json.dumps({"model": "qwen2.5-coder:7b", "message": {"content": "ollama local reply"}, "done": True}).encode() + b"\n")

    vault = _StubVault()
    models = ModelChannels(vault, open_request=stub_http, codex_adapter=codex)
    app = Studio(tmp_path / "studio", tmp_path / "secrets", models=models, embedder=BgeM3Embedder(embed_fn=local_hash_embed))
    platform = Platform(tmp_path / "platform")
    op_token = token_urlsafe(32)
    gw = PlatformV24(platform, tokens={"operator": op_token}, enable_v40=True)

    with LocalServer(0, platform, token_urlsafe(32), token_urlsafe(32), platform_v24=gw, studio=app) as server:
        t = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        t.start()
        try:
            port = server.server_port

            # 1. /api/studio/providers reports Codex CLI ready
            provs = _http(port, op_token, "GET", "/api/studio/providers")
            cdx_prov = next(p for p in provs["items"] if p["id"] == "codex")
            assert cdx_prov["configured"] is True and cdx_prov["cli_managed"] is True

            # 2. Direct @codex route streams cleanly via Codex CLI with workspace/account scope!
            raw = _http(port, op_token, "POST", "/api/studio/chat/stream", {
                "agent_id": "codex", "run_id": "c" * 32, "preset": "developer", "allow_cloud": True,
                "messages": [{"role": "user", "content": "请给出架构检查清单"}],
            }, expected=200)
            evs = [json.loads(line) for line in raw.splitlines() if line]
            assert evs[-1]["type"] == "done" and evs[-1]["provider"] == "codex"
            assert any("Codex CLI 真实执行结果" in ev.get("text", "") for ev in evs if ev.get("type") == "delta")

            # 3. Privacy local_only blocks @codex with pre-stream HTTP 403!
            err_priv = _http(port, op_token, "POST", "/api/studio/chat/stream", {
                "agent_id": "codex", "run_id": "d" * 32, "preset": "", "allow_cloud": True,
                "privacy": "local_only",
                "messages": [{"role": "user", "content": "普通文本"}],
            }, expected=403)
            assert err_priv["error"] == "STUDIO_PRIVACY_CLOUD_BLOCKED"

            # 4. Auto route with local_only strictly excludes Codex CLI and uses Ollama!
            raw_priv_auto = _http(port, op_token, "POST", "/api/studio/chat/stream", {
                "agent_id": "auto", "run_id": "e" * 32, "preset": "planner", "allow_cloud": True,
                "privacy": "local_only",
                "messages": [{"role": "user", "content": "帮我拆解内部私有架构方案"}],
            }, expected=200)
            evs_pa = [json.loads(line) for line in raw_priv_auto.splitlines() if line]
            assert evs_pa[-1]["type"] == "done" and evs_pa[-1]["provider"] == "ollama"

            # 5. Hard proxy boundary: multi-account Autonomy MUST NOT auto-activate user-space codex.exe!
            summary = _http(port, op_token, "GET", "/api/studio/autonomy/summary")
            assert summary["executor_configured"] is False
            assert summary["executor_status_label"] == "待配置真实执行器"

            _http(port, op_token, "POST", "/api/studio/autonomy/accounts", {
                "account_id": "acct_cdx_1", "label": "Pro Codex 1", "profile_id": "prof_cdx_1",
                "proxy_endpoint": "socks5://198.51.100.121:1080", "entitlement_tier": "pro_max",
            }, expected=201)
            err_auto = _http(port, op_token, "POST", "/api/studio/autonomy/tasks", {
                "title": "强代理自治通道拒绝用户态Codex",
                "input_context": "缺原生硬绑代理执行器应返回 503",
                "steps": ["pro_execute"],
            }, expected=503)
            assert err_auto["error"] == "AUTONOMY_EXECUTOR_NOT_CONFIGURED"

            # 6. If Codex CLI logs out at runtime -> Studio /api/studio/providers reflects unavailable cleanly!
            available_flag["ready"] = False
            codex.invalidate_probe_cache()
            provs_off = _http(port, op_token, "GET", "/api/studio/providers")
            cdx_off = next(p for p in provs_off["items"] if p["id"] == "codex")
            assert cdx_off["configured"] is False
        finally:
            server.shutdown()
            t.join()
            if getattr(server, "autonomy", None) is not None:
                server.autonomy.close()
    app.memory.close()
    app.prewarmer.close()
    codex.close()
    platform.close()


def test_codex_stdin_deadline_and_grandchild_process_tree_reclaim(tmp_path):
    """Verify oversized stdin write obeys hard deadline AND kills entire child+grandchild process tree."""
    from core.v40_browser import process_alive

    pid_file = tmp_path / "grandchild.pid"
    child_py = tmp_path / "spawn_grandchild_no_stdin.py"
    child_py.write_text(
        "import subprocess, sys, time\n"
        f"gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"open({str(pid_file)!r}, 'w', encoding='ascii').write(str(gc.pid))\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    wrapper = tmp_path / ("fake_codex_tree.cmd" if os.name == "nt" else "fake_codex_tree.sh")
    if os.name == "nt":
        wrapper.write_text(f'@echo off\n"{sys.executable}" "{child_py}"\n', encoding="utf-8")
    else:
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{child_py}"\n', encoding="utf-8")
        wrapper.chmod(0o755)

    adapter = CodexCliAdapter(
        tmp_path / "tree_reclaim",
        binary_override=wrapper,
        probe_fn=lambda _: {"installed": True, "logged_in": True, "available": True, "binary_name": wrapper.name},
    )
    try:
        # Huge >80KB prompt that exceeds Windows 4KB-64KB anonymous pipe buffer while child NEVER reads stdin!
        huge_prompt = "analyze line 0123456789\n" * 3500
        t0 = time.monotonic()
        with pytest.raises(APIError) as to_err:
            list(adapter.stream_chat(
                [{"role": "user", "content": huge_prompt}],
                deadline=t0 + 0.65,
            ))
        elapsed = time.monotonic() - t0
        assert to_err.value.status == 504 and to_err.value.code == "AI_CHANNEL_TIMEOUT"
        assert elapsed < 3.0, f"Stdin/timeout blocked too long: {elapsed:.2f}s"

        # Give OS a tiny moment to finalize process termination, then confirm grandchild PID is DEAD!
        if pid_file.is_file():
            gc_pid = int(pid_file.read_text(encoding="ascii").strip())
            deadline_check = time.monotonic() + 1.5
            while process_alive(gc_pid) and time.monotonic() < deadline_check:
                time.sleep(0.05)
            assert not process_alive(gc_pid), f"Grandchild PID {gc_pid} survived process-tree reclaim!"
    finally:
        adapter.close()
