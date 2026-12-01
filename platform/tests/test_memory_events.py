import json

import pytest
from fastapi.testclient import TestClient

from orchestrator.cli import main
from orchestrator.core.event_bus import EventBus
from orchestrator.governance_db import GovernanceDatabase
from orchestrator.memory.approval_queue import MemoryStore
from orchestrator.state.event_store import EventStore
from services.devpulse.app.config import Settings
from services.devpulse.app.main import create_app


def test_memory_lifecycle_emits_allowlisted_outcomes(tmp_path, monkeypatch):
    rows = []
    store = MemoryStore(tmp_path, GovernanceDatabase(tmp_path / "memory.db"), bus=EventBus(rows.append))
    sample = "PRIVATE_MEMORY_CONTENT"
    proposal = store.propose("MEMORY.md", sample, tags="PRIVATE_TAG",
                             reason="PRIVATE_REASON", source_event_id="PRIVATE_SOURCE")
    entry = store.add("KEY.md", sample, local_only=True)
    store.context("PRIVATE_QUERY")
    store.files()
    store.proposals()
    store.decide(proposal["id"], "approve")
    reject = store.propose("MEMORY.md", sample)
    store.decide(reject["id"], "reject")
    store.archive("KEY.md", entry["id"])
    store.save("AGENTS.md", "")

    def unavailable(*_):
        raise OSError("PRIVATE_EXCEPTION")

    monkeypatch.setattr(store, "_index", unavailable)
    with pytest.raises(OSError, match="PRIVATE_EXCEPTION"):
        store.add("KEY.md", "PRIVATE_WRITE")
    with pytest.raises(LookupError):
        store.decide(999, "reject")

    assert [(row.action, row.status) for row in rows] == [
        ("memory-propose", "PASS"), ("memory-add", "PASS"), ("memory-context", "PASS"),
        ("memory-files", "PASS"), ("memory-proposals", "PASS"), ("memory-approve", "PASS"),
        ("memory-propose", "PASS"), ("memory-reject", "PASS"), ("memory-archive", "PASS"),
        ("memory-save", "PASS"), ("memory-add", "FAIL"), ("memory-decide", "FAIL"),
    ]
    assert len({row.run_id for row in rows}) == len(rows)
    assert all(row.event_type == row.worker == "memory" and not row.payload for row in rows)
    assert "PRIVATE_" not in repr(rows)


def test_cli_and_devpulse_persist_memory_events_without_snapshotting(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("JJH_MEMORY_DB", raising=False)
    monkeypatch.delenv("DEVPULSE_URL", raising=False)
    (tmp_path / "HANDOFF.md").write_text("PRIVATE_HANDOFF", encoding="utf-8")
    assert main(["mem", "--repo", str(tmp_path), "--offline", "add", "--file", "MEMORY.md",
                 "--text", "PRIVATE_CLI", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["content"] == "PRIVATE_CLI"
    config = Settings(_env_file=None, api_key="test-memory-key", ip_hash_salt="test-memory-salt",
                      data_dir=tmp_path / "pulse", memory_root=tmp_path)
    with TestClient(create_app(config, schedule=False)) as client:
        headers = {"X-API-Key": "test-memory-key"}
        assert client.post("/api/memory/context", headers=headers, json={"task": "PRIVATE_WEB"}).is_success
        assert client.post("/api/memory/files/save", headers=headers,
                           json={"target_file": "KEY.md", "text": "PRIVATE_BAD_FORMAT"}).status_code == 422
    rows = EventStore(tmp_path).timeline(timeline_id="platform-memory")
    assert [(row["action"], row["verdict"]) for row in rows] == [
        ("memory-add", "PASS"), ("memory-context", "PASS"), ("memory-save", "FAIL"),
    ]
    assert all(not row["handoff_snapshot_path"] for row in rows)
    for relative in ("logs/events.jsonl", "logs/run_ledger.log"):
        assert "PRIVATE_" not in (tmp_path / relative).read_text(encoding="utf-8")
