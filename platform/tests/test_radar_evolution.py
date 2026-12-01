"""7→10 radar evolution: formulas, activation, replay, and compatibility."""
import json
import sqlite3

from core.evolution_model import DIMENSIONS, METRICS, RUBRIC_VERSION, score_radar
from core.radar_evolution import (
    AXIS_SPECS, LEGACY_ACTIVATION_NOTE, SCORING_VERSION, STATUS_ACTIVE, STATUS_PENDING,
    STATUS_STALE, STATUS_UNSAMPLED, activation_progress, align_radar_trend,
    collect_extended_evidence, extend_radar_snapshot, project_legacy_v2, replay_snapshot,
    snapshot_view,
)


NOW = 2_000_000_000
LEGACY_IDS = tuple(axis.id for axis in DIMENSIONS)


def test_score_radar_seven_axis_formula_is_unchanged():
    ttl = METRICS["sqlite_integrity"].ttl
    now = 6 * ttl
    future = {"sqlite_integrity": {"value": 100, "measured_at": now + 10}}
    stale = {"sqlite_integrity": {"value": 100, "measured_at": now - 5 * ttl}}
    for inputs, expected_status, expected_credit in ((future, "future", 0), (stale, "stale", 0.5)):
        axes = score_radar(inputs, None, now)
        assert [axis["id"] for axis in axes] == list(LEGACY_IDS)
        point = next(item for axis in axes for item in axis["evidence"] if item["id"] == "sqlite_integrity")
        assert point["status"] == expected_status
        assert point["contribution"] == point["weight"] * expected_credit


def test_historical_seven_axis_snapshot_replays_bit_identically():
    body = {
        "rubric_version": 2,
        "computed_at": "2026-11-30T09:03:20+00:00",
        "trigger": "aesthetic_audit",
        "references": ["aesthetic:6898d0256cf94e7ca030f8d01af62484"],
        "previous_snapshot_id": 31,
        "era": 2,
        "evo_index": 185.6,
        "navigation_ms": 91.6000000089407,
        "axes": [
            {"id": "resilience", "label": "容错韧性", "score": 76.2, "delta": 0.0,
             "coverage": 100, "changed_at": 1795951184.374839, "lagging": False, "evidence": []},
            {"id": "safety", "label": "安全确定", "score": 93.7, "delta": 0.0,
             "coverage": 100, "changed_at": 1795951277.5710585, "lagging": False, "evidence": []},
            {"id": "offline", "label": "离线主权", "score": 92.7, "delta": 0.0,
             "coverage": 100, "changed_at": 1795951277.5710585, "lagging": False, "evidence": []},
            {"id": "interaction", "label": "交互仪器", "score": 70.9, "delta": 0.0,
             "coverage": 100, "changed_at": 1795973401.6605005, "lagging": False, "evidence": []},
            {"id": "rendering", "label": "渲染纪律", "score": 88.8, "delta": 0.0,
             "coverage": 100, "changed_at": 1795951275.3678331, "lagging": False, "evidence": []},
            {"id": "design", "label": "审美艺术", "score": 100.0, "delta": 0.0,
             "coverage": 100, "changed_at": 1796028931.3558836, "lagging": False, "evidence": []},
            {"id": "delivery", "label": "交付运维", "score": 87.6, "delta": 0.0,
             "coverage": 100, "changed_at": 1795973385.1072114, "lagging": False, "evidence": []},
        ],
        "recommendations": [{"dimension": "interaction", "score": 70.9}],
    }
    encoded = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    replayed = replay_snapshot(json.loads(encoded))
    assert replayed is not None
    assert "scoring_version" not in replayed
    assert "dimensions" not in replayed
    assert [axis["id"] for axis in replayed["axes"]] == list(LEGACY_IDS)
    assert json.dumps(replayed, ensure_ascii=False, sort_keys=True, separators=(",", ":")) == encoded
    # Replay must not invent 10d fields when projecting either.
    legacy = project_legacy_v2(replayed)
    assert [axis["id"] for axis in legacy["axes"]] == list(LEGACY_IDS)
    assert "scoring_version" not in legacy
    assert "pending_dimensions" not in legacy
    assert [axis["score"] for axis in legacy["axes"]] == [axis["score"] for axis in body["axes"]]
    viewed = snapshot_view(body)
    assert json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")) == encoded
    assert "scoring_version" not in viewed
    assert "dimensions" not in viewed
    assert "pending_dimensions" not in viewed
    assert "axis_specs" not in viewed
    assert [axis["id"] for axis in viewed["axes"]] == list(LEGACY_IDS)
    progress = activation_progress(body)
    assert progress["legacy_note"] == LEGACY_ACTIVATION_NOTE
    assert progress["items"] == []
    assert all(axis["score"] != 0 or axis["id"] == "unused" for axis in viewed["axes"])
    viewed["axes"][0]["score"] = 0
    assert body["axes"][0]["score"] == 76.2


def _core_snapshot(scores=None):
    axes = []
    for axis in DIMENSIONS:
        score = 80 if scores is None else scores[axis.id]
        axes.append({
            "id": axis.id, "label": axis.label, "score": score, "delta": None,
            "coverage": 100, "changed_at": NOW - 10, "lagging": False,
            "evidence": [{"id": key, "weight": weight, "status": "measured", "value": 100,
                          "freshness": 1, "contribution": weight} for key, weight in axis.weights],
        })
    return {
        "rubric_version": RUBRIC_VERSION, "computed_at": "2026-12-01T01:00:00+00:00",
        "trigger": "test", "references": [], "previous_snapshot_id": None,
        "axes": axes, "recommendations": [], "era": 1, "evo_index": 0,
    }


def _bridge_row(slot, operation, created_at, *, ok=True, ms=40.0, event=None, switch=None, trace=None, table="route_attempts"):
    event = event or ("success" if ok else "failure")
    ident = trace or f"{slot}-{operation}-{int(created_at)}"
    return {
        "source_table": table, "row_ref": ident, "trace_id": ident, "slot": slot,
        "operation": operation, "event": event, "ok": ok and event == "success",
        "ms": ms, "code": None if event == "success" else event.upper(),
        "switched_from": switch, "slot_switch": bool(switch),
        "created_at": created_at, "has_trace": True,
    }


def _enough_bridge(now=NOW):
    rows = []
    # 4 nodes × handshake+task, plus timeout, cancel, switch receipts.
    for index, slot in enumerate(("codex_1", "codex_2", "grokbot", "cursor")):
        for kind in ("handshake", "task"):
            rows.append(_bridge_row(slot, kind, now - 60 - index, ms=20 + index * 5))
    rows.append(_bridge_row("codex_1", "task", now - 30, ok=False, event="timeout", ms=5000, trace="t-timeout"))
    rows.append(_bridge_row("codex_2", "task", now - 29, ok=False, event="cancel", ms=12, trace="t-cancel"))
    rows.append(_bridge_row("cursor", "task", now - 28, ms=33, switch="grokbot", trace="t-switch"))
    return rows


def _channel_row(slot, created_at, *, trace=None, usage=True, sse=True, interrupt=None, label=None):
    ident = trace or f"{slot}-{int(created_at)}"
    usage_obj = {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14} if usage else None
    return {
        "source_table": "route_attempts", "row_ref": ident, "trace_id": ident,
        "created_at": created_at, "slot": slot, "outcome": "stream_interrupted" if interrupt else "completed",
        "status": 200, "cache": "miss", "is_cache_hit": False, "usage": usage_obj,
        "official_usage": bool(usage), "sse_complete": bool(sse) and interrupt is None,
        "sse_explicit": True, "interrupt_class": interrupt, "labeled_class": label or interrupt,
        "class_match": (label or interrupt) == interrupt if interrupt else None,
        "trace_match": True, "has_trace": True, "attempts": [{"slot": slot, "ok": True, "ms": 40, "trace_id": ident,
                                                              "event": "done" if sse and not interrupt else "error"}],
    }


def _enough_channel(now=NOW):
    rows = []
    for slot in ("deepseek", "bailian", "gemini", "anthropic"):
        for offset in range(3):
            rows.append(_channel_row(slot, now - 20 - offset, trace=f"{slot}-ok-{offset}"))
    interrupts = (
        ("deepseek", "client_cancel"),
        ("bailian", "upstream_cutoff"),
        ("gemini", "timeout"),
        ("anthropic", "rate_limit"),
    )
    for slot, klass in interrupts:
        rows.append(_channel_row(slot, now - 5, trace=f"{slot}-{klass}", sse=False, interrupt=klass, label=klass))
    return rows


def _workflow_bundle(now=NOW):
    jobs, transitions, checkpoints = [], [], []

    def add(kind, status, job_n, *, events, window="anytime"):
        job_id = f"wf_{kind}_{job_n}"
        trace = f"tr_{kind}_{job_n}"
        jobs.append({
            "job_id": job_id, "trace_id": trace, "kind": kind, "status": status,
            "window_policy": window, "version": len(events) - 1, "created_at": now - 200,
            "updated_at": now - 10 - job_n, "request": {}, "result": {"code": "INTERRUPTED_ON_RESTART"} if any(
                event[0] == "interrupt" for event in events) and status != "running" else None,
        })
        for version, event in enumerate(events):
            name, to_status, checkpoint = event
            transitions.append({
                "job_id": job_id, "idempotency_key": f"key-{kind}-{job_n}-{name}-{version}",
                "trace_id": trace, "from_status": None if version == 0 else events[version - 1][1],
                "to_status": to_status, "version": version, "actor": "tester", "event": name,
                "checkpoint_id": checkpoint, "created_at": now - 100 + version,
            })
            if checkpoint:
                checkpoints.append({
                    "thread_id": job_id, "ns": "workflow", "checkpoint_id": checkpoint,
                    "parent_checkpoint_id": None, "resume_payload": {"step": 1}, "created_at": now - 90,
                })

    # Four classes, 8+ terminal jobs, plus resume/cancel/crash examples.
    add("inspect", "succeeded", 1, events=[("create", "queued", None), ("start", "running", None), ("succeed", "succeeded", None)])
    add("inspect", "succeeded", 2, events=[("create", "queued", None), ("start", "running", "cp1"), ("resume", "queued", "cp1"), ("start", "running", None), ("succeed", "succeeded", None)])
    add("archive", "succeeded", 1, events=[("create", "queued", None), ("start", "running", None), ("succeed", "succeeded", None)])
    add("archive", "cancelled", 2, events=[("create", "queued", None), ("start", "running", None), ("cancel", "cancelled", None)])
    add("night", "succeeded", 1, events=[("create", "queued", None), ("start", "running", None), ("succeed", "succeeded", None)])
    add("night", "succeeded", 2, events=[("create", "queued", None), ("start", "running", None), ("succeed", "succeeded", None)])
    add("protected_vm", "succeeded", 1, events=[("create", "awaiting_approval", None), ("approve", "queued", None), ("start", "running", None), ("succeed", "succeeded", None)])
    add("protected_vm", "failed", 2, events=[("create", "queued", None), ("start", "running", None), ("interrupt", "interrupted", None), ("fail", "failed", None)])
    return {"jobs": jobs, "transitions": transitions, "checkpoints": checkpoints, "source_missing": False}


def _bundle(bridge=None, workflow=None, channel=None, now=NOW, tables=None):
    return {
        "collected_at": now,
        "tables": tables or ["route_attempts", "workflow_jobs", "workflow_transitions", "workflow_checkpoints"],
        "bridge": bridge or [],
        "workflow": workflow or {"jobs": [], "transitions": [], "checkpoints": [], "source_missing": True},
        "channel": channel or [],
        "sources_missing": [],
    }


def test_zero_sample_snapshot_stays_seven_axes_and_lists_pending():
    data, activation = extend_radar_snapshot(_core_snapshot(), _bundle(), NOW)
    assert data["scoring_version"] == SCORING_VERSION
    assert data["rubric_version"] == RUBRIC_VERSION
    assert [axis["id"] for axis in data["axes"]] == list(LEGACY_IDS)
    assert [item["id"] for item in data["dimensions"]] == list(LEGACY_IDS)
    assert [item["id"] for item in data["pending_dimensions"]] == [spec["id"] for spec in AXIS_SPECS]
    assert all(item["status"] == STATUS_PENDING for item in data["pending_dimensions"])
    assert activation == {}
    by_spec = {spec["id"]: spec for spec in AXIS_SPECS}
    for item in data["pending_dimensions"]:
        assert item["missing_receipts"], item
        assert item["min_samples"] == by_spec[item["id"]]["min_samples"]
        assert item["sample_size"] == 0
    progress = activation_progress(data)
    assert progress["declared"] is True
    pending = {item["id"]: item for item in progress["items"]}
    for spec in AXIS_SPECS:
        assert pending[spec["id"]]["sample_size"] == 0
        assert pending[spec["id"]]["min_samples"] == spec["min_samples"]
        assert f"{pending[spec['id']]['short_label']} 0/{spec['min_samples']}" in progress["caption"]
    viewed = snapshot_view(data)
    assert "axis_specs" in viewed and viewed["axis_specs"][0]["min_samples"] == AXIS_SPECS[0]["min_samples"]
    viewed["axis_specs"].clear()
    assert data["axis_specs"]


def test_chronicle_projects_stored_activation_and_preserves_legacy_snapshot():
    from core.intelligence.workbench import _versions

    legacy = {**_core_snapshot(), "snapshot_id": 1}
    current, _ = extend_radar_snapshot(_core_snapshot(), _bundle(), NOW)
    current["snapshot_id"] = 2
    versions, _, _ = _versions({"nodes": []}, [], [legacy, current], None, None)
    old, new = [version["radar"] for version in versions]
    assert "pending_dimensions" not in old
    assert old["activation_progress"]["legacy_note"]
    assert new["pending_dimensions"] == current["pending_dimensions"]
    assert new["axis_specs"] == current["axis_specs"]
    assert new["activation_progress"] == activation_progress(current)
    new["pending_dimensions"].clear()
    assert current["pending_dimensions"]


def test_evolution_7_8_9_10_and_activation_timestamps():
    core = _core_snapshot()
    first, act1 = extend_radar_snapshot(core, _bundle(), NOW)
    assert [axis["id"] for axis in first["axes"]] == list(LEGACY_IDS)

    eight, act2 = extend_radar_snapshot(core, _bundle(bridge=_enough_bridge()), NOW + 1, previous=first, prior_activation=act1)
    assert [axis["id"] for axis in eight["axes"]] == list(LEGACY_IDS) + ["local_bridge"]
    bridge = eight["axes"][-1]
    assert bridge["status"] == STATUS_ACTIVE and bridge["activated_at"] == NOW + 1
    assert all(point["source_table"] for point in bridge["evidence"])
    assert all("weight" in point and "contribution" in point for point in bridge["evidence"])
    assert any(point.get("trace_id") for point in bridge["evidence"])
    assert act2["local_bridge"]["activated_at"] == NOW + 1
    assert [item["id"] for item in eight["pending_dimensions"]] == ["workflow_loop", "channel_metering"]

    nine, act3 = extend_radar_snapshot(core, _bundle(bridge=_enough_bridge(), workflow=_workflow_bundle()),
                                      NOW + 2, previous=eight, prior_activation=act2)
    assert [axis["id"] for axis in nine["axes"]] == list(LEGACY_IDS) + ["local_bridge", "workflow_loop"]
    assert nine["axes"][-2]["activated_at"] == NOW + 1  # position and first-activation preserved
    assert nine["axes"][-1]["id"] == "workflow_loop" and nine["axes"][-1]["activated_at"] == NOW + 2
    assert [item["id"] for item in nine["pending_dimensions"]] == ["channel_metering"]

    ten, act4 = extend_radar_snapshot(
        core, _bundle(bridge=_enough_bridge(), workflow=_workflow_bundle(), channel=_enough_channel()),
        NOW + 3, previous=nine, prior_activation=act3)
    assert [axis["id"] for axis in ten["axes"]] == list(LEGACY_IDS) + ["local_bridge", "workflow_loop", "channel_metering"]
    assert [item["id"] for item in ten["dimensions"]] == [axis["id"] for axis in ten["axes"]]
    assert ten["pending_dimensions"] == []
    viewed = snapshot_view(ten)
    assert viewed["scoring_version"] == SCORING_VERSION
    assert [item["id"] for item in viewed["dimensions"]] == [axis["id"] for axis in ten["axes"]]
    assert viewed["pending_dimensions"] == []
    viewed["dimensions"].append({"id": "forged"})
    assert [item["id"] for item in ten["dimensions"]] == [axis["id"] for axis in ten["axes"]]
    assert ten["axes"][-1]["status"] == STATUS_ACTIVE and ten["axes"][-1]["activated_at"] == NOW + 3
    assert act4["local_bridge"]["activated_at"] == NOW + 1
    metering = ten["axes"][-1]
    assert all(point["source_table"] == "route_attempts" for point in metering["evidence"])
    # Downgrade keeps the original seven scores bit-equal.
    downgraded = project_legacy_v2(ten)
    assert [axis["id"] for axis in downgraded["axes"]] == list(LEGACY_IDS)
    assert [axis["score"] for axis in downgraded["axes"]] == [axis["score"] for axis in core["axes"]]
    assert "scoring_version" not in downgraded


def test_stale_evidence_after_activation_stays_in_place_as_recheck():
    core = _core_snapshot()
    active, activation = extend_radar_snapshot(core, _bundle(bridge=_enough_bridge(NOW)), NOW)
    later, _ = extend_radar_snapshot(
        core, _bundle(bridge=_enough_bridge(NOW)), NOW + 8 * 86400,
        previous=active, prior_activation=activation)
    assert [axis["id"] for axis in later["axes"]] == list(LEGACY_IDS) + ["local_bridge"]
    axis = later["axes"][-1]
    assert axis["status"] == STATUS_STALE
    assert axis["activated_at"] == NOW
    assert any(point["freshness"] < 1 for point in axis["evidence"] if point["status"] == "stale")


def test_source_interruption_marks_activated_axis_for_recheck():
    core = _core_snapshot()
    active, activation = extend_radar_snapshot(core, _bundle(workflow=_workflow_bundle()), NOW)
    # workflow was not activated alone? Need workflow only - activation requires workflow evidence, not bridge.
    # local_bridge not ready; workflow may activate independently.
    assert "workflow_loop" in [axis["id"] for axis in active["axes"]]
    broken = _bundle(workflow={"jobs": [], "transitions": [], "checkpoints": [], "source_missing": True},
                     tables=["route_attempts"])
    later, _ = extend_radar_snapshot(core, broken, NOW + 10, previous=active, prior_activation=activation)
    axis = next(item for item in later["axes"] if item["id"] == "workflow_loop")
    assert axis["status"] == STATUS_STALE
    assert any("source_table_unavailable" in item or "workflow" in item for item in axis["missing_receipts"])


def test_live_like_partial_receipts_do_not_activate_and_list_gaps():
    # Mirrors the live 18767 ledger: two /v1 channels, official usage, no trace_id,
    # no explicit SSE frames, no interrupts; one Codex task dispatch; no workflows.
    channel = []
    for slot, tokens, created, ident in (
        ("deepseek", 87, NOW - 100, 1),
        ("bailian", 19, NOW - 80, 3),
        ("bailian", 16, NOW - 40, 5),
    ):
        channel.append({
            "source_table": "v2_completion_receipts", "row_ref": ident, "trace_id": None,
            "created_at": created, "slot": slot, "outcome": "completed", "status": 200,
            "cache": "miss", "is_cache_hit": False,
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": tokens},
            "official_usage": True, "sse_complete": False, "sse_explicit": False,
            "interrupt_class": None, "labeled_class": None, "class_match": None,
            "trace_match": False, "has_trace": False, "attempts": [{"slot": slot, "ok": True, "ms": 500}],
        })
    bridge = [_bridge_row("codex_2", "task", NOW - 10, ms=9528.604, table="v2_dispatch_tasks", trace="dt_live")]
    data, activation = extend_radar_snapshot(core := _core_snapshot(), _bundle(bridge=bridge, channel=channel), NOW)
    assert [axis["id"] for axis in data["axes"]] == list(LEGACY_IDS)
    assert activation == {}
    pending = {item["id"]: item for item in data["pending_dimensions"]}
    assert "local_bridge" in pending and "channel_metering" in pending and "workflow_loop" in pending
    text = " ".join(pending["local_bridge"]["missing_receipts"])
    assert "handshake" in text and "cursor" in text and "timeout" in text
    text = " ".join(pending["channel_metering"]["missing_receipts"])
    assert "gemini" in text and "anthropic" in text
    assert "trace_id" in text and "SSE" in text
    assert "interrupt" in text
    text = " ".join(pending["workflow_loop"]["missing_receipts"])
    assert "workflow_jobs" in text or "goal" in text
    # Counts come from this fixture and stored axis_specs, not from a hardcoded live trial.
    assert pending["local_bridge"]["sample_size"] == 1
    assert pending["workflow_loop"]["sample_size"] == 0
    assert pending["channel_metering"]["sample_size"] == 3
    assert pending["local_bridge"]["min_samples"] == 8
    assert pending["workflow_loop"]["min_samples"] == 8
    assert pending["channel_metering"]["min_samples"] == 12
    progress = activation_progress(data)
    assert progress["caption"] == "待激活：桥接 1/8、工作流 0/8、计量 3/12"
    assert [axis["score"] for axis in data["axes"]] == [axis["score"] for axis in core["axes"]]
    assert all(axis["id"] in LEGACY_IDS for axis in data["axes"])
    # Cache hits, missing traces, and isolated receipts must not become a 0-score new axis.
    assert "local_bridge" not in [axis["id"] for axis in data["axes"]]


def test_trend_alignment_marks_unsampled_dimensions():
    seven = extend_radar_snapshot(_core_snapshot(), _bundle(), NOW)[0]
    seven["snapshot_id"] = 1
    ten = extend_radar_snapshot(_core_snapshot(), _bundle(bridge=_enough_bridge(), workflow=_workflow_bundle(),
                                                         channel=_enough_channel()), NOW + 3, previous=seven)[0]
    ten["snapshot_id"] = 2
    series = align_radar_trend([seven, ten])
    assert series[0]["points"]["resilience"]["score"] == 80
    assert series[0]["points"]["local_bridge"]["status"] == STATUS_UNSAMPLED
    assert series[0]["points"]["channel_metering"]["score"] is None
    assert series[1]["points"]["local_bridge"]["status"] == STATUS_ACTIVE
    assert series[1]["points"]["channel_metering"]["score"] is not None


def test_collect_extended_evidence_from_sqlite_and_old_receipt_table():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute("""CREATE TABLE v2_completion_receipts (
        id INTEGER PRIMARY KEY, created_at REAL, elapsed_ms REAL, status INTEGER,
        outcome TEXT, cache TEXT, slot TEXT, quota REAL, usage TEXT, attempts TEXT)""")
    db.execute("""INSERT INTO v2_completion_receipts VALUES (1,?,?,200,'completed','miss','deepseek',NULL,?,?)""",
               (NOW - 10, 100.0, json.dumps({"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}),
                json.dumps([{"slot": "deepseek", "status": 200, "ok": True, "ms": 90}])))
    db.execute("""CREATE TABLE v2_dispatch_tasks (
        id TEXT, engine TEXT, slot TEXT, status TEXT, created_at REAL, finished_at REAL,
        elapsed_ms REAL, live INTEGER, attempts TEXT, code TEXT)""")
    db.execute("""INSERT INTO v2_dispatch_tasks VALUES ('dt_1','codex','codex_2','succeeded',?,?,9528.6,1,?,NULL)""",
               (NOW - 9, NOW - 8, json.dumps([{"slot": "codex_2", "status": "succeeded", "code": None, "ms": 9528.6}])))
    evidence = collect_extended_evidence(db, NOW)
    assert evidence["workflow"]["source_missing"] is True
    assert any(row["slot"] == "deepseek" for row in evidence["channel"])
    assert all(row["has_trace"] is False or row["trace_id"] in (None, 1, "1") for row in evidence["channel"])
    assert any(row["slot"] == "codex_2" and row["operation"] == "task" for row in evidence["bridge"])
    data, _ = extend_radar_snapshot(_core_snapshot(), evidence, NOW)
    pending = {item["id"]: item["missing_receipts"] for item in data["pending_dimensions"]}
    assert "channel_metering" in pending and any("trace_id" in item or "gemini" in item for item in pending["channel_metering"])


def test_evidence_items_are_traceable():
    data, _ = extend_radar_snapshot(
        _core_snapshot(),
        _bundle(bridge=_enough_bridge(), workflow=_workflow_bundle(), channel=_enough_channel()),
        NOW)
    for axis in data["axes"]:
        if axis["id"] in LEGACY_IDS:
            continue
        assert axis["scoring_version"] == SCORING_VERSION
        for point in axis["evidence"]:
            assert point["weight"] > 0
            assert "contribution" in point and "status" in point
            assert point["source_table"]
            assert point["trace_id"] or point["trace_ids"]


def test_activation_progress_does_not_invent_live_samples_or_zero_scores():
    core = _core_snapshot()
    encoded = json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    progress = activation_progress(core)
    assert progress["legacy_note"] == LEGACY_ACTIVATION_NOTE
    assert progress["items"] == []
    assert json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")) == encoded

    eight, _ = extend_radar_snapshot(core, _bundle(bridge=_enough_bridge()), NOW)
    progress = activation_progress(eight)
    labels = {item["id"]: item["text"] for item in progress["items"] if item["status"] == STATUS_PENDING}
    assert "local_bridge" not in labels
    assert labels["workflow_loop"].startswith("工作流 ")
    assert labels["channel_metering"].startswith("计量 ")
    assert eight["axes"][-1]["id"] == "local_bridge"
    assert eight["axes"][-1]["score"] not in (0, None) or eight["axes"][-1]["status"] == STATUS_STALE
    viewed = snapshot_view(eight)
    assert viewed["pending_dimensions"][0]["min_samples"] == 8
    assert "sample_size" in viewed["axes"][-1]
    stored = json.dumps(eight, sort_keys=True)
    viewed["pending_dimensions"][0]["sample_size"] = 99
    viewed["axes"][-1]["missing_receipts"].append("projection only")
    viewed["axis_specs"][0]["weights"][0][1] = 0
    assert json.dumps(eight, sort_keys=True) == stored


def test_channel_requires_fresh_official_usage_and_excludes_estimates_and_cache():
    usage = json.dumps({"input_tokens": 3, "output_tokens": 2})
    estimated = json.dumps({"input_tokens": 3, "output_tokens": 2, "source": "mock"})
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    try:
        db.execute("""CREATE TABLE route_attempts (
            id INTEGER PRIMARY KEY, surface TEXT, created_at REAL, status INTEGER, outcome TEXT,
            cache TEXT, slot TEXT, usage TEXT, usage_source TEXT, attempts TEXT, trace_id TEXT,
            sse_complete INTEGER, labeled_class TEXT, interrupt_class TEXT)""")
        for index, row in enumerate(_enough_channel(), 1):
            label = row["labeled_class"]
            db.execute("INSERT INTO route_attempts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                index, "v1", row["created_at"], row["status"], row["outcome"], "miss", row["slot"],
                estimated if index % 2 else usage, None if index % 2 else " Estimated ",
                json.dumps(row["attempts"]), row["trace_id"], int(row["sse_complete"]), label, label,
            ))
        db.execute("""INSERT INTO route_attempts
            SELECT 17, surface, created_at, status, outcome, 'hit', slot, ?, 'provider',
                   attempts, trace_id, sse_complete, labeled_class, interrupt_class
            FROM route_attempts WHERE id=1""", (usage,))

        def project():
            data, _ = extend_radar_snapshot(_core_snapshot(), collect_extended_evidence(db, NOW), NOW)
            return data

        pending = next(axis for axis in project()["pending_dimensions"] if axis["id"] == "channel_metering")
        assert pending["sample_size"] == 0
        db.execute("UPDATE route_attempts SET usage_source=NULL, usage=NULL WHERE cache='miss'")
        db.execute("UPDATE route_attempts SET usage=? WHERE cache='miss' AND id<=7", (usage,))
        pending = next(axis for axis in project()["pending_dimensions"] if axis["id"] == "channel_metering")
        assert pending["sample_size"] == 16
        assert "fresh official usage coverage 43.8% < 50%" in pending["missing_receipts"]
        db.execute("UPDATE route_attempts SET usage=? WHERE id=8", (usage,))
        active = next(axis for axis in project()["axes"] if axis["id"] == "channel_metering")
        assert active["sample_size"] == 16 and active["status"] == STATUS_ACTIVE
    finally:
        db.close()
