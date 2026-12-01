"""Persistent routing evidence, provider policy and cooldowns."""

from datetime import datetime, time as wall_time, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
from zoneinfo import ZoneInfo

from .providers import SLOTS


FALLBACK = frozenset({429, 500, 502, 503, 504, 529})
DISABLED = frozenset({"openai_api", "grok_api"})
SCHEMA = (
    """CREATE TABLE IF NOT EXISTS route_providers (
        provider_id TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK (enabled IN (0,1)),
        CHECK (provider_id NOT IN ('openai_api','grok_api') OR enabled=0)
    )""",
    """CREATE TABLE IF NOT EXISTS route_cooldowns (
        provider_id TEXT PRIMARY KEY REFERENCES route_providers(provider_id),
        cooldown_kind TEXT NOT NULL CHECK (cooldown_kind IN ('short','window_reset','manual_clear')),
        until_at REAL, reason TEXT NOT NULL, trace_id TEXT NOT NULL, observed_at REAL NOT NULL,
        CHECK ((cooldown_kind='manual_clear') = (until_at IS NULL))
    )""",
    """CREATE TABLE IF NOT EXISTS route_attempts (
        id INTEGER PRIMARY KEY, trace_id TEXT UNIQUE, created_at REAL NOT NULL, elapsed_ms REAL NOT NULL,
        status INTEGER NOT NULL, outcome TEXT NOT NULL, cache TEXT NOT NULL,
        slot TEXT REFERENCES route_providers(provider_id), quota REAL, usage TEXT, attempts TEXT NOT NULL,
        surface TEXT NOT NULL DEFAULT 'v1' CHECK (surface IN ('v1','bridge')),
        sse_complete INTEGER, finish_reason TEXT, interrupt_class TEXT, labeled_class TEXT, usage_source TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS route_attempts_live ON route_attempts(id) WHERE slot IS NOT NULL",
)


def initialize_route_ledger(db):
    for statement in SCHEMA:
        db.execute(statement)
    if not any(column[1] == "surface" for column in db.execute("PRAGMA table_info(route_attempts)")):
        db.execute("ALTER TABLE route_attempts ADD COLUMN surface TEXT NOT NULL DEFAULT 'v1' CHECK (surface IN ('v1','bridge'))")
    existing = {column[1] for column in db.execute("PRAGMA table_info(route_attempts)")}
    for name, typ in (
        ("sse_complete", "INTEGER"),
        ("finish_reason", "TEXT"),
        ("interrupt_class", "TEXT"),
        ("labeled_class", "TEXT"),
        ("usage_source", "TEXT"),
    ):
        if name not in existing:
            db.execute(f"ALTER TABLE route_attempts ADD COLUMN {name} {typ}")
    db.executemany("INSERT OR IGNORE INTO route_providers(provider_id,enabled) VALUES (?,?)",
                   [(name, int(name not in DISABLED)) for name in sorted(set(SLOTS) | DISABLED | {"gemini", "anthropic"})])
    previous = db.execute("SELECT type FROM sqlite_schema WHERE name='v2_completion_receipts'").fetchone()
    if previous and previous[0] == "table":
        db.execute("""INSERT OR IGNORE INTO route_providers(provider_id,enabled)
            SELECT DISTINCT slot,0 FROM v2_completion_receipts WHERE slot IS NOT NULL""")
        db.execute("""INSERT INTO route_attempts
            (id,created_at,elapsed_ms,status,outcome,cache,slot,quota,usage,attempts)
            SELECT id,created_at,elapsed_ms,status,outcome,cache,slot,quota,usage,attempts
            FROM v2_completion_receipts""")
        db.execute("DROP TABLE v2_completion_receipts")
    if previous and previous[0] == "view":
        db.execute("DROP VIEW v2_completion_receipts")
    db.execute("""CREATE VIEW v2_completion_receipts AS
        SELECT id,trace_id,created_at,elapsed_ms,status,outcome,cache,slot,quota,usage,attempts
        FROM route_attempts WHERE surface='v1'""")


def retry_after(value, now):
    if isinstance(value, str) and len(value) <= 100:
        if re.fullmatch(r"[0-9]{1,3}", value.strip()):
            delay = int(value)
        else:
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = date.timestamp() - now
            except (ValueError, TypeError, OverflowError, OSError):
                return 5
        if 0 <= delay <= 60:
            return delay
    return 5


def reset_window(provider, now):
    if provider == "gemini":
        zone = ZoneInfo("America/Los_Angeles")
        tomorrow = datetime.fromtimestamp(now, zone).date() + timedelta(days=1)
        return datetime.combine(tomorrow, wall_time(), zone).timestamp()
    if provider == "anthropic":
        zone = ZoneInfo("Asia/Shanghai")
        today = datetime.fromtimestamp(now, zone).date()
        next_month = (today.replace(day=28) + timedelta(days=4)).replace(day=1)
        return datetime.combine(next_month, wall_time(8), zone).timestamp()
    raise ValueError("Provider has no defined reset window")


def record_cooldown(db, trace, attempt, now):
    status = attempt["status"]
    if status == 402:
        kind, until, reason = "manual_clear", None, "PAYMENT_REQUIRED"
    elif attempt.get("reset_window"):
        kind, until, reason = "window_reset", reset_window(attempt["slot"], now), "OFFICIAL_WINDOW"
    elif status in FALLBACK or attempt.get("outcome") == "upstream_error":
        kind, until, reason = "short", now + attempt.get("retry_after", 5), "UPSTREAM_ERROR"
    else:
        return
    db.execute("""INSERT INTO route_cooldowns VALUES (?,?,?,?,?,?)
        ON CONFLICT(provider_id) DO UPDATE SET cooldown_kind=excluded.cooldown_kind,until_at=excluded.until_at,
            reason=excluded.reason,trace_id=excluded.trace_id,observed_at=excluded.observed_at
        WHERE route_cooldowns.cooldown_kind <> 'manual_clear'
          AND (excluded.cooldown_kind='manual_clear' OR excluded.until_at >= route_cooldowns.until_at)""",
        (attempt["slot"], kind, until, reason, trace, now))
