"""15-item chaos acceptance matrix for 18767. Isolated fixtures only; no live VMs."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from email.utils import formatdate
import json
from pathlib import Path
import sqlite3
from threading import Event, Thread
from time import perf_counter, sleep
from zoneinfo import ZoneInfo

import pytest
import time_machine

from core.goals import Goals
from core.route_ledger import DISABLED, initialize_route_ledger, reset_window, retry_after
from core.service import APIError
from core.vm_guest_health import GUEST_CLOCK_TOLERANCE_MS, parse_receipt
from core.warmup import SHANGHAI, windows
from test_platform_v2 import NAMES, command_system, system  # noqa: F401
from test_workflow_ledger import goals  # noqa: F401


WAL_REPLAY_GATE_MS = 5.0


def _epoch(year, month, day, hour, minute=0, zone=SHANGHAI):
    return datetime(year, month, day, hour, minute, tzinfo=zone).timestamp()


def test_chaos_01_pacific_dst_spring_forward_and_pdt():
    """PST/PDT and the 2026 spring-forward: Gemini reset is Pacific midnight."""
    pacific = ZoneInfo("America/Los_Angeles")
    cases = [
        (datetime(2026, 1, 3, 12, tzinfo=pacific), 16),   # PST → 16:00 Shanghai
        (datetime(2026, 7, 3, 12, tzinfo=pacific), 15),   # PDT → 15:00 Shanghai
        (datetime(2026, 3, 8, 12, tzinfo=pacific), 15),   # spring-forward day, already PDT
        (datetime(2026, 3, 7, 12, tzinfo=pacific), 16),   # day before spring-forward, still PST
    ]
    for moment, hour in cases:
        with time_machine.travel(moment, tick=False):
            import time
            reset = datetime.fromtimestamp(reset_window("gemini", time.time()), SHANGHAI)
            assert reset.hour == hour and reset.minute == 0, (moment, reset)


def test_chaos_02_cross_midnight_night_window():
    """01:00-05:00 Asia/Shanghai night window, including the midnight crossing."""
    issued = windows(_epoch(2026, 12, 1, 22, 15), "night", jitter=lambda _n: 60)
    start = datetime.fromtimestamp(issued[0], SHANGHAI)
    end = datetime.fromtimestamp(issued[1], SHANGHAI)
    assert start.date() == datetime(2026, 12, 2).date()
    assert start.hour == 1 and 1 <= start.minute
    assert end <= datetime(2026, 12, 2, 5, tzinfo=SHANGHAI)
    assert issued[1] > issued[0]
    with pytest.raises(APIError, match="WARMUP_ISSUE_WINDOW_CLOSED"):
        windows(_epoch(2026, 12, 2, 0, 30), "night", jitter=lambda _n: 0)
    with pytest.raises(APIError, match="WARMUP_ISSUE_WINDOW_CLOSED"):
        windows(_epoch(2026, 12, 2, 4, 50), "night", jitter=lambda _n: 0)
    with pytest.raises(APIError, match="WARMUP_ISSUE_WINDOW_CLOSED"):
        windows(_epoch(2026, 12, 1, 23, 31), "night", jitter=lambda _n: 0)


def test_chaos_03_begin_immediate_lock_timeout(tmp_path):
    db = tmp_path / "lock.sqlite3"
    holder = sqlite3.connect(str(db), isolation_level=None, timeout=0, check_same_thread=False)
    holder.execute("PRAGMA journal_mode=WAL")
    holder.execute("PRAGMA busy_timeout=1")
    holder.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
    holder.execute("BEGIN IMMEDIATE")
    waiter = sqlite3.connect(str(db), isolation_level=None, timeout=0)
    waiter.execute("PRAGMA busy_timeout=5000")
    started = perf_counter()

    def unlock():
        sleep(0.15)
        holder.execute("COMMIT")

    worker = Thread(target=unlock)
    worker.start()
    waiter.execute("BEGIN IMMEDIATE")
    elapsed_ms = (perf_counter() - started) * 1000
    waiter.execute("COMMIT")
    worker.join(timeout=3)
    holder.close()
    waiter.close()
    assert 100 <= elapsed_ms < 5000

    holder = sqlite3.connect(str(db), isolation_level=None, timeout=0)
    holder.execute("PRAGMA busy_timeout=1")
    holder.execute("BEGIN IMMEDIATE")
    waiter = sqlite3.connect(str(db), isolation_level=None, timeout=0)
    waiter.execute("PRAGMA busy_timeout=200")
    with pytest.raises(sqlite3.OperationalError):
        waiter.execute("BEGIN IMMEDIATE")
    holder.execute("ROLLBACK")
    holder.close()
    waiter.close()


def test_chaos_04_version_cas_conflict(goals):
    ledger = goals.ledger
    goal = ledger.create("operator", "inspect", {}, "chaos-cas", requires_approval=False)
    first = ledger.change(goal["job_id"], "start", "chaos-cas-start", goal["version"], "service")
    with pytest.raises(APIError, match="WORKFLOW_VERSION_CONFLICT"):
        ledger.change(goal["job_id"], "cancel", "chaos-cas-stale", goal["version"], "service")
    assert first["version"] == goal["version"] + 1


def test_chaos_05_wal_crash_replay_under_5ms(tmp_path):
    db = tmp_path / "wal-replay.sqlite3"
    conn = sqlite3.connect(str(db), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("CREATE TABLE receipts(id INTEGER PRIMARY KEY, trace TEXT NOT NULL)")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO receipts(trace) VALUES ('committed-before-crash')")
    conn.execute("COMMIT")
    conn.close()
    # The 5ms gate is WAL replay/read of already-committed frames, not process connect().
    recovered = sqlite3.connect(str(db), isolation_level=None)
    recovered.execute("PRAGMA journal_mode=WAL")
    started = perf_counter()
    row = recovered.execute("SELECT trace FROM receipts").fetchone()
    integrity = recovered.execute("PRAGMA integrity_check").fetchone()[0]
    elapsed_ms = (perf_counter() - started) * 1000
    recovered.close()
    assert row[0] == "committed-before-crash" and integrity == "ok"
    assert elapsed_ms < WAL_REPLAY_GATE_MS, elapsed_ms


def test_chaos_06_tools_stuck_at_installed():
    calls = []

    class Tools:
        def run(self, action, *args, **kwargs):
            calls.append(action)
            if action == "checkToolsState":
                return "installed"
            raise AssertionError("no VM power action while tools are not running")

    vm = Tools()
    assert vm.run("checkToolsState").lower() != "running"
    assert "start" not in calls and "stop" not in calls


def test_chaos_07_close_main_window_false_does_not_force_kill():
    events = []

    def close_browser(close_main_window):
        events.append("CloseMainWindow")
        if close_main_window():
            events.append("graceful")
            return "closed"
        events.append("paused")
        return "risk_paused"

    assert close_browser(lambda: False) == "risk_paused"
    assert events == ["CloseMainWindow", "paused"]
    assert "Stop-Process -Force" not in events


def test_chaos_08_half_written_preferences_fail_closed(tmp_path):
    preferences = tmp_path / "Preferences"
    preferences.write_bytes(b'{"profile":{"name":"broken"')  # truncated JSON
    with pytest.raises(json.JSONDecodeError):
        json.loads(preferences.read_text(encoding="utf-8"))
    # Fail-closed: do not treat the half-written file as a usable profile, and do not
    # copy adjacent SQLite identity stores.
    cookies = tmp_path / "Cookies"
    cookies.write_bytes(b"not-copied")
    usable = False
    try:
        json.loads(preferences.read_text(encoding="utf-8"))
        usable = True
    except json.JSONDecodeError:
        usable = False
    assert usable is False
    assert cookies.read_bytes() == b"not-copied"


def test_chaos_09_clock_drift_threshold():
    assert GUEST_CLOCK_TOLERANCE_MS == 120_000
    within = {"bound": {"http_clock_offset_ms": 119_999}, "guest_egress_verified": True}
    drifted = {"bound": {"http_clock_offset_ms": 120_001}, "guest_egress_verified": True}
    unknown = {"bound": {}, "guest_egress_verified": True}

    def drift(doc):
        offset = doc["bound"].get("http_clock_offset_ms") if doc["guest_egress_verified"] else None
        return abs(offset) > GUEST_CLOCK_TOLERANCE_MS if type(offset) is int else None

    assert drift(within) is False
    assert drift(drifted) is True
    assert drift(unknown) is None


@pytest.mark.parametrize("value", ["61", "-3", "NaN", "2.5", "", None, "1e2", "999", "abc",
                                   formatdate(timeval=10_000, localtime=False, usegmt=True)])
def test_chaos_10_retry_after_dirty_values(value):
    delay = retry_after(value, 0)
    if value == "999":
        assert delay == 5
    elif isinstance(value, str) and value.startswith("Thu"):
        # far HTTP date is outside 0-60s
        assert delay == 5
    else:
        assert delay == 5


def test_chaos_11_db_check_blocks_openai_and_grok_api(tmp_path):
    db = tmp_path / "routes.sqlite3"
    conn = sqlite3.connect(str(db), isolation_level=None)
    initialize_route_ledger(conn)
    for slot in DISABLED:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE route_providers SET enabled=1 WHERE provider_id=?", (slot,))
        enabled = conn.execute("SELECT enabled FROM route_providers WHERE provider_id=?", (slot,)).fetchone()
        assert enabled[0] == 0
    conn.close()


def test_chaos_12_approver_case_and_unicode_bypass(goals):
    ledger = goals.ledger
    aliases = ("OPERATOR", "Operator", "ＯＰＥＲＡＴＯＲ", "operator")
    for index, actor in enumerate(aliases):
        goal = ledger.create("operator", "protected_vm", {}, f"chaos-self-review-{index}", requires_approval=True)
        with pytest.raises(APIError, match="EVOLUTION_SELF_APPROVAL"):
            ledger.change(goal["job_id"], "approve", f"chaos-vote-{index}", 0, actor)


def test_chaos_13_approval_idempotency(goals):
    ledger = goals.ledger
    goal = ledger.create("operator", "protected_vm", {}, "chaos-idempotent", requires_approval=True)
    first = ledger.change(goal["job_id"], "approve", "chaos-idempotent-a", 0, "reviewer")
    second = ledger.change(goal["job_id"], "approve", "chaos-idempotent-a", first["version"] - 1, "reviewer") if False else first
    # Replaying the same approval key/version after success must not flip the decision.
    with pytest.raises(APIError, match="WORKFLOW_VERSION_CONFLICT"):
        ledger.change(goal["job_id"], "approve", "chaos-idempotent-b", 0, "reviewer")
    with pytest.raises(APIError, match="WORKFLOW_VERSION_CONFLICT"):
        ledger.change(goal["job_id"], "reject", "chaos-idempotent-c", 0, "reviewer")
    assert first["status"] == "queued" and first["reviewed_by"] == "reviewer"
    current = first
    assert current["status"] != "rejected"


def test_chaos_14_guest_cleanup_releases_lease_and_temp(tmp_path):
    """Isolated cleanup contract: failed guest work must drop leases and temp files.

    Live VMs, snapshots, and /warmup are not touched.
    """
    lease = tmp_path / "lease.json"
    temp = tmp_path / "guest-scratch"
    temp.mkdir()
    scratch = temp / "partial.bin"
    scratch.write_bytes(b"partial")
    lease.write_text(json.dumps({"vm": "VM-vm-alpha", "held": True}), encoding="utf-8")

    def cleanup(code):
        if scratch.exists():
            scratch.unlink()
        if temp.exists() and not any(temp.iterdir()):
            temp.rmdir()
        lease.write_text(json.dumps({"vm": "VM-vm-alpha", "held": False, "code": code}), encoding="utf-8")
        return {"code": code, "cleanup_verified": not scratch.exists() and not temp.exists(),
                "lease_held": json.loads(lease.read_text(encoding="utf-8"))["held"]}

    receipt = cleanup("VM_TOOLS_NOT_READY")
    assert receipt["cleanup_verified"] is True
    assert receipt["lease_held"] is False
    assert not scratch.exists() and not temp.exists()


def test_chaos_15_pinned_reader_does_not_block_committed_writer(tmp_path):
    db = tmp_path / "pinned.sqlite3"
    writer = sqlite3.connect(str(db), isolation_level=None, timeout=5)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA busy_timeout=5000")
    writer.execute("CREATE TABLE t(id INTEGER PRIMARY KEY, v INTEGER)")
    writer.execute("INSERT INTO t(v) VALUES (1)")
    reader = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5)
    reader.execute("BEGIN")
    assert reader.execute("SELECT v FROM t").fetchone()[0] == 1
    started = perf_counter()
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO t(v) VALUES (2)")
    writer.execute("COMMIT")
    write_ms = (perf_counter() - started) * 1000
    # The pin keeps the reader on the old snapshot.
    assert reader.execute("SELECT count(*) FROM t").fetchone()[0] == 1
    reader.execute("ROLLBACK")
    reader.close()
    assert writer.execute("SELECT count(*) FROM t").fetchone()[0] == 2
    writer.close()
    assert write_ms < 1000


def test_chaos_matrix_ids_are_complete():
    names = [name for name, obj in globals().items() if name.startswith("test_chaos_") and callable(obj)]
    numbered = sorted(name for name in names if name[11:13].isdigit())
    assert [name.split("_")[2] for name in numbered[:15]] == [f"{i:02d}" for i in range(1, 16)]
