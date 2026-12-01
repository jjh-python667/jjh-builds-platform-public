"""Public 7→10 radar evolution: formulas, activation, and snapshot compatibility.

The original seven-dimension rubric (``core.evolution_model.score_radar``,
``RUBRIC_VERSION = 2``) is left unchanged. This module appends up to three
new axes, enables them only on real evidence, and keeps historical 7-axis
snapshot bodies bit-identical on replay.

Scoring version
    ``10d-v1`` — additive snapshot schema. ``rubric_version`` stays 2.

New axes (canonical order, reserved positions once activated)
    1. ``local_bridge`` 本地桥接可靠性
    2. ``workflow_loop`` 工作流执行闭环
    3. ``channel_metering`` 跨渠道计量质量

Display status
    待激活 — never activated, evidence missing or below threshold (not drawn).
    待复验 — previously activated, evidence stale or source interrupted (drawn).
    已激活 — activated and currently fresh enough to score (drawn).
    未采样 — trend comparison placeholder when a snapshot has no such dimension.
"""
from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timezone

from .evolution_model import DIMENSIONS, RUBRIC_VERSION, utc_iso


def half_life_credit(age, ttl):
    # Same formula as core.intelligence.autonomous_evolver.half_life_credit.
    return 1.0 if age <= ttl else 2 ** (-(age - ttl) / (4 * ttl))


SCORING_VERSION = "10d-v1"
LEGACY_RUBRIC = RUBRIC_VERSION
DAY = 86400
STATUS_PENDING = "待激活"
STATUS_STALE = "待复验"
STATUS_ACTIVE = "已激活"
STATUS_UNSAMPLED = "未采样"

BRIDGE_NODES = ("codex_1", "codex_2", "grokbot", "cursor")
BRIDGE_CLASSES = ("handshake", "task")
WORKFLOW_CLASSES = {
    "goal": frozenset({"inspect", "goal"}),
    "archive": frozenset({"archive"}),
    "night": frozenset({"night", "night_schedule"}),
    "protected": frozenset({"protected_vm", "protected"}),
}
CHANNEL_SLOTS = ("deepseek", "bailian", "gemini", "anthropic")
INTERRUPT_CLASSES = frozenset({
    "client_cancel", "upstream_cutoff", "stream_error", "timeout", "rate_limit",
})
HANDSHAKE_OPS = frozenset({
    "handshake", "hello", "acp_initialize", "acp_hello", "initialize",
})
TASK_OPS = frozenset({
    "task", "invoke", "prompt", "execute", "chat", "completion", "dispatch",
})
COMPLETED_OUTCOMES = frozenset({"completed", "succeeded", "success"})
CACHE_HITS = frozenset({"hit", "cache_hit"})


def _spec(axis_id, label, formula, weights, min_samples, min_coverage, ttl, extra):
    return {
        "id": axis_id, "label": label, "formula": formula, "weights": weights,
        "min_samples": min_samples, "min_coverage": min_coverage, "ttl": ttl,
        **extra,
    }


AXIS_SPECS = (
    _spec(
        "local_bridge", "本地桥接可靠性",
        "100 * (0.25*handshake_success + 0.25*task_success + 0.20*latency_credit "
        "+ 0.15*timeout_cancel_receipt + 0.15*slot_switch_receipt) * freshness; "
        "handshake and task are scored separately; freshness uses half-life after TTL.",
        (("bridge_handshake", 25), ("bridge_task", 25), ("bridge_latency", 20),
         ("bridge_timeout_cancel", 15), ("bridge_slot_switch", 15)),
        8, 0.5, 7 * DAY,
        {
            "min_class_samples": {"handshake": 3, "task": 3},
            "min_nodes": 2,
            "requires": (
                "route_attempts.surface=bridge handshake receipts with trace_id "
                "for Codex 1/2, GrokBot and Cursor",
                "route_attempts.surface=bridge task execution receipts with latency",
                "timeout receipts (code/status=timeout) with matching slot release",
                "cancel receipts (code/status=cancelled) with matching slot release",
                "slot-switch receipts (switched_from or slot_switch) when a node changes",
            ),
        },
    ),
    _spec(
        "workflow_loop", "工作流执行闭环",
        "100 * (0.25*completion + 0.20*checkpoint_resume + 0.20*cancel_effective "
        "+ 0.20*crash_recovery + 0.15*(1-duplicate_run_rate)) * freshness.",
        (("workflow_completion", 25), ("workflow_resume", 20), ("workflow_cancel", 20),
         ("workflow_crash_recovery", 20), ("workflow_duplicate_rate", 15)),
        8, 0.75, 14 * DAY,
        {
            "min_classes": 3,
            "required_events": ("resume", "cancel", "crash_recovery"),
            "requires": (
                "workflow_jobs/workflow_transitions /goal (kind=inspect|goal) terminal receipts",
                "archive workflow terminal receipts (kind=archive)",
                "night scheduler receipts (kind=night|night_schedule or window_policy=night_only)",
                "protected-task receipts (kind=protected_vm|protected)",
                "checkpoint resume transitions (event=resume with checkpoint_id)",
                "cancel transitions that reach cancelled and do not continue",
                "crash-recovery receipts (INTERRUPTED_ON_RESTART or event=interrupt then recovered)",
            ),
        },
    ),
    _spec(
        "channel_metering", "跨渠道计量质量",
        "100 * (0.30*sse_completion + 0.25*official_usage + 0.25*trace_id_match "
        "+ 0.20*interrupt_class_accuracy) * freshness. Cached and estimated samples are excluded. "
        "Activation requires all four /v1 channels and at least 50% fresh official usage coverage.",
        (("meter_sse_completion", 30), ("meter_official_usage", 25),
         ("meter_trace_match", 25), ("meter_interrupt_class", 20)),
        12, 1.0, 7 * DAY,
        {
            "channels": CHANNEL_SLOTS,
            "min_per_channel": 2,
            "min_interrupt_samples": 3,
            "min_official_usage_percent": 50,
            "requires": (
                "v2_completion_receipts or route_attempts(surface=v1) for deepseek",
                "same table receipts for bailian",
                "same table receipts for gemini",
                "same table receipts for anthropic",
                "official usage objects (prompt/completion or input/output tokens), not estimated",
                "trace_id present and matching on the receipt and attempt payload",
                "explicit SSE completion frames (sse_complete/finish_reason/done event)",
                "labeled mid-stream interrupt classifications in "
                "{client_cancel,upstream_cutoff,stream_error,timeout,rate_limit}",
            ),
        },
    ),
)
AXIS_BY_ID = {spec["id"]: spec for spec in AXIS_SPECS}


def replay_snapshot(body):
    """Return a historical snapshot body unchanged (no field injection)."""
    if not isinstance(body, dict):
        raise TypeError("snapshot body must be a dict")
    return body


def project_legacy_v2(snapshot):
    """Downgrade a snapshot to the v2 7-axis projection used before 10d-v1."""
    legacy_ids = {axis.id for axis in DIMENSIONS}
    axes = [axis for axis in snapshot.get("axes") or [] if axis.get("id") in legacy_ids]
    keep = ("rubric_version", "computed_at", "trigger", "references",
            "previous_snapshot_id", "recommendations", "era", "evo_index", "navigation_ms")
    data = {key: snapshot[key] for key in keep if key in snapshot}
    data["rubric_version"] = snapshot.get("rubric_version", LEGACY_RUBRIC)
    data["axes"] = axes
    return data


def snapshot_view(snapshot):
    """Display copy for the instrument. 10d keys are copied only when stored."""
    if not isinstance(snapshot, dict):
        raise TypeError("snapshot body must be a dict")
    axes = []
    axis_keys = (
        "id", "label", "score", "delta", "coverage", "status",
        "sample_size", "missing_receipts", "activated_at", "activated_at_iso",
        "scoring_version",
    )
    for axis in snapshot.get("axes") or []:
        if not isinstance(axis, dict):
            continue
        axes.append({key: copy.deepcopy(axis[key]) for key in axis_keys if key in axis})
    view = {"axes": axes}
    for key in ("scoring_version", "rubric_version", "dimensions", "pending_dimensions", "axis_specs"):
        if key in snapshot:
            view[key] = copy.deepcopy(snapshot[key])
    return view


PROGRESS_SHORT_LABELS = {
    "local_bridge": "桥接",
    "workflow_loop": "工作流",
    "channel_metering": "计量",
}
LEGACY_ACTIVATION_NOTE = "旧七轴快照，激活进度将在下次评估后显示"


def activation_progress(snapshot):
    """Read-only activation progress. Never invents scores or live samples."""
    if not isinstance(snapshot, dict):
        raise TypeError("snapshot body must be a dict")
    declared = "pending_dimensions" in snapshot
    if not declared and not snapshot.get("scoring_version"):
        if "rubric_version" in snapshot:
            return {
                "declared": False,
                "legacy_note": LEGACY_ACTIVATION_NOTE,
                "items": [],
                "caption": LEGACY_ACTIVATION_NOTE,
            }
        return {"declared": False, "legacy_note": None, "items": [], "caption": ""}
    specs = {
        item["id"]: item
        for item in snapshot.get("axis_specs") or []
        if isinstance(item, dict) and item.get("id")
    }

    def _number(value):
        return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    items = []

    def add(item, status):
        axis_id = item.get("id")
        min_samples = _number(item.get("min_samples"))
        if min_samples is None and axis_id in specs:
            min_samples = _number(specs[axis_id].get("min_samples"))
        sample = _number(item.get("sample_size"))
        coverage = _number(item.get("coverage"))
        missing = list(item.get("missing_receipts") or [])
        short = PROGRESS_SHORT_LABELS.get(axis_id, item.get("label") or axis_id or "")
        if sample is not None and min_samples is not None:
            ratio = f"{int(sample)}/{int(min_samples)}"
        elif sample is not None:
            ratio = f"{int(sample)} 份样本"
        else:
            ratio = None
        text = f"{short} {ratio}" if ratio else short
        if status == STATUS_STALE and "待复验" not in text:
            text = f"{text} 待复验"
        items.append({
            "id": axis_id,
            "label": item.get("label") or axis_id,
            "short_label": short,
            "status": status,
            "sample_size": sample,
            "min_samples": min_samples,
            "coverage": coverage,
            "missing_receipts": missing,
            "text": text,
        })

    for item in snapshot.get("pending_dimensions") or []:
        if isinstance(item, dict):
            add(item, STATUS_PENDING)
    pending_ids = {item["id"] for item in items}
    for axis in snapshot.get("axes") or []:
        if isinstance(axis, dict) and axis.get("status") == STATUS_STALE and axis.get("id") not in pending_ids:
            add(axis, STATUS_STALE)
    pending_text = [item["text"] for item in items if item["status"] == STATUS_PENDING]
    caption = ("待激活：" + ("、".join(pending_text) if pending_text else "无")) if declared else ""
    return {"declared": declared, "legacy_note": None, "items": items, "caption": caption}


def align_radar_trend(snapshots):
    """Align history by dimension id. Missing entries are 未采样."""
    series = []
    for snapshot in snapshots:
        by_id = {axis["id"]: axis for axis in snapshot.get("axes") or []}
        dimensions = snapshot.get("dimensions")
        if not dimensions:
            dimensions = [{"id": axis["id"], "label": axis.get("label"), "index": index}
                          for index, axis in enumerate(snapshot.get("axes") or [])]
        known = {item["id"] for item in dimensions}
        row = {
            "snapshot_id": snapshot.get("snapshot_id"),
            "computed_at": snapshot.get("computed_at"),
            "scoring_version": snapshot.get("scoring_version"),
            "rubric_version": snapshot.get("rubric_version"),
            "points": {},
        }
        for spec in list(DIMENSIONS) + list(AXIS_SPECS):
            axis_id = spec["id"] if isinstance(spec, dict) else spec.id
            label = spec["label"] if isinstance(spec, dict) else spec.label
            axis = by_id.get(axis_id)
            if axis is None and axis_id not in known:
                row["points"][axis_id] = {"id": axis_id, "label": label, "status": STATUS_UNSAMPLED,
                                          "score": None}
            elif axis is None:
                row["points"][axis_id] = {"id": axis_id, "label": label, "status": STATUS_PENDING,
                                          "score": None}
            else:
                row["points"][axis_id] = {
                    "id": axis_id, "label": axis.get("label", label),
                    "status": axis.get("status") or STATUS_ACTIVE,
                    "score": axis.get("score"),
                }
        series.append(row)
    return series


def collect_extended_evidence(db, now):
    """Read-only harvest of bridge, workflow, and /v1 metering receipts."""
    tables = {row[0] for row in db.execute(
        "SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    return {
        "collected_at": now,
        "tables": sorted(tables),
        "bridge": _collect_bridge(db, tables),
        "workflow": _collect_workflow(db, tables),
        "channel": _collect_channel(db, tables),
        "sources_missing": _missing_sources(tables),
    }


def extend_radar_snapshot(data, evidence, now, previous=None, prior_activation=None):
    """Append new axes that are already active or that now meet the threshold."""
    activation = dict(prior_activation or {})
    if previous and previous.get("activation"):
        for key, value in previous["activation"].items():
            activation.setdefault(key, value)
    core_axes = list(data["axes"])
    extended, pending = [], []
    for spec in AXIS_SPECS:
        axis, ready, missing = _score_new_axis(spec, evidence, now, previous, activation)
        was_active = spec["id"] in activation
        if ready and not was_active:
            activation[spec["id"]] = {
                "activated_at": now,
                "activated_at_iso": utc_iso(now),
                "scoring_version": SCORING_VERSION,
            }
        if ready or was_active:
            record = activation[spec["id"]]
            axis["activated_at"] = record["activated_at"]
            axis["activated_at_iso"] = record.get("activated_at_iso") or utc_iso(record["activated_at"])
            axis["scoring_version"] = SCORING_VERSION
            if not ready:
                axis["status"] = STATUS_STALE
            extended.append(axis)
        else:
            pending.append({
                "id": spec["id"], "label": spec["label"], "status": STATUS_PENDING,
                "scoring_version": SCORING_VERSION, "missing_receipts": missing,
                "sample_size": axis.get("sample_size", 0),
                "coverage": axis.get("coverage", 0),
                "min_samples": spec["min_samples"],
                "min_coverage": spec["min_coverage"],
            })
    dimensions = []
    for index, axis in enumerate(list(DIMENSIONS)):
        current = core_axes[index]
        stale = all(item.get("status") in {"stale", "missing", "future"} for item in current.get("evidence") or [])
        dimensions.append({
            "id": axis.id, "label": axis.label, "index": index,
            "status": STATUS_STALE if stale and current.get("coverage") == 0 else STATUS_ACTIVE,
            "scoring_version": f"rubric-{LEGACY_RUBRIC}",
            "activated_at": None,
        })
    for offset, axis in enumerate(extended, start=len(DIMENSIONS)):
        dimensions.append({
            "id": axis["id"], "label": axis["label"], "index": offset,
            "status": axis["status"], "scoring_version": SCORING_VERSION,
            "activated_at": axis.get("activated_at_iso"),
        })
    data = {
        **data,
        "rubric_version": data.get("rubric_version", LEGACY_RUBRIC),
        "scoring_version": SCORING_VERSION,
        "dimensions": dimensions,
        "axes": core_axes + extended,
        "pending_dimensions": pending,
        "activation": activation,
        "axis_specs": [
            {"id": spec["id"], "label": spec["label"], "formula": spec["formula"],
             "min_samples": spec["min_samples"], "min_coverage": spec["min_coverage"],
             "ttl": spec["ttl"], "weights": [list(item) for item in spec["weights"]]}
            for spec in AXIS_SPECS
        ],
    }
    return data, activation


def _missing_sources(tables):
    missing = []
    if "route_attempts" not in tables and "v2_completion_receipts" not in tables:
        missing.append("route_attempts_or_v2_completion_receipts")
    if "route_attempts" not in tables and "v2_dispatch_tasks" not in tables:
        missing.append("route_attempts.surface=bridge")
    if "workflow_jobs" not in tables:
        missing.append("workflow_jobs")
    if "workflow_transitions" not in tables:
        missing.append("workflow_transitions")
    if "workflow_checkpoints" not in tables:
        missing.append("workflow_checkpoints")
    return missing


def _columns(db, table):
    return {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def _load_json(value, default):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return default
    return default


def _collect_bridge(db, tables):
    receipts = []
    if "route_attempts" in tables:
        columns = _columns(db, "route_attempts")
        surface = "AND surface='bridge'" if "surface" in columns else ""
        query = f"""SELECT * FROM route_attempts WHERE 1=1 {surface} ORDER BY created_at"""
        try:
            rows = db.execute(query).fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            item = dict(row)
            attempts = _load_json(item.get("attempts"), [])
            if not attempts:
                attempts = [_attempt_from_route_row(item, default_op="task")]
            group = [_normalize_bridge(item, attempt, "route_attempts") for attempt in attempts]
            _mark_slot_switches(group)
            receipts.extend(group)
    if "v2_dispatch_tasks" in tables:
        try:
            rows = db.execute("SELECT * FROM v2_dispatch_tasks").fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            item = dict(row)
            if item.get("engine") == "api" or item.get("live") == 0:
                continue
            attempts = _load_json(item.get("attempts"), []) or [_attempt_from_dispatch(item)]
            group = [_normalize_bridge(item, attempt, "v2_dispatch_tasks") for attempt in attempts]
            _mark_slot_switches(group)
            receipts.extend(group)
    return receipts


def _mark_slot_switches(receipts):
    """Recover slot-switch evidence when writers omitted switched_from flags."""
    previous = None
    for row in receipts:
        if row.get("slot_switch") or row.get("switched_from"):
            previous = row.get("slot") or previous
            continue
        if previous and row.get("slot") and previous != row.get("slot"):
            row["switched_from"] = previous
            row["slot_switch"] = True
        previous = row.get("slot") or previous


def _attempt_from_route_row(item, default_op):
    return {
        "slot": item.get("slot"),
        "status": item.get("outcome") or item.get("status"),
        "ms": item.get("elapsed_ms"),
        "code": item.get("code"),
        "operation": item.get("operation") or default_op,
        "ok": item.get("outcome") in COMPLETED_OUTCOMES or item.get("status") in (200, "succeeded"),
    }


def _attempt_from_dispatch(item):
    return {
        "slot": item.get("slot"),
        "status": item.get("status"),
        "ms": item.get("elapsed_ms"),
        "code": item.get("code"),
        "operation": "task",
        "ok": item.get("status") == "succeeded",
    }


def _normalize_bridge(row, attempt, table):
    slot = attempt.get("slot") or row.get("slot")
    operation = str(attempt.get("operation") or attempt.get("kind") or attempt.get("phase")
                    or attempt.get("op") or "").strip().lower()
    if operation in HANDSHAKE_OPS:
        kind = "handshake"
    elif operation in TASK_OPS or not operation:
        kind = "task" if table == "v2_dispatch_tasks" or operation in TASK_OPS else "task"
        if not operation and table == "route_attempts" and attempt.get("handshake"):
            kind = "handshake"
    else:
        kind = "task"
    status = attempt.get("status")
    code = attempt.get("code") or row.get("code")
    ok = attempt.get("ok")
    if ok is None:
        ok = status in ("succeeded", "success", 200, "200") or status is True
    text = f"{status} {code}".lower()
    if "cancel" in text:
        event = "cancel"
        ok = False
    elif "timeout" in text or "timed_out" in text:
        event = "timeout"
        ok = False
    elif ok:
        event = "success"
    else:
        event = "failure"
    switched = attempt.get("switched_from") or attempt.get("previous_slot")
    if attempt.get("slot_switch") or (switched and switched != slot):
        switch = True
    else:
        switch = False
    trace = (attempt.get("trace_id") or row.get("trace_id") or row.get("id"))
    created = attempt.get("created_at") or row.get("created_at") or row.get("finished_at")
    try:
        latency = float(attempt.get("ms")) if attempt.get("ms") is not None else None
    except (TypeError, ValueError):
        latency = None
    return {
        "source_table": table,
        "row_ref": row.get("id") or row.get("trace_id"),
        "trace_id": str(trace) if trace else None,
        "slot": slot,
        "operation": kind,
        "event": event,
        "ok": bool(ok) and event == "success",
        "ms": latency,
        "code": code,
        "switched_from": switched if switch else None,
        "slot_switch": switch,
        "created_at": created,
        "has_trace": bool(row.get("trace_id") or attempt.get("trace_id")),
    }


def _collect_workflow(db, tables):
    if "workflow_jobs" not in tables:
        return {"jobs": [], "transitions": [], "checkpoints": [], "source_missing": True}
    try:
        jobs = [dict(row) for row in db.execute("SELECT * FROM workflow_jobs")]
    except sqlite3.Error:
        jobs = []
    transitions, checkpoints = [], []
    if "workflow_transitions" in tables:
        try:
            transitions = [dict(row) for row in db.execute("SELECT * FROM workflow_transitions")]
        except sqlite3.Error:
            transitions = []
    if "workflow_checkpoints" in tables:
        try:
            checkpoints = [dict(row) for row in db.execute("SELECT * FROM workflow_checkpoints")]
        except sqlite3.Error:
            checkpoints = []
    for job in jobs:
        job["request"] = _load_json(job.get("request"), {})
        job["result"] = _load_json(job.get("result"), None)
    return {"jobs": jobs, "transitions": transitions, "checkpoints": checkpoints, "source_missing": False}


def _collect_channel(db, tables):
    receipts = []
    seen = set()

    def add(table, query):
        if table not in tables:
            return
        columns = _columns(db, table)
        try:
            rows = db.execute(query).fetchall()
        except sqlite3.Error:
            return
        for row in rows:
            item = dict(row)
            key = (
                item.get("trace_id"), item.get("created_at"), item.get("slot"),
                item.get("elapsed_ms"), item.get("cache"), item.get("outcome"),
                item.get("status"),
            )
            if key in seen:
                continue
            seen.add(key)
            receipts.append(_normalize_channel(item, table, columns))

    if "route_attempts" in tables:
        columns = _columns(db, "route_attempts")
        surface = "AND surface='v1'" if "surface" in columns else ""
        add("route_attempts", f"SELECT * FROM route_attempts WHERE 1=1 {surface}")
    # Always also read the legacy receipt table/view. Previously this branch was
    # an ``elif``, so official /v1 rows stored only in v2_completion_receipts were
    # dropped whenever route_attempts existed (even if it held only bridge rows).
    add("v2_completion_receipts", "SELECT * FROM v2_completion_receipts")
    return receipts


def _normalize_channel(row, table, columns):
    usage = _load_json(row.get("usage"), None)
    attempts = _load_json(row.get("attempts"), [])
    finish = row.get("finish_reason")
    sse = row.get("sse_complete")
    if sse is None:
        sse = _infer_sse(row, attempts, finish)
    labeled = row.get("labeled_class") or row.get("expected_class") or row.get("interrupt_label")
    inferred = row.get("interrupt_class") or _infer_interrupt(row)
    cache = str(row.get("cache") or "").lower()
    slot = row.get("slot")
    is_cache = cache in CACHE_HITS or (slot is None and cache == "hit")
    sources = (row.get("usage_source"), row.get("source"),
               usage.get("source") if isinstance(usage, dict) else None,
               usage.get("usage_source") if isinstance(usage, dict) else None)
    estimated = any(isinstance(source, str) and source.strip().lower() in {"estimated", "mock"}
                    for source in sources)
    official = not estimated and _official_usage(usage)
    trace = row.get("trace_id") if "trace_id" in columns else row.get("trace_id")
    attempt_trace = None
    if isinstance(attempts, list):
        for item in attempts:
            if isinstance(item, dict) and item.get("trace_id"):
                attempt_trace = item.get("trace_id")
                break
    elif isinstance(attempts, dict):
        attempt_trace = attempts.get("trace_id")
    match = bool(trace) and (attempt_trace in (None, trace) or attempt_trace == trace)
    if trace and attempt_trace is None and "trace_id" in columns:
        match = True
    elif not trace:
        match = False
    return {
        "source_table": table,
        "row_ref": row.get("id") or row.get("trace_id"),
        "trace_id": trace,
        "created_at": row.get("created_at"),
        "slot": slot,
        "outcome": row.get("outcome"),
        "status": row.get("status"),
        "cache": cache,
        "is_cache_hit": is_cache,
        "is_estimated_usage": estimated,
        "usage": usage,
        "official_usage": official,
        "sse_complete": bool(sse) if sse is not None else False,
        "sse_explicit": sse is not None and (
            row.get("sse_complete") is not None or finish is not None
            or _has_done_event(attempts)),
        "interrupt_class": inferred,
        "labeled_class": labeled,
        "class_match": (labeled in INTERRUPT_CLASSES and labeled == inferred) if labeled else None,
        "trace_match": match,
        "has_trace": bool(trace),
        "attempts": attempts,
    }


def _has_done_event(attempts):
    items = attempts if isinstance(attempts, list) else [attempts]
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("event", "frame", "type", "sse"):
            value = str(item.get(key) or "").lower()
            if value in {"done", "complete", "completed", "finish"}:
                return True
        if item.get("sse_complete") or item.get("finish_reason"):
            return True
    return False


def _infer_sse(row, attempts, finish):
    if row.get("sse_complete") is not None:
        return bool(row.get("sse_complete"))
    if finish:
        return True
    if _has_done_event(attempts):
        return True
    if row.get("outcome") in COMPLETED_OUTCOMES and row.get("status") in (200, "200", "succeeded"):
        return None  # weak proxy only; not an explicit SSE frame
    if str(row.get("outcome") or "").startswith("stream") or row.get("outcome") in {"stream_interrupted", "interrupted"}:
        return False
    return None


def _official_usage(usage):
    if not isinstance(usage, dict):
        return False
    token_pairs = (("prompt_tokens", "completion_tokens"), ("input_tokens", "output_tokens"))
    return any(all(type(usage.get(key)) is int and usage[key] >= 0 for key in pair)
               for pair in token_pairs)


def _infer_interrupt(row):
    labeled = row.get("interrupt_class")
    if labeled in INTERRUPT_CLASSES:
        return labeled
    text = " ".join(
        str(row.get(key) or "")
        for key in ("outcome", "code", "status", "error", "labeled_class", "finish_reason")
    ).lower()
    if "429" in text or "rate_limit" in text:
        return "rate_limit"
    if "cancel" in text or "client_disconnected" in text or "client_cancel" in text:
        return "client_cancel"
    if "timeout" in text or "timed_out" in text:
        return "timeout"
    if "upstream_cutoff" in text or "cutoff" in text:
        return "upstream_cutoff"
    if "stream_error" in text or "stream_interrupted" in text or "interrupted" in text:
        return "stream_error"
    return None


def _fresh(created_at, now, ttl):
    if created_at is None:
        return False, None, 0.0, "missing"
    age = now - created_at
    if age < 0:
        return False, age, 0.0, "future"
    if age > ttl:
        return False, age, half_life_credit(age, ttl), "stale"
    return True, age, 1.0 if age <= ttl else half_life_credit(age, ttl), "measured"


def _point(metric_id, label, weight, value, status, freshness, samples, source_table, traces, measured_at, receipts=None, extra=None):
    contribution = (value or 0) * weight * freshness / 100 if status in {"measured", "stale"} and value is not None else 0.0
    point = {
        "id": metric_id, "label": label, "weight": weight, "value": value,
        "status": status, "freshness": freshness, "contribution": contribution,
        "sample_size": samples, "source_table": source_table,
        "trace_id": traces[0] if traces else None,
        "trace_ids": traces[:24],
        "measured_at": measured_at,
        "receipts": receipts or [],
    }
    if extra:
        point.update(extra)
    return point


def _score_new_axis(spec, evidence, now, previous, activation):
    if spec["id"] == "local_bridge":
        return _score_bridge(spec, evidence, now, previous)
    if spec["id"] == "workflow_loop":
        return _score_workflow(spec, evidence, now, previous)
    return _score_channel(spec, evidence, now, previous)


def _axis_shell(spec, evidence_points, status, sample_size, coverage, now, previous, missing):
    score = round(sum(item["contribution"] for item in evidence_points), 1)
    prior = None
    if previous:
        prior = next((axis for axis in previous.get("axes") or [] if axis["id"] == spec["id"]), None)
    delta = round(score - prior["score"], 1) if prior and prior.get("score") is not None else None
    changed_at = prior["changed_at"] if prior and delta == 0 else now
    axis = {
        "id": spec["id"], "label": spec["label"], "score": score, "delta": delta,
        "coverage": coverage, "changed_at": changed_at, "lagging": False,
        "status": status, "sample_size": sample_size, "evidence": evidence_points,
        "missing_receipts": missing, "scoring_version": SCORING_VERSION,
    }
    return axis


def _score_bridge(spec, evidence, now, previous):
    ttl = spec["ttl"]
    rows = [row for row in evidence.get("bridge") or [] if row.get("slot") in BRIDGE_NODES]
    fresh = [row for row in rows if _fresh(row.get("created_at"), now, ttl)[0]]
    usable = [row for row in rows if _fresh(row.get("created_at"), now, ttl)[3] in {"measured", "stale"}]
    missing = []
    by_node_class = {(node, kind): [] for node in BRIDGE_NODES for kind in BRIDGE_CLASSES}
    for row in fresh:
        key = (row.get("slot"), row.get("operation"))
        if key in by_node_class:
            by_node_class[key].append(row)
    handshake = [row for row in usable if row["operation"] == "handshake"]
    task = [row for row in usable if row["operation"] == "task"]
    nodes = {row["slot"] for row in fresh}
    cells = sum(1 for items in by_node_class.values() if items)
    coverage = cells / 8
    sample_size = len(fresh)
    handshake_fresh = [row for row in fresh if row["operation"] == "handshake"]
    task_fresh = [row for row in fresh if row["operation"] == "task"]

    def rate(items):
        if not items:
            return None, "missing", 0.0, 0
        latest = max(item["created_at"] for item in items if item.get("created_at") is not None)
        _ok, _age, freshness, status = _fresh(latest, now, ttl)
        status = "measured" if status == "measured" else status
        return 100.0 * sum(item["ok"] for item in items) / len(items), status, freshness, len(items)

    h_val, h_status, h_fresh, h_n = rate(handshake)
    t_val, t_status, t_fresh, t_n = rate(task)
    task_ms = [row["ms"] for row in task if row.get("ms") is not None]
    if task_ms:
        task_ms.sort()
        p95 = task_ms[min(len(task_ms) - 1, max(0, int(round((len(task_ms) - 1) * 0.95))))]
        latency_val = max(0.0, min(100.0, 100.0 / (1.0 + p95 / 1000.0)))
        latency_status, latency_fresh = "measured", t_fresh
    else:
        p95, latency_val, latency_status, latency_fresh = None, None, "missing", 0.0
    timeouts = [row for row in usable if row["event"] == "timeout"]
    cancels = [row for row in usable if row["event"] == "cancel"]
    timeouts_fresh = [row for row in fresh if row["event"] == "timeout"]
    cancels_fresh = [row for row in fresh if row["event"] == "cancel"]
    # A receipt is integral when it carries a trace and a slot.
    def receipt_rate(items, label):
        if not items:
            return None, "missing", 0.0, 0, f"{label} receipts"
        good = [row for row in items if row.get("has_trace") and row.get("slot")]
        latest = max(item["created_at"] for item in items if item.get("created_at") is not None)
        return 100.0 * len(good) / len(items), "measured", _fresh(latest, now, ttl)[2], len(items), None

    to_val, to_st, to_fr, to_n, to_miss = receipt_rate(timeouts, "timeout")
    ca_val, ca_st, ca_fr, ca_n, ca_miss = receipt_rate(cancels, "cancel")
    if to_val is None and ca_val is None:
        tc_val, tc_st, tc_fr, tc_n = None, "missing", 0.0, 0
    else:
        parts = [val for val in (to_val, ca_val) if val is not None]
        tc_val = sum(parts) / len(parts)
        tc_st, tc_fr = "measured", max(to_fr, ca_fr)
        tc_n = to_n + ca_n
    switches = [row for row in usable if row.get("slot_switch")]
    switches_fresh = [row for row in fresh if row.get("slot_switch")]
    if not switches:
        sw_val, sw_st, sw_fr, sw_n = None, "missing", 0.0, 0
    else:
        good = [row for row in switches if row.get("has_trace") and row.get("switched_from")]
        latest = max(item["created_at"] for item in switches if item.get("created_at") is not None)
        sw_val, sw_st, sw_fr, sw_n = 100.0 * len(good) / len(switches), "measured", _fresh(latest, now, ttl)[2], len(switches)

    traces = lambda items: [row["trace_id"] for row in items if row.get("trace_id")]
    table = "route_attempts" if any(row["source_table"] == "route_attempts" for row in rows) else (
        "v2_dispatch_tasks" if rows else None)
    measured_at = max((row["created_at"] for row in fresh if row.get("created_at") is not None), default=None)
    points = [
        _point("bridge_handshake", "握手成功率", 25, h_val, h_status, h_fresh, h_n, table, traces(handshake), measured_at),
        _point("bridge_task", "任务执行成功率", 25, t_val, t_status, t_fresh, t_n, table, traces(task), measured_at),
        _point("bridge_latency", "任务 P95 时延信用", 20, latency_val, latency_status, latency_fresh, len(task_ms), table, traces(task), measured_at, extra={"p95_ms": p95}),
        _point("bridge_timeout_cancel", "超时与取消回执完整性", 15, tc_val, tc_st, tc_fr, tc_n, table, traces(timeouts + cancels), measured_at),
        _point("bridge_slot_switch", "切槽回执完整率", 15, sw_val, sw_st, sw_fr, sw_n, table, traces(switches), measured_at),
    ]
    if sample_size < spec["min_samples"]:
        missing.append(f"fresh bridge samples {sample_size}/{spec['min_samples']}")
    if len(handshake_fresh) < spec["min_class_samples"]["handshake"]:
        missing.append("handshake receipts (operation=handshake) with trace_id, need ≥3 fresh")
    if len(task_fresh) < spec["min_class_samples"]["task"]:
        missing.append("task execution receipts with latency and trace_id, need ≥3 fresh")
    if len(nodes) < spec["min_nodes"]:
        present = ",".join(sorted(nodes)) or "none"
        missing.append(f"node coverage {len(nodes)}/{spec['min_nodes']} (have {present}; need Codex 1/2, GrokBot, Cursor)")
    if coverage < spec["min_coverage"]:
        missing.append(f"handshake×task cell coverage {coverage:.2f} < {spec['min_coverage']}")
    if not any(row.get("has_trace") for row in fresh):
        missing.append("trace_id on bridge receipts")
    if tc_st == "missing":
        missing.append("timeout receipts and cancel receipts with slot release")
    else:
        if to_miss:
            missing.append(to_miss)
        if ca_miss:
            missing.append(ca_miss)
        if to_st == "missing":
            missing.append("timeout receipts (code/status=timeout)")
        if ca_st == "missing":
            missing.append("cancel receipts (code/status=cancelled)")
    if sw_st == "missing":
        missing.append("slot-switch receipts (switched_from or slot_switch)")
    for node in BRIDGE_NODES:
        for kind in BRIDGE_CLASSES:
            if not by_node_class[(node, kind)]:
                missing.append(f"{node} {kind} receipts")
    # Unique, stable order
    seen, ordered = set(), []
    for item in missing:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    ready = not ordered
    # Activation should not require every single node×class if coverage threshold already listed;
    # the per-cell missing items are diagnostic. Ready uses the numeric gates plus timeout/cancel/switch.
    numeric_ok = (
        sample_size >= spec["min_samples"]
        and len(handshake_fresh) >= spec["min_class_samples"]["handshake"]
        and len(task_fresh) >= spec["min_class_samples"]["task"]
        and len(nodes) >= spec["min_nodes"]
        and coverage >= spec["min_coverage"]
        and any(row.get("has_trace") for row in fresh)
        and timeouts_fresh and cancels_fresh and switches_fresh
        and to_st in {"measured", "stale"} and ca_st in {"measured", "stale"} and sw_st in {"measured", "stale"}
    )
    ready = numeric_ok
    status = STATUS_ACTIVE if ready else STATUS_PENDING
    axis = _axis_shell(spec, points, status, sample_size, round(coverage * 100, 1), now, previous, ordered)
    return axis, ready, ordered


def _workflow_class(job):
    kind = str(job.get("kind") or "")
    for name, aliases in WORKFLOW_CLASSES.items():
        if kind in aliases:
            return name
    if job.get("window_policy") == "night_only":
        return "night"
    return None


def _score_workflow(spec, evidence, now, previous):
    ttl = spec["ttl"]
    payload = evidence.get("workflow") or {}
    jobs = payload.get("jobs") or []
    transitions = payload.get("transitions") or []
    if payload.get("source_missing"):
        missing = list(spec["requires"])
        missing.insert(0, "source_table_unavailable: workflow_jobs")
        points = [
            _point(metric, label, weight, None, "missing", 0.0, 0, None, [], None)
            for metric, weight, label in (
                ("workflow_completion", 25, "任务完成率"),
                ("workflow_resume", 20, "检查点续跑成功率"),
                ("workflow_cancel", 20, "取消生效率"),
                ("workflow_crash_recovery", 20, "崩溃恢复一致率"),
                ("workflow_duplicate_rate", 15, "非重复执行率"),
            )
        ]
        axis = _axis_shell(spec, points, STATUS_PENDING, 0, 0, now, previous, missing)
        return axis, False, missing

    fresh_jobs = [job for job in jobs if _fresh(job.get("updated_at") or job.get("created_at"), now, ttl)[0]]
    usable_jobs = [job for job in jobs if _fresh(job.get("updated_at") or job.get("created_at"), now, ttl)[3] in {"measured", "stale"}]
    terminal = {"succeeded", "failed", "cancelled", "interrupted"}
    finished_fresh = [job for job in fresh_jobs if job.get("status") in terminal]
    finished = [job for job in usable_jobs if job.get("status") in terminal]
    sample_size = len(finished_fresh)
    classes = {name: [] for name in WORKFLOW_CLASSES}
    for job in finished_fresh:
        name = _workflow_class(job)
        if name:
            classes[name].append(job)
    covered = sum(1 for items in classes.values() if items)
    coverage = covered / 4

    by_job = {}
    for event in transitions:
        by_job.setdefault(event.get("job_id"), []).append(event)
    for events in by_job.values():
        events.sort(key=lambda item: (item.get("version") or 0, item.get("created_at") or 0))

    completion = 100.0 * sum(job["status"] == "succeeded" for job in finished) / sample_size if sample_size else None
    resume_jobs, resume_ok = [], 0
    cancel_jobs, cancel_ok = [], 0
    crash_jobs, crash_ok = [], 0
    for job in fresh_jobs:
        events = by_job.get(job["job_id"], [])
        if any(item.get("event") == "resume" or item.get("checkpoint_id") for item in events if item.get("event") in {"resume", "start"} or item.get("checkpoint_id")):
            # count explicit resume events
            pass
        resumed = [item for item in events if item.get("event") == "resume"]
        if resumed:
            resume_jobs.append(job)
            if job["status"] in {"succeeded", "cancelled"} or (
                    job["status"] in terminal and any(item.get("checkpoint_id") for item in resumed)):
                resume_ok += 1 if job["status"] == "succeeded" or (
                    job["status"] in terminal and any(item.get("checkpoint_id") for item in events)) else 0
            if job["status"] == "succeeded":
                resume_ok = resume_ok  # already counted
        cancelled = [item for item in events if item.get("event") == "cancel"]
        if cancelled:
            cancel_jobs.append(job)
            later = [item for item in events if (item.get("version") or 0) > (cancelled[-1].get("version") or 0)]
            continued = [item for item in later if item.get("to_status") not in {None, "cancelled"} and item.get("event") != "cancel"]
            if job["status"] == "cancelled" and not continued:
                cancel_ok += 1
        interrupted = [item for item in events if item.get("event") == "interrupt"
                       or (item.get("result") and "INTERRUPTED" in str(item.get("result")))]
        result = job.get("result") or {}
        if interrupted or (isinstance(result, dict) and "INTERRUPTED" in str(result.get("code") or "")):
            crash_jobs.append(job)
            recovered = [item for item in events if item.get("event") in {"resume", "start", "succeed", "fail", "cancel"}
                         and (item.get("version") or 0) >= (interrupted[-1].get("version") if interrupted else 0)]
            if job["status"] in terminal:
                crash_ok += 1

    # Fix resume_ok counting cleanly
    resume_ok = sum(1 for job in resume_jobs if job["status"] == "succeeded")
    # Duplicates: same idempotency key appearing on version=0 of more than one job,
    # or two running starts for one key.
    keys = {}
    for event in transitions:
        if event.get("version") == 0 or event.get("event") in {"create", "start"}:
            keys.setdefault(event.get("idempotency_key"), set()).add(event.get("job_id"))
    duplicate_jobs = sum(1 for jobs_for_key in keys.values() if len(jobs_for_key) > 1)
    unique_starts = sum(len(jobs_for_key) for jobs_for_key in keys.values()) or len(fresh_jobs)
    dup_rate = duplicate_jobs / unique_starts if unique_starts else 0.0
    anti_dup = 100.0 * (1.0 - dup_rate) if unique_starts else None

    def pack(value, items, ok_status="measured"):
        if value is None or not items:
            return None, "missing", 0.0, len(items or [])
        latest = max((job.get("updated_at") or job.get("created_at") or 0) for job in items)
        return value, ok_status, _fresh(latest, now, ttl)[2], len(items)

    c_val, c_st, c_fr, c_n = pack(completion, finished) if completion is not None else (None, "missing", 0.0, 0)
    r_val, r_st, r_fr, r_n = pack((100.0 * resume_ok / len(resume_jobs)) if resume_jobs else None, resume_jobs)
    k_val, k_st, k_fr, k_n = pack((100.0 * cancel_ok / len(cancel_jobs)) if cancel_jobs else None, cancel_jobs)
    x_val, x_st, x_fr, x_n = pack((100.0 * crash_ok / len(crash_jobs)) if crash_jobs else None, crash_jobs)
    d_val, d_st, d_fr, d_n = pack(anti_dup, fresh_jobs or jobs) if anti_dup is not None else (None, "missing", 0.0, 0)

    traces = [job.get("trace_id") for job in finished if job.get("trace_id")]
    table = "workflow_jobs"
    measured_at = max((job.get("updated_at") or job.get("created_at") or 0) for job in fresh_jobs) if fresh_jobs else None
    points = [
        _point("workflow_completion", "任务完成率", 25, c_val, c_st, c_fr, c_n, table, traces, measured_at),
        _point("workflow_resume", "检查点续跑成功率", 20, r_val, r_st, r_fr, r_n, "workflow_transitions", traces, measured_at),
        _point("workflow_cancel", "取消生效率", 20, k_val, k_st, k_fr, k_n, "workflow_transitions", traces, measured_at),
        _point("workflow_crash_recovery", "崩溃恢复一致率", 20, x_val, x_st, x_fr, x_n, "workflow_transitions", traces, measured_at),
        _point("workflow_duplicate_rate", "非重复执行率", 15, d_val, d_st, d_fr, d_n, "workflow_transitions", traces, measured_at, extra={"duplicate_run_rate": dup_rate}),
    ]
    missing = []
    if sample_size < spec["min_samples"]:
        missing.append(f"terminal workflow jobs {sample_size}/{spec['min_samples']}")
    if coverage < spec["min_coverage"]:
        present = ",".join(name for name, items in classes.items() if items) or "none"
        missing.append(f"workflow class coverage {covered}/4={coverage:.2f} < {spec['min_coverage']} (have {present})")
    for name in WORKFLOW_CLASSES:
        if not classes[name]:
            missing.append(f"{name} workflow terminal receipts")
    if r_st == "missing":
        missing.append("checkpoint resume transitions (event=resume with checkpoint_id)")
    if k_st == "missing":
        missing.append("cancel transitions that reach cancelled and do not continue")
    if x_st == "missing":
        missing.append("crash-recovery receipts (interrupt then terminal recover)")
    if not traces:
        missing.append("trace_id on workflow_jobs")
    seen, ordered = set(), []
    for item in missing:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    ready = (
        sample_size >= spec["min_samples"]
        and coverage >= spec["min_coverage"]
        and r_st == "measured" and k_st == "measured" and x_st == "measured"
        and bool(traces)
    )
    status = STATUS_ACTIVE if ready else STATUS_PENDING
    axis = _axis_shell(spec, points, status, sample_size, round(coverage * 100, 1), now, previous, ordered)
    return axis, ready, ordered


def _score_channel(spec, evidence, now, previous):
    ttl = spec["ttl"]
    rows = evidence.get("channel") or []
    samples = [row for row in rows if not row.get("is_cache_hit")
               and not row.get("is_estimated_usage") and row.get("slot") in CHANNEL_SLOTS]
    fresh = [row for row in samples if _fresh(row.get("created_at"), now, ttl)[0]]
    usable = [row for row in samples if _fresh(row.get("created_at"), now, ttl)[3] in {"measured", "stale"}]
    sample_size = len(fresh)
    by_slot = {slot: [row for row in fresh if row["slot"] == slot] for slot in CHANNEL_SLOTS}
    covered = sum(1 for slot, items in by_slot.items() if len(items) >= spec["min_per_channel"])
    coverage = covered / 4

    def latest_freshness(items):
        if not items:
            return 0.0
        latest = max(row["created_at"] for row in items if row.get("created_at") is not None)
        return _fresh(latest, now, ttl)[2]

    # SSE: only explicit frames count toward the scored rate used for activation;
    # weak completed outcomes without frames are reported as missing evidence.
    explicit = [row for row in usable if row.get("sse_explicit")]
    explicit_fresh = [row for row in fresh if row.get("sse_explicit")]
    if explicit:
        sse_val = 100.0 * sum(1 for row in explicit if row.get("sse_complete")) / len(explicit)
        sse_st, sse_fr, sse_n = "measured", latest_freshness(explicit), len(explicit)
    else:
        sse_val, sse_st, sse_fr, sse_n = None, "missing", 0.0, 0
    usage_rows = usable
    min_usage = spec["min_official_usage_percent"]
    fresh_usage_percent = 100.0 * sum(1 for row in fresh if row.get("official_usage")) / len(fresh) if fresh else None
    if usage_rows:
        usage_val = 100.0 * sum(1 for row in usage_rows if row.get("official_usage")) / len(usage_rows)
        usage_st, usage_fr, usage_n = "measured", latest_freshness(usage_rows), len(usage_rows)
    else:
        usage_val, usage_st, usage_fr, usage_n = None, "missing", 0.0, 0
    if usable:
        match_val = 100.0 * sum(1 for row in usable if row.get("trace_match")) / len(usable)
        match_status = "stale" if usable and not fresh else "measured"
        match_st, match_fr, match_n = match_status, latest_freshness(usable), len(usable)
    else:
        match_val, match_st, match_fr, match_n = None, "missing", 0.0, 0
    labeled = [row for row in usable if row.get("labeled_class")]
    labeled_fresh = [row for row in fresh if row.get("labeled_class")]
    # Mid-stream interrupts with a label, plus inferred closed-set rows only if labeled.
    if labeled:
        acc = 100.0 * sum(1 for row in labeled if row.get("class_match")) / len(labeled)
        int_st, int_fr, int_n = "measured", latest_freshness(labeled), len(labeled)
        int_val = acc
    else:
        int_val, int_st, int_fr, int_n = None, "missing", 0.0, len(labeled)

    traces = [row["trace_id"] for row in fresh if row.get("trace_id")]
    table = fresh[0]["source_table"] if fresh else (
        "route_attempts" if "route_attempts" in (evidence.get("tables") or []) else "v2_completion_receipts")
    measured_at = max((row["created_at"] for row in fresh if row.get("created_at") is not None), default=None)
    points = [
        _point("meter_sse_completion", "SSE 完成帧率", 30, sse_val, sse_st, sse_fr, sse_n, table, traces, measured_at),
        _point("meter_official_usage", "官方 usage 覆盖率", 25, usage_val, usage_st, usage_fr, usage_n, table, traces, measured_at),
        _point("meter_trace_match", "trace_id 匹配率", 25, match_val, match_st, match_fr, match_n, table, traces, measured_at),
        _point("meter_interrupt_class", "流中断分类准确率", 20, int_val, int_st, int_fr, int_n, table, traces, measured_at),
    ]
    missing = []
    if sample_size < spec["min_samples"]:
        missing.append(f"fresh non-cache /v1 receipts {sample_size}/{spec['min_samples']} (estimates excluded)")
    if coverage < spec["min_coverage"]:
        missing.append(f"channel coverage {covered}/4 < 4 (need ≥{spec['min_per_channel']} fresh samples each)")
    for slot in CHANNEL_SLOTS:
        have = len(by_slot[slot])
        if have < spec["min_per_channel"]:
            missing.append(f"{slot} /v1 receipts {have}/{spec['min_per_channel']}")
    if sse_st == "missing":
        missing.append("explicit SSE completion frames (sse_complete/finish_reason/done event)")
    if not any(row.get("has_trace") for row in fresh):
        missing.append("trace_id column/value on /v1 receipts")
    elif match_val is not None and match_val < 95:
        missing.append(f"trace_id match rate {match_val:.1f}% < 95%")
    if int_st == "missing":
        missing.append(
            "labeled mid-stream interrupt receipts "
            f"{int_n}/{spec['min_interrupt_samples']} in {sorted(INTERRUPT_CLASSES)}"
        )
    if fresh_usage_percent is None:
        missing.append("official usage coverage unavailable for fresh receipts")
    elif fresh_usage_percent < min_usage:
        missing.append(f"fresh official usage coverage {fresh_usage_percent:.1f}% < {min_usage}%")
    for row in evidence.get("sources_missing") or []:
        if "completion" in row or "route_attempts" in row:
            missing.append("source_table_unavailable: " + row)
    seen, ordered = set(), []
    for item in missing:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    ready = (
        sample_size >= spec["min_samples"]
        and coverage >= spec["min_coverage"]
        and sse_st == "measured"
        and fresh_usage_percent is not None and fresh_usage_percent >= min_usage
        and match_st == "measured" and (match_val or 0) >= 95
        and int_st in {"measured", "stale"} and len(labeled_fresh) >= spec["min_interrupt_samples"]
        and all(len(by_slot[slot]) >= spec["min_per_channel"] for slot in CHANNEL_SLOTS)
        and explicit_fresh
    )
    status = STATUS_ACTIVE if ready else STATUS_PENDING
    axis = _axis_shell(spec, points, status, sample_size, round(coverage * 100, 1), now, previous, ordered)
    return axis, ready, ordered
