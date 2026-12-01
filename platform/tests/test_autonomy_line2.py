"""Comprehensive unit, integration, and browser smoke tests for Line 2:
T0 Autonomous Account Warming, Dynamic Entitlement Dispatch, PID Risk Control,
Lossless Checkpointed Hot-Migration, and Isolated Account Memory.
"""

from __future__ import annotations

from contextlib import closing
from http.client import HTTPConnection
from io import BytesIO
import json
import os
from pathlib import Path
import random
from secrets import token_urlsafe
from threading import Thread
from time import time

import pytest

from core.autonomy_engine import AutonomyEngine
from core.autonomy_entitlement import (
    ContextualBanditDispatcher,
    EntitlementProfiler,
    TaskContext,
)
from core.autonomy_memory import AccountMemoryStore
from core.autonomy_migration import AccountStepFault, StepExecutionResult
from core.autonomy_risk import AccountRiskState, BreakerState, CircuitBreaker, PIDRiskController, ProxyFailClosedGuard
from core.autonomy_warming import (
    AccountWarmingRecord,
    HMMHawkesWarmingEngine,
    HawkesConfig,
    LocalAnomalyAdvisor,
    WarmingState,
    hmm_transition_matrix,
    is_sensitive_action,
)
from core.dispatch_phase2 import Dispatch
from core.http_api import LocalServer
from core.quota_router import QuotaRouter
from core.service import APIError, Platform
from core.studio_http import Studio
from core.studio_memory import BgeM3Embedder, local_hash_embed
from core.studio_models import ModelChannels, OLLAMA_TAGS
from core.v24_platform import PlatformV24


class _ReadOnlyFleet:
    """Strictly read-only Fleet stub mirroring JJH_FLEET_READ_ONLY=1."""

    read_only = True

    def status(self):
        return {
            "items": [
                {
                    "config": {
                        "vm_id": "vm_1",
                        "vm_name": "VM-PRO-1",
                        "node_label": "高阶节点 1",
                    },
                    "power_state": "running",
                    "active": True,
                    "reported": {"maturity_score": 82, "readiness_ok": True},
                    "snapshot": "Clean-Ready",
                }
            ],
            "telemetry": {"memory_available_gib": 16, "lease": {"live": True, "owner_vm_id": "vm_1"}},
        }

    def failover(self):
        raise AssertionError("JJH_FLEET_READ_ONLY violated: failover called")

    def configure(self, *args, **kwargs):
        raise AssertionError("JJH_FLEET_READ_ONLY violated: configure called")


class _StubVault:
    def __init__(self):
        self.keys = {}

    def read(self):
        return self.keys.copy()

    def set_key(self, provider, key):
        self.keys[provider] = key


# ---------------------------------------------------------------------------
# 1. HMM + Hawkes Auto-Warming Engine & Local Vision/LLM Anomaly Triage
# ---------------------------------------------------------------------------

def test_hmm_hawkes_rhythm_anti_burst_and_sensitive_action_guard():
    # Supercritical alpha/beta input must be clamped to strict subcritical stability (< 1.0)
    cfg = HawkesConfig(alpha_per_hour=10.0, beta_per_hour=2.5, min_gap_s=90.0, max_events_per_hour=4, daily_limit=10)
    assert cfg.branching_ratio <= 0.65 < 1.0

    # Row-stochastic validation across all 24 hours + risk-pressure modulation
    for h in range(24):
        mat = hmm_transition_matrix(h)
        for src, row in mat.items():
            assert abs(sum(row.values()) - 1.0) < 1e-9
    night_mat = hmm_transition_matrix(2)
    assert night_mat[WarmingState.SLEEP][WarmingState.SLEEP] > 0.85
    calm_mat = hmm_transition_matrix(15, risk_pressure=0.0)
    stressed_mat = hmm_transition_matrix(15, risk_pressure=0.8)
    assert stressed_mat[WarmingState.LIGHT_BROWSE][WarmingState.COOLDOWN] > calm_mat[WarmingState.LIGHT_BROWSE][WarmingState.COOLDOWN]
    assert stressed_mat[WarmingState.LIGHT_BROWSE][WarmingState.DEEP_INTERACT] < calm_mat[WarmingState.LIGHT_BROWSE][WarmingState.DEEP_INTERACT]

    # Sensitive action blocklist
    for bad in ("billing_change", "password_change", "delete_account", "security_settings_write", "oauth_revoke", "payment_submit"):
        assert is_sensitive_action(bad) is True
    assert is_sensitive_action("read_docs") is False

    # Simulate natural bursts during daytime LA timezone (UTC 22:00 = LA 14:00/15:00)
    engine = HMMHawkesWarmingEngine(config=cfg, advisor=LocalAnomalyAdvisor(enable_local_llm=False))
    rec = AccountWarmingRecord(account_id="acct_warm_1", state=WarmingState.LIGHT_BROWSE)
    rng = random.Random(20261127)
    now_ts = 1_764_280_800.0  # afternoon daytime

    delays = []
    actions = []
    for _ in range(18):
        plan, _ = engine.step(rec, now_ts=now_ts, tz_name="America/Los_Angeles", rng=rng, force=True)
        assert plan is not None
        assert not is_sensitive_action(plan.action)
        delay = plan.next_due_at - now_ts
        assert delay >= cfg.min_gap_s
        delays.append(delay)
        actions.append(plan.action)
        # Advance clock to scheduled next_due_at
        now_ts = plan.next_due_at

    # Delays must NOT be mechanically identical (positive variance / non-periodic)
    assert len(set(round(d, 1) for d in delays)) > 6
    # Sliding hourly cap and daily cap must NEVER be exceeded
    assert rec.daily_count <= cfg.daily_limit
    for ts in rec.event_timestamps:
        in_hour = sum(1 for other in rec.event_timestamps if ts - 3600.0 <= other <= ts)
        assert in_hour <= cfg.max_events_per_hour

    # Rapid forced call inside min_gap_s must immediately force COOLDOWN instead of firing a burst
    burst_rec = AccountWarmingRecord(
        account_id="acct_burst",
        state=WarmingState.DEEP_INTERACT,
        event_timestamps=[now_ts - 10.0],
        day_key="",
    )
    burst_plan, _ = engine.step(burst_rec, now_ts=now_ts, tz_name="America/Los_Angeles", rng=rng, force=True)
    assert burst_plan is not None
    assert burst_plan.next_state in (WarmingState.COOLDOWN, WarmingState.SLEEP)


def test_local_vision_and_reasoning_anomaly_triage():
    called_models = []

    def stub_ollama(request, *, timeout):
        payload = json.loads(request.data)
        called_models.append(payload["model"])
        if payload["model"] == "qwen2.5vl:7b":
            assert "images" in payload["messages"][0]
            reply = {"message": {"content": '{"verdict":"safe_degrade","reason":"导航栏布局改版，已降级为静默浏览"}'}}
        else:
            reply = {"message": {"content": '<think>checking</think>{"verdict":"needs_human","reason":"检测到二次身份确认弹窗"}'}}
        return BytesIO(json.dumps(reply, ensure_ascii=False).encode("utf-8"))

    advisor = LocalAnomalyAdvisor(open_request=stub_ollama, enable_local_llm=True)

    # Screenshot present -> routes to local qwen2.5vl:7b and degrades safely
    vis_decision = advisor.analyze(dom_summary="unexpected layout banner", screenshot_b64="iVBORw0KGgoAAAANSUhEUg==")
    assert vis_decision.model_used == "qwen2.5vl:7b"
    assert vis_decision.verdict == "safe_degrade"
    assert vis_decision.requires_human is False
    assert vis_decision.safe_action == "idle_dwell"

    # DOM/text anomaly without screenshot -> routes to local deepseek-r1:8b
    txt_decision = advisor.analyze(dom_summary="unknown interstitial dialog blocking workspace")
    assert txt_decision.model_used == "deepseek-r1:8b"
    assert txt_decision.verdict == "needs_human"
    assert txt_decision.requires_human is True
    assert called_models == ["qwen2.5vl:7b", "deepseek-r1:8b"]

    # Deterministic guardrail works even with Ollama offline
    offline_advisor = LocalAnomalyAdvisor(enable_local_llm=False)
    cap = offline_advisor.analyze(dom_summary="Please complete CAPTCHA to verify you are human")
    assert cap.verdict == "needs_human" and cap.requires_human is True
    rl = offline_advisor.analyze(error_hint="HTTP 429 Too Many Requests")
    assert rl.verdict == "cooldown" and rl.requires_human is False


# ---------------------------------------------------------------------------
# 2. Entitlement Profiling + Contextual Thompson Sampling Bandit
# ---------------------------------------------------------------------------

def test_entitlement_profiler_and_contextual_bandit_dispatch():
    profiler = EntitlementProfiler()
    bandit = ContextualBanditDispatcher(exploration_v=0.12)
    guard = ProxyFailClosedGuard()
    now_ts = 1_764_280_800.0

    def make_profile(aid, tier, quota, maturity, *, healthy=True, locked=True):
        acct = {
            "account_id": aid,
            "workspace_id": "ws1",
            "label": aid,
            "entitlement_tier": tier,
            "remaining_quota_pct": quota,
            "managed_locked": locked,
            "login_verified": True,
            "needs_human": False,
            "proxy_endpoint": f"socks5://198.51.100.{abs(hash(aid)) % 200 + 10}:1080",
            "proxy_required": True,
        }
        risk = AccountRiskState(account_id=aid, proxy_id="px_" + aid)
        if not healthy:
            risk.account_breaker.trip(now_ts, reason="TEST_OPEN")
        px_check = guard.validate(
            account_id=aid,
            proxy_endpoint=acct["proxy_endpoint"],
            proxy_required=True,
            proxy_status="healthy",
            proxy_breaker=risk.proxy_breaker,
            active_bindings={aid: acct["proxy_endpoint"]},
            now_ts=now_ts,
        )
        return profiler.evaluate(
            account=acct, risk=risk, proxy_check=px_check, maturity_score=maturity, now_ts=now_ts
        )

    pro_a = make_profile("acct_pro_a", "pro_max", 92.0, 88.0)
    pro_b = make_profile("acct_pro_b", "pro", 88.0, 84.0)
    std_c = make_profile("acct_std_c", "standard", 100.0, 90.0)
    broken_d = make_profile("acct_broken_d", "pro_max", 99.0, 95.0, healthy=False)

    assert pro_a.pool == "pro_business" and pro_a.eligible_for_pro_business
    assert pro_b.pool == "pro_business" and pro_b.eligible_for_pro_business
    assert std_c.pool == "warming" and not std_c.eligible_for_pro_business
    assert broken_d.pool == "cooling" and not broken_d.eligible_for_pro_business

    task = TaskContext(task_type="pro_coding", estimated_minutes=8.0, pro_required=True)
    ranked = bandit.rank([std_c, broken_d, pro_b, pro_a], task, explore=False)
    # Only healthy Pro accounts eligible; standard and broken/cooling excluded
    assert [r.account_id for r in ranked] == ["acct_pro_a", "acct_pro_b"]

    # Online Contextual Bandit update: penalize pro_a with rate limits, reward pro_b cleanly
    ctx_a = ranked[0].context
    ctx_b = ranked[1].context
    for _ in range(8):
        bandit.record_feedback("acct_pro_a", ctx_a, success=False, rate_limited=True, migrated_away=True)
        bandit.record_feedback("acct_pro_b", ctx_b, success=True, latency_ms=280.0)

    rng = random.Random(77)
    wins_b = sum(
        1
        for _ in range(25)
        if bandit.select([pro_a, pro_b], task, rng=rng, explore=True).account_id == "acct_pro_b"
    )
    assert wins_b >= 22

    # Serialization roundtrip preserves learned posteriors
    snapshot = bandit.to_dict()
    restored = ContextualBanditDispatcher()
    restored.load_dict(snapshot)
    assert restored.select([pro_a, pro_b], task, explore=False).account_id == "acct_pro_b"


# ---------------------------------------------------------------------------
# 3. PID Controller, Circuit Breaker & Fail-Closed Zero-Naked-Connect Guard
# ---------------------------------------------------------------------------

def test_pid_throttling_circuit_breaker_and_zero_naked_connect():
    pid = PIDRiskController(base_concurrency=3, base_interval_s=10.0)
    t = 1000.0
    baseline_snap = pid.snapshot
    assert baseline_snap.concurrency_limit == 3
    assert baseline_snap.dispatch_weight == 1.0

    # Repeated 429 + latency spikes drive PID control effort u up, lowering weight & concurrency and raising interval
    for _ in range(4):
        t += 5.0
        snap = pid.observe(now_ts=t, rate_limited=True, latency_ms=2600.0, proxy_jitter=0.4)
    assert snap.control_u > 1.0
    assert snap.dispatch_weight < 0.40
    assert snap.min_interval_s > baseline_snap.min_interval_s * 2.5
    assert snap.concurrency_limit <= 1

    # Sustained clean telemetry smoothly relaxes PID throttle back down
    for _ in range(25):
        t += 10.0
        recovered = pid.observe(now_ts=t, latency_ms=260.0)
    assert recovered.dispatch_weight > snap.dispatch_weight
    assert recovered.min_interval_s < snap.min_interval_s

    # Circuit Breaker 3-state transitions (CLOSED -> OPEN -> HALF_OPEN -> CLOSED)
    cb = CircuitBreaker(failure_threshold=3, rate_limit_threshold=2, base_cooldown_s=60.0)
    assert cb.can_dispatch(1000.0) is True
    cb.record_failure(1000.0, rate_limited=True, reason="429_1")
    assert cb.state == BreakerState.CLOSED
    tripped = cb.record_failure(1005.0, rate_limited=True, reason="429_2")
    assert tripped is True and cb.state == BreakerState.OPEN
    # Strictly refuses dispatch during OPEN window
    assert cb.can_dispatch(1030.0) is False
    assert cb.can_dispatch(1030.0, allow_probe=True) is False
    # Automatically advances to HALF_OPEN after cooldown elapses
    assert cb.refresh(1070.0) == BreakerState.HALF_OPEN
    assert cb.can_dispatch(1070.0, allow_probe=False) is False
    assert cb.can_dispatch(1070.0, allow_probe=True) is True
    assert cb.begin_probe(1070.0) is True
    assert cb.begin_probe(1070.0) is False  # Only 1 concurrent probe allowed
    cb.record_success()
    assert cb.state == BreakerState.CLOSED and cb.can_dispatch(1071.0) is True

    # Zero-Naked-Connect Proxy Guard
    guard = ProxyFailClosedGuard()
    px_cb = CircuitBreaker()
    # Unbound proxy -> DIRECT_CONNECT_BLOCKED
    res_unbound = guard.validate(
        account_id="a1", proxy_endpoint="", proxy_required=True,
        proxy_status="healthy", proxy_breaker=px_cb, active_bindings={}, now_ts=1000.0,
    )
    assert not res_unbound.allowed and res_unbound.code == "DIRECT_CONNECT_BLOCKED"

    # Disconnected proxy -> DIRECT_CONNECT_BLOCKED (NEVER naked connect!)
    res_drop = guard.validate(
        account_id="a1", proxy_endpoint="socks5://198.51.100.11:1080", proxy_required=True,
        proxy_status="disconnected", proxy_breaker=px_cb,
        active_bindings={"a1": "socks5://198.51.100.11:1080"}, now_ts=1000.0,
    )
    assert not res_drop.allowed and res_drop.code == "DIRECT_CONNECT_BLOCKED"

    # Proxy collision across accounts -> PROXY_COLLISION_BLOCKED
    res_collide = guard.validate(
        account_id="a1", proxy_endpoint="socks5://198.51.100.11:1080", proxy_required=True,
        proxy_status="healthy", proxy_breaker=px_cb,
        active_bindings={"a1": "socks5://198.51.100.11:1080", "a2": "socks5://198.51.100.11:1080"}, now_ts=1000.0,
    )
    assert not res_collide.allowed and res_collide.code == "PROXY_COLLISION_BLOCKED"

    # Exemption bypass (proxy_required=False) MUST fail closed!
    res_exempt = guard.validate(
        account_id="a1", proxy_endpoint="socks5://198.51.100.11:1080", proxy_required=False,
        proxy_status="healthy", proxy_breaker=px_cb,
        active_bindings={"a1": "socks5://198.51.100.11:1080"}, now_ts=1000.0,
    )
    assert not res_exempt.allowed and res_exempt.code == "DIRECT_CONNECT_BLOCKED"


# ---------------------------------------------------------------------------
# 4. Checkpointed Hot-Migration, Power-Off Resume & Account Memory Isolation
# ---------------------------------------------------------------------------

def test_lossless_hot_migration_crash_resume_and_proxy_block(tmp_path):
    clock_box = [1_764_280_800.0]
    embedder = BgeM3Embedder(embed_fn=local_hash_embed)
    engine = AutonomyEngine(
        tmp_path / "studio",
        embedder=embedder,
        enable_local_llm=False,
        clock=lambda: clock_box[0],
        rng=random.Random(101),
        business_step_terminator=lambda *_: False,
    )

    engine.register_account(
        account_id="pro_a",
        label="Pro 主力 A",
        profile_id="prof_a_001",
        proxy_endpoint_raw="socks5://198.51.100.21:1080",
        entitlement_tier="pro_max",
        remaining_quota_pct=96.0,
        maturity_score=90.0,
    )
    engine.register_account(
        account_id="pro_b",
        label="Pro 备用 B",
        profile_id="prof_b_002",
        proxy_endpoint_raw="socks5://198.51.100.22:1080",
        entitlement_tier="pro",
        remaining_quota_pct=88.0,
        maturity_score=82.0,
    )

    # Profile & proxy collision strictly rejected
    with pytest.raises(APIError) as prof_err:
        engine.register_account(
            account_id="pro_dup", label="重复环境", profile_id="prof_a_001", proxy_endpoint_raw="socks5://198.51.100.23:1080"
        )
    assert prof_err.value.code == "AUTONOMY_PROFILE_CONFLICT"
    with pytest.raises(APIError) as px_err:
        engine.register_account(
            account_id="pro_dup2", label="重复代理", profile_id="prof_c_003", proxy_endpoint_raw="socks5://198.51.100.21:1080"
        )
    assert px_err.value.code == "AUTONOMY_PROXY_CONFLICT"

    executed_log = []
    handoff_seen_by_backup = []
    fault_state = {"primary": ""}

    def step_exec(acct, step_idx, step_name, handoff):
        aid = acct["account_id"]
        if not fault_state["primary"]:
            fault_state["primary"] = aid
        executed_log.append((aid, step_idx, step_name))
        if aid == fault_state["primary"] and step_idx == 2:
            # Simulate mid-task 429 rate-limit / circuit fault at step 2 after steps 0 & 1 succeeded!
            raise AccountStepFault("rate_limit_429", detail="Upstream 429 burst", latency_ms=2400.0)
        if aid != fault_state["primary"]:
            handoff_seen_by_backup.append(handoff)
        return StepExecutionResult(output_snapshot=f"{aid} 完成 {step_name}", latency_ms=260.0)

    receipt = engine.submit_and_run_business_task(
        title="Pro 核心代码架构评审",
        input_context="审核分布式检查点与容错设计",
        step_executor=step_exec,
    )

    primary_id = fault_state["primary"]
    backup_id = "pro_b" if primary_id == "pro_a" else "pro_a"
    assert receipt["state"] == "succeeded"
    assert receipt["initial_account_id"] == primary_id
    assert receipt["current_account_id"] == backup_id
    assert receipt["migration_count"] == 1
    assert receipt["completed_count"] == 4
    # Steps 0 & 1 ran ONLY ONCE on primary; step 2 failed on primary and resumed seamlessly at step 2 on backup!
    assert executed_log == [
        (primary_id, 0, "context_prepare"),
        (primary_id, 1, "pro_execute"),
        (primary_id, 2, "quality_verify"),
        (backup_id, 2, "quality_verify"),
        (backup_id, 3, "package_deliverable"),
    ]
    # Verify lossless checkpoint & zero cross-account session/profile leakage in handoff
    assert len(handoff_seen_by_backup[0]["completed_steps"]) == 2
    assert "profile_id" not in handoff_seen_by_backup[0]
    assert "fingerprint_hash" not in handoff_seen_by_backup[0]
    assert "无损续跑完成" in receipt["quiet_footnote"]
    # Failed primary MUST now be isolated in cooling pool (cannot eat next order!)
    assert engine.account_view(primary_id)["pool"] == "cooling"
    assert engine.verify_account_isolation(primary_id)[0] is False

    # Real proxy probe failure on backup blocks execution (ZERO naked connect) and preserves partial checkpoint across restart!
    engine.probe_account(backup_id, proxy_reachable=False, latency_ms=2500.0)
    assert engine.verify_account_isolation(backup_id) == (False, "DIRECT_CONNECT_BLOCKED")

    # Simulate crash/restart recovery: create task, commit step 0 & 1, reopen fresh engine from disk, recover backup, resume!
    crashed_task = engine.tasks.create_task(
        workspace_id="default", title="断电恢复验证", input_context="验证重启后从检查点续跑"
    )
    engine.tasks.commit_step_checkpoint(
        crashed_task["task_id"],
        step_index=0,
        step_name="context_prepare",
        output_snapshot="重启前步骤0产物",
        account_id=primary_id,
        account_label="Pro 主力",
        latency_ms=200.0,
    )
    engine.tasks.commit_step_checkpoint(
        crashed_task["task_id"],
        step_index=1,
        step_name="pro_execute",
        output_snapshot="重启前步骤1产物",
        account_id=primary_id,
        account_label="Pro 主力",
        latency_ms=350.0,
    )

    reopened = AutonomyEngine(
        tmp_path / "studio",
        embedder=embedder,
        enable_local_llm=False,
        clock=lambda: clock_box[0],
        rng=random.Random(102),
        business_step_terminator=lambda *_: False,
    )
    # Without a real executor configured -> 503 AUTONOMY_EXECUTOR_NOT_CONFIGURED!
    with pytest.raises(APIError) as no_exec_err:
        reopened.run_task(crashed_task["task_id"])
    assert no_exec_err.value.status == 503 and no_exec_err.value.code == "AUTONOMY_EXECUTOR_NOT_CONFIGURED"

    # While both accounts unavailable (with real executor) -> blocked cleanly with progress intact
    resumed_steps = []
    real_exec = lambda acct, idx, name, handoff: (
        resumed_steps.append(idx) or StepExecutionResult(output_snapshot=f"恢复步骤{idx}", upstream_receipt_id=f"rcpt_{idx}")
    )
    blocked = reopened.run_task(crashed_task["task_id"], step_executor=real_exec)
    assert blocked["state"] == "blocked_no_account"
    assert blocked["next_step_index"] == 2
    # Restore backup & advance clock past PID min_interval_s -> resumes ONLY steps 2 and 3!
    reopened.confirm_human_resolved(backup_id, restore_proxy=True)
    clock_box[0] += 120.0
    resumed = reopened.run_task(crashed_task["task_id"], step_executor=real_exec)
    assert resumed["state"] == "succeeded"
    assert resumed_steps == [2, 3]
    assert [cp["step_index"] for cp in resumed["completed_steps"]] == [0, 1, 2, 3]


def test_account_memory_strict_cross_account_and_secret_isolation(tmp_path):
    store = AccountMemoryStore(tmp_path / "studio", embedder=BgeM3Embedder(embed_fn=local_hash_embed))
    fake_secret = "sk-" + token_urlsafe(24)

    # Secrets are rejected outright
    assert store.record("ws_a", "acct_1", "risk_lesson", f"切勿泄露密钥 {fake_secret}") is None

    # Store distinct account lessons in same workspace and different workspace
    assert store.record("ws_a", "acct_1", "warming_lesson", "洛杉矶下午时段浅浏览最稳健，避开高频连点") is not None
    assert store.record("ws_a", "acct_2", "risk_lesson", "日本代理节点晚间延迟升高触发 429 限流") is not None
    assert store.record("ws_b", "acct_1", "entitlement_history", "工作区B的独立 Pro Max 权益升级记录") is not None

    # Strict (workspace_id, account_id) isolation check
    res_a1 = store.retrieve("ws_a", "acct_1", "下午时段 浏览 限流 Pro Max", top_k=10, min_score=0.0)
    assert res_a1 and all(r.workspace_id == "ws_a" and r.account_id == "acct_1" for r in res_a1)
    assert all("日本代理" not in r.content and "工作区B" not in r.content for r in res_a1)

    res_a2 = store.retrieve("ws_a", "acct_2", "日本代理 429 洛杉矶", top_k=10, min_score=0.0)
    assert res_a2 and all(r.workspace_id == "ws_a" and r.account_id == "acct_2" for r in res_a2)
    assert all("洛杉矶" not in r.content for r in res_a2)

    audit_b1 = store.recent_audit("ws_b", "acct_1")
    assert len(audit_b1) == 1 and "工作区B" in audit_b1[0]["content"]


# ---------------------------------------------------------------------------
# 5. End-to-End 18767 HTTP API, Read-Only Fleet, /legacy & Playwright Browser Smoke
# ---------------------------------------------------------------------------

@pytest.fixture
def autonomy_server(tmp_path, monkeypatch):
    monkeypatch.delenv("JJH_RUNTIME_ROOT", raising=False)
    monkeypatch.delenv("JJH_ENFORCE_D_DRIVE", raising=False)
    monkeypatch.setenv("JJH_ANTIGRAVITY_VM_ONLY", "1")
    monkeypatch.setenv("JJH_FLEET_READ_ONLY", "1")

    vault = _StubVault()

    def stub_http(request, *, timeout):
        if request.full_url == OLLAMA_TAGS:
            return BytesIO(b'{"models":[{"name":"qwen2.5-coder:7b"},{"name":"deepseek-r1:8b"},{"name":"qwen2.5vl:7b"}]}')
        return BytesIO(b'{"message":{"content":"ok"}}')

    app = Studio(tmp_path / "studio", tmp_path / "secrets", models=ModelChannels(vault, open_request=stub_http))
    platform = Platform(tmp_path / "platform")
    operator, reviewer = token_urlsafe(32), token_urlsafe(32)
    gateway = PlatformV24(platform, tokens={"operator": operator, "chatgpt-review": reviewer}, enable_v40=True)
    quota = QuotaRouter(runtime_dir=tmp_path / "quota", antigravity_home=tmp_path / "ai", codex_session_dirs={})
    quota.report("codex_1", stage="READY", remaining_pct=84, manual=True)

    with LocalServer(
        0, platform, token_urlsafe(32), token_urlsafe(32),
        platform_v24=gateway, quota_router=quota, studio=app,
    ) as server:
        server.phase2_dispatch = Dispatch(tmp_path / "dispatch", projects=tmp_path / "projects")
        server.fleet = _ReadOnlyFleet()
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server, app, operator, reviewer
        finally:
            server.shutdown()
            thread.join()
    platform.close()


def _req(server, method, path, expected, body=None, *, token="", origin=True, extra_headers=None):
    base_origin = f"http://127.0.0.1:{server.server_port}"
    headers = {}
    if origin:
        headers["Origin"] = base_origin
    if token:
        headers["Authorization"] = "Bearer " + token
    if body is not None:
        headers["Content-Type"] = "application/json"
    headers.update(extra_headers or {})
    with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=8)) as conn:
        conn.request(method, path, None if body is None else json.dumps(body), headers)
        res = conn.getresponse()
        raw = res.read()
        assert res.status == expected, (method, path, res.status, raw[:300])
        if "application/json" in (res.getheader("Content-Type") or "") and raw:
            return json.loads(raw)
        return raw


def test_autonomy_http_api_security_readonly_fleet_and_legacy_intact(autonomy_server):
    server, _, operator, reviewer = autonomy_server

    # Auth & CSRF boundaries
    _req(server, "GET", "/api/studio/autonomy/summary", 401)
    _req(server, "GET", "/api/studio/autonomy/summary", 403, token=reviewer)
    _req(
        server, "POST", "/api/studio/autonomy/accounts", 403,
        {"label": "X", "profile_id": "p1", "proxy_endpoint": "198.51.100.1"},
        token=operator, extra_headers={"Origin": "http://evil.invalid"},
    )
    # Credentials embedded in proxy URL are strictly rejected!
    _req(
        server, "POST", "/api/studio/autonomy/accounts", 400,
        {"label": "BadProxy", "profile_id": "p_bad", "proxy_endpoint": "http://user:pass@198.51.100.9:8080"},
        token=operator,
    )

    # Enroll two isolated Pro accounts + 1 account awaiting first login (structured scheme://host:port proxies)
    a1 = _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "acct_pro_1",
            "label": "Pro 主力号",
            "profile_id": "prof_pro_1",
            "proxy_endpoint": "socks5://198.51.100.41:1080",
            "entitlement_tier": "pro_max",
            "vm_id": "vm_1",
            "slot_ref": "codex_1",
        },
        token=operator,
    )
    assert a1["pool"] == "pro_business"
    assert a1["proxy_masked"] == "198.51.*.*"

    a2 = _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "acct_pro_2",
            "label": "Pro 备用号",
            "profile_id": "prof_pro_2",
            "proxy_endpoint": "socks5://198.51.100.42:1080",
            "entitlement_tier": "pro",
        },
        token=operator,
    )
    assert a2["pool"] == "pro_business"

    a3 = _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "acct_need_login",
            "label": "新纳管号",
            "profile_id": "prof_new_3",
            "proxy_endpoint": "socks5://198.51.100.43:1080",
            "entitlement_tier": "standard",
            "login_verified": False,
        },
        token=operator,
    )
    assert a3["pool"] == "attention" and a3["needs_human"] is True

    # Natural-language summary has ZERO algorithm jargon & reports honest executor status
    summary = _req(server, "GET", "/api/studio/autonomy/summary", 200, token=operator)
    assert "自动托管中" in summary["capsule_text"]
    assert "2 个账号承接业务" in summary["capsule_text"]
    assert summary["executor_configured"] is False
    assert summary["executor_status_label"] == "待配置真实执行器"
    for jargon in ("HMM", "Hawkes", "PID", "Bandit", "Thompson", "bge-m3"):
        assert jargon.lower() not in summary["capsule_text"].lower()

    # One-click toggle pause/lock
    paused = _req(server, "POST", "/api/studio/autonomy/accounts/acct_pro_2/toggle", 200, {"locked": False}, token=operator)
    assert paused["pool"] == "paused" and paused["managed_locked"] is False
    relocked = _req(server, "POST", "/api/studio/autonomy/accounts/acct_pro_2/toggle", 200, {"locked": True}, token=operator)
    assert relocked["pool"] == "pro_business" and relocked["managed_locked"] is True

    # Launch isolated environment & resolve human attention
    launch = _req(server, "POST", "/api/studio/autonomy/accounts/acct_need_login/launch", 200, {}, token=operator)
    assert launch["entry_url"] == "/legacy?view=browser"
    resolved = _req(server, "POST", "/api/studio/autonomy/accounts/acct_need_login/resolve", 200, {}, token=operator)
    assert resolved["needs_human"] is False and resolved["pool"] == "warming"

    # Run autonomous warming tick (no fake 320ms success when warming executor unconfigured)
    tick_res = _req(server, "POST", "/api/studio/autonomy/tick", 200, {"force_warming": True}, token=operator)
    assert tick_res["tick"] >= 1

    # Production task endpoint without real executor MUST return 503 AUTONOMY_EXECUTOR_NOT_CONFIGURED!
    err_no_exec = _req(
        server, "POST", "/api/studio/autonomy/tasks", 503,
        {"title": "未配置执行器验证", "input_context": "应拒绝模拟成功路径"},
        token=operator,
    )
    assert err_no_exec["error"] == "AUTONOMY_EXECUTOR_NOT_CONFIGURED"

    # Legacy production simulation parameters & routes are permanently removed
    _req(
        server, "POST", "/api/studio/autonomy/tasks", 400,
        {"title": "演练参数拒绝", "input_context": "x", "simulate_mid_task_fault": "rate_limit_429"},
        token=operator,
    )
    _req(
        server, "POST", "/api/studio/autonomy/accounts/acct_pro_1/simulate-fault", 404,
        {"fault_type": "rate_limit_429"},
        token=operator,
    )

    # Isolated sandbox drill succeeds WITHOUT mutating production accounts/breakers/tasks!
    drill = _req(
        server, "POST", "/api/studio/autonomy/drill/failover", 200,
        {"fault_type": "rate_limit_429"},
        token=operator,
    )
    assert drill["sandbox"] is True and drill["production_mutated"] is False
    assert drill["task"]["state"] == "succeeded" and drill["task"]["migration_count"] == 1
    diag_after_drill = _req(server, "GET", "/api/studio/autonomy/diagnostics", 200, token=operator)
    assert all(a["risk"]["account_breaker"]["state"] == "CLOSED" for a in diag_after_drill["accounts"])
    assert diag_after_drill["recent_tasks"] == []

    # Wire a real business executor -> production task executes & hot-migrates cleanly on real 429 fault
    fault_fired = {"done": False}

    def _real_executor(acct, step_idx, step_name, handoff):
        if not fault_fired["done"] and step_idx == 1:
            fault_fired["done"] = True
            raise AccountStepFault("rate_limit_429", detail="real upstream 429", latency_ms=2100.0)
        return StepExecutionResult(
            output_snapshot=f"real output for {step_name} via {acct['account_id']}",
            latency_ms=295.0,
            quota_cost_pct=2.5,
            upstream_receipt_id=f"rcpt_live_{step_idx}_{acct['account_id']}",
        )

    server.autonomy._business_executor = _real_executor
    server.autonomy._business_step_terminator = lambda *_: False
    task = _req(
        server, "POST", "/api/studio/autonomy/tasks", 201,
        {
            "title": "自动换号验收任务",
            "input_context": "验证执行期间主号限流熔断后自动无损切换备用 Pro 账号完成交付。",
        },
        token=operator,
    )
    assert task["state"] == "succeeded"
    assert task["migration_count"] == 1
    assert task["initial_account_id"] != task["current_account_id"]
    assert "无损续跑完成" in task["quiet_footnote"]

    # Tier-3 diagnostics exposes full tenant observability without mutating Fleet
    diag = _req(server, "GET", "/api/studio/autonomy/diagnostics", 200, token=operator)
    assert diag["read_only"] is True
    assert len(diag["accounts"]) == 3
    assert any(a["risk"]["account_breaker"]["state"] == "OPEN" for a in diag["accounts"])

    # /legacy entry & Fleet read-only status remain 100% intact
    legacy_html = _req(server, "GET", "/legacy", 200)
    assert legacy_html == Path("core/web/v24.html").read_bytes()
    _req(server, "POST", "/api/fleet/failover", 409, {}, token=operator)


def test_autonomy_minimalist_ui_browser_smoke(autonomy_server):
    build = os.getenv("STUDIO_QA_BUILD_DIR")
    if not build:
        pytest.skip("Set STUDIO_QA_BUILD_DIR to a built Studio bundle")
    from playwright.sync_api import expect, sync_playwright

    server, app, operator, _ = autonomy_server
    app.releases.activate(app.releases.stage(Path(build)))
    origin = f"http://127.0.0.1:{server.server_port}"

    # Pre-seed 2 Pro accounts + 1 account needing human confirmation via API (structured proxy addresses)
    _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "ui_pro_1",
            "label": "Pro 主力-1",
            "profile_id": "prof_ui_1",
            "proxy_endpoint": "socks5://198.51.100.81:1080",
            "entitlement_tier": "pro_max",
        },
        token=operator,
    )
    _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "ui_pro_2",
            "label": "Pro 备用-2",
            "profile_id": "prof_ui_2",
            "proxy_endpoint": "socks5://198.51.100.82:1080",
            "entitlement_tier": "pro",
        },
        token=operator,
    )
    _req(
        server, "POST", "/api/studio/autonomy/accounts", 201,
        {
            "account_id": "ui_verify_3",
            "label": "待验证账号-3",
            "profile_id": "prof_ui_3",
            "proxy_endpoint": "socks5://198.51.100.83:1080",
            "entitlement_tier": "standard",
            "login_verified": False,
        },
        token=operator,
    )

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        page.set_default_timeout(10000)
        errors = []
        mutating_diag_reqs = []
        diag_open = {"active": False}
        page.on("pageerror", lambda err: errors.append(str(err)))
        page.on("console", lambda entry: errors.append(entry.text) if entry.type == "error" else None)
        page.on("request", lambda req: mutating_diag_reqs.append((req.method, req.url)) if diag_open["active"] and req.method != "GET" else None)

        page.goto(origin, wait_until="networkidle")
        page.get_by_role("button", name="解锁工作台").click()
        page.get_by_label("操作员口令").fill(operator)
        page.get_by_role("dialog").get_by_role("button", name="解锁工作台").click()
        expect(page.get_by_role("button", name="操作员菜单")).to_be_visible()

        # 1. Topbar capsule displays natural Chinese summary with ZERO algorithm jargon
        capsule = page.locator(".status-capsule")
        expect(capsule).to_contain_text("自动托管中 · 2 个账号承接业务 · 1 个需人工确认")
        main_text = page.evaluate("document.body.innerText")
        for jargon in ("HMM", "Hawkes", "PID", "Bandit", "Thompson", "bge-m3", "P95", "TTFT", "RAG"):
            assert jargon.lower() not in main_text.lower(), f"Jargon leaked on main screen: {jargon}"

        # 2. Open drawer -> daily autonomy panel has ZERO algorithm jargon & calmly shows 待配置真实执行器
        capsule.click()
        drawer = page.get_by_role("dialog", name="养号、隔离与设置")
        expect(drawer.get_by_text("Pro 主力-1", exact=True)).to_be_visible()
        expect(drawer.get_by_text("需人工确认", exact=True)).to_be_visible()
        expect(drawer.get_by_text("待配置真实执行器", exact=True)).to_be_visible()
        drawer_text = drawer.inner_text()
        for jargon in ("HMM", "Hawkes", "PID", "Bandit", "Thompson", "bge-m3"):
            assert jargon.lower() not in drawer_text.lower(), f"Jargon leaked in daily drawer: {jargon}"

        # 3. One-click resolve human confirmation -> updates status smoothly
        drawer.get_by_role("button", name="已完成确认").click()
        expect(drawer.get_by_text("已恢复自动托管")).to_be_visible()

        # 4. One-click toggle pause & re-lock
        drawer.get_by_role("button", name="暂停托管").first.click()
        expect(drawer.get_by_text("已暂停托管").first).to_be_visible()
        drawer.get_by_role("button", name="锁定托管").first.click()
        expect(drawer.get_by_text("已锁定托管")).to_be_visible()

        # 5. Tier-3 Diagnostics modal is STRICTLY READ-ONLY (zero mutating buttons/writes) & displays tenant telemetry
        diag_open["active"] = True
        drawer.get_by_role("button", name="运行引擎三级透视").click()
        diag_dialog = page.get_by_role("dialog", name="运行引擎透视")
        expect(diag_dialog.get_by_text("当前空间养号节律、PID 风控与分流观测")).to_be_visible()
        expect(diag_dialog).to_contain_text("HMM")
        expect(diag_dialog).to_contain_text("Hawkes")
        expect(diag_dialog.get_by_text("待配置真实执行器", exact=True)).to_be_visible()
        assert diag_dialog.get_by_role("button", name="演练限流换号").count() == 0
        diag_dialog.get_by_role("button", name="刷新").click()
        assert mutating_diag_reqs == [], f"Read-only diagnostics emitted mutating requests: {mutating_diag_reqs}"
        diag_open["active"] = False
        page.keyboard.press("Escape")

        # 6. Zero storage leakage, zero console/page errors, mobile zero-overflow & /legacy preserved
        page.keyboard.press("Escape")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.evaluate("localStorage.length === 0 && sessionStorage.length === 0")
        assert not errors
        assert page.request.get(origin + "/legacy?view=browser").ok
