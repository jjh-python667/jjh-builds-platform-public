import hashlib
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from orchestrator.cli import main
from orchestrator.state.event_store import EventStore, TimeTravelError


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True,
        encoding="utf-8", errors="replace",
    ).stdout.strip()


@pytest.fixture
def history(tmp_path, monkeypatch):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "M3 Test")
    git(tmp_path, "config", "user.email", "m3@example.invalid")
    git(tmp_path, "config", "core.autocrlf", "false")
    monkeypatch.chdir(tmp_path)
    store = EventStore(tmp_path)
    events = []
    for stage, verdict in enumerate(("PASS", "PASS", "FAIL"), 1):
        (tmp_path / ("fault.py" if stage == 3 else "layout.py")).write_text(
            f"stage = {stage}\n", encoding="utf-8",
        )
        store.handoff.write_bytes(f"第 {stage} 棒\r\n".encode("utf-8"))
        git(tmp_path, "add", "--", "HANDOFF.md", "*.py")
        git(tmp_path, "commit", "-m", f"Stage {stage}")
        events.append(store.record_event("CODING", "worker", "handoff", verdict=verdict))
    return store, events


def cli_json(capsys, *args, code=0):
    assert main([*args, "--json"]) == code
    return json.loads(capsys.readouterr().out)


def test_blame_and_timeline_cli(history, capsys):
    store, (first, baseline, failure) = history
    result = cli_json(capsys, "blame", failure["event_id"])
    assert failure["parent_event_id"] == baseline["event_id"]
    assert result["baseline_event_id"] == baseline["event_id"]
    assert result["changed_files"] == ["HANDOFF.md", "fault.py"]
    assert "fault.py" in result["diff_stat"]
    assert "-第 2 棒" in result["handoff_diff"]
    assert "+第 3 棒" in result["handoff_diff"]
    assert cli_json(capsys, "timeline", "--limit", "2") == [baseline, failure]
    assert main(["timeline"]) == 0
    text = capsys.readouterr().out
    assert first["git_commit"][:8] in text and "worker [PASS]" in text
    assert "0.00s CNY 0.0000" in text
    assert store.timeline(limit=1) == [failure]


def test_rewind_preserves_history_and_moves_cursor(history, capsys):
    store, events = history
    rewind = cli_json(capsys, "rewind", events[1]["event_id"])
    assert rewind["state_name"] == "SYSTEM_REWIND"
    assert rewind["parent_event_id"] == events[2]["event_id"]
    assert rewind["metadata_json"]["rewound_to"] == events[1]["event_id"]
    archive = rewind["metadata_json"]["archive_branch"]
    assert archive.startswith("archive/before-rewind-")
    assert git(store.root, "rev-parse", archive) == events[2]["git_commit"]
    assert git(store.root, "rev-parse", "HEAD") == events[1]["git_commit"]
    assert store.handoff.read_bytes() == "第 2 棒\r\n".encode("utf-8")
    assert not (store.root / "fault.py").exists()
    assert store.timeline() == [*events, rewind]
    next_event = store.record_event("CODING", "worker", "continue")
    assert next_event["parent_event_id"] == rewind["event_id"]


def test_fork_tracks_new_branch_and_isolates_main(history, capsys):
    store, events = history
    forked = cli_json(capsys, "fork", events[1]["event_id"], "--note", "换网格布局")
    assert forked["state_name"] == "FORKED"
    assert forked["parent_event_id"] == events[1]["event_id"]
    branch = f"fork/{forked['timeline_id']}"
    assert git(store.root, "branch", "--show-current") == branch
    assert git(store.root, "rev-parse", "HEAD") == events[1]["git_commit"]
    assert git(store.root, "rev-parse", "main") == events[2]["git_commit"]
    assert store.handoff.read_bytes() == "## 分叉策略说明: 换网格布局\n\n第 2 棒\r\n".encode()
    failure = store.record_event("AUDITING", "worker", "audit", verdict="FAIL")
    assert failure["parent_event_id"] == forked["event_id"]
    assert cli_json(capsys, "timeline", "--timeline", forked["timeline_id"]) == [forked, failure]
    assert store.timeline() == events
    assert "No PASS ancestor" in cli_json(capsys, "blame", failure["event_id"], code=1)["error"]


def test_rewind_dirty_and_force(history, capsys):
    store, events = history
    (store.root / "layout.py").write_text("dirty", encoding="utf-8")
    error = cli_json(capsys, "rewind", events[1]["event_id"], code=1)
    assert "--force" in error["error"]
    assert git(store.root, "branch", "--list", "archive/*") == ""
    assert store.timeline() == events
    cli_json(capsys, "rewind", events[1]["event_id"], "--force")
    assert (store.root / "layout.py").read_text(encoding="utf-8") == "stage = 2\n"


def test_snapshot_corruption_prevents_mutation(history):
    store, events = history
    target = events[1]
    snapshot = store.root / target["handoff_snapshot_path"]
    assert hashlib.sha256(snapshot.read_bytes()).hexdigest() == target["handoff_sha256"]
    snapshot.write_bytes(b"tampered")
    with pytest.raises(TimeTravelError, match="checksum mismatch"):
        store.rewind(target["event_id"], force=True)
    snapshot.unlink()
    with pytest.raises(TimeTravelError, match="Missing handoff"):
        store.fork(target["event_id"], note="retry")
    assert git(store.root, "branch", "--list") == "* main"
    assert store.timeline() == events


def test_journal_wal_rebuild_and_torn_tail(history):
    store, events = history
    original = store.log_path.read_bytes()
    assert len(original.splitlines()) == 3
    assert json.loads(original.splitlines()[2]) == events[2]
    with sqlite3.connect(store.db_path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
    db.close()
    store.db_path.unlink()
    with store.log_path.open("ab") as stream:
        stream.write(b'{"event_id": "partial')
    assert EventStore(store.root).timeline() == events
    assert store.log_path.read_bytes() == original
    next_event = store.record_event("AUDITING", "worker", "audit", metadata={"说明": "重建"})
    assert next_event["parent_event_id"] == events[-1]["event_id"]


def test_replay_recovers_journaled_event_after_db_rollback(history, monkeypatch):
    store, events = history
    append = store._append

    def interrupted_append(db, event):
        append(db, event)
        raise OSError("simulated interruption before database commit")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_append", interrupted_append)
        with pytest.raises(OSError, match="simulated interruption"):
            store.record_event("CODING", "worker", "recoverable")
    recovered = store.timeline()
    assert recovered[:-1] == events
    assert recovered[-1]["parent_event_id"] == events[-1]["event_id"]
    assert recovered[-1]["action"] == "recoverable"
    assert store.timeline() == recovered


def test_fork_protects_unrelated_untracked_files_in_history(history):
    store, events = history
    local = store.root / "history" / "local.txt"
    local.write_text("retain", encoding="utf-8")
    with pytest.raises(TimeTravelError, match="uncommitted changes"):
        store.fork(events[0]["event_id"], note="alternate layout")
    assert local.read_text(encoding="utf-8") == "retain"
    assert git(store.root, "branch", "--list") == "* main"
    assert store.timeline() == events


def test_concurrent_events_have_single_causal_chain(history):
    store, events = history
    with ThreadPoolExecutor(max_workers=4) as pool:
        recorded = list(pool.map(
            lambda number: store.record_event("CODING", "worker", str(number)), range(8),
        ))
    timeline = store.timeline()
    assert timeline[:3] == events
    assert {event["event_id"] for event in timeline[3:]} == {
        event["event_id"] for event in recorded
    }
    assert [event["parent_event_id"] for event in timeline[1:]] == [
        event["event_id"] for event in timeline[:-1]
    ]
    assert len(store.log_path.read_text(encoding="utf-8").splitlines()) == 11


def test_absent_handoff_and_empty_git_diff(history):
    store, _ = history
    store.handoff.unlink()
    baseline = store.record_event("CODING", "worker", "missing", verdict="PASS")
    assert baseline["handoff_snapshot_path"] == baseline["handoff_sha256"] == ""
    (store.root / "unrelated").mkdir()
    failure = store.record_event("AUDITING", "worker", "audit", verdict="FAIL")
    assert store.blame(failure["event_id"])["changed_files"] == []
    (store.root / "unrelated" / "local.txt").write_text("local", encoding="utf-8")
    store.rewind(baseline["event_id"], force=True)
    assert not store.handoff.exists()
    assert (store.root / "unrelated" / "local.txt").exists()


def test_invalid_requests_leave_history_intact(history, capsys):
    store, events = history
    for args, expected in (
        (("timeline", "--limit", "0"), "positive"),
        (("rewind", "unknown"), "Unknown event"),
        (("fork", events[0]["event_id"], "--note", " "), "blank"),
        (("blame", events[0]["event_id"]), "requires a FAIL"),
    ):
        assert expected in cli_json(capsys, *args, code=1)["error"]
    with pytest.raises(TimeTravelError, match="Unknown event"):
        store.record_event("CODING", "worker", "invalid parent", parent_event_id="unknown")
    with pytest.raises(TimeTravelError, match="finite"):
        store.record_event("CODING", "worker", "invalid duration", duration_sec=float("nan"))
    assert store.timeline() == events


def test_fork_after_rewind_with_snapshot_different_from_git(history):
    store, events = history
    store.handoff.write_bytes(b"handoff written between commits")
    target = store.record_event("PLANNING", "worker", "handoff")
    store.rewind(target["event_id"], force=True)
    assert store.handoff.read_bytes() == b"handoff written between commits"
    forked = store.fork(events[0]["event_id"], note="alternate layout")
    assert forked["parent_event_id"] == events[0]["event_id"]
    assert store.handoff.read_bytes().endswith("第 1 棒\r\n".encode())
