import json
import socket
from contextlib import contextmanager
from threading import Barrier, Thread
from time import monotonic, sleep
from unittest.mock import Mock

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from shipgate.core import memory as shipgate_memory

from orchestrator.cli import main
from orchestrator.integrations.delivery import Delivery
from orchestrator.integrations.devpulse_client import DevPulseClient
from orchestrator.integrations.mobile_fix_parser import SCORES
from orchestrator.memory.hierarchical_store import parse_memory_file
from orchestrator.memory.lifecycle import MemoryGateway
from orchestrator.swarm.reviewer_swarm import ROLES, reviewer_swarm
from orchestrator.swarm.topology import Run
from services.devpulse.app.config import Settings
from services.devpulse.app.main import create_app

KEY = {"X-API-Key": "m7-test-key"}
PROPOSALS = "/api/memory/proposals"
FILES = "/api/memory/files"
TREE = "/api/topology/tree"


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch):
    for name in ("DEVPULSE_URL", "DEVPULSE_API_KEY", "JJH_MEMORY_REVIEW_WEBHOOK_URL",
                 "JJH_SWARM_REVIEW_COMMAND", "JJH_VISUAL_REVIEW_WEBHOOK_URL", "JJH_MEMORY_DB"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(api_key=KEY["X-API-Key"], ip_hash_salt="fixture-salt", _env_file=None,
                               data_dir=tmp_path / "data", memory_root=tmp_path), schedule=False)


@pytest.fixture
def client(app):
    with TestClient(app) as client:
        yield client


@contextmanager
def live(app):
    with socket.socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        endpoint.listen(128)
        base = f"http://127.0.0.1:{endpoint.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="error", timeout_graceful_shutdown=2))
        worker = Thread(target=server.run, kwargs={"sockets": [endpoint]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 8
            while not server.started and worker.is_alive() and monotonic() < deadline:
                sleep(.025)
            assert server.started
            yield base
        finally:
            server.should_exit = True
            worker.join(timeout=8)
            assert not worker.is_alive()


def post(client, path, **payload):
    response = client.post(path, json=payload, headers=KEY)
    assert response.status_code == 200, response.text
    return response.json()


def test_memory_context_filters_all_private_and_archived_layers(tmp_path):
    gateway = MemoryGateway(tmp_path, DevPulseClient("", root=tmp_path))
    store = gateway.local()
    for name in ("KEY.md", "AGENTS.md", "USER.md", "MEMORY.md"):
        store.add(name, f"mobile matching global {name}")
        store.add(name, f"mobile literal-private-{name}", local_only=True)
        archived = store.add(name, f"mobile old-archived-{name}")
        store.archive(name, archived["id"])
    for index in range(4):
        store.add("MEMORY.md", f"mobile extra rank record {index}")
    handoff = tmp_path / "HANDOFF.md"
    handoff.write_text("Operator notes\n", encoding="utf-8")
    gateway.before_task("mobile matching", handoff)
    text = handoff.read_text(encoding="utf-8")
    assert all(f"global {name}" in text for name in ("AGENTS.md", "KEY.md", "USER.md", "MEMORY.md"))
    assert "literal-private" not in text and "old-archived" not in text
    assert len(store.context("mobile matching")["MEMORY.md"]) == 3
    shipgate_memory.add(store.path("KEY.md"), store.db.path)
    with pytest.raises(ValueError, match="Archived memory"):
        shipgate_memory.add(store.directory / "MEMORY-archive.md", store.db.path)
    rows = shipgate_memory.recall("literal-private", 30, store.db.path)["results"]
    assert all("literal-private" not in row["content"] for row in rows)
    gateway.before_task("database indexing", handoff)
    assert "Operator notes" in handoff.read_text(encoding="utf-8")
    assert "global USER.md" not in handoff.read_text(encoding="utf-8")


def test_invalid_raw_write_reports_exact_line_and_preserves_bytes(client, tmp_path):
    post(client, "/api/memory/entries", target_file="KEY.md", content="stable")
    path = tmp_path / "memories" / "KEY.md"
    original = path.read_bytes()
    for invalid, line in [
        ("\ncorrupt", 2),
        ("\n§ id:foo | ts:2026-11-24 14:30:00 | scope:global | tags:ui §\nmissing end", 2),
        ("§ id:foo | ts:2026-15-24 14:30:00 | scope:global | tags:ui §\nbody\n§ end §", 1),
    ]:
        reply = client.post(FILES + "/save", json={"target_file": "KEY.md", "text": invalid}, headers=KEY)
        assert reply.status_code == 422 and f"Line {line}:" in reply.json()["detail"]
        assert path.read_bytes() == original
    assert client.get(FILES).status_code == 401


def test_proposal_approve_retarget_archive_and_recall(client, tmp_path):
    text = "quokka_layout_resilience"
    data = {"target_file": "KEY.md", "content": text, "source_event_id": "fixture:1", "tags": "ui"}
    assert client.post(PROPOSALS, json=data).status_code == 401
    proposal = post(client, PROPOSALS, **data)
    assert proposal["id"] == post(client, PROPOSALS, **data)["id"]
    assert client.get(PROPOSALS, headers=KEY).json()["unread_count"] == 1
    memory = tmp_path / "memories"
    db = tmp_path / "data" / "devpulse.db"
    assert not (memory / "MEMORY.md").exists() and not (memory / "KEY.md").exists()
    assert shipgate_memory.recall(text, 3, db)["results"] == []
    decision = post(client, f"{PROPOSALS}/{proposal['id']}/decide", action="approve", target_file="MEMORY.md")
    assert decision["status"] == "approved" and not (memory / "KEY.md").exists()
    entry, = parse_memory_file(memory / "MEMORY.md")
    assert entry["content"] == text
    assert text in shipgate_memory.recall(text, 3, db)["results"][0]["content"]
    assert client.post(f"{PROPOSALS}/{proposal['id']}/decide", json={"action": "approve"},
                       headers=KEY).status_code == 422
    post(client, "/api/memory/archive", target_file="MEMORY.md", id=entry["id"])
    assert parse_memory_file(memory / "MEMORY.md") == []
    assert parse_memory_file(memory / "MEMORY-archive.md")[0]["id"] == entry["id"]
    assert shipgate_memory.recall(text, 3, db)["results"] == []
    assert client.get(PROPOSALS, params={"status": "archived"}, headers=KEY).json()["proposals"][0]["id"] == proposal["id"]


def test_index_failure_rolls_back_formal_memory_and_decision(tmp_path, monkeypatch):
    store = MemoryGateway(tmp_path, DevPulseClient("", root=tmp_path)).local()
    store.add("KEY.md", "known existing memory")
    proposal = store.propose("KEY.md", "candidate memory")
    original = store.path("KEY.md").read_bytes()

    def break_index(*args):
        raise OSError("simulated write failure")

    monkeypatch.setattr(store, "_index", break_index)
    with pytest.raises(OSError, match="simulated"):
        store.decide(proposal["id"], "approve")
    assert store.path("KEY.md").read_bytes() == original
    assert store.proposals("pending")["proposals"][0]["id"] == proposal["id"]


def test_delivery_repair_submits_proposal_and_mobile_rejects(tmp_path, monkeypatch):
    pulse = DevPulseClient("", root=tmp_path)
    monkeypatch.setattr(pulse, "visual_diff", Mock(return_value=None))
    gateway = MemoryGateway(tmp_path, pulse)

    def verdict(value):
        return json.dumps({"verdict": value, "scores": dict.fromkeys(SCORES, 4), "issues": []})

    judge = Mock(side_effect=[verdict("FAIL"), verdict("PASS")])
    bridge = Mock()
    bridge.pre_audit.return_value = None
    delivery = Delivery(tmp_path, bridge, pulse, judge, governance=gateway)
    delivery.start("layout reform")
    for value in ("FAIL", "PASS"):
        assert delivery.audit("http://127.0.0.1:1", "desktop", "mobile", "old")["verdict"] == value
    assert not (tmp_path / "memories" / "MEMORY.md").exists()
    bridge.on_fix_resolved.assert_not_called()
    proposal, = gateway.local().proposals()["proposals"]
    assert "layout reform" in proposal["content"]
    assert delivery.mobile(f"/mem-no {proposal['id']}")["status"] == "rejected"
    tree = pulse.read_topology()
    assert tree["roots"][0]["children"][0]["children"][0]["status"] == "waiting"


def test_swarm_runs_five_in_parallel_and_wakes_only_target(app, tmp_path):
    barrier = Barrier(5)
    calls = []

    def review(role, root, preview):
        calls.append(role)
        if len(calls) <= 5:
            barrier.wait(8)
        status = "waiting" if role == "child_3" and calls.count(role) == 1 else "done"
        return {"status": status, "message": role}

    with live(app) as url, httpx.Client(base_url=url, headers=KEY, trust_env=False) as http:
        pulse = DevPulseClient(url, KEY["X-API-Key"], tmp_path)
        report = reviewer_swarm(tmp_path, pulse, executor=review)
        assert report["status"] == "waiting"
        run_id = report["run_id"]
        post(http, f"/api/topology/node/{run_id}-child_3/wake")
        report = reviewer_swarm(tmp_path, pulse, executor=review, run_id=run_id)
        tree = http.get(TREE).json()
    root, = tree["roots"]
    workflow, = root["children"]
    assert len(workflow["children"]) == 5 and workflow["progress_text"] == "5/5 成员"
    assert {node["parent_id"] for node in workflow["children"]} == {workflow["node_id"]}
    assert len(tree["events"]) == 7
    assert calls.count("child_3") == 2 and all(calls.count(role) == 1 for role in ROLES if role != "child_3")
    archive = tmp_path / "history" / "swarm" / run_id / "review_report.json"
    assert json.loads(archive.read_text(encoding="utf-8")) == report
    assert report["status"] == "done"


def test_sse_initial_snapshot_update_and_wake_consumption(app, tmp_path):
    with live(app) as url, httpx.Client(base_url=url, headers=KEY, trust_env=False, timeout=5) as http:
        pulse = DevPulseClient(url, KEY["X-API-Key"], tmp_path)
        run = Run(pulse, "workflow", {"lane": "waiting lane"})
        run.start()
        run.leaf("lane", "paused")
        other = Run(pulse, "other workflow", {"other": "separate lane"})
        other.start()
        other.leaf("other", "failed")
        with http.stream("GET", "/api/topology/stream", params={"run_id": run.id}) as stream:
            assert stream.headers["content-type"].startswith("text/event-stream")
            lines = stream.iter_lines()
            assert next(lines) == "event: topology"
            first = json.loads(next(lines).removeprefix("data: "))
            assert first["run_id"] == run.id and first["counts"]["paused"] == 1
            assert next(lines) == ""
            post(http, f"/api/topology/node/{run.node_id('lane')}/wake")
            assert next(lines) == "event: topology"
            second = json.loads(next(lines).removeprefix("data: "))
            assert any(event["wake_requested"] == 1 for event in second["events"])
        post(http, f"/api/topology/node/{other.node_id('other')}/wake")
        assert pulse.poll_wake_signals(run.id) == [run.node_id("lane")]
        assert pulse.poll_wake_signals(run.id) == []
        assert pulse.poll_wake_signals(other.id) == [other.node_id("other")]
        response = http.post("/api/topology/node/upsert", json={
            "node_id": "orphan", "run_id": run.id, "parent_id": other.workflow,
            "name": "orphan", "node_type": "tool",
        })
        assert response.status_code == 422


def test_dead_port_offline_run_and_cli(tmp_path, monkeypatch, capsys):
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{port.getsockname()[1]}"
        monkeypatch.setenv("DEVPULSE_URL", url)
        pulse = DevPulseClient(url, root=tmp_path)
        run = Run(pulse, "local review", {"lane": "local lane"})
        run.start()
        run.leaf("lane", "waiting")
        pulse._topology().wake(run.node_id("lane"))
        assert pulse.poll_wake_signals(run.id) == [run.node_id("lane")]
        assert main(["topology", "--repo", str(tmp_path), "show"]) == 0
        assert "local lane" in capsys.readouterr().out
    assert main(["mem", "--repo", str(tmp_path), "--offline", "add", "--file", "KEY.md",
                 "--text", "private fixture", "--local-only", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["scope"] == "local_only"


def test_hud_real_browser_sse_memory_keyboard_and_replay(app, tmp_path):
    with live(app) as url, httpx.Client(base_url=url, headers=KEY, trust_env=False) as http:
        html = http.get("/dashboard")
        assert html.status_code == 200
        for label in ("Ctrl+K", "记忆中枢", "topology-canvas", "tmux", "重放轨迹"):
            assert label in html.text
        pulse = DevPulseClient(url, KEY["X-API-Key"], tmp_path)
        run = Run(pulse, "HUD 测试运行", {"lane": "测试节点"})
        run.start()
        run.leaf("lane", "waiting")
        proposal = post(http, PROPOSALS, target_file="KEY.md", content="HUD proposal fixture")
        with sync_playwright() as playwright, playwright.chromium.launch() as browser:
            page = browser.new_page()
            page.set_default_timeout(8000)
            failures = []
            page.on("pageerror", lambda error: failures.append(str(error)))
            page.goto(url + "/dashboard")
            page.get_by_text("SSE:LIVE", exact=True).wait_for()
            page.keyboard.press("Control+k")
            page.locator("#command-search").fill("memory")
            page.locator("#command-search").press("Enter")
            page.locator("#api-key").fill(KEY["X-API-Key"])
            page.get_by_role("button", name="连接", exact=True).click()
            page.get_by_text("HUD proposal fixture", exact=True).wait_for()
            page.get_by_role("button", name="批准落库", exact=True).click()
            page.get_by_text("记忆操作已完成", exact=True).wait_for()
            assert http.get(PROPOSALS, params={"status": "approved"}).json()["proposals"][0]["id"] == proposal["id"]
            page.get_by_role("button", name="实时拓扑编队", exact=True).click()
            page.get_by_role("button", name="测试节点 waiting").click()
            page.get_by_role("button", name="唤醒 / 重试").click()
            page.get_by_text("已请求唤醒 " + run.node_id("lane"), exact=True).wait_for()
            assert pulse.poll_wake_signals(run.id) == [run.node_id("lane")]
            page.locator("#detail-close").click()
            page.get_by_role("button", name="▶ 重放轨迹").click()
            page.wait_for_function("document.querySelector('#replay-clock').textContent.startsWith('+')")
            page.locator("#crt-toggle").click()
            assert page.locator("body").evaluate("body => body.classList.contains('crt')")
            assert failures == []
            fallback = browser.new_page()
            fallback.route("**/api/topology/stream?*", lambda route: route.abort())
            fallback.goto(url + "/dashboard")
            fallback.get_by_text("POLL:2S", exact=True).wait_for()
            fallback.get_by_role("button", name="实时拓扑编队", exact=True).click()
            fallback.get_by_role("button", name="测试节点 waiting").wait_for()
