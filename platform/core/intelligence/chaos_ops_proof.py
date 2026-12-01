"""Exercise production primitives against isolated data and read-only host evidence."""
import asyncio
from contextlib import contextmanager, closing
from hashlib import sha256
import json
import sqlite3

import httpx

from .contextual_router import Context, PrimalDualLinUCB
from .handoff_envelope import HandoffEnvelope
from .hedged_cascade import race, TailCalibration
from .quota_pacing import QuotaPacing
from .safety_conformal import PROTECTED_FLEET, SafetyGuard


def approval_drill():
    from ..evolution import Evolution, SCHEMA
    from ..evolution_http import barrier_response
    from ..evolution_push import EvolutionPush
    from ..service import APIError

    class SandboxGateway:
        def __init__(self, db):
            self.db = db
            self.events = []

        def clock(self):
            return 18767

        @contextmanager
        def transaction(self):
            with self.db:
                yield self.db

        def authenticate(self, token):
            return {"subject_id": token, "scopes": ["approval.decide"]}

        @staticmethod
        def _require(subject, scope):
            if scope not in subject["scopes"]:
                raise APIError(403, "FORBIDDEN")

        def _event(self, _, name, **fields):
            self.events.append((name, fields))

    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        for sql in SCHEMA:
            db.execute(sql)
        gate = SandboxGateway(db)
        engine = object.__new__(Evolution)
        from threading import Event
        engine.gw, engine._wake, engine.safety = gate, Event(), SafetyGuard()
        engine.push = EvolutionPush()
        engine._operator = lambda token: token
        engine.safety.observe(PROTECTED_FLEET, PROTECTED_FLEET)
        gate.evolution = engine
        code, denied = barrier_response(gate, "operator", "vm_snapshot", "sandbox-write")
        refused_self_review = False
        try:
            engine.decide("operator", denied["approval_id"], {"approved": True})
        except APIError as exc:
            refused_self_review = exc.code == "EVOLUTION_SELF_APPROVAL"
        verdict = engine.decide("reviewer", denied["approval_id"], {"approved": True})
        result = verdict["result"]
        return {"passed": code == 403 and refused_self_review and result["released"] is False
                and any(name == "evolution.approval_decided" for name, _ in gate.events),
                "http_status": code, "h_before": result["h_before"], "h_after": result["h_after"],
                "minimum": result["minimum"], "self_review_denied": refused_self_review,
                "review_written": result["review_approved"], "write_released": result["released"]}


async def tail_drill():
    started, cancelled = asyncio.Event(), asyncio.Event()
    calibration = TailCalibration()
    for _ in range(16):
        calibration.observe("codex_1", 0.002)

    async def slow():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def fast():
        await started.wait()
        return "validated"

    boundary = calibration.boundary("codex_1")
    winner = await race(slow, fast, boundary=boundary, deadline=0.5)
    return {"passed": winner == ("backup", "validated") and cancelled.is_set(),
            "winner": winner[0] if winner else None, "cancelled": cancelled.is_set(), "p90_ms": boundary * 1000}


def quota_drill():
    at = 3600
    pacing = QuotaPacing(61, 0, 18000).update(4, at, 18000)
    policy = PrimalDualLinUCB(("codex_1", "codex_2"))
    states = {"codex_1": "active", "codex_2": "active"}
    before = policy.choose(Context(), states, allow_probe=True)
    selected = policy.choose(Context(), states, allow_probe=True, quota_risk={"codex_1": pacing.risk(at)})
    states["codex_1"] = "cooldown"
    recovered = policy.choose(Context(), states, allow_probe=True)
    envelope = HandoffEnvelope("retain goal", ("planned", "verified"), ("no production writes",),
                               "quota_projection", "continue from verified checkpoint")
    received = json.loads(json.dumps(envelope.for_executor()))
    return {"passed": before == "codex_1" and selected == recovered == "codex_2"
            and received == envelope.for_executor(), "simulated_http_status": 429,
            "eta_min": pacing.eta(at), "handoff": envelope.public_receipt(before, selected)}


def notification_drill():
    from ..aggregation_probes import ProbeAdapters
    def unexpected(request):
        raise AssertionError("Retired notification transport attempted to connect")

    env = {"NTFY_SERVER": "https://notifications.invalid", "NTFY_TOPIC": "drilltopic"}
    probe = ProbeAdapters(".", "http://127.0.0.1:18767", None, env=lambda key: env.get(key, ""),
                          transport=httpx.MockTransport(unexpected))
    try:
        state = probe.readiness([])
        disabled = state["ntfy_state"] == "disabled" and not state["notifications_ready"]
        external = state["notification_channel"] == "external_grokbot"
        return {"passed": disabled and external, "transport": state["notification_channel"],
                "ntfy_disabled": disabled, "readiness_validated": external}
    finally:
        probe.close()


def supervisor_drill(heartbeat, verify_release):
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE checkpoint (version INT NOT NULL)")
        db.execute("INSERT INTO checkpoint VALUES (1)")
        db.commit()
        db.execute("SAVEPOINT before_change")
        db.execute("UPDATE checkpoint SET version=2")
        db.execute("ROLLBACK TO before_change")
        intact = db.execute("SELECT version FROM checkpoint").fetchone() == (1,)
    pulse, release = heartbeat(), verify_release()
    return {"passed": intact and pulse and release, "memory_rollback": intact,
            "watchdog_heartbeat": pulse, "active_release_verified": release}


def run_drills(heartbeat, verify_release):
    checks = {"quota_429": quota_drill(), "latency_tail": asyncio.run(tail_drill()),
              "approval_barrier": approval_drill(), "notification_transport": notification_drill(),
              "watchdog_rollback": supervisor_drill(heartbeat, verify_release)}
    digest = sha256(json.dumps(checks, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return {"sandbox": True, "checks": checks, "passed": sum(row["passed"] for row in checks.values()),
            "total": len(checks), "sha256": digest}
