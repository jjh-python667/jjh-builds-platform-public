import re
from datetime import datetime
from math import isfinite

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from ..auth import require_api_key
from ..config import SERVICE_ROOT

router = APIRouter()
NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")


def parse_line(line):
    timestamp, worker, action, commit, seconds, cost = (part.strip() for part in line.split("|"))
    logged_at = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").isoformat(sep=" ")
    if not worker or not action or max(map(len, (worker, action, commit))) > 100 or not seconds.endswith("s") or not cost.startswith("¥"):
        raise ValueError("Invalid ledger fields")
    if not NUMBER.fullmatch(seconds[:-1]) or not NUMBER.fullmatch(cost[1:]):
        raise ValueError("Invalid ledger measurements")
    duration, amount = float(seconds[:-1]), float(cost[1:])
    if not isfinite(duration) or not isfinite(amount):
        raise ValueError("Ledger measurements must be finite")
    return logged_at, worker, action, commit, duration, amount


@router.post("/api/ledger/upload", dependencies=[Depends(require_api_key)])
async def upload(request: Request):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256_000:
            raise HTTPException(status_code=413, detail="Ledger too large")
        body.extend(chunk)
    lines = body.decode("utf-8", errors="replace").splitlines()
    return await run_in_threadpool(store_lines, request.app.state.db, lines)


def store_lines(database, lines):
    counts = {"inserted": 0, "duplicated": 0, "skipped": 0}
    with database.connect() as db:
        for line in lines:
            try:
                if "\ufffd" in line:
                    raise ValueError("Invalid encoding")
                values = parse_line(line)
            except ValueError:
                counts["skipped"] += 1
                continue
            row = db.execute("""
                INSERT OR IGNORE INTO ledger_entries
                (logged_at, worker, action, commit_id, duration_sec, cost_cny)
                VALUES (?, ?, ?, ?, ?, ?)
            """, values)
            counts["inserted" if row.rowcount else "duplicated"] += 1
    return counts


@router.get("/api/ledger/summary")
def summary(request: Request):
    aggregates = """
        count(*) task_count, coalesce(sum(duration_sec), 0) total_duration_sec,
        coalesce(round(sum(cost_cny), 8), 0) total_cost_cny
    """
    with request.app.state.db.connect() as db:
        db.execute("BEGIN")
        totals = dict(db.execute(f"SELECT {aggregates} FROM ledger_entries").fetchone())
        by_day = db.execute(f"""
            SELECT date(logged_at) day, {aggregates}
            FROM ledger_entries GROUP BY day ORDER BY day DESC
        """).fetchall()
        by_node = db.execute(f"""
            SELECT worker, {aggregates} FROM ledger_entries
            GROUP BY worker ORDER BY task_count DESC, worker
        """).fetchall()
        recent = db.execute("SELECT * FROM ledger_entries ORDER BY logged_at DESC, id DESC LIMIT 50")
        checks = db.execute("SELECT * FROM site_checks ORDER BY id DESC LIMIT 50").fetchall()
        nodes = db.execute("""
            SELECT * FROM heartbeats
            WHERE last_seen_at >= datetime('now', ?) ORDER BY node_id
        """, (f"-{request.app.state.settings.heartbeat_timeout_sec} seconds",)).fetchall()
        entries = [dict(row) for row in recent]
        active = [dict(row) for row in nodes]
        return {
            **totals,
            "totals": {
                "runs": totals["task_count"],
                "duration_sec": totals["total_duration_sec"],
                "cost_cny": totals["total_cost_cny"],
            },
            "recent": entries,
            "workers": [{"worker": row["worker"], "runs": row["task_count"]} for row in by_node],
            "days": [{"day": row["day"], "runs": row["task_count"]} for row in by_day[:30]],
            "checks": [
                {key: row[key] for key in ("status_code", "latency_ms", "ssl_days_left", "checked_at")}
                for row in checks[:30]
            ],
            "nodes": active,
            "by_day": [dict(row) for row in by_day],
            "by_node": [dict(row) for row in by_node],
            "recent_entries": entries,
            "latest_check": dict(checks[0]) if checks else None,
            "recent_checks": [dict(row) for row in reversed(checks)],
            "active_nodes": active,
        }


@router.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(SERVICE_ROOT / "app" / "static" / "dashboard.html")
