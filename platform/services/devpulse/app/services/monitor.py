import asyncio
import socket
import ssl
from datetime import UTC, datetime
from time import perf_counter
from urllib.parse import urlsplit

import httpx
from starlette.concurrency import run_in_threadpool

from .notifier import notify


def certificate_days(url: str) -> int:
    target = urlsplit(url)
    with socket.create_connection((target.hostname, target.port or 443), timeout=5) as raw:
        with ssl.create_default_context().wrap_socket(raw, server_hostname=target.hostname) as tls:
            expires = ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"])
    return (datetime.fromtimestamp(expires, UTC) - datetime.now(UTC)).days


async def probe(url: str):
    start = perf_counter()
    status = 0
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=True, trust_env=False) as client:
            async with client.stream("GET", url) as response:
                status = response.status_code
    except (httpx.HTTPError, httpx.InvalidURL):
        status = 0
    return status, round((perf_counter() - start) * 1000, 2)


def transition(connection, target, failed, threshold=2):
    current = connection.execute(
        "SELECT fail_count, is_alerting FROM alert_states WHERE target_key=?", (target,)
    ).fetchone()
    count = ((current["fail_count"] if current else 0) + 1) if failed else 0
    was_alerting = bool(current and current["is_alerting"])
    alerting = failed and (was_alerting or count >= threshold)
    changed = alerting != was_alerting
    connection.execute("""
        INSERT INTO alert_states(target_key, fail_count, is_alerting, last_alert_at)
        VALUES (?, ?, ?, CASE WHEN ? THEN CURRENT_TIMESTAMP END)
        ON CONFLICT(target_key) DO UPDATE SET
            fail_count=excluded.fail_count, is_alerting=excluded.is_alerting,
            last_alert_at=coalesce(excluded.last_alert_at, alert_states.last_alert_at)
    """, (target, count, alerting, changed))
    if changed:
        return "failure" if alerting else "recovered"
    return None


class Monitor:
    def __init__(self, database, settings):
        self.db = database
        self.settings = settings
        self.lock = asyncio.Lock()

    async def check_once(self):
        async with self.lock:
            url = str(self.settings.monitor_url or "")
            site = None
            if url:
                status, latency = await probe(url)
                days = None
                if urlsplit(url).scheme == "https":
                    try:
                        days = await run_in_threadpool(certificate_days, url)
                    except (OSError, ValueError, KeyError):
                        days = None
                site = url, status, latency, days
            messages = await run_in_threadpool(self.record, site)
            for event, target in messages:
                await notify(self.settings.webhook_url, event, target)

    def record(self, site):
        messages = []

        def update(key, failed, threshold=2):
            change = transition(db, key, failed, threshold)
            if change:
                messages.append((change, key))

        with self.db.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if site:
                url, status, latency, days = site
                db.execute("""
                    INSERT INTO site_checks(url, status_code, latency_ms, ssl_days_left)
                    VALUES (?, ?, ?, ?)
                """, (url, status, latency, days if days is not None else -1))
                update(f"site:{url}", not 200 <= status < 400)
                if days is not None:
                    update(f"ssl:{url}", days < 14, threshold=1)
            nodes = db.execute("""
                SELECT node_id, last_seen_at < datetime('now', ?) AS stale FROM heartbeats
            """, (f"-{self.settings.heartbeat_timeout_sec} seconds",)).fetchall()
            for node in nodes:
                node_id = node["node_id"]
                update(f"heartbeat:{node_id}", node["stale"])
        return messages
