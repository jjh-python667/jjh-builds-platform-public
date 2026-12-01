"""Versioned BoB settings and the runtime gate for automatic night jobs."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
from threading import Lock


BOB_PROFILE = Path(__file__).with_name("bob_operations.json")
NIGHT_PAUSE_FILE = "night-schedule.paused"
WAL_WARNING_BYTES = 16 * 1024**2


def night_schedule_paused(runtime):
    marker = Path(runtime) / "state" / NIGHT_PAUSE_FILE
    try:
        marker.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


class OperationsSettings:
    def __init__(self, gateway, runtime):
        self.gateway = gateway
        self.runtime = runtime
        self.wal_path = Path(str(gateway.store.db_path) + "-wal")
        self._wal_lock = Lock()
        self._wal = {"wal_bytes": 0, "status": "unknown", "sampled_at": None, "pending_pages": None}
        self._last_report = None
        profile = json.loads(BOB_PROFILE.read_text(encoding="utf-8-sig"))
        payload = json.dumps(profile, ensure_ascii=False, sort_keys=True)
        with gateway.transaction() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS operations_settings (
                key TEXT PRIMARY KEY, version TEXT NOT NULL, settings TEXT NOT NULL
            )""")
            db.execute("""INSERT INTO operations_settings (key, version, settings)
                VALUES ('bob', ?, ?)
                ON CONFLICT(key) DO UPDATE SET version=excluded.version, settings=excluded.settings
                WHERE operations_settings.version IS NOT excluded.version
                   OR operations_settings.settings IS NOT excluded.settings""",
                (profile["version"], payload))

    def view(self):
        with self.gateway.transaction() as db:
            profile = db.execute("SELECT settings FROM operations_settings WHERE key='bob'").fetchone()[0]
        with self._wal_lock:
            wal = dict(self._wal)
        return {"bob": json.loads(profile), "night_schedule_paused": night_schedule_paused(self.runtime), "wal": wal}

    def sample_wal(self):
        now = self.gateway.clock()
        with self._wal_lock:
            last = self._wal["sampled_at"]
            if last is not None and 0 <= now - last < 30:
                return
        pages = None
        size = 0
        try:
            try:
                size = self.wal_path.stat().st_size
            except FileNotFoundError:
                size = 0
            status = "normal"
            if size >= WAL_WARNING_BYTES:
                path = self.gateway.store.db_path.resolve().as_uri() + "?mode=rw"
                with closing(sqlite3.connect(path, uri=True, timeout=0.1, isolation_level=None)) as db:
                    _, frames, flushed = db.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                pages = max(0, frames - flushed) if frames >= 0 and flushed >= 0 else None
                status = "pinned" if pages else "large"
        except (OSError, sqlite3.Error):
            status = "unavailable"
        wal = {"wal_bytes": size, "status": status, "sampled_at": now, "pending_pages": pages}
        with self._wal_lock:
            self._wal = wal
        if status in {"large", "pinned", "unavailable"} and status != self._last_report:
            with self.gateway.transaction() as db:
                self.gateway._event(db, "operations.wal_attention", payload=wal)
        self._last_report = status
