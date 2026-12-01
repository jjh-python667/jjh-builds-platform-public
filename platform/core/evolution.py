"""Persistent chronicle, scored evidence, and fenced improvement jobs."""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from threading import Event, Lock, Thread
from uuid import uuid4

from .approval_identity import independently_reviewed
from .evolution_model import (ACTIONS, AUDIT_URL, ERA_ASCEND, EVENT_ID, RUBRIC_VERSION, SAFETY_REVIEW, WARMUP_REVIEW, qualifies,
                              recommendations, score_radar, utc_iso, validate_event)
from .radar_evolution import collect_extended_evidence, extend_radar_snapshot
from .evolution_push import EvolutionPush
from .evolution_reviewer import can_review
from .service import APIError, PROJECT
from .v40_conversation import sanitize_text


LOG = logging.getLogger("jjh.evolution")
POLL_SECONDS = 15
INSPECTION_SECONDS = 6 * 3600
OWNER_DEADLINE = 120
WATCHED = ("v40.delivery_accepted", "v40.local_vm_operation")
ARTIFACTS = {
    "v24-acceptance": ("V2.4 阶段验收候选报告", "docs/audits/JJH-Builds-V2.4-Stage-Acceptance.md"),
    "v261-regression": ("V2.6.1 回归报告", "docs/audits/V2.6.1-Regression-Test-Report.md"),
    "18765-release": ("18765 本机升级与实测记录", "docs/chronicle-18765-release.md"),
}

SCHEMA = (
    """CREATE TABLE IF NOT EXISTS evolution_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS evolution_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE, digest TEXT NOT NULL,
        published INTEGER NOT NULL CHECK(published IN (0,1)), occurred_at TEXT NOT NULL,
        body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS evolution_metrics (
        metric TEXT PRIMARY KEY, measured_at REAL NOT NULL, body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS evolution_metric_observations (
        trace_id TEXT PRIMARY KEY, metric TEXT NOT NULL, measured_at REAL NOT NULL,
        body TEXT NOT NULL CHECK(json_valid(body)))""",
    """CREATE TABLE IF NOT EXISTS evolution_snapshots (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, created_at REAL NOT NULL, body TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS evolution_jobs (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL UNIQUE,
        action TEXT NOT NULL, dimension TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('awaiting_approval','queued','running','completed','failed','rejected')),
        requested_by TEXT NOT NULL, approval_id TEXT UNIQUE, reviewed_by TEXT, decided_at REAL,
        created_at REAL NOT NULL, started_at REAL, claim TEXT, finished_at REAL, before_score INTEGER,
        result TEXT, push_status TEXT, push_detail TEXT, push_attempts INTEGER NOT NULL DEFAULT 0, push_at REAL)""",
    """CREATE TABLE IF NOT EXISTS evolution_job_requests (
        request_key TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES evolution_jobs(job_id))""",
    """CREATE INDEX IF NOT EXISTS evolution_published ON evolution_events(published, occurred_at, seq)""",
    """CREATE INDEX IF NOT EXISTS evolution_job_queue ON evolution_jobs(status, seq)""",
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _atomic_text(target, content):
    temp = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with temp.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def _md(value):
    return re.sub(r"([\\`*_{}\[\]<>|])", r"\\\1", str(value))


class Evolution:
    def __init__(self, gateway, repository, host, push=None):
        self.gw = gateway
        self.repository = Path(repository)
        self.host = host
        self.push = push if push is not None else EvolutionPush()
        self._publish_lock = Lock()
        self._published = None
        self._projection_error = None
        self._background_error = None
        self._stop = Event()
        self._wake = Event()
        self.safety = None
        self.intelligence = None
        self.autonomous = None
        self.warmup = None
        self.goals = None
        self.operations_settings = None
        self.freeze_archive = False
        self._intelligence_inputs = None
        with gateway.transaction() as db:
            for sql in SCHEMA:
                db.execute(sql)
            if self._state(db, "audit_cursor") is None:
                self._save_state(db, "audit_cursor", db.execute("SELECT coalesce(max(id),0) FROM v24_events").fetchone()[0])
            if self._state(db, "seed_loaded") is None:
                seed = self.repository / "docs" / "chronicle.json"
                rows = json.loads(seed.read_text(encoding="utf-8-sig"))
                for raw in rows["entries"]:
                    self._admit(db, validate_event(raw, self.gw.clock()), "seed", "system:evolution")
                self._save_state(db, "seed_loaded", rows["version"])
        self._recover_notifications()

    def _recover_notifications(self):
        self._sync_notifications(self.push.recover_on_restart())

    def _sync_notifications(self, records):
        approvals = [record for record in records if record.get("kind") == "approval" and record.get("approval_id")]
        if not approvals:
            return
        with self.gw.transaction() as db:
            for record in approvals:
                db.execute("""UPDATE evolution_jobs SET push_status=?,push_detail=?,push_attempts=?,push_at=?
                              WHERE approval_id=? AND push_status IS NOT 'local_only'""",
                           (record.get("status"), _json({
                               "directory_writable": record.get("directory_writable"),
                               "request_delivered": record.get("request_delivered"),
                               "receiver_responded": record.get("receiver_responded"),
                               "approval_completed": record.get("approval_completed"),
                               "status": record.get("status"),
                               "task_id": record.get("task_id"),
                               "last_error": record.get("last_error"),
                               "retry_state": record.get("retry_state"),
                               "kind": record.get("kind"),
                           }), record.get("attempts") or 0, record.get("updated_at"), record["approval_id"]))

    @staticmethod
    def _state(db, key):
        row = db.execute("SELECT value FROM evolution_state WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def _save_state(db, key, value):
        db.execute("""INSERT INTO evolution_state(key,value) VALUES (?,?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, _json(value)))

    def _reader(self, token):
        subject = self.gw.authenticate(token)
        if "admin.read" not in subject["scopes"] and not can_review(subject):
            raise APIError(403, "FORBIDDEN")
        return subject

    def _operator(self, token):
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, PROJECT, write=True, required_scope="admin.write")
        return subject["subject_id"]

    @staticmethod
    def catalog():
        return [
            {"id": action.id, "title": action.title, "assigned_to": action.bot,
             "dimension": action.default_dimension,
             "risk": "system_write" if action.writes_system else "read_only"}
            for action in ACTIONS.values() if action not in (SAFETY_REVIEW, ERA_ASCEND, WARMUP_REVIEW)
        ]

    @staticmethod
    def _observe(db, key, value, detail, href, source, timestamp):
        measurement = {"value": value, "detail": detail, "href": href, "source": source, "measured_at": timestamp}
        trace = sha256(_json([key, measurement]).encode("utf-8")).hexdigest()[:32]
        body = _json({**measurement, "trace_id": trace})
        saved = db.execute("""INSERT INTO evolution_metrics(metric,measured_at,body) VALUES (?,?,?)
                              ON CONFLICT(metric) DO UPDATE SET measured_at=excluded.measured_at,body=excluded.body
                              WHERE excluded.measured_at >= evolution_metrics.measured_at""", (key, timestamp, body))
        if saved.rowcount:
            db.execute("INSERT OR IGNORE INTO evolution_metric_observations VALUES (?,?,?,?)",
                       (trace, key, timestamp, body))

    def _admit(self, db, event, source, subject):
        digest = sha256(_json(event).encode("utf-8")).hexdigest()
        prior = db.execute("SELECT digest,published FROM evolution_events WHERE event_id=?",
                           (event["event_id"],)).fetchone()
        if prior:
            if prior["digest"] != digest:
                raise APIError(409, "EVOLUTION_EVENT_ID_CONFLICT")
            return bool(prior["published"]), True

        published = qualifies(event) or event["kind"] == "evolution_result"
        stored = {**event, "occurred_at": event["occurred_at"] or utc_iso(self.gw.clock()), "source": source}
        db.execute("INSERT INTO evolution_events(event_id,digest,published,occurred_at,body) VALUES (?,?,?,?,?)",
                   (event["event_id"], digest, int(published), stored["occurred_at"], _json(stored)))
        if source == "receipt":
            self.gw._event(db, "evolution.event_recorded" if published else "evolution.event_logged",
                           subject_id=subject, payload={"event_id": event["event_id"], "kind": event["kind"],
                                                       "summary": event["summary"], "chronicle": published})
        timestamp = datetime.fromisoformat(stored["occurred_at"]).timestamp()
        if published and event["kind"] != "evolution_result":
            self._observe(db, "milestone_evidence", 100, stored["summary"], stored["evidence"][0]["href"],
                          source, timestamp)
        if event["kind"] in {"batch_acceptance", "inspection"}:
            href = event["evidence"][0]["href"]
            for key, result in (event.get("checks") or {}).items():
                self._observe(db, key, 100 if result else 0, stored["summary"], href, source, timestamp)
            tests = event.get("tests")
            if tests:
                total = tests["passed"] + tests["failed"]
                self._observe(db, "test_pass_rate", round(100 * tests["passed"] / total),
                              f"{tests['passed']}/{total} · {stored['summary']}", href, source, timestamp)
        return published, False

    @staticmethod
    def _snapshot(row):
        return {"snapshot_id": row["seq"], **json.loads(row["body"])} if row else None

    def _latest(self, db):
        return self._snapshot(db.execute("SELECT seq,body FROM evolution_snapshots ORDER BY seq DESC LIMIT 1").fetchone())

    @staticmethod
    def _metrics(db):
        return {row["metric"]: json.loads(row["body"]) for row in db.execute("SELECT metric,body FROM evolution_metrics")}

    def _assess(self, db, trigger, references=(), auto=True, *, navigation_ms=None):
        now = self.gw.clock()
        previous = self._latest(db)
        axes = score_radar(self._metrics(db), previous, now)
        era_state = self._state(db, "autonomous_evolver") or {"era": 1}
        if era_state["era"] > 1 and era_state.get("defects"):
            from .intelligence.autonomous_evolver import era_scores

            axes = era_scores(axes, era_state["era"], era_state["defects"])
            prior = {axis["id"]: axis for axis in previous["axes"]} if previous else {}
            for axis in axes:
                old = prior.get(axis["id"])
                axis["delta"] = round(axis["score"] - old["score"], 1) if old else None
                if old and axis["delta"] == 0:
                    axis["changed_at"] = old["changed_at"]
        suggestions = recommendations(axes)
        data = {"rubric_version": RUBRIC_VERSION, "computed_at": utc_iso(now), "trigger": trigger,
                "references": list(references), "previous_snapshot_id": previous["snapshot_id"] if previous else None,
                "axes": axes, "recommendations": suggestions, "era": era_state["era"],
                "evo_index": era_state.get("evo_index", 0)}
        if navigation_ms is not None:
            data["navigation_ms"] = navigation_ms
        data, activation = extend_radar_snapshot(
            data, collect_extended_evidence(db, now), now,
            previous=previous, prior_activation=self._state(db, "radar_axis_activation"))
        if activation:
            self._save_state(db, "radar_axis_activation", activation)
        snapshot_id = db.execute("INSERT INTO evolution_snapshots(created_at,body) VALUES (?,?)",
                                 (now, _json(data))).lastrowid
        queued = self._plan(db, suggestions) if auto else None
        return {"snapshot_id": snapshot_id, **data}, queued

    def ingest(self, token, body):
        subject = self._operator(token)
        event = validate_event(body, self.gw.clock())
        if event["event_id"].startswith(("seed:", "job:", "audit:", "aesthetic:", "apex:")):
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "event_id uses an internal prefix")
        with self.gw.transaction() as db:
            published, replayed = self._admit(db, event, "receipt", subject)
            relevant = (published or event["kind"] in {"inspection", "batch_acceptance"}) and not replayed
            snapshot, job = self._assess(db, event["kind"], (event["event_id"],)) if relevant else (self._latest(db), None)
        self._wake.set()
        self.publish()
        return {"event_id": event["event_id"], "recorded": published, "replayed": replayed,
                "snapshot_id": snapshot["snapshot_id"] if snapshot else None, "job": job}

    def _refresh(self, trigger, actor=None):
        now = self.gw.clock()
        try:
            observations = self.host.observe(now)
        except (OSError, ValueError, sqlite3.Error) as exc:
            LOG.exception("Evolution inspection could not gather local evidence")
            raise APIError(503, "EVOLUTION_INSPECTION_FAILED") from exc
        with self.gw.transaction() as db:
            for key, (value, detail, href) in observations.items():
                self._observe(db, key, value, detail, href, "local_probe", now)
            self._save_state(db, "last_inspection", now)
            if actor:
                self.gw._event(db, "evolution.inspection_requested", subject_id=actor)
            return self._assess(db, trigger)

    def recompute(self, token):
        actor = self._operator(token)
        snapshot, job = self._refresh("manual_inspection", actor)
        self._wake.set()
        self.publish()
        return {"snapshot": snapshot, "job": job}

    def _system_event(self, db, row):
        payload = json.loads(row["payload"])
        phase, scope, href = "Fleet 底座", ["VMware"], AUDIT_URL
        if row["type"] == "v40.local_vm_operation":
            name = payload.get("name")
            if name not in {"VM-vm-alpha", "VM-vm-beta", "VM-vm-gamma"}:
                return None
            if payload.get("action") in {"snapshot", "snapshot-ag"} and payload.get("snapshot") == "Role-Agent":
                summary = f"{name} 完成 Role-Agent 基线封存"
                decision = "根据虚拟机管理审计记录采录受管基线。"
                kind = "fleet_baseline"
            elif payload.get("action") == "restore" and payload.get("checkpoint"):
                summary = f"{name} 完成独立复核后的恢复"
                decision = "保留恢复前的 VMware 快照后执行批准的目标恢复。"
                kind = "milestone"
            else:
                return None
            scope.append(name)
        elif row["type"] == "v40.delivery_accepted" and payload.get("accepted") is True and payload.get("final_state") == "succeeded":
            task = db.execute("SELECT title FROM v23_workflows WHERE task_id=? AND project=?",
                              (row["task_id"], PROJECT)).fetchone()
            if not task or not re.match(r"^\s*\[(?:Batch|Milestone|验收)\]", task["title"], re.I):
                return None
            proof = db.execute("""SELECT attempt_id,test_receipt_json FROM v40_evidence_records
                                  WHERE task_id=? ORDER BY verified_at DESC LIMIT 1""", (row["task_id"],)).fetchone()
            if not proof:
                return None
            kind, phase, scope = "milestone", "Batch 独立验收", ["任务编排", "验收"]
            summary = "独立验收通过 · " + sanitize_text(task["title"])[0][:250]
            decision = "采录带里程碑标记且具有执行证据的独立验收。"
            if re.fullmatch(r"[a-f0-9]{32}", proof["attempt_id"]):
                href = "/v2/admin/antigravity/evidence/" + proof["attempt_id"]
        else:
            return None
        event = {"event_id": "audit:" + row["event_id"], "kind": kind, "occurred_at": utc_iso(row["created_at"]),
                 "phase": phase, "summary": summary, "decision": decision, "scope": scope,
                 "evidence": [{"label": "平台执行证据 " + row["event_id"], "href": href}]}
        if row["type"] == "v40.delivery_accepted":
            tests = json.loads(proof["test_receipt_json"]) or {}
            if tests.get("exit_code") == 0 and tests.get("passed", 0) > 0 and not (
                    tests.get("failed", 0) or tests.get("errors", 0)):
                event.update(kind="batch_acceptance", outcome="passed",
                             tests={"passed": tests["passed"], "failed": 0})
        return event

    def poll_audit(self):
        with self.gw.transaction() as db:
            cursor = self._state(db, "audit_cursor")
            items = db.execute("""SELECT * FROM v24_events WHERE id>? AND project=? AND type IN (?,?)
                                 ORDER BY id LIMIT 100""", (cursor, PROJECT, *WATCHED)).fetchall()
            end = items[-1]["id"] if len(items) == 100 else db.execute("SELECT coalesce(max(id),0) FROM v24_events").fetchone()[0]
            events = []
            for row in items:
                candidate = self._system_event(db, row)
                if candidate:
                    published, replayed = self._admit(db, candidate, "platform_audit", "system:evolution")
                    if published and not replayed:
                        events.append(candidate["event_id"])
            if end != cursor:
                self._save_state(db, "audit_cursor", end)
            if events:
                self._assess(db, "platform_audit", events)
        return events

    @staticmethod
    def _window(limit, before, maximum=100):
        try:
            count = int(limit)
            bound = None if before is None else int(before)
            if not 1 <= count <= maximum or (bound is not None and not 1 <= bound < 2**63):
                raise ValueError("range")
        except (ValueError, TypeError, OverflowError) as exc:
            raise APIError(400, "EVOLUTION_PAGE_INVALID") from exc
        return count, bound

    @staticmethod
    def _entries(db, count=None, bound=None):
        query, params = "SELECT seq,body FROM evolution_events WHERE published=1", []
        if bound is not None:
            anchor = db.execute("SELECT occurred_at FROM evolution_events WHERE seq=? AND published=1", (bound,)).fetchone()
            if not anchor:
                raise APIError(400, "EVOLUTION_PAGE_INVALID")
            query += " AND (occurred_at,seq)<(?,?)"
            params.extend((anchor["occurred_at"], bound))
        query += " ORDER BY occurred_at DESC,seq DESC"
        if count is not None:
            query += " LIMIT ?"
            params.append(count + 1)
        rows = db.execute(query, params).fetchall()
        return [{"seq": row["seq"], **json.loads(row["body"])} for row in rows]

    def chronicle(self, token, limit=30, before=None):
        self._reader(token)
        count, bound = self._window(limit, before)
        with self.gw.transaction() as db:
            rows = self._entries(db, count, bound)
            version = db.execute("SELECT coalesce(max(seq),0) FROM evolution_events WHERE published=1").fetchone()[0]
        return {"version": version, "items": rows[:count], "next_before": rows[count - 1]["seq"] if len(rows) > count else None,
                "projection_error": self._projection_error}

    def radar(self, token, limit=12, before=None):
        subject = self._reader(token)
        count, bound = self._window(limit, before)
        with self.gw.transaction() as db:
            latest = self._latest(db)
            if bound is None:
                rows = db.execute("SELECT seq,body FROM evolution_snapshots ORDER BY seq DESC LIMIT ?",
                                  (count + 1,)).fetchall()
            else:
                rows = db.execute("SELECT seq,body FROM evolution_snapshots WHERE seq<? ORDER BY seq DESC LIMIT ?",
                                  (bound, count + 1)).fetchall()
            jobs = [self._job_view(row) for row in db.execute("SELECT * FROM evolution_jobs ORDER BY seq DESC LIMIT 12")]
        return {"latest": latest, "history": [self._snapshot(row) for row in rows[:count]],
                "next_before": rows[count - 1]["seq"] if len(rows) > count else None,
                "jobs": jobs, "actions": self.catalog(), "can_request": "admin.write" in subject["scopes"],
                "push": self.push.state, "background_error": self._background_error}

    def intelligence_inputs(self):
        with self.gw.transaction() as db:
            marker = tuple(db.execute("""SELECT
                (SELECT coalesce(max(seq),0) FROM evolution_events),
                (SELECT coalesce(max(seq),0) FROM evolution_snapshots)""").fetchone())
            if self._intelligence_inputs and self._intelligence_inputs["revision"] == marker:
                return self._intelligence_inputs
            snapshots = [self._snapshot(row) for row in db.execute(
                "SELECT seq,body FROM evolution_snapshots ORDER BY seq")]
            rows = db.execute("SELECT body FROM evolution_events ORDER BY occurred_at,seq")
            audit = self._state(db, "aesthetic_latest")
            self._intelligence_inputs = {
                "revision": marker, "events": [json.loads(row["body"]) for row in rows],
                "snapshots": snapshots, "audit": audit,
            }
            return self._intelligence_inputs

    def aesthetic_receipt(self, report_id):
        with self.gw.transaction() as db:
            return self._state(db, "aesthetic:" + report_id)

    def record_aesthetic(self, report, release):
        # Only the in-process browser auditor can call this entry point.
        from .intelligence.aesthetic_auditor import FILES, METRIC_NAMES, score

        report_id = report["id"]
        if (not re.fullmatch(r"[a-f0-9]{32}", report_id)
                or not re.fullmatch(r"[a-f0-9]{32}", release)
                or set(report["scores"]) != set(METRIC_NAMES)
                or report["page_errors"] or report["http_errors"]
                or set(report["files"]) != set(FILES)):
            raise ValueError("Invalid browser evidence")
        measured = score(report["viewports"], report["motion"])
        if measured["scores"] != report["scores"] or measured["overall"] != report["overall"]:
            raise ValueError("Browser evidence does not reproduce its score")

        root = self.host.path_guard(self.host.root / "aesthetic" / report_id)
        files = dict(report["files"])
        for name in FILES:
            if sha256((root / name).read_bytes()).hexdigest() != files[name]:
                raise ValueError("Screenshot digest mismatch")
        files["report.json"] = sha256((root / "report.json").read_bytes()).hexdigest()
        href = f"/api/telemetry/evolution/evidence/{report_id}/report.json"
        event_id = "aesthetic:" + report_id
        now = self.gw.clock()
        with self.gw.transaction() as db:
            if self._state(db, event_id) is not None:
                return self._latest(db)
            summary = {
                "id": report_id, "release": release, "measured_at": now, **measured,
                "motion": report["motion"], "href": href, "screenshots": {
                    name: f"/api/telemetry/evolution/evidence/{report_id}/{name}" for name in FILES
                },
            }
            self._save_state(db, event_id, {"files": files})
            self._save_state(db, "aesthetic_latest", summary)
            detail = (f"{report['motion']['fps']:.1f} fps · "
                      + " / ".join(f"{METRIC_NAMES[key]} {value:g}" for key, value in measured["scores"].items()))
            self._admit(db, {"event_id": event_id, "kind": "milestone", "occurred_at": utc_iso(now),
                             "phase": "18767 精密仪器验收", "summary": "审美艺术 · 六项浏览器审计",
                             "decision": detail, "scope": ["审美艺术", "交互仪器", "渲染纪律"],
                             "evidence": [{"label": "桌面、移动端截图与 DOM 指标", "href": href}]},
                        "headless_audit", "system:evolution")
            self._observe(db, "aesthetic_audit", measured["overall"], detail, href, "headless_audit", now)
            self._observe(db, "accessibility", round((measured["scores"]["contrast"] + measured["scores"]["layout"]) / 2),
                          "真实窄屏布局与文本对比度", href, "headless_audit", now)
            self._observe(db, "rendering", 100, "主页面与编年史零 HTTP 失败、零 Console 异常",
                          href, "headless_audit", now)
            self.gw._event(db, "evolution.aesthetic_measured", payload={"report": report_id, "release": release})
            latest, _ = self._assess(db, "aesthetic_audit", (event_id,), auto=False,
                                     navigation_ms=report["motion"].get("navigation_ms"))
        self.publish()
        return latest

    def artifact(self, token, key):
        self._reader(token)
        if key == "chronicle":
            self.publish()
            content = self.host.path_guard(self.host.root / "CHRONICLE.md").read_text(encoding="utf-8")
            return {"id": key, "title": "来时路", "content": content}
        if key not in ARTIFACTS:
            raise APIError(404, "NOT_FOUND")
        title, path = ARTIFACTS[key]
        try:
            with (self.repository / path).open(encoding="utf-8-sig") as file:
                text = file.read(35001)
        except OSError as exc:
            raise APIError(503, "EVOLUTION_EVIDENCE_UNAVAILABLE") from exc
        return {"title": title, "text": sanitize_text(text[:35000])[0], "truncated": len(text) > 35000}

    def _job_view(self, row):
        action = ACTIONS[row["action"]]
        return {
            "job_id": row["job_id"], "action_id": action.id, "title": action.title, "assigned_to": action.bot,
            "risk": "system_write" if action.writes_system else "read_only", "dimension": row["dimension"],
            "status": row["status"], "approval_id": row["approval_id"], "requested_by": row["requested_by"],
            "reviewed_by": row["reviewed_by"], "decided_at": row["decided_at"], "created_at": row["created_at"],
            "started_at": row["started_at"], "finished_at": row["finished_at"],
            "result": json.loads(row["result"]) if row["result"] else None,
            "push_status": row["push_status"], "push_detail": row["push_detail"],
            "approval_link": self.push.link(row["approval_id"]) if row["approval_id"] else None,
        }

    @staticmethod
    def _job(db, job_id):
        row = db.execute("SELECT * FROM evolution_jobs WHERE job_id=?", (job_id,)).fetchone()
        if not row:
            raise APIError(404, "NOT_FOUND")
        return row

    def job(self, token, job_id):
        self._reader(token)
        with self.gw.transaction() as db:
            return self._job_view(self._job(db, job_id))

    def _queue(self, db, action, dimension, key, actor, *, barrier=None, proposal=None):
        prior = db.execute("""SELECT j.* FROM evolution_job_requests r JOIN evolution_jobs j ON r.job_id=j.job_id
                              WHERE r.request_key=?""", (key,)).fetchone()
        if prior:
            if prior["action"] != action.id or prior["dimension"] != dimension:
                raise APIError(409, "EVOLUTION_JOB_ID_CONFLICT")
            return self._job_view(prior)
        existing = None if barrier or action == WARMUP_REVIEW else db.execute("""SELECT * FROM evolution_jobs WHERE action=? AND dimension=?
                                 AND status IN ('queued','awaiting_approval','running') ORDER BY seq LIMIT 1""",
                              (action.id, dimension)).fetchone()
        if existing:
            db.execute("INSERT INTO evolution_job_requests VALUES (?,?)", (key, existing["job_id"]))
            return self._job_view(existing)
        job_id = "evj_" + uuid4().hex
        readonly_warmup = action == WARMUP_REVIEW and (proposal or {}).get("operator_dry_run") is True
        approval = "eva_" + uuid4().hex if action.writes_system and not readonly_warmup else None
        status = "awaiting_approval" if approval else "queued"
        now = self.gw.clock()
        push_status = None
        push_detail = None
        push_attempts = 0
        if approval:
            try:
                record = self.push.approval(job_id, approval, actor) if self.push is not None else None
            except (APIError, OSError, ValueError) as exc:
                record = {"status": "failed", "directory_writable": False, "request_delivered": False,
                          "receiver_responded": False, "approval_completed": False,
                          "last_error": getattr(exc, "code", type(exc).__name__)}
            if record:
                push_status = record.get("status") or "disabled"
                push_attempts = record.get("attempts") or 0
                push_detail = _json({key: record.get(key) for key in (
                    "directory_writable", "request_delivered", "receiver_responded",
                    "approval_completed", "status", "task_id", "last_error", "retry_state", "kind")})
            else:
                push_status = "disabled"
        db.execute("""INSERT INTO evolution_jobs(job_id,action,dimension,status,requested_by,
                      approval_id,created_at,push_status,push_detail,push_attempts,push_at)
                      VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                   (job_id, action.id, dimension, status, actor, approval, now, push_status, push_detail, push_attempts, now))
        db.execute("INSERT INTO evolution_job_requests VALUES (?,?)", (key, job_id))
        if barrier:
            db.execute("UPDATE evolution_jobs SET result=?,push_status='local_only' WHERE job_id=?",
                       (_json(barrier), job_id))
        if proposal:
            db.execute("UPDATE evolution_jobs SET result=? WHERE job_id=?", (_json(proposal), job_id))
        self.gw._event(db, "evolution.approval_required" if approval else "evolution.job_queued",
                       subject_id=actor, payload={"job_id": job_id, "action_id": action.id, "approval_id": approval,
                                                 "http_status": 403 if approval else 202})
        return self._job_view(self._job(db, job_id))

    def _plan(self, db, suggestions):
        if db.execute("SELECT 1 FROM evolution_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            return None
        for suggestion in suggestions:
            action_id = suggestion["action_id"]
            if not action_id or (self.freeze_archive and action_id == "archive_runtime"):
                continue
            action = ACTIONS[action_id]
            dimension = suggestion["dimension"]
            status = suggestion["evidence_status"]
            evidence_generation = suggestion["measured_at"] if status == "stale" else None
            facts = [dimension, action.id, status, suggestion["measured_value"], evidence_generation]
            key = "auto:" + sha256(_json(facts).encode("utf-8")).hexdigest()
            if db.execute("SELECT 1 FROM evolution_job_requests WHERE request_key=?", (key,)).fetchone():
                continue
            if db.execute("SELECT 1 FROM evolution_jobs WHERE action=? AND status='awaiting_approval'", (action.id,)).fetchone():
                continue
            return self._queue(db, action, dimension, key, "system:evolution")
        return None

    def request_job(self, token, data):
        actor = self._operator(token)
        if (set(data) != {"action_id", "request_id"} or not isinstance(data["action_id"], str)
                or data["action_id"] not in ACTIONS or data["action_id"] in {SAFETY_REVIEW.id, ERA_ASCEND.id, WARMUP_REVIEW.id}
                or (self.freeze_archive and data["action_id"] == "archive_runtime")
                or not isinstance(data["request_id"], str)
                or not EVENT_ID.fullmatch(data["request_id"])):
            raise APIError(400, "EVOLUTION_JOB_INVALID")
        action = ACTIONS[data["action_id"]]
        with self.gw.transaction() as db:
            result = self._queue(db, action, action.default_dimension, "manual:" + actor + ":" + data["request_id"], actor)
        self._wake.set()
        return result

    def block_write(self, token, operation, intent):
        if self.safety is None:
            return None
        decision = self.safety.check(operation)
        if decision.allowed:
            return None
        actor = self._operator(token)
        key = "cbf:" + sha256(_json([actor, operation, intent, int(self.gw.clock() // 300)]).encode()).hexdigest()
        barrier = {"operation": operation, "intent": intent, "reason": decision.reason,
                   "h_before": decision.before, "h_after": decision.after, "minimum": decision.minimum}
        with self.gw.transaction() as db:
            return self._queue(db, SAFETY_REVIEW, "safety", key, actor, barrier=barrier)

    def approvals(self, token):
        subject = self._reader(token)
        actor = subject["subject_id"]
        can_decide = can_review(subject)
        with self.gw.transaction() as db:
            rows = db.execute("""SELECT * FROM evolution_jobs WHERE approval_id IS NOT NULL
                                ORDER BY (status='awaiting_approval') DESC,seq DESC LIMIT 100""").fetchall()
        return {"items": [{**self._job_view(row),
                           "can_decide": can_decide and independently_reviewed(row["requested_by"], actor)
                           and row["status"] == "awaiting_approval"}
                          for row in rows], "push": self.push.state}

    def decide(self, token, approval_id, data):
        subject = self.gw.authenticate(token)
        if not can_review(subject):
            raise APIError(403, "FORBIDDEN")
        if set(data) != {"approved"} or type(data["approved"]) is not bool:
            raise APIError(400, "INVALID_APPROVAL")
        actor, approved = subject["subject_id"], data["approved"]
        if approval_id.startswith("wfa_"):
            if self.goals is None:
                raise APIError(404, "NOT_FOUND")
            return self.goals.decide(approval_id, actor, approved)
        if approved:
            with self.gw.transaction() as db:
                pending = db.execute("""SELECT action,status,requested_by,result FROM evolution_jobs
                    WHERE approval_id=?""", (approval_id,)).fetchone()
            if pending and pending["status"] == "awaiting_approval" and pending["action"] == WARMUP_REVIEW.id:
                if not independently_reviewed(pending["requested_by"], actor):
                    raise APIError(403, "EVOLUTION_SELF_APPROVAL")
                spec = json.loads(pending["result"])
                if spec.get("dry_run") is False:
                    if self.warmup is None or self.warmup.entitlements is None:
                        raise APIError(503, "VM_GUEST_AGENT_REQUIRED")
                    self.warmup.entitlements.require_live_review(spec["vm"])
        now = self.gw.clock()
        with self.gw.transaction() as db:
            row = db.execute("SELECT * FROM evolution_jobs WHERE approval_id=?", (approval_id,)).fetchone()
            if not row:
                raise APIError(404, "NOT_FOUND")
            job = self._apply_review(db, row, actor, approved, now)
        try:
            if self.push is not None:
                self.push.mark_approval_completed(approval_id)
                self.push.acceptance(job["job_id"], approval_id, actor)
        except (APIError, OSError, ValueError):
            pass
        self._wake.set()
        return job

    def _apply_review(self, db, row, actor, approved, now):
        if not independently_reviewed(row["requested_by"], actor):
            raise APIError(403, "EVOLUTION_SELF_APPROVAL")
        if (row["action"] == WARMUP_REVIEW.id and approved and row["status"] == "awaiting_approval"
                and now >= self._job_view(row)["result"]["approve_by"]):
            raise APIError(409, "WARMUP_APPROVAL_EXPIRED")
        protected = row["action"] == SAFETY_REVIEW.id
        if row["status"] != "awaiting_approval":
            previous_vote = (self._job_view(row)["result"].get("review_approved") if protected
                             else row["status"] != "rejected")
            if approved != previous_vote:
                raise APIError(409, "EVOLUTION_APPROVAL_DECIDED")
            return self._job_view(row)
        if protected:
            review = {**self._job_view(row)["result"], "review_approved": approved, "released": False}
            db.execute("UPDATE evolution_jobs SET result=? WHERE job_id=?", (_json(review), row["job_id"]))
        db.execute("""UPDATE evolution_jobs SET status=?,reviewed_by=?,decided_at=?,
                      finished_at=?,push_status=CASE WHEN push_status='pending' THEN 'cancelled' ELSE push_status END
                      WHERE approval_id=?""",
                   ("queued" if approved and not protected else "rejected", actor, now,
                    None if approved and not protected else now, row["approval_id"]))
        self.gw._event(db, "evolution.approval_decided", subject_id=actor,
                       payload={"job_id": row["job_id"], "approval_id": row["approval_id"], "approved": approved})
        return self._job_view(self._job(db, row["job_id"]))

    def _claim(self):
        now = self.gw.clock()
        with self.gw.transaction() as db:
            expired = db.execute("SELECT job_id FROM evolution_jobs WHERE status='running' AND action<>'review_protected_warmup' AND started_at<=?",
                                 (now - OWNER_DEADLINE,)).fetchall()
            for row in expired:
                db.execute("UPDATE evolution_jobs SET status='queued',claim=NULL WHERE job_id=?", (row["job_id"],))
                self.gw._event(db, "evolution.job_requeued", payload={"job_id": row["job_id"]})
            row = db.execute("""SELECT * FROM evolution_jobs WHERE status='queued' AND action<>'review_protected_warmup'
                AND (?=0 OR action<>'archive_runtime') ORDER BY seq LIMIT 1""", (int(self.freeze_archive),)).fetchone()
            if row is None:
                return None
            action = ACTIONS[row["action"]]
            if action.writes_system and (not row["approval_id"] or row["decided_at"] is None
                                         or not independently_reviewed(row["requested_by"], row["reviewed_by"])):
                db.execute("""UPDATE evolution_jobs SET status='awaiting_approval',
                              approval_id=coalesce(approval_id,?),push_status='disabled',push_at=? WHERE job_id=?""",
                           ("eva_" + uuid4().hex, now, row["job_id"]))
                self.gw._event(db, "evolution.job_blocked", payload={"job_id": row["job_id"], "code": "APPROVAL_REQUIRED"})
                LOG.error("Blocked evolution write without independent approval · %s", row["job_id"])
                return None
            if action == SAFETY_REVIEW:
                db.execute("UPDATE evolution_jobs SET status='rejected',finished_at=? WHERE job_id=?", (now, row["job_id"]))
                return None
            axes = score_radar(self._metrics(db), None, now)
            before = next(axis["score"] for axis in axes if axis["id"] == row["dimension"])
            claim = uuid4().hex
            db.execute("""UPDATE evolution_jobs SET status='running',started_at=?,claim=?,before_score=coalesce(before_score,?)
                          WHERE job_id=?""", (now, claim, before, row["job_id"]))
            self.gw._event(db, "evolution.job_started", payload={"job_id": row["job_id"], "action": action.id})
            return self._job(db, row["job_id"])

    def run_one(self):
        row = self._claim()
        if row is None:
            return None
        action = ACTIONS[row["action"]]
        error = None
        try:
            if self.safety is not None and action.writes_system:
                verdict = self.safety.check("protected_archive")
                if not verdict.allowed:
                    raise APIError(403, verdict.reason)
            if action == ERA_ASCEND and self.autonomous is not None:
                result = self.autonomous.ascend_approved()
            else:
                result = self.host.execute(action.id, row["job_id"])
        except Exception as exc:
            error = exc.code if isinstance(exc, APIError) else "EVOLUTION_ACTION_FAILED"
            detail = (exc.detail or str(exc)) if isinstance(exc, APIError) else str(exc)
            result = {"detail": sanitize_text(str(detail))[0][:400]}
            LOG.exception("Evolution job %s failed · %s", row["job_id"], error)
        return self._finish(row, action, result, error)

    def _finish(self, row, action, result, error):
        now = self.gw.clock()
        job_id = row["job_id"]
        href = "/?chronicle#evolution-job-" + job_id
        with self.gw.transaction() as db:
            here = self._job(db, job_id)
            if here["claim"] != row["claim"] or here["status"] != "running":
                raise APIError(409, "EVOLUTION_JOB_CLAIM_LOST")
            current = score_radar(self._metrics(db), None, now)
            without_result = next(axis["score"] for axis in current if axis["id"] == row["dimension"])
            self._observe(db, action.metric, 0 if error else result["value"], result["detail"], href,
                          "sub_bot_failed" if error else "sub_bot", now)
            snapshot, _ = self._assess(db, "sub_bot_verify", (job_id,), auto=False)
            after = next(axis for axis in snapshot["axes"] if axis["id"] == row["dimension"])
            delta = after["score"] - row["before_score"]
            effect = after["score"] - without_result
            verdict = "unchanged"
            if error:
                verdict = "failed"
            elif delta < 0 or effect < 0:
                verdict = "regressed"
            elif delta > 0 and effect > 0:
                verdict = "improved"
            data = {**result, "before_score": row["before_score"], "after_score": after["score"],
                    "delta": delta, "effect_delta": effect, "verification": verdict,
                    "snapshot_id": snapshot["snapshot_id"], "error": error}
            db.execute("UPDATE evolution_jobs SET status=?,finished_at=?,result=? WHERE job_id=?",
                       ("failed" if error else "completed", now, _json(data), job_id))
            summary = f"{after['label']} 完成{action.bot}复评（{row['before_score']} → {after['score']}）"
            if error:
                summary = f"{after['label']} · {action.bot}执行失败（{error}）"
            self._admit(db, {"event_id": "job:" + job_id, "kind": "evolution_result", "occurred_at": utc_iso(now),
                             "phase": "七维进化闭环", "summary": summary, "decision": data["detail"],
                             "scope": [after["label"], action.bot], "evidence": [{"label": "任务单与前后分数", "href": href}],
                             "outcome": verdict}, "sub_bot", "system:evolution")
            self.gw._event(db, "evolution.job_failed" if error else "evolution.job_verified",
                           payload={"job_id": job_id, "dimension": row["dimension"], "delta": delta,
                                    "verification": verdict, "error": error})
            self._plan(db, snapshot["recommendations"])
            return self._job_view(self._job(db, job_id))

    def record_handoff(self, receipt):
        with self.gw.transaction() as db:
            now = self.gw.clock()
            self._admit(db, {"event_id": "apex:" + uuid4().hex, "kind": "evolution_result",
                "occurred_at": utc_iso(now), "phase": "算力聚合",
                "summary": f"跨引擎接力 · {receipt['from']} → {receipt['to']}",
                "decision": receipt["reason"] + " · SHA-256 " + receipt["context_sha256"],
                "scope": ["交互仪器"], "evidence": [{"label": "接力摘要", "href": "/api/aggregation/overview"}],
                "outcome": "verified"}, "aggregation", "system:aggregation")
            self._assess(db, "handoff", auto=False)
        self._wake.set()

    def publish(self):
        with self._publish_lock:
            with self.gw.transaction() as db:
                marker = db.execute("SELECT coalesce(max(seq),0) FROM evolution_events WHERE published=1").fetchone()[0]
                if self._published == marker and all(
                        (self.host.root / name).is_file() for name in ("CHRONICLE.md", "chronicle.json")):
                    return
                entries = self._entries(db)
            try:
                output = self.host.path_guard(self.host.root)
                output.mkdir(parents=True, exist_ok=True)
                markdown = ["# 来时路", "", f"编年史版本 {marker}", ""]
                for data in entries:
                    markdown.extend([
                        f"## {_md(data['summary'])}", "",
                        f"{data['occurred_at']} · {_md(data['phase'])}", "",
                        _md(data["decision"]), "", "影响范围 " + "、".join(map(_md, data["scope"])), "",
                        *[f"- [{_md(link['label'])}](<{link['href']}>)" for link in data["evidence"]], "",
                    ])
                _atomic_text(self.host.path_guard(output / "CHRONICLE.md"), "\n".join(markdown))
                _atomic_text(self.host.path_guard(output / "chronicle.json"),
                             json.dumps({"version": marker, "entries": entries}, ensure_ascii=False, indent=2) + "\n")
            except (OSError, ValueError, RuntimeError) as exc:
                self._projection_error = "EVOLUTION_PROJECTION_FAILED"
                LOG.exception("Chronicle projection failed; committed evidence is still available")
                raise APIError(503, self._projection_error, "SQLite 记录已提交，导出将重试。") from exc
            self._published = marker
            self._projection_error = None

    def tick(self):
        if not self.gw.accepting:
            return
        self._sync_notifications(self.push.poll())
        if self.operations_settings is not None:
            self.operations_settings.sample_wal()
        if self.warmup is not None:
            self.warmup.tick()
        if self.goals is not None:
            self.goals.tick()
        self.poll_audit()
        with self.gw.transaction() as db:
            last = self._state(db, "last_inspection")
        if last is None or self.gw.clock() - last >= INSPECTION_SECONDS:
            self._refresh("scheduled_inspection")
        self.run_one()
        self.publish()

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
                self._background_error = None
            except Exception as exc:
                code = exc.code if isinstance(exc, APIError) else "EVOLUTION_BACKGROUND_FAILED"
                if self._background_error != code:
                    LOG.exception("Evolution background cycle failed · %s", code)
                self._background_error = code
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()

    @contextmanager
    def running(self):
        worker = Thread(target=self._loop, name="jjh-evolution", daemon=True)
        worker.start()
        try:
            yield
        finally:
            self._stop.set()
            self._wake.set()
            worker.join(timeout=50)
            if worker.is_alive():
                LOG.error("Evolution worker did not stop within the normal shutdown window")
