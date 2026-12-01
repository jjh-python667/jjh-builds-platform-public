"""Health routing, SSE metering contracts, degradation, and read-snapshot tests."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event, Thread
from time import perf_counter, sleep
from types import SimpleNamespace

import httpx
import pytest

from core.aggregation import Aggregation, Reading
from core.openai_v1_proxy import LocalCompletions, screening_payload
from core.platform_credentials import Credential
from core.provider_protocols import reported_usage
from core.route_health import (
    COLD, COLD_ORDER, DISABLED, WEIGHTS, ChannelStats, RouteHealth, available_from_rows,
    batch_metrics, load_provider_rows, load_rows_from_path, percentile, read_snapshot,
    score_channel,
)
from core.route_ledger import FALLBACK, initialize_route_ledger, record_cooldown, retry_after
from test_platform_v2 import CHAT, USAGE, completion_receipts, system  # noqa: F401


def test_public_weights_sum_to_one():
    assert abs(sum(WEIGHTS.values()) - 1.0) < 1e-12
    assert set(COLD_ORDER).isdisjoint(DISABLED)


def test_score_formula_and_explainable_breakdown():
    stats = ChannelStats()
    for ms, failed in ((80, False), (90, False), (100, False), (120, False), (400, True)):
        stats.observe(ms, failed)
    score, eligible, breakdown = score_channel(stats, credential=True, now=1_000)
    assert eligible and breakdown["eligible"]
    reconstructed = sum(WEIGHTS[name] * breakdown["terms"][name] for name in WEIGHTS)
    assert abs(reconstructed - breakdown["score"]) < 1e-6
    assert abs(sum(breakdown["contributions"].values()) - breakdown["score"]) < 1e-12
    assert breakdown["score"] == score
    assert breakdown["p95_ms"] == percentile(list(stats.latencies), 0.95)
    assert breakdown["failure_rate"] == pytest.approx(1.0 - breakdown["terms"]["success"])
    assert breakdown["weights"] == WEIGHTS
    assert set(breakdown["contributions"]) == set(WEIGHTS)


def test_missing_credential_and_manual_clear_are_ineligible():
    stats = ChannelStats()
    score, eligible, breakdown = score_channel(stats, credential=False, now=10)
    assert not eligible and "no_credential" in breakdown["reasons"]
    assert breakdown["terms"]["credential"] == 0
    _, blocked, detail = score_channel(stats, credential=True, kind="manual_clear", until_at=None, now=10)
    assert not blocked and "manual_clear" in detail["reasons"]
    _, cooling, cool = score_channel(stats, credential=True, kind="short", until_at=20, now=10)
    assert not cooling and "short" in cool["reasons"] and cool["terms"]["cooldown"] == 0
    _, recovered, rec = score_channel(stats, credential=True, kind="short", until_at=10, now=40)
    assert recovered and rec["cooldown_state"] == "clear" and rec["terms"]["cooldown"] == 1.0
    _, mid, mid_detail = score_channel(stats, credential=True, kind="short", until_at=10, now=25)
    assert mid and mid_detail["cooldown_state"] == "recovering"
    assert mid_detail["terms"]["cooldown"] == pytest.approx(0.5)


def test_auto_ranks_by_health_and_preserves_cold_tie_break():
    health = RouteHealth(clock=lambda: 100)
    names = ["bailian", "deepseek", "gemini"]
    creds = {name: True for name in names}
    cold = [row["id"] for row in health.rank(names, credentials=creds, now=100) if row["eligible"]]
    assert cold == ["deepseek", "bailian", "gemini"]
    for _ in range(8):
        health.observe("deepseek", 1800, True)
        health.observe("bailian", 80, False)
    hot = [row["id"] for row in health.rank(names, credentials=creds, now=100) if row["eligible"]]
    assert hot[0] == "bailian" and "deepseek" in hot
    explain = {row["id"]: row for row in health.rank(names, credentials=creds, now=100)}
    assert explain["bailian"]["score"] > explain["deepseek"]["score"]
    assert explain["deepseek"]["breakdown"]["p95_ms"] is not None
    assert explain["deepseek"]["breakdown"]["failure_rate"] > explain["bailian"]["breakdown"]["failure_rate"]


def test_occupancy_and_queue_lag_reduce_score():
    health = RouteHealth(clock=lambda: 1)
    health.observe("deepseek", 80, False)
    health.observe("bailian", 80, False)
    idle = health.snapshot("deepseek", credential=True, now=1)[0]
    health.begin("deepseek", waited_ms=800)
    health.begin("deepseek", waited_ms=800)
    busy = health.snapshot("deepseek", credential=True, now=1)
    assert busy[2]["in_flight"] == 2
    assert busy[2]["queue_lag_ms"] == pytest.approx(800)
    assert busy[0] < idle
    health.end("deepseek")
    health.end("deepseek")
    assert health.snapshot("deepseek", credential=True, now=1)[2]["in_flight"] == 0


@pytest.mark.parametrize(("provider", "frame", "previous", "expected"), [
    ("gemini", {"usageMetadata": {"promptTokenCount": 2, "candidatesTokenCount": 7, "totalTokenCount": 9}},
     {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
     {"prompt_tokens": 2, "completion_tokens": 7, "total_tokens": 9}),
    ("deepseek", {"usage": {"prompt_tokens": 4, "completion_tokens": 8, "total_tokens": 12}},
     {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
     {"prompt_tokens": 4, "completion_tokens": 8, "total_tokens": 12}),
    ("bailian", {"usage": {"input_tokens": 3, "output_tokens": 5}}, None,
     {"prompt_tokens": 3, "completion_tokens": 5}),
    ("bailian", {"usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}, None,
     {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}),
    ("anthropic", {"type": "message_delta", "usage": {"output_tokens": 7}},
     {"prompt_tokens": 2, "completion_tokens": 1},
     {"prompt_tokens": 2, "completion_tokens": 7}),
    ("anthropic", {"type": "message_start", "message": {"usage": {"input_tokens": 2, "output_tokens": 0}}},
     None, {"prompt_tokens": 2, "completion_tokens": 0}),
    ("deepseek", {"choices": [{"delta": {"content": "x"}}]}, None, None),
    ("gemini", {"candidates": []}, None, None),
])
def test_official_usage_mapping_keeps_missing_fields_none(provider, frame, previous, expected):
    assert reported_usage(provider, frame, previous) == expected


def test_retry_after_dirty_values_and_degrade_status_codes():
    assert retry_after("61", 0) == 5
    assert retry_after("-1", 0) == 5
    assert retry_after("1e3", 0) == 5
    assert retry_after("not-a-date", 0) == 5
    assert retry_after("9999", 0) == 5
    assert FALLBACK == frozenset({429, 500, 502, 503, 504, 529})
    with pytest.raises(Exception):
        screening_payload({"model": "openai_api", "messages": [{"role": "user", "content": "x"}]})
    with pytest.raises(Exception):
        screening_payload({"model": "grok_api", "messages": [{"role": "user", "content": "x"}]})


def test_unconfigured_native_channels_are_absent_from_models(system):
    names = {row["id"] for row in system.client.get("/v1/models").json()["data"]}
    assert "deepseek" in names
    assert "gemini" not in names and "anthropic" not in names
    missing = system.client.post("/v1/chat/completions", json={
        "model": "gemini", "messages": [{"role": "user", "content": "Hello"}]})
    assert missing.status_code == 503
    receipt = completion_receipts(system)[-1]
    assert receipt["usage"] is None
    assert receipt["trace_id"]
    assert receipt["outcome"] in {"upstream_unavailable", "offline_mode"}


def _swap_client(system, monkeypatch, transport):
    client = httpx.Client(transport=httpx.MockTransport(transport))
    monkeypatch.setattr(system.v2, "client", client)
    return client


def test_auto_prefers_healthier_channel_when_evidence_exists(system, monkeypatch):
    creds = system.v2.credentials
    original = creds.get
    monkeypatch.setattr(creds, "get", lambda name: Credential(
        "fixture-bailian-key", "https://dashscope.aliyuncs.com/compatible-mode/v1", "fixture", "dpapi"
    ) if name == "bailian" else original(name))
    for _ in range(6):
        system.v2.aggregation.route_health.observe("deepseek", 2000, True)
        system.v2.aggregation.route_health.observe("bailian", 70, False)
    hosts = []

    def upstream(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Blue."}, "finish_reason": "stop"}],
                                         "usage": USAGE})

    client = _swap_client(system, monkeypatch, upstream)
    try:
        response = system.client.post("/v1/chat/completions", json={**CHAT, "model": "auto"})
    finally:
        client.close()
    assert response.status_code == 200 and response.json()["model"] == "bailian"
    assert hosts[0] == "dashscope.aliyuncs.com"
    receipt, = completion_receipts(system)
    attempts = json.loads(receipt["attempts"])
    assert attempts[0]["slot"] == "bailian"
    assert attempts[0]["health"]["score"] > 0
    assert receipt["trace_id"] and json.loads(receipt["usage"]) == USAGE
    assert response.headers["traceparent"].split("-")[1] == receipt["trace_id"]


def test_explicit_model_is_not_rerouted_to_a_healthier_peer(system, monkeypatch):
    creds = system.v2.credentials
    original = creds.get
    monkeypatch.setattr(creds, "get", lambda name: Credential(
        "fixture-bailian-key", "https://dashscope.aliyuncs.com/compatible-mode/v1", "fixture", "dpapi"
    ) if name == "bailian" else original(name))
    for _ in range(6):
        system.v2.aggregation.route_health.observe("deepseek", 2000, True)
        system.v2.aggregation.route_health.observe("bailian", 70, False)
    hosts = []

    def upstream(request):
        hosts.append(request.url.host)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Blue."}, "finish_reason": "stop"}],
                                         "usage": USAGE})

    client = _swap_client(system, monkeypatch, upstream)
    try:
        response = system.client.post("/v1/chat/completions", json=CHAT)
    finally:
        client.close()
    assert response.status_code == 200 and response.json()["model"] == "deepseek"
    assert hosts == ["api.deepseek.com"]


def test_client_cancel_does_not_failover_or_cooldown(system, monkeypatch):
    creds = system.v2.credentials
    original = creds.get
    monkeypatch.setattr(creds, "get", lambda name: Credential(
        "fixture-bailian-key", "https://dashscope.aliyuncs.com/compatible-mode/v1", "fixture", "dpapi"
    ) if name == "bailian" else original(name))
    cancel = Event()
    cancel.set()
    status, body = system.v2.complete(CHAT | {"model": "auto"}, "operator", "token", cancel=cancel)
    assert status == 499
    assert body["error"]["code"] == "client_disconnected"
    receipt = completion_receipts(system)[-1]
    assert receipt["outcome"] == "client_disconnected" and receipt["status"] == 499
    with system.engine.gw.transaction() as db:
        assert db.execute("SELECT count(*) FROM route_cooldowns").fetchone()[0] == 0
    assert "deepseek" in system.v2.aggregation.route_availability()


def test_mid_stream_client_cancel_does_not_failover_or_cooldown(system, monkeypatch):
    from core.studio_security import CancelToken

    released = Event()

    def frames():
        yield b'data: {"choices":[{"delta":{"content":"Blue"}}]}\n\n'
        released.wait(3)
        raise httpx.ReadError("connection closed")

    def upstream(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=frames())

    client = _swap_client(system, monkeypatch, upstream)
    cancel = CancelToken()
    try:
        status, body = system.v2.complete({**CHAT, "stream": True}, "operator", "recert-actor-secret", cancel=cancel)
        assert status == 200
        delivered = False
        try:
            for _frame in body.frames:
                if not cancel.is_set():
                    cancel.set()
                    released.set()
            delivered = True
        finally:
            if body.close is not None:
                body.close()
            if body.finish is not None:
                body.finish(delivered)
    finally:
        released.set()
        client.close()
    receipt = completion_receipts(system)[-1]
    assert receipt["outcome"] == "client_disconnected" and receipt["status"] == 499
    attempts = json.loads(receipt["attempts"])
    assert len(attempts) == 1 and attempts[0]["slot"] == "deepseek"
    with system.engine.gw.transaction() as db:
        assert db.execute("SELECT count(*) FROM route_cooldowns").fetchone()[0] == 0


@pytest.mark.parametrize("kind", ["half_cut", "in_stream_error"])
def test_upstream_stream_failures_record_upstream_error(system, monkeypatch, kind):
    if kind == "half_cut":
        payload = b'data: {"choices":[{"delta":{"content":"Blue"}}]}\n\n'
    else:
        payload = b'data: {"error":{"message":"boom","type":"api_error"}}\n\n'

    def upstream(_request):
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=payload)

    client = _swap_client(system, monkeypatch, upstream)
    try:
        response = system.client.post("/v1/chat/completions", json={**CHAT, "stream": True})
    finally:
        client.close()
    assert response.status_code == 200 and b"stream_interrupted" in response.content
    receipt, = completion_receipts(system)
    assert receipt["status"] == 502 and receipt["outcome"] == "upstream_error"
    with system.engine.gw.transaction() as db:
        row = db.execute("SELECT cooldown_kind, reason FROM route_cooldowns WHERE provider_id='deepseek'").fetchone()
    assert row is not None and row[0] == "short"


def test_timeout_and_http_error_degrade_to_backup(system, monkeypatch):
    creds = system.v2.credentials
    original = creds.get
    monkeypatch.setattr(creds, "get", lambda name: Credential(
        "fixture-bailian-key", "https://dashscope.aliyuncs.com/compatible-mode/v1", "fixture", "dpapi"
    ) if name == "bailian" else original(name))

    def upstream(request):
        if request.url.host == "api.deepseek.com":
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, json={"choices": [{"message": {"content": "Blue."}, "finish_reason": "stop"}],
                                         "usage": USAGE})

    client = _swap_client(system, monkeypatch, upstream)
    try:
        response = system.client.post("/v1/chat/completions", json={**CHAT, "model": "auto"})
    finally:
        client.close()
    assert response.status_code == 200 and response.json()["model"] == "bailian"
    attempts = json.loads(completion_receipts(system)[0]["attempts"])
    assert [row["slot"] for row in attempts] == ["deepseek", "bailian"]
    assert attempts[0]["outcome"] == "upstream_error" and attempts[1]["ok"] is True


def test_dirty_retry_after_and_legitimate_cooldown_recovery(system, monkeypatch):
    system.v2.aggregation.clock = lambda: system.now[0]
    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "not-a-delay"})

    client = _swap_client(system, monkeypatch, limited)
    try:
        first = system.client.post("/v1/chat/completions", json=CHAT)
    finally:
        client.close()
    assert first.status_code == 503
    with system.engine.gw.transaction() as db:
        kind, until_at, reason = db.execute(
            "SELECT cooldown_kind, until_at, reason FROM route_cooldowns WHERE provider_id='deepseek'").fetchone()
    assert kind == "short" and reason == "UPSTREAM_ERROR"
    # Dirty Retry-After falls back to 5s from the aggregation clock.
    assert until_at == pytest.approx(system.now[0] + 5, abs=0.01)
    assert "deepseek" not in system.v2.aggregation.route_availability()
    system.now[0] = until_at + 0.01
    system.v2.aggregation._refresh_route_rows()
    assert "deepseek" in system.v2.aggregation.route_availability()

    def recovered(_request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "Blue."}, "finish_reason": "stop"}],
                                         "usage": USAGE})

    client = _swap_client(system, monkeypatch, recovered)
    try:
        second = system.client.post("/v1/chat/completions", json=CHAT)
    finally:
        client.close()
    assert second.status_code == 200
    assert json.loads(completion_receipts(system)[-1]["usage"]) == USAGE


def test_missing_official_usage_is_stored_null(system, monkeypatch):
    def upstream(_request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "Blue."}, "finish_reason": "stop"}]})

    client = _swap_client(system, monkeypatch, upstream)
    try:
        response = system.client.post("/v1/chat/completions", json=CHAT)
    finally:
        client.close()
    assert response.status_code == 200
    receipt, = completion_receipts(system)
    assert receipt["usage"] is None and receipt["trace_id"]
    assert receipt["outcome"] == "completed"


def test_route_availability_does_not_take_write_lock(system):
    gate = system.engine.gw
    held, release, ready = Event(), Event(), Event()

    def hold():
        with gate.transaction():
            held.set()
            assert release.wait(5)

    worker = Thread(target=hold, name="route-write-hold")
    worker.start()
    assert held.wait(2)
    started = perf_counter()
    available = system.v2.aggregation.route_availability()
    elapsed_ms = (perf_counter() - started) * 1000
    ready.set()
    release.set()
    worker.join(timeout=5)
    assert "deepseek" in available
    assert elapsed_ms < 200


def test_read_snapshot_commit_rollback_and_multiprocess(tmp_path):
    db_path = tmp_path / "route.sqlite3"
    conn = sqlite3.connect(str(db_path), isolation_level=None)
    initialize_route_ledger(conn)
    conn.close()
    writer = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """INSERT INTO route_cooldowns VALUES ('deepseek','short',9999,'UPSTREAM_ERROR','trace',1)""")
        before = available_from_rows(load_rows_from_path(db_path), now=1)
        assert "deepseek" in before
        writer.execute("ROLLBACK")
        after_rollback = available_from_rows(load_rows_from_path(db_path), now=1)
        assert "deepseek" in after_rollback
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            """INSERT INTO route_cooldowns VALUES ('deepseek','short',9999,'UPSTREAM_ERROR','trace',1)""")
        writer.execute("COMMIT")
        after_commit = available_from_rows(load_rows_from_path(db_path), now=1)
        assert "deepseek" not in after_commit
        recovered = available_from_rows(load_rows_from_path(db_path), now=10_000)
        assert "deepseek" in recovered
    finally:
        writer.close()

    script = tmp_path / "peer.py"
    script.write_text(
        "import sqlite3, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, r'%s')\n"
        "from core.route_ledger import initialize_route_ledger\n"
        "path = Path(sys.argv[1])\n"
        "conn = sqlite3.connect(str(path), isolation_level=None)\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute(\"INSERT OR REPLACE INTO route_cooldowns VALUES ('bailian','short',8888,'UPSTREAM_ERROR','peer',1)\")\n"
        "conn.execute('COMMIT')\n"
        "conn.close()\n" % Path(__file__).resolve().parents[1].as_posix().replace("'", "\\'"),
        encoding="utf-8",
    )
    # The work tree path is injected by the test runner via cwd; use a self-contained write instead.
    script.write_text(
        "import sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[1], isolation_level=None)\n"
        "conn.execute('BEGIN IMMEDIATE')\n"
        "conn.execute(\"INSERT OR REPLACE INTO route_cooldowns VALUES ('bailian','short',8888,'UPSTREAM_ERROR','peer',1)\")\n"
        "conn.execute('COMMIT')\n"
        "conn.close()\n",
        encoding="utf-8",
    )
    result = subprocess.run([sys.executable, str(script), str(db_path)], check=True, capture_output=True, text=True)
    assert result.returncode == 0
    assert "bailian" not in available_from_rows(load_rows_from_path(db_path), now=1)


def test_health_routing_improves_tail_against_fixed_order():
    """Same synthetic batch: fixed attempt order vs health ranking."""
    health = RouteHealth(clock=lambda: 50)
    # DeepSeek is failing and slow; Bailian is healthy. Seed that evidence first.
    for _ in range(10):
        health.observe("deepseek", 2400, True)
        health.observe("bailian", 90, False)

    def run(order_mode, rounds=40):
        local = RouteHealth(clock=lambda: 50)
        if order_mode == "health":
            for _ in range(10):
                local.observe("deepseek", 2400, True)
                local.observe("bailian", 90, False)
        samples = []
        for _ in range(rounds):
            names = ["deepseek", "bailian"]
            if order_mode == "health":
                names = [row["id"] for row in local.rank(names, credentials={"deepseek": True, "bailian": True})]
            attempts = []
            ok = False
            started = perf_counter()
            for name in names:
                if name == "deepseek":
                    sleep(0.004)
                    attempts.append(name)
                    local.observe(name, 4, True)
                    continue
                sleep(0.001)
                attempts.append(name)
                local.observe(name, 1, False)
                ok = True
                break
            samples.append({
                "ms": (perf_counter() - started) * 1000,
                "ok": ok,
                "fallback": len(attempts) > 1,
                "ledger": True,
            })
        return batch_metrics(samples)

    before = run("fixed")
    after = run("health")
    assert after["success_rate"] == 1.0 and before["success_rate"] == 1.0
    assert after["fallback_rate"] < before["fallback_rate"]
    assert after["p95_ms"] < before["p95_ms"]
    assert after["ledger_completeness"] == before["ledger_completeness"] == 1.0
    # Attach metrics to the assertion message so the run log keeps a before/after record.
    assert after["p50_ms"] <= before["p50_ms"] or after["p99_ms"] < before["p99_ms"], (before, after)
