"""The read-only evolution instrument and its local evidence producers."""

from contextlib import closing, contextmanager
from datetime import datetime
from hashlib import sha256
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from time import monotonic

from ..chronicle_indexer import RELEASES, collect
from ..evolution_model import DIMENSIONS
from ..radar_evolution import activation_progress, snapshot_view
from ..service import APIError
from . import aesthetic_auditor, evolution_bo
from .causal_chronicle import ChronicleSCM, Link, Node
from .contextual_router import Context, ProviderRegistry
from .mcts_planner import orchestration_preview
from .safety_conformal import SafetyGuard, ServiceTelemetry

LOG = logging.getLogger("jjh.evolution.workbench")
AXES = tuple(axis.id for axis in DIMENSIONS)
LABELS = tuple(axis.label for axis in DIMENSIONS)
REPORT = re.compile(r"[a-f0-9]{32}")
ZERO = (0.0,) * 7
AUDIT_ROUTES = frozenset({"/", "/healthz", "/v2/admin/evolution/radar", "/v2/admin/evolution/chronicle",
                          "/v2/admin/dispatch/start", "/api/providers"})

ACTION_LIBRARY = {
    "restore": (0, "复验恢复、租约回收和故障切换", 0.2, "恢复与租约证据"),
    "guard": (1, "补齐三机约束与独立审批回执", 0.4, "权限及快照证据"),
    "local": (2, "复验本机入口与静态资源闭包", 0.2, "离线路径证据"),
    "player": (3, "验收时间轴键盘操作和窄屏反馈", 0.4, "浏览器流程证据"),
    "frames": (4, "拍摄切换帧并核对资源和控制台", 0.35, "渲染与时延证据"),
    "design": (5, "运行六项浏览器视觉审计", 0.55, "截图与 DOM 读数"),
    "release": (6, "核验独立启动、回滚副本和整轮测试", 0.7, "发布与运维证据"),
}
KNOWN_EVENTS = {
    "migration:mainline-18767": ("18767 主线收敛", "迁入 18765 编年史、雷达快照及独立审批记录"),
    "release:18765-evolution-20261129": ("18765 演进验收", "编年史、七维雷达与独立复核联通"),
    "seed:18765-snapshot-and-provider": ("底座配置升级", "记录快照树能力与 Provider Registry"),
}
TRIGGERS = {
    "batch_acceptance": "发布验收", "inspection": "隔离回归",
    "milestone": "主线里程碑", "scheduled_inspection": "运行证据采样",
    "manual_inspection": "运行证据复验", "sub_bot_verify": "巡检复评",
    "aesthetic_audit": "六项浏览器审计", "chaos": "沙盒混沌自证", "cycle": "L1 自主进化",
    "ascend": "纪元升维", "rollback": "共形自动回滚", "canary_verified": "L1 实流金丝雀通过",
    "handoff": "跨引擎接力",
}
RELEASE_TITLES = {key: description for key, (_, description) in RELEASES.items()}


def _profile(values):
    return dict(zip(AXES, values))


def _targets(index):
    return tuple(float(index == i) for i in range(len(AXES)))


def _versions(index, entries, snapshots, release, audit):
    versions, nodes, outcomes, history, learning = [], [], [], [], []
    last, indexed_ids = None, {}
    for item in index["nodes"]:
        proof = item["evidence"][0]
        kind = proof["kind"]
        commit = kind == "Git" and any(proof.get("points", {}).values())
        manifest = kind == "发布清单"
        accepted = kind == "验收报告"
        if not (commit or manifest or accepted):
            continue
        key = item["id"]
        if not last and not commit:
            continue
        title = (item["phase_name"] if commit else
                 "当前发布" if manifest and key == release else
                 RELEASE_TITLES.get(key, "发布清单") if manifest else "验收报告")
        version = (key[:12] if commit or manifest else proof["label"])
        scores = item["scores"]
        delta = [a - b for a, b in zip(scores, last["scores"])] if last else scores
        parents = [Link(last["id"], 1.0, "同一能力量表的上一版本")] if last else []
        if commit:
            config = any("config" in path or path.endswith((".toml", ".ps1", ".vbs"))
                         for path in proof.get("paths", []))
            key_action = f"change:{key}"
            nodes.append(Node(key_action, item["changes"][0]["text"], "配置变更" if config else "版本动作",
                              _profile(delta), baseline=_profile(ZERO)))
            parents.append(Link(key_action, 1.0, "Git 证据中的能力变更"))
            indexed_ids[key[:12]] = key
        if manifest and (linked := indexed_ids.get(proof["label"].split("-", 1)[0])):
            if not last or linked != last["id"]:
                parents.append(Link(linked, 0.0, "发布清单绑定的 Git 提交"))
        nodes.append(Node(key, title, kind, _profile(scores), tuple(parents),
                          _profile(last["scores"]) if last else {}))
        row = {"id": key, "title": title, "version": version, "phase": item["phase_name"], "time": item["iso"],
               "source": kind if manifest or accepted else "Git 里程碑", "scores": scores,
               "delta": delta, "coverage": [None] * 7, "changes": [change["text"] for change in item["changes"]]}
        # Keep every manifest and report in the DAG. Only points of interest are playback stops.
        if commit or accepted or key in RELEASES or key == release:
            versions.append(row)
        last = row

    by_id = {}
    for entry in entries:
        event = entry["event_id"]
        by_id[event] = entry
        if event.startswith("job:"):
            by_id[event[4:]] = entry

    last, previous_latency = None, None
    for snapshot in snapshots:
        key = f"snapshot:{snapshot['snapshot_id']}"
        values = {axis["id"]: axis for axis in snapshot["axes"]}
        scores = [values[axis]["score"] for axis in AXES]
        coverage = [values[axis]["coverage"] for axis in AXES]
        trigger = snapshot["trigger"]
        title = TRIGGERS.get(trigger, "雷达复评")
        references = snapshot["references"]
        # A snapshot can carry a measured navigation duration from a visual receipt.
        latency = snapshot.get("navigation_ms")
        observed = _profile(scores)
        baseline = _profile(last["scores"]) if last else {}
        if latency is not None:
            observed["latency_ms"] = latency
        compare_latency = latency is not None and previous_latency is not None
        if compare_latency:
            baseline["latency_ms"] = previous_latency[1]
        delta = [a - b for a, b in zip(scores, last["scores"])] if last else [0] * 7
        factual = [by_id[ref] for ref in references if ref in by_id]
        known = next((KNOWN_EVENTS[record["event_id"]] for record in factual
                      if record["event_id"] in KNOWN_EVENTS), None)
        if known:
            title, action_label = known
        elif trigger == "sub_bot_verify":
            action_label = next((axis["label"] + " · 巡检证据已复评" for axis in snapshot["axes"] if axis["delta"]),
                                "巡检记录已挂载")
        elif trigger == "aesthetic_audit":
            action_label = "桌面与移动视口、对比度与实测雷达帧率"
        else:
            action_label = " · ".join(LABELS[i] for i, value in enumerate(delta) if value) or "证据权重与分数沿用"
        parents = [Link(last["id"], 1, "相同雷达量表的上一份快照")] if last else []
        if compare_latency and (not last or previous_latency[0] != last["id"]):
            parents.append(Link(previous_latency[0], 1, "同一页面的上一份导航测量"))
        if references:
            kind = "配置变更" if any(record["kind"] in {"architecture", "critical_fix"} for record in factual) else "验收与实施"
            action_key = f"receipt:{key}"
            inputs = _profile(delta)
            zero = _profile(ZERO)
            if compare_latency:
                inputs["latency_ms"] = latency - previous_latency[1]
                zero["latency_ms"] = 0
            nodes.append(Node(action_key, action_label, kind, inputs, baseline=zero))
            parents.append(Link(action_key, -1 if trigger == "rollback" else 1,
                                f"持久雷达 R{snapshot['snapshot_id']:03d} 的直接证据"))
            known_intent = bool(factual or trigger == "aesthetic_audit")
            if last and known_intent:
                # Tags and event kind form the action input. Never use the
                # observed gain to choose an input for an unclassified event.
                tagged = {label for record in factual for label in record.get("scope", [])}
                explicit_axis = next((i for i, label in enumerate(LABELS) if label in tagged), None)
                if trigger == "aesthetic_audit":
                    explicit_axis = 5
                if explicit_axis is None and trigger == "batch_acceptance":
                    explicit_axis = 6
                if explicit_axis is not None:
                    effort = 0.55 if trigger == "aesthetic_audit" else 0.45 if trigger == "sub_bot_verify" else 0.7
                    learning.append(evolution_bo.Observation(
                        evolution_bo.Action(action_key, action_label, _targets(explicit_axis), effort), tuple(delta)))
        nodes.append(Node(key, title, "持久雷达", observed, tuple(parents), baseline))
        outcomes.append(key)
        if last and last.get("era", 1) != snapshot.get("era", 1):
            history.clear()
            learning.clear()
        history.append(scores)
        radar = snapshot_view(snapshot)
        radar["activation_progress"] = activation_progress(radar)
        row = {"id": key, "title": title, "version": f"R{snapshot['snapshot_id']:03d}", "phase": "证据雷达",
               "time": snapshot["computed_at"], "source": "持久雷达", "scores": scores, "delta": delta,
               "coverage": coverage, "changes": [action_label], "era": snapshot.get("era", 1),
               "radar": radar}
        versions.append(row)
        last = row
        if latency is not None:
            previous_latency = (key, latency)

    model = ChronicleSCM(nodes)
    for version in versions:
        attribution = {axis: model.explain(version["id"], axis, limit=2) for axis in (*AXES, "latency_ms")}
        version["attribution"] = {axis: values for axis, values in attribution.items() if values}
    risk = model.risk_prior(outcomes, (*AXES, "latency_ms"))
    current = history[-1] if history else versions[-1]["scores"] if versions else ZERO
    actions = []
    for key, (axis, title, effort, evidence) in ACTION_LIBRARY.items():
        predicted = list(ZERO)
        predicted[axis] = 0.12 * (100 - current[axis])
        actions.append(evolution_bo.Action(key, title, _targets(axis), effort, prior_gain=tuple(predicted), evidence=evidence))
    for fix in (audit or {}).get("improvements", []):
        gain = list(ZERO)
        gain[5] = (100 - fix["score"]) / 6
        actions.append(evolution_bo.Action("audit-" + fix["id"], fix["title"], _targets(5), 0.42,
                                           prior_gain=tuple(gain), evidence="本次 DOM 审计"))
    versions.sort(key=lambda item: datetime.fromisoformat(item["time"]).timestamp())
    return versions, risk, evolution_bo.propose(current, history, learning[-64:], actions)


class IntelligenceWorkbench:
    def __init__(self, evolution, studio, *, audit_enabled=False):
        self.evolution = evolution
        self.host = evolution.host
        self.studio = studio
        self.registry = ProviderRegistry()
        self.safety = evolution.safety or SafetyGuard()
        self.telemetry = ServiceTelemetry()
        self.audit_enabled = audit_enabled
        self.audit_root = self.host.path_guard(self.host.root / "aesthetic")
        self.clock = evolution.gw.clock
        self.started = monotonic()
        self._lock = Lock()
        self._history = None
        self._model = None
        self._stop = Event()

    def _index(self):
        pointer = self.studio.releases._current()
        release = pointer["release"]
        cached = self._history
        if cached and cached[0] == release and monotonic() - cached[1] < 120:
            return release, cached[2]
        indexed = collect(self.studio.releases.root, root=self.host.repository)
        self._history = (release, monotonic(), indexed)
        return release, indexed

    def _projection(self):
        with self._lock:
            release, indexed = self._index()
            data = self.evolution.intelligence_inputs()
            marker = (release, data["revision"], self._history[1])
            if self._model is None or self._model[0] != marker:
                versions, risk, forecast = _versions(indexed, data["events"], data["snapshots"], release, data["audit"])
                first = min((datetime.fromisoformat(node["iso"]).timestamp()
                             for node in indexed["nodes"] if node["evidence"][0]["kind"] == "发布清单"),
                            default=self.clock())
                latest = data["snapshots"][-1] if data["snapshots"] else None
                model = {
                    "dimensions": [{"id": axis.id, "label": axis.label} for axis in DIMENSIONS],
                    "versions": versions, "risk": risk, "forecast": forecast,
                    "latest_snapshot": latest["snapshot_id"] if latest else None, "release": release,
                    "counts": {"commits": indexed["counters"]["commits"], "releases": indexed["release_count"],
                               "reports": indexed["report_count"] + int(data["audit"] is not None),
                               "development_days": indexed["counters"]["dev_days"], "nodes": len(indexed["nodes"]) + len(data["events"])},
                    "service_since": first, "audit": data["audit"],
                }
                self._model = (marker, model)
            return self._model[1]

    def plan(self, *, mode="dispatch"):
        model = self._model
        rates = {axis: item["probability"] for axis, item in model[1]["risk"].items()} if model else {}
        return orchestration_preview(self.safety.state(), rates, mode=mode)

    def snapshot(self):
        model = self._model
        if model is None:
            raise APIError(503, "EVOLUTION_TELEMETRY_WARMING")
        data = model[1]
        return {
            **data, "uptime_s": round(monotonic() - self.started),
            "service_days": max(0, int((self.clock() - data["service_since"]) // 86400)),
            "conformal": self.telemetry.view(), "cbf": self.safety.view(),
            "routing": self.registry.view(), "plan": self.plan(),
        }

    def observe_http(self, path, elapsed, status):
        if path in AUDIT_ROUTES and (status in {200, 202, 408, 429} or status >= 500):
            self.telemetry.observe(elapsed * 1000, status in {408, 429} or status >= 500)

    def _refresh_providers(self):
        source = self.evolution.gw.store.db_path.resolve().as_uri() + "?mode=ro"
        codex = getattr(self.studio.models, "codex", None)
        codex_ready = bool(codex and codex.is_available())
        with closing(sqlite3.connect(source, uri=True, timeout=0.35)) as db:
            active = {row[0] for row in db.execute("SELECT subject_id FROM v24_subjects WHERE status='active'")}

            def check(subjects):
                ids = tuple(subjects)
                return db.execute("SELECT status FROM v24_subjects WHERE subject_id IN ("
                                  + ",".join("?" for _ in ids) + ") AND status='active'", ids).fetchone() is not None

            self.registry.update(subjects=active, codex_ready=codex_ready)
            self.registry.probe_local(Context(), {key: lambda provider=provider: check(provider.subjects)
                                                   for key, provider in self.registry.providers.items()
                                                   if provider.subjects})

    def _refresh_fleet(self):
        if self.host.clones is None:
            return
        try:
            off, intact = self.host.fleet_evidence()
        except (APIError, OSError, ValueError):
            LOG.warning("Protected fleet read-only observation unavailable")
            return
        self.safety.observe(off, intact)

    def _audit(self, origin):
        release = self.studio.releases._current()["release"]
        if not release:
            return
        existing = self.evolution.intelligence_inputs()["audit"]
        if existing and existing["release"] == release and self.clock() - existing["measured_at"] < 86400:
            return
        edge = Path(os.environ.get("ProgramFiles(x86)", r"${PROGRAM_FILES_X86}")) / "Microsoft/Edge/Application/msedge.exe"
        document = aesthetic_auditor.audit(origin, self.audit_root, executable=edge if edge.is_file() else None)
        # Bind captured DOM to the release that served it.
        if release != self.studio.releases._current()["release"]:
            return
        self.evolution.record_aesthetic(document, release)

    def evidence(self, report, name):
        if not REPORT.fullmatch(report) or name not in {*aesthetic_auditor.FILES, "report.json"}:
            raise APIError(404, "NOT_FOUND")
        receipt = self.evolution.aesthetic_receipt(report)
        if receipt is None:
            raise APIError(404, "NOT_FOUND")
        try:
            file = self.host.path_guard(self.audit_root / report / name)
            if file.stat().st_size > 12 * 1024 * 1024:
                raise ValueError("oversized audit artifact")
            data = file.read_bytes()
        except (OSError, ValueError):
            raise APIError(404, "NOT_FOUND") from None
        if sha256(data).hexdigest() != receipt["files"].get(name):
            raise APIError(409, "AESTHETIC_EVIDENCE_DIGEST")
        return data, "application/json; charset=utf-8" if name == "report.json" else "image/png"

    @contextmanager
    def running(self, origin):
        def operate():
            next_fleet = 0.0
            while not self._stop.is_set():
                try:
                    if monotonic() >= next_fleet:
                        self._refresh_fleet()
                        next_fleet = monotonic() + 60
                    self._refresh_providers()
                    self._projection()
                except (OSError, APIError, sqlite3.Error, ValueError):
                    LOG.exception("Evolution telemetry refresh failed")
                if self._stop.wait(8):
                    break

        def audit_periodically():
            if self._stop.wait(4):
                return
            while not self._stop.is_set():
                try:
                    self._audit(origin)
                except Exception:
                    LOG.exception("Browser audit failed before radar writeback")
                    if self._stop.wait(120):
                        break
                    continue
                if self._stop.wait(900):
                    break

        workers = [Thread(target=operate, daemon=True, name="evolution-intelligence")]
        if self.audit_enabled:
            workers.append(Thread(target=audit_periodically, daemon=True, name="evolution-aesthetic"))
        for worker in workers:
            worker.start()
        try:
            yield
        finally:
            self._stop.set()
            for worker in workers:
                worker.join(timeout=25)
