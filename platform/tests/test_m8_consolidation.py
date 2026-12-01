"""M8 acceptance tests in temporary workspaces and on ephemeral loopback ports."""

import asyncio
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from time import monotonic, sleep, time
from unittest.mock import Mock

import httpx
import pytest

from orchestrator.cli import main
from orchestrator.config import load_config
from orchestrator.core.browser_pool import BrowserPool
from orchestrator.core.event_bus import (
    DevPulseSubscriber, EventBus, EventStoreSubscriber, LedgerFileSubscriber,
    MemoryProposalSubscriber, PlatformEvent,
)
from orchestrator.core.runtime import PlatformRuntime, shutdown_signals
from orchestrator.integrations.devpulse_client import DevPulseClient
from orchestrator.integrations.shipgate_bridge import ShipGateBridge
from orchestrator.memory.hierarchical_store import make_entry, render_entry
from orchestrator.memory.lifecycle import MemoryGateway
from orchestrator.state.event_store import EventStore, git
from services.devpulse.app.routers.ledger import parse_line


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch):
    for key in ("DEVPULSE_API_KEY", "API_KEY", "IP_HASH_SALT", "DEVPULSE_URL", "DEVPULSE_DATA",
                "JJH_MEMORY_DB", "DEVPULSE_PORT", "DEVPULSE_ENABLED", "MONITOR_URL", "WEBHOOK_URL",
                "JJH_VISUAL_REVIEW_WEBHOOK_URL", "JJH_MEMORY_REVIEW_WEBHOOK_URL", "KEEP_RUNS"):
        monkeypatch.delenv(key, raising=False)


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    return path


def age(path, days=3):
    timestamp = time() - days * 86400
    os.utime(path, (timestamp, timestamp))


def database(path, wal=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        if wal:
            db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE keep (value TEXT)")
        db.execute("INSERT INTO keep VALUES ('preserve')")
        db.commit()
    return path


def json_output(capsys):
    return json.loads(capsys.readouterr().out)


def test_event_fanout_is_immutable_and_isolates_a_broken_subscriber(tmp_path, caplog):
    pulse = DevPulseClient("", root=tmp_path)
    pulse.queue_event = Mock(side_effect=RuntimeError("out of service"))
    gateway = MemoryGateway(tmp_path, pulse, offline=True)
    bus = EventBus(EventStoreSubscriber(tmp_path), DevPulseSubscriber(pulse),
                   LedgerFileSubscriber(tmp_path), MemoryProposalSubscriber(gateway.on_fix_resolved))
    payload = {"previous_status": "FAIL", "repair": {"task_id": "delivery-1", "round": 2,
               "task": "修复导航", "problem": "overflow", "resolution": "wrap"}}
    event = PlatformEvent("delivery", "delivery-1", worker="test", action="audit",
                          status="PASS", payload=payload)
    payload["repair"]["problem"] = "mutated"
    with pytest.raises(TypeError):
        event.payload["repair"]["problem"] = "mutable"
    result = bus.emit(event)
    pulse.queue_event.assert_called_once()
    [row] = EventStore(tmp_path).timeline()
    mirror, memory_mirror = (tmp_path / "logs/events.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(mirror) == row
    [memory_row] = EventStore(tmp_path).timeline(timeline_id="platform-memory")
    assert json.loads(memory_mirror) == memory_row
    assert memory_row["action"] == "memory-propose"
    assert row["event_id"] == result["EventStoreSubscriber"]["event_id"]
    assert row["metadata_json"]["run_id"] == "delivery-1"
    assert row["created_at"] == event.timestamp.isoformat(timespec="microseconds")
    ledger = (tmp_path / "logs/run_ledger.log").read_text(encoding="utf-8").splitlines()
    assert [parse_line(line)[1:3] for line in ledger] == [("test", "audit"), ("memory", "memory-propose")]
    [proposal] = gateway.local().proposals()["proposals"]
    assert proposal["status"] == "pending" and "overflow" in proposal["content"]
    assert any(getattr(item, "subscriber", None) == "DevPulseSubscriber" and
               item.error_type == "RuntimeError" for item in caplog.records)


def test_shipgate_direct_and_command_json_have_the_same_contract(tmp_path, monkeypatch):
    fault = write(tmp_path / "sample.txt",
                  'fixture_value="2DBuFs8axJpw_N4r-7Gzg1ZBwMrdILjoXATUi5sHeRm1UQyvsYpL0KtkcOz6F3"\n')
    command = [sys.executable, "-m", "shipgate.cli", "scan", str(tmp_path), "--json"]
    cli = subprocess.run(command, cwd=tmp_path, capture_output=True,
                         encoding="utf-8", errors="replace", timeout=15)
    assert cli.returncode == 1, cli.stderr
    bridge = ShipGateBridge(tmp_path)
    original = subprocess.run

    def no_shipgate_subprocess(argv, **kwargs):
        assert "shipgate" not in " ".join(map(str, argv[:3])).lower()
        return original(argv, **kwargs)

    monkeypatch.setattr(subprocess, "run", no_shipgate_subprocess)
    actual = bridge.invoke("scan", tmp_path)
    assert actual == json.loads(cli.stdout)
    assert actual["status"] == "FAIL" and actual["exit_code"] == 1
    assert [item["file"] for item in actual["details"]["findings"]] == [fault.name]
    assert bridge.invoke("scan", tmp_path / "missing")["status"] == "ERROR"


def test_doctor_diagnoses_and_repairs_only_safe_artifacts(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q")
    write(tmp_path / "platform.yaml", "devpulse_enabled: false\n")
    damaged = write(tmp_path / "memories/KEY.md", "\n§ damaged §\n")
    code = write(tmp_path / "app.py", "preserve = True\n")
    sql = database(tmp_path / "state/events.db", wal=True)
    orphan = tmp_path / ".git/worktrees/orphan"
    write(orphan / "gitdir", (tmp_path / "gone/.git").as_posix() + "\n")
    write(orphan / "HEAD", "ref: refs/heads/missing\n")
    (tmp_path / ".worktrees/leftover").mkdir(parents=True)
    sandbox = tmp_path / "sandbox/drill_stale"
    sample = write(sandbox / "fixture.txt", "synthetic")
    age(sample)
    age(sandbox)
    protected = database(tmp_path / "sandbox/drill_protected/sample.sqlite")
    age(protected)
    age(protected.parent)
    original = {path: path.read_bytes() for path in (damaged, code, sql, protected)}

    start = monotonic()
    assert main(["doctor", "--json"]) == 1
    assert monotonic() - start < 3
    report = json_output(capsys)
    memory = next(item for item in report["checks"] if item.get("path") == "memories/KEY.md")
    assert memory["status"] == "red" and memory["line"] == 2
    assert any(item["check"] == "orphan_worktree" for item in report["checks"])
    assert any(item.get("path") == "sandbox/drill_stale" and item["stale"] for item in report["checks"])
    assert sandbox.exists()
    assert main(["doctor", "--fix", "--json"]) == 1
    report = json_output(capsys)
    assert not orphan.exists() and not sandbox.exists()
    [quarantined] = (tmp_path / "sandbox/.doctor-quarantine").glob("drill_stale-*")
    assert (quarantined / sample.name).read_text(encoding="utf-8") == "synthetic"
    assert (tmp_path / "memories/USER.md").read_bytes() == b""
    assert (tmp_path / ".worktrees/leftover").is_dir()
    assert all(path.read_bytes() == before for path, before in original.items())


def test_doctor_reports_sqlite_writer_lock_without_checkpointing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write(tmp_path / "platform.yaml", "devpulse_enabled: false\n")
    path = database(tmp_path / "state/events.db", wal=True)
    with closing(sqlite3.connect(path)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO keep VALUES ('uncommitted')")
        before = path.read_bytes()
        assert main(["doctor", "--json"]) == 0
        check = next(item for item in json_output(capsys)["checks"] if item.get("path") == "state/events.db")
        assert check["status"] == "yellow" and check["message"] == "SQLITE_BUSY"
        assert path.read_bytes() == before
        writer.rollback()


def test_gc_rollover_and_dry_run_preserve_memory_and_databases(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    git(tmp_path, "init", "-q")
    paths = [write(tmp_path / "history/snapshots" / f"run_{index:02d}.md", "snapshot")
             for index in range(35)]
    for number, path in enumerate(paths):
        os.utime(path, (1_700_000_000 + number, 1_700_000_000 + number))
    for category in ("races", "swarm"):
        for index in range(11):
            entry = write(tmp_path / "history" / category / f"run_{index:02d}" / "report.json", "{}")
            os.utime(entry.parent, (1_700_000_000 + index, 1_700_000_000 + index))
    report = write(tmp_path / "reports/battle_report-old.png", "old")
    age(report)
    recent = write(tmp_path / "reports/battle_report.png", "keep")
    keep = [write(tmp_path / "memories/KEY.md", render_entry(make_entry("durable"))),
            write(tmp_path / "history/lessons.jsonl", "{}\n")]
    keep += [database(tmp_path / name) for name in ("state/events.db", "state/memory.db",
             "history/snapshots/keep.db", "services/devpulse/data/devpulse.db")]
    originals = {path: path.read_bytes() for path in keep}
    assert main(["gc", "--keep-runs", "10", "--dry-run", "--json"]) == 0
    proposed = json_output(capsys)
    assert proposed["dry_run"] and report.exists() and all(path.exists() for path in paths)
    assert main(["gc", "--keep-runs", "10", "--json"]) == 0
    result = json_output(capsys)
    assert result["files"] == proposed["files"]
    assert result["released_bytes"] == proposed["released_bytes"] == 25 * 8 + 2 * 2 + 3
    assert [path for path in paths if path.exists()] == paths[-10:]
    assert all(path.read_bytes() == before for path, before in originals.items())
    assert not report.exists() and recent.exists()


def test_settings_precedence_required_secrets_and_redaction(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write(tmp_path / "platform.yaml", "devpulse_port: 8181\nkeep_runs: 12\n")
    write(tmp_path / ".env", "DEVPULSE_PORT=8282\n")
    assert load_config(tmp_path).devpulse_port == 8282
    monkeypatch.setenv("DEVPULSE_PORT", "8383")
    assert load_config(tmp_path).devpulse_port == 8383
    assert load_config(tmp_path, devpulse_port=8484).devpulse_port == 8484
    assert load_config(tmp_path).keep_runs == 12
    assert main(["up"]) == 1
    assert "Set DEVPULSE_API_KEY" in capsys.readouterr().err
    write(tmp_path / "platform.yaml", "devpulse_api_key: do-not-print\n")
    assert main(["up"]) == 1
    assert "do-not-print" not in capsys.readouterr().err


def test_browser_pool_isolates_parallel_contexts_and_restarts_after_idle():
    pool = BrowserPool(idle_timeout=0.15, max_contexts=2)

    async def inspect(context):
        async with context() as first, context() as second:
            await first.add_cookies([{"name": "session", "value": "private", "url": "http://localhost"}])
            assert len(await first.cookies()) == 1 and await second.cookies() == []
            assert first.browser is second.browser
            return first.browser

    try:
        original = pool.run(inspect)
        deadline = monotonic() + 5
        while original.is_connected() and monotonic() < deadline:
            sleep(0.03)
        assert not original.is_connected()
        assert pool.run(inspect) is not original
    finally:
        pool.close()


def test_up_starts_hud_and_heartbeat_then_releases_port_on_signal(tmp_path, capsys):
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    write(tmp_path / ".env", "DEVPULSE_API_KEY=test-api-key\nIP_HASH_SALT=test-salt\n")
    settings = load_config(tmp_path, devpulse_port=port, heartbeat_interval_sec=0.1)

    async def exercise():
        stop = asyncio.Event()
        runtime = PlatformRuntime(settings)
        with shutdown_signals(stop):
            job = asyncio.create_task(runtime.run(stop))
            try:
                async with httpx.AsyncClient(base_url=settings.local_url, trust_env=False, timeout=1) as client:
                    async with asyncio.timeout(10):
                        while True:
                            try:
                                status = (await client.get("/api/status")).json()
                                ledger = (await client.get("/api/ledger/summary")).json()
                                if status["state"] == "RUNNING" and ledger["nodes"]:
                                    break
                            except httpx.TransportError:
                                await asyncio.sleep(0.05)
                            else:
                                await asyncio.sleep(0.05)
                        hud = await client.get("/dashboard")
                        assert hud.status_code == 200 and "topology-canvas" in hud.text
                signal.raise_signal(signal.SIGINT)
                assert await asyncio.wait_for(job, 12) == 0
            finally:
                stop.set()
                await job

    asyncio.run(exercise())
    assert settings.local_url + "/dashboard" in capsys.readouterr().out
    assert [event["action"] for event in EventStore(tmp_path).timeline()] == ["up", "down"]
    with socket.create_server(("127.0.0.1", port)):
        assert not (tmp_path / "state/events.db-wal").exists()


def test_up_does_not_take_over_an_occupied_port(tmp_path, capsys):
    write(tmp_path / ".env", "DEVPULSE_API_KEY=test-api-key\nIP_HASH_SALT=test-salt\n")
    with socket.create_server(("127.0.0.1", 0)) as occupied:
        port = occupied.getsockname()[1]
        config = load_config(tmp_path, devpulse_port=port)

        async def exercise():
            stop = asyncio.Event()
            runtime = PlatformRuntime(config)
            task = asyncio.create_task(runtime.run(stop))
            while runtime.bus is None and not task.done():
                await asyncio.sleep(0.01)
            stop.set()
            assert await task == 0

        asyncio.run(exercise())
        assert occupied.getsockname()[1] == port
        assert "HUD disabled" in capsys.readouterr().out
        assert not config.path("devpulse_data").exists()
