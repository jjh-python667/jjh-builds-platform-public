"""Read-only projection of fresh health, routing and radar evidence."""
def routing(slots):
    """Prefer live latency over probe latency; unknown quotas stay unknown."""
    candidates = []
    excluded = {}
    for slot in slots:
        key = slot["slot_id"]
        quota = slot["quota_remaining_pct"]
        if not slot["config_ready"]:
            excluded[key] = "UNCONFIGURED"
        elif not slot["enabled"] or slot["status"] != "active" or slot["group"] == "protected" or key == "vm_fleet":
            excluded[key] = "BLOCKED"
        elif quota is not None and quota <= 0:
            excluded[key] = "QUOTA_EXHAUSTED"
        else:
            live = slot["live_latency_p95_ms"]
            delay = live if live is not None else slot["latency_p95_ms"]
            candidates.append({"slot_id": key, "quota_remaining_pct": quota, "latency_ms": delay,
                               "latency_source": "live" if live is not None else "probe" if delay is not None else None})
    candidates.sort(key=lambda row: (row["latency_ms"] is None, row["latency_ms"] or 0,
                    row["quota_remaining_pct"] is None, -(row["quota_remaining_pct"] or 0), row["slot_id"]))
    return {"status": "REAL" if candidates else "BLOCKED", "candidates": candidates, "excluded": excluded}


def evidence(service, console):
    view = service.aggregation.overview()
    engine = service.evolution
    with service.gateway.transaction() as db:
        snapshot = engine._latest(db)
    axes = [{**axis, "score": axis["score"] if axis.get("coverage") else None,
             "status": "REAL" if axis.get("coverage") else "BLOCKED"}
            for axis in snapshot["axes"]] if snapshot else None
    return {"routing": routing(view["slots"]), "observed_live_samples": view["live_samples"],
            "radar": {"snapshot_id": snapshot["snapshot_id"], "axes": axes} if snapshot else None,
            "daemon": console.status() if console else {"daemon_status": "UNAVAILABLE", "profiles": None}}



def sync_daemon(service, console):
    status = console.status(include_bindings=True) if console else {"daemon_status": "UNAVAILABLE"}
    if status["daemon_status"] != "REAL":
        return status
    bindings = list(status.pop("bindings"))
    with service.gateway.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS v2_daemon_proxy_bindings (
            profile_id TEXT PRIMARY KEY, scheme TEXT NOT NULL, host TEXT NOT NULL, port INTEGER NOT NULL)""")
        db.execute("DELETE FROM v2_daemon_proxy_bindings")
        db.executemany("INSERT INTO v2_daemon_proxy_bindings VALUES (?,?,?,?)", bindings)
    return {**status, "bindings_synced": len(bindings)}
