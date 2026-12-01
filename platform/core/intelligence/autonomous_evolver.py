"""Evidence-driven era scores, bounded parameter proposals and conformal rollback."""
from concurrent.futures import ThreadPoolExecutor
from math import exp
from threading import RLock
from uuid import uuid4

from . import evolution_bo
from .chaos_ops_proof import run_drills
from .safety_conformal import OnlineConformal
from ..evolution_model import DIMENSIONS, utc_iso
from ..providers import EXECUTORS

ERA = {1: "基础稳态", 2: "算力聚合", 3: "真流量自治", 4: "科研极限"}
DEFAULT = {"exploration": 0.25, "step": 0.35, "reserve": 12.0, "ttl_scale": 1.0, "backoff": 1.0}
BOUNDS = {"exploration": (0.12, 0.45), "step": (0.1, 0.5), "reserve": (8.0, 22.0),
          "ttl_scale": (0.8, 1.3), "backoff": (1.0, 1.8)}


def proof(parameters, guard):
    import z3

    if set(parameters) != set(BOUNDS):
        return False
    solver = z3.Solver()
    solver.set(timeout=750)
    violations = []
    for name, (low, high) in BOUNDS.items():
        variable = z3.Real(name)
        solver.add(variable == z3.RealVal(str(parameters[name])))
        violations.append(z3.Or(variable < z3.RealVal(str(low)), variable > z3.RealVal(str(high))))
    solver.add(z3.Or(*violations))
    return solver.check() == z3.unsat and guard.check("isolated_write").allowed


def half_life_credit(age, ttl):
    return 1.0 if age <= ttl else 2 ** (-(age - ttl) / (4 * ttl))


def critic(overview, trace, chaos):
    from ..aggregation import percentile

    executors = [row for row in overview["slots"] if row["slot_id"] in EXECUTORS and not row.get("excluded")]
    active = sum(row["status"] == "active" for row in executors)
    live = [row for row in trace if not row["sandbox"]]
    tail = [row["ms"] for row in live]
    p95, p99 = percentile(tail, 0.95), percentile(tail, 0.99)
    drills = chaos["passed"] / chaos["total"] if chaos else 0
    return {"activation": active / max(1, len(executors)), "live_samples": len(live),
            "live_ratio": len(live) / len(trace) if trace else 0.0,
            "success": sum(not row["failed"] for row in live) / len(live) if live else 0.0,
            "p95_ms": p95, "p99_ms": p99, "drills": drills, "handoff_samples": int(bool(overview.get("handoff") or
                ((overview.get("v1") or {}).get("last_handoff") or {}).get("succeeded"))),
            "findings": [f"{len(executors) - active} 个执行槽缺少可用证据"] * (active < len(executors))
            + ["真实调用样本不足 20 条"] * (len(live) < 20)
            + ["P99 长尾超过 3 秒"] * (p99 is not None and p99 > 3000)
            + ["混沌路径待补验"] * (drills < 1)}


def era_scores(axes, era, facts):
    if era == 1:
        return axes
    sample_credit = 1 - exp(-facts["live_samples"] / (18 * (era - 1)))
    responsiveness = 1 / (1 + (facts["p95_ms"] or 0) / 2500) if facts["p95_ms"] is not None else 0
    tail = 1 / (1 + (facts["p99_ms"] or 0) / 3000) if facts["p99_ms"] is not None else 0
    signals = (
        0.32 * facts["drills"] + 0.26 * facts["success"] * sample_credit + 0.42 * tail,
        0.82 * facts["drills"] + 0.18 * sample_credit,
        0.65 * facts["drills"] + 0.35 * facts["activation"],
        0.42 * facts["activation"] + 0.33 * responsiveness + 0.25 * facts["live_ratio"] * sample_credit,
        0.68 * facts["drills"] + 0.32 * tail,
        None,  # Design is scored only from its own measured aesthetic evidence.
        0.56 * facts["drills"] + 0.23 * facts["activation"] + 0.21 * facts["handoff_samples"],
    )
    return [axis if signal is None else {**axis,
             "score": round(0.65 * axis["score"] + 35 * signal / (1 + 0.15 * (era - 2)), 1),
             "era_evidence": {"signal": round(signal, 4), "live_samples": facts["live_samples"],
                              "base_scale": 0.65, "signal_points": 35 * signal / (1 + 0.15 * (era - 2)),
                              "p95_ms": facts["p95_ms"], "p99_ms": facts["p99_ms"],
                              "drill_score": facts["drills"], "activation": facts["activation"]}}
            for axis, signal in zip(axes, signals)]


def probe_replay(samples, scale):
    from ..providers import SLOTS

    # Probe cost per baseline interval plus the extra uncertainty of stale observations.
    return sum((1 + row["ms"] / 20) / scale + (25 if row["changed"] else 0.2) * max(0, scale - 1)
               for row in samples if row["slot"] != "deepseek" and SLOTS[row["slot"]].ttl < 120) / len(samples)


def replay(trace, reserve):
    """Project the cost of admission with only observed 429s and preceding quota values."""
    losses = []
    for sample in trace:
        quota = sample["quota"]
        defer = quota is not None and quota <= reserve
        losses.append((0.35 if defer else 1.0 if sample["failed"] else min(0.95, sample["ms"] / 8000)))
    return sum(losses) / len(losses) if losses else None


class ConformalRollback:
    def __init__(self, baseline):
        self.latency = OnlineConformal()
        self.errors = OnlineConformal(upper=1.0)
        self.error_baseline = sum(row["failed"] for row in baseline) / len(baseline) if baseline else 0
        for sample in baseline:
            self.latency.observe(sample["ms"])
        for start in range(0, len(baseline) - 4, 5):
            self.errors.observe(sum(row["failed"] for row in baseline[start:start + 5]) / 5)
        self.buffer = []
        self.strikes = 0

    def breach(self, milliseconds, failed):
        upper = self.latency.interval(95)["high"]
        latency_limit = max(150.0, upper * 1.35) if upper is not None else 3000.0
        self.strikes = self.strikes + 1 if milliseconds > latency_limit else 0
        self.buffer.append(failed)
        errors = False
        if len(self.buffer) == 5:
            bound = self.errors.interval(95)["high"]
            limit = bound if bound is not None else self.error_baseline
            errors = sum(self.buffer) / 5 > min(1.0, limit + 0.25)
            self.buffer.clear()
        return self.strikes >= 2 or errors


class AutonomousEvolver:
    def __init__(self, engine, aggregation, safety, heartbeat, verify_release):
        self.engine, self.aggregation, self.safety = engine, aggregation, safety
        self.heartbeat, self.verify_release = heartbeat, verify_release
        self.lock = RLock()
        self.worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="autonomous-evolver")
        self.running = False
        self.operation = None
        self.monitor = None
        self.projection_dirty = False
        with engine.gw.transaction() as db:
            stored = engine._state(db, "autonomous_evolver")
        self.state = stored or {"era": 1, "evo_index": 0, "score_high_water": 0, "parameters": DEFAULT,
                                "last_l1": None, "chaos": None, "defects": None}
        # A process exit during a canary restores the previous safe set.
        if self.state.get("canary"):
            self.state = {**self.state, "parameters": self.state["canary"]["previous"], "canary": None}
        self.aggregation.apply(self.state["parameters"])
        self.aggregation.monitor = self.observe

    def close(self):
        self.aggregation.monitor = None
        self.worker.shutdown(wait=True, cancel_futures=False)

    def view(self):
        with self.lock:
            view = {**self.state, "era_label": ERA[self.state["era"]],
                    "phase": self.operation or ("EVOLVED" if (self.state.get("last_l1") or {}).get("result") == "applied" else "IDLE")}
        overview = self.aggregation.overview()
        live = overview["v1"]
        samples = live["live_samples"] + overview.get("dispatch_live_samples", 0)
        observed_at = overview.get("live_observed_at", live["observed_at"])
        facts = critic(overview, self.aggregation.trace(), view["chaos"])
        view["defects"] = {**(view.get("defects") or {}), "live_samples": samples,
                           "live_samples_observed_at": observed_at}
        view["live_evidence"] = {"samples": samples, "observed_at": observed_at, "ready": samples >= 20,
                                 "success_rate": facts["success"] if samples >= 20 else None,
                                 "p95_ms": facts["p95_ms"], "p99_ms": facts["p99_ms"]}
        return view

    def submit(self, task):
        with self.lock:
            if self.running:
                return False
            self.running = True
            self.operation = "CRITICIZING" if task == "cycle" else "SIMULATING"
            self.worker.submit(self._run, task)
            return True

    def _run(self, task):
        try:
            if task == "chaos":
                result = run_drills(self.heartbeat, self.verify_release)
                self.commit("chaos", chaos=result)
                if result["passed"] == result["total"]:
                    self.maybe_request_era("system:evolution")
            else:
                self.cycle()
        except Exception as exc:
            from ..service import APIError
            with self.lock:
                self.state = {**self.state, "last_error": exc.code if isinstance(exc, APIError) else "EVOLUTION_CYCLE_FAILED"}
            if not isinstance(exc, APIError):
                import logging
                logging.getLogger(__name__).exception("Autonomous evolution background task failed")
        finally:
            with self.lock:
                self.running = False
                self.operation = None

    def cycle(self):
        trace = self.aggregation.trace()
        facts = critic(self.aggregation.overview(), trace, self.state["chaos"])
        parameters = self.state["parameters"]
        live = [row for row in trace if not row["sandbox"]]
        if self.state.get("canary"):
            with self.lock:
                self.state = {**self.state, "last_error": "EVOLUTION_CANARY_IN_PROGRESS"}
            return
        with self.lock:
            self.operation = "SIMULATING"
        base = replay(live, parameters["reserve"])
        choices = {}
        if base is not None:
            for delta in (-4, -2, 2, 4):
                reserve = parameters["reserve"] + delta
                if not BOUNDS["reserve"][0] <= reserve <= BOUNDS["reserve"][1]:
                    continue
                gain = base - replay(live, reserve)
                if gain > 0:
                    choices[str(delta)] = ({**parameters, "reserve": reserve}, gain)
        source, baseline = "live", live
        if not choices:
            stable = [row for row in self.aggregation.probe_history() if row["prior"] and row["slot"] != "deepseek"]
            if len(stable) >= 6:
                split = len(stable) // 2
                training, validation = stable[:split], stable[split:]
                old = parameters["ttl_scale"]
                for scale in (round(old + 0.05, 2), round(old + 0.1, 2)):
                    if scale > BOUNDS["ttl_scale"][1]:
                        continue
                    gains = [probe_replay(sample, old) - probe_replay(sample, scale) for sample in (training, validation)]
                    if min(gains) > 0:
                        choices[f"ttl:{scale}"] = ({**parameters, "ttl_scale": scale}, min(gains))
                if choices:
                    source, baseline = "probe", stable
        if not choices:
            self.commit("cycle", defects=facts, last_l1={"result": "insufficient_evidence" if not live else "no_replay_gain",
                                                        "samples": len(live)})
            self.maybe_request_era("system:evolution")
            return
        with self.engine.gw.transaction() as db:
            latest = self.engine._latest(db)
        scores = [axis["score"] for axis in latest["axes"]]
        actions = [evolution_bo.Action(key, "MPC 配额警戒线" if source == "live" else "探针 TTL 复用",
                   (1, 0, 0, 1, 0, 0, 0.5), 0.3,
                   prior_gain=(min(gain, 1) * 10, 0, 0, min(gain, 1) * 5, 0, 0, 0))
                   for key, (_, gain) in choices.items()]
        forecast = evolution_bo.propose(scores, [], [], actions)
        choice = forecast["proposals"][0]
        candidate, gain = choices[choice["id"]]
        if not proof(candidate, self.safety):
            self.commit("cycle", defects=facts, last_l1={"result": "cbf_held", "samples": len(live)})
            return
        receipt = {"result": "applied", "samples": len(baseline), "source": source,
                   "parameters": {key: value for key, value in candidate.items() if value != parameters[key]},
                   "replay_gain": round(gain, 5),
                   "ehvi": choice["ehvi"], "gain": choice["gain"], "cbf_proven": True}
        with self.lock:
            self.monitor = ConformalRollback(baseline)
            self.commit("cycle", parameters=candidate, canary={"previous": parameters, "observations": 0, "source": source},
                        defects=facts, last_l1=receipt)
            self.aggregation.apply(candidate)

    def observe(self, milliseconds, failed, *, source="live"):
        with self.lock:
            canary = self.state.get("canary")
            if not canary or self.monitor is None or canary["source"] != source:
                return
            if self.monitor.breach(milliseconds, failed):
                previous = canary["previous"]
                self.aggregation.apply(previous)
                self.monitor = None
                self.state = {**self.state, "canary": None, "parameters": previous,
                              "last_l1": {**self.state["last_l1"], "result": "rolled_back",
                                          "causal_weight": -1.0, "breach_ms": round(milliseconds, 2)}}
                self.worker.submit(self.commit, "rollback")
            elif canary["observations"] >= 29:
                self.monitor = None
                self.state = {**self.state, "canary": None}
                self.worker.submit(self.commit, "canary_verified")
            else:
                canary["observations"] += 1

    def commit(self, reason, **updates):
        from ..evolution_model import score_radar
        with self.lock:
            with self.engine.gw.transaction() as db:
                now = self.engine.gw.clock()
                state = {**self.state, **updates, "updated_at": utc_iso(now), "last_error": None}
                if reason == "chaos":
                    result = state["chaos"]
                    self.engine._observe(db, "chaos_ops", 100 * result["passed"] / result["total"],
                                         "内存混沌及只读运行证据 " + result["sha256"][:16],
                                         "/api/evolution/status", "chaos_dryrun", now)
                facts = critic(self.aggregation.overview(), self.aggregation.trace(), state["chaos"])
                previous = self.engine._latest(db)
                axes = era_scores(score_radar(self.engine._metrics(db), previous, now), state["era"], facts)
                mean = sum(row["score"] for row in axes) / len(axes)
                high = state["score_high_water"]
                state["evo_index"] = round(state["evo_index"] + max(0.0, mean - high)
                                           + (0.1 if reason == "canary_verified" else 0), 1)
                state["score_high_water"] = max(high, mean)
                state["scores"] = {axis["id"]: axis["score"] for axis in axes}
                state["defects"] = facts
                self.engine._save_state(db, "autonomous_evolver", state)
                event_id = "apex:" + uuid4().hex
                labels = {"chaos": "沙盒混沌自证", "cycle": "L1 自主进化", "rollback": "共形自动回滚",
                          "canary_verified": "L1 实流金丝雀通过", "ascend": "纪元升维"}
                decision = state["chaos"] if reason == "chaos" else state.get("last_l1") if reason != "ascend" else state["scores"]
                self.engine._admit(db, {"event_id": event_id, "kind": "evolution_result",
                    "occurred_at": utc_iso(now), "phase": f"ERA-{state['era']} {ERA[state['era']]}",
                    "summary": labels[reason], "decision": str(decision)[:700],
                    "scope": ["18767"], "evidence": [{"label": "运行证据", "href": "/api/evolution/status"}],
                    "outcome": "regressed" if reason == "rollback" else "verified"},
                    "autonomous", "system:evolution")
                self.engine._assess(db, reason, (event_id,), auto=False)
            self.state = state
        self.engine._wake.set()

    def _eligible_scores(self, db):
        from ..evolution_model import score_radar

        scores = [row["score"] for row in score_radar(self.engine._metrics(db), None, self.engine.gw.clock())]
        chaos = self.state["chaos"]
        if not chaos or chaos["passed"] != chaos["total"] or min(scores) < 90 or sum(scores) / len(scores) < 94:
            return None
        return scores

    def maybe_request_era(self, actor):
        from ..evolution_model import ERA_ASCEND
        with self.lock, self.engine.gw.transaction() as db:
            era = self.state["era"]
            if era != 1:
                return None
            scores = self._eligible_scores(db)
            chaos = self.state["chaos"]
            if scores is None:
                return None
            forecast = getattr(self.engine.intelligence, "_model", None)
            contour = forecast[1]["forecast"]["proposals"][0] if forecast and forecast[1]["forecast"]["proposals"] else None
            proposal = {"target_era": 2, "scores": scores, "ehvi_forecast": contour,
                        "rollback_snapshot": (self.engine._latest(db) or {}).get("snapshot_id"),
                        "cbf": self.safety.view(), "chaos_sha256": chaos["sha256"]}
            return self.engine._queue(db, ERA_ASCEND, "delivery", "apex:era:2", actor, proposal=proposal)

    def ascend_approved(self):
        from ..service import APIError
        with self.lock:
            if self.state["era"] != 1:
                if self.state["era"] == 2:
                    return {"value": 100, "detail": "ERA-2 证据已写入"}
                raise APIError(409, "ERA_ALREADY_ASCENDED")
            with self.engine.gw.transaction() as db:
                if self._eligible_scores(db) is None:
                    raise APIError(409, "ERA_ASCENSION_EVIDENCE_PENDING")
            self.commit("ascend", era=2, score_high_water=0)
            return {"value": 100, "detail": "独立审批后切换至 ERA-2 算力聚合"}
