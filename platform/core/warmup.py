"""Protected fleet projection, read-only preflights and independently approved execution."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, time as wall_time, timedelta
import json
from pathlib import Path
import re
import secrets
import socket
import sqlite3
from threading import Event, RLock
from uuid import uuid4
from zoneinfo import ZoneInfo

from .approval_identity import independently_reviewed
from .evolution_model import WARMUP_REVIEW, utc_iso
from .intelligence.safety_conformal import BASELINE_CHAIN, PROTECTED_FLEET
from .operations_settings import night_schedule_paused
from .service import APIError
from .vmware_manager import ZONES

VM_IDS = {name: "protected-" + name.lower() for name in PROTECTED_FLEET}
CHANNELS = ("codex_1", "codex_2", "grokbot")
SHANGHAI = ZoneInfo("Asia/Shanghai")


def windows(now, mode, jitter=secrets.randbelow):
    moment = datetime.fromtimestamp(now, SHANGHAI)
    today = moment.date()

    def epoch(day, hour, minute=0):
        return datetime.combine(day, wall_time(hour, minute), SHANGHAI).timestamp()

    if mode == "night" and epoch(today, 22) <= now < epoch(today, 23, 30):
        tomorrow = today + timedelta(days=1)
        # First 3.5 hours allow the entire bounded lease before 05:00.
        offset = 35 + jitter(12530)
        start = epoch(tomorrow, 1) + offset
        if offset % 60 == 0:
            start += 1
        return start, min(start + 1800, epoch(tomorrow, 5)), epoch(today, 23, 30)
    if mode == "manual" and epoch(today, 5) <= now < epoch(today, 22):
        return now, min(now + 1800, epoch(today, 22)), min(now + 900, epoch(today, 22))
    raise APIError(409, "WARMUP_ISSUE_WINDOW_CLOSED")


class Warmup:
    def __init__(self, evolution, safety, connectivity, runtime, *, probe=None, entitlements=None):
        self.evolution, self.safety, self.network = evolution, safety, connectivity
        self.runtime = Path(runtime)
        self.state_file = self.runtime / "state" / "local-vms.sqlite3"
        self.probe = probe or self._proxy
        self.lock = RLock()
        self.entitlements = entitlements
        self.dispatch_receipt = None
        self.live_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="vm-warmup")
        self.live_job = None
        self.live_cancel = Event()
        self.closing = False
        self.last_reconcile = None

    def close(self):
        with self.lock:
            self.closing = True
            self.live_cancel.set()
        self.live_pool.shutdown(wait=True, cancel_futures=False)

    def cancel(self, job_id):
        with self.lock, self.evolution.gw.transaction() as db:
            self.cancel_locked(db, job_id)

    def cancel_locked(self, db, job_id):
        if self.live_job == job_id:
            self.live_cancel.set()
        changed = db.execute("""UPDATE evolution_jobs SET status='rejected',finished_at=?
            WHERE job_id=? AND action=? AND status IN ('queued','awaiting_approval')""",
            (self.evolution.gw.clock(), job_id, WARMUP_REVIEW.id))
        if changed.rowcount and self.entitlements:
            db.execute("INSERT OR IGNORE INTO v2_vm_health_steps(job_id,phase,observed,detail) VALUES (?,?,?,?)",
                       (job_id, "CANCELLED", self.evolution.gw.clock(), "OPERATOR_CANCELLED"))
        if (changed.rowcount or self.live_job == job_id) and self.evolution.goals is not None:
            row = self.evolution._job(db, job_id)
            self.evolution.goals.follow_warmup(db, json.loads(row["result"] or "{}"), job_id, "DISPATCH_CANCELLED")

    @staticmethod
    def _proxy(endpoint):
        try:
            with socket.create_connection(endpoint, timeout=1.0):
                return True
        except OSError:
            return False

    def endpoints(self, *, socks_only=False):
        from .local_vm import legacy_proxy_note, parse_proxy_address
        try:
            with closing(sqlite3.connect(self.state_file.resolve().as_uri() + "?mode=ro", uri=True, timeout=.1)) as db:
                has_quick = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='asset_quick_settings'").fetchone()
                quick_join = "LEFT JOIN asset_quick_settings q ON q.asset_id=a.id" if has_quick else ""
                address = "q.proxy_address" if has_quick else "NULL"
                entries = db.execute(f"""SELECT e.name,a.endpoint,e.proxy_note,{address} FROM environments e
                     LEFT JOIN asset_details a ON a.id='vm:' || e.name {quick_join}""").fetchall()
        except sqlite3.Error:
            return {}
        values = {}
        for name, endpoint, note, saved in entries:
            if name not in VM_IDS:
                continue
            raw = saved or endpoint or legacy_proxy_note(note)[1]
            try:
                scheme, host, port = parse_proxy_address(raw)
                if socks_only and scheme not in ("socks5", "socks5h"):
                    continue
                if saved and endpoint and endpoint.casefold() != host.casefold():
                    continue
                if 1 <= port <= 65535:
                    values[name] = (host, port)
            except (ValueError, APIError, TypeError, AttributeError):
                continue
        duplicates = [host for host, _ in values.values()]
        return {name: item for name, item in values.items() if duplicates.count(item[0]) == 1}

    def nat(self, name):
        clones = self.evolution.host.clones
        if clones is None:
            return False
        try:
            vmx = clones / name / (name + ".vmx")
            from .quota_router import checked_quota_path
            with checked_quota_path(vmx).open("rb") as reader:
                data = reader.read(256 * 1024 + 1)
            if len(data) > 256 * 1024:
                return False
            config = dict((key.lower(), value.lower()) for key, value in re.findall(
                r'^\s*(ethernet\d+\.\w+)\s*=\s*"([^"]+)"', data.decode("utf-8", "replace"), re.M | re.I))
            cards = [key.split(".")[0] for key, value in config.items() if key.endswith(".present") and value == "true"]
            return bool(cards) and all(config.get(card + ".connectiontype") == "nat" for card in cards)
        except (ValueError, OSError, APIError):
            return False

    @staticmethod
    def requests(db):
        return db.execute("""SELECT job_id,approval_id,status,result,reviewed_by,finished_at
                   FROM evolution_jobs WHERE action=? AND result IS NOT NULL ORDER BY seq DESC LIMIT 30""",
                          (WARMUP_REVIEW.id,)).fetchall()

    def view(self):
        with self.evolution.gw.transaction() as db:
            rows = self.requests(db)
        jobs = [{**json.loads(row["result"]), "approval_id": row["approval_id"], "job_id": row["job_id"],
                 "status": row["status"], "reviewed": bool(row["reviewed_by"])} for row in rows]
        newest, completed = {}, {}
        for row in jobs:
            newest.setdefault(row["vm"], row)
            if row["status"] == "completed" and row.get("result") != "EXPIRED":
                completed.setdefault(row["vm"], row)
        state, proxies = self.safety.state(), self.endpoints()
        observations = {item["vm_id"]: item for item in self.entitlements.rows()} if self.entitlements else {}
        environments = []
        for name in PROTECTED_FLEET:
            task = newest.get(name)
            receipt = completed.get(name)
            proxy_ready = bool(receipt and receipt.get("proxy_verified")
                               and receipt.get("finished", 0) >= self.evolution.gw.clock() - 1800)
            evidence = observations.get(name, {})
            if evidence.get("host_proxy_verified") is not None:
                proxy_ready = evidence["host_proxy_verified"]
            environments.append({"vm": name, "account_id": VM_IDS[name], "power": "off" if name in (state.off or ()) else "on" if evidence.get("power_state") == "on" else "unknown",
                          "snapshots": list(BASELINE_CHAIN) if name in (state.intact or ()) else [],
                          "proxy_configured": name in proxies, "proxy_verified": proxy_ready,
                          "host_proxy_observed_at": evidence.get("host_proxy_observed_at"),
                          "nat": self.nat(name), "timezone": ZONES[name], "status": "PAUSED",
                          "last": task, "last_receipt": receipt})
        return {**self.mode_view(state.barrier), "environments": environments, "requests": jobs,
                "channels": list(CHANNELS)}

    @staticmethod
    def needs_review(row):
        return (not row or row["status"] in {"awaiting_approval", "rejected"}
                or (row["status"] == "completed" and row.get("result") not in {"DRY_RUN_PASSED", "LIVE_PASSED", "PROBE_PASSED", "AG_PASSED"}))

    def summary(self):
        now = self.evolution.gw.clock()
        moment = datetime.fromtimestamp(now, SHANGHAI)
        day = moment.date() + timedelta(days=moment.hour >= 5)
        start = datetime.combine(day, wall_time(1), SHANGHAI)
        end = datetime.combine(day, wall_time(5), SHANGHAI)
        with self.evolution.gw.transaction() as db:
            rows = db.execute("""SELECT status,result,finished_at FROM (
                SELECT status,result,finished_at,seq, row_number() OVER (
                    PARTITION BY json_extract(result,'$.vm') ORDER BY seq DESC) AS rank
                FROM evolution_jobs WHERE action=? AND result IS NOT NULL)
                WHERE rank=1 ORDER BY seq DESC""", (WARMUP_REVIEW.id,)).fetchall()
            latest = db.execute("""SELECT result,finished_at FROM evolution_jobs
                WHERE action=? AND status='completed' AND result IS NOT NULL AND finished_at IS NOT NULL
                ORDER BY finished_at DESC,seq DESC LIMIT 1""", (WARMUP_REVIEW.id,)).fetchone()
        jobs = {data["vm"]: {**data, "status": row["status"]}
                for row in rows for data in [json.loads(row["result"])] if data.get("vm") in VM_IDS}
        paused = night_schedule_paused(self.runtime)
        upcoming = [row["run_at"] for row in jobs.values() if row["status"] == "queued"
                    and not (paused and self.night_job(row))
                    and row["run_at"] >= now and row["expires_at"] > now]
        receipt = None
        if latest:
            result = json.loads(latest["result"]).get("result")
            if result in {"DRY_RUN_PASSED", "SKIPPED_OFFLINE", "CBF_HELD", "NAT_UNVERIFIED",
                          "PROXY_UNVERIFIED", "TIMED_OUT", "EXPIRED", "PREFLIGHT_UNAVAILABLE",
                          "LIVE_PASSED", "PROBE_PASSED", "AG_PASSED", "VM_GUEST_AGENT_REQUIRED",
                          "VM_SOFT_OFF_UNVERIFIED_LEASE_HELD", "CBF_LEASE_HELD"}:
                receipt = {"result": result, "finished_at": utc_iso(latest["finished_at"])}
        return {**self.mode_view(self.safety.state().barrier, paused=paused), "managed_total": len(VM_IDS),
                "pending_review": sum(self.needs_review(jobs.get(name)) for name in VM_IDS),
                "next_window": {"start": start.isoformat(), "end": end.isoformat(), "timezone": "Asia/Shanghai"},
                "next_scheduled_at": utc_iso(min(upcoming)) if upcoming else None,
                "recent_preflight": receipt}

    def mode_view(self, barrier, *, paused=None):
        online = self.network.connected()
        live_preflight_ready = bool(barrier == 1 and online and self.entitlements and self.entitlements.probe_version())
        return {"dry_run": not live_preflight_ready,
                "mode": "approval_required" if live_preflight_ready else "dry_run",
                "internet_online": online, "cbf": barrier,
                "night_schedule_paused": night_schedule_paused(self.runtime) if paused is None else paused}

    def accounts(self):
        accounts = []
        for env in self.view()["environments"]:
            latest = env["last"] or {}
            needs_review = self.needs_review(latest)
            accounts.append({"account_id": env["account_id"], "workspace_id": "default", "label": env["vm"],
                             "profile_id": env["vm"], "protected_vm": env["vm"], "proxy_ready": env["proxy_verified"],
                             "proxy_masked": "已核验" if env["proxy_verified"] else "已绑定 · 待核验" if env["proxy_configured"] else "待绑定",
                             "managed_locked": False, "login_verified": False, "needs_human": needs_review,
                             "human_reason": latest.get("result") or "独立审批待办", "tier": "standard", "tier_label": "保护底座",
                             "remaining_quota_pct": None, "pro_capable": False, "pool": "paused",
                             "status_label": "纳管待确认" if needs_review else "PAUSED · 已审核", "health_pct": None,
                             "updated_at": latest.get("finished")})
        return accounts

    def request(self, actor, body):
        if "vm_id" in body:
            if set(body) - {"vm_id", "mode"}:
                raise APIError(400, "WARMUP_INVALID_REQUEST")
            return self.request_manual(actor, body["vm_id"], body.get("mode", "dry_run"))
        if (set(body) != {"vm", "mode"} or not isinstance(body["vm"], str) or body["vm"] not in VM_IDS
                or body["mode"] not in ("manual", "night")):
            raise APIError(400, "WARMUP_INVALID_REQUEST")
        name, mode = body["vm"], body["mode"]
        now = self.evolution.gw.clock()
        start, until, approve_by = windows(now, mode)
        if mode == "manual" and not self.network.connected():
            raise APIError(503, "offline_mode")
        key = f"warmup:{name}:{mode}:{datetime.fromtimestamp(now, SHANGHAI).date()}"
        with self.evolution.gw.transaction() as db:
            return self.evolution._queue(db, WARMUP_REVIEW, "safety", key, actor,
                proposal={"vm": name, "mode": mode, "run_at": start, "expires_at": until, "approve_by": approve_by,
                          "dry_run": True, "scope": "protected-fleet"})

    def request_manual(self, actor, name, mode="dry_run", *, intent="warmup",
                       dispatch_id=None, timeout=180, db=None, delay=0, workflow_job_id=None):
        if not isinstance(name, str) or name not in VM_IDS or mode not in ("dry_run", "live"):
            raise APIError(400, "WARMUP_INVALID_REQUEST")
        now = self.evolution.gw.clock()
        dry = mode == "dry_run"
        if not dry and intent == "warmup":
            intent = "probe"
        spec = {"vm": name, "mode": mode, "dry_run": dry, "operator_dry_run": dry,
                "run_at": now + delay, "expires_at": now + 1800, "approve_by": now + 900,
                "scope": "protected-fleet", "intent": intent, "timeout_s": timeout}
        if not dry and self.entitlements is not None:
            spec["probe_version"] = self.entitlements.probe_version()
        if dispatch_id is not None:
            spec["dispatch_id"] = dispatch_id
        if workflow_job_id is not None:
            spec["workflow_job_id"] = workflow_job_id
        key = "warmup:manual:" + uuid4().hex

        def enqueue(conn):
            if not dry and intent == "probe":
                existing = conn.execute("""SELECT * FROM evolution_jobs WHERE action=? AND
                    json_extract(result,'$.vm')=? AND json_extract(result,'$.intent')='probe'
                    AND status IN ('awaiting_approval','queued','running')
                    AND json_extract(result,'$.expires_at')>? ORDER BY seq DESC LIMIT 1""",
                    (WARMUP_REVIEW.id, name, now)).fetchone()
                if existing:
                    if workflow_job_id is not None:
                        raise APIError(409, "VM_WORKFLOW_CONFLICT")
                    return self.evolution._job_view(existing)
            return self.evolution._queue(conn, WARMUP_REVIEW, "safety", key, actor, proposal=spec)

        if db is not None:
            return enqueue(db)
        with self.evolution.gw.transaction() as conn:
            return enqueue(conn)

    def preflight(self, name, *, live=False):
        if not self.network.connected():
            return "SKIPPED_OFFLINE", False
        if self.safety.state().barrier != 1 or not self.safety.check("read").allowed:
            return "CBF_HELD", False
        if not self.nat(name):
            return "NAT_UNVERIFIED", False
        proxy = self.endpoints(socks_only=live).get(name)
        if proxy is None or (not live and not self.probe(proxy)):
            return "PROXY_UNVERIFIED", False
        return ("LIVE_PREREQUISITES_VERIFIED" if live else "DRY_RUN_PASSED"), True

    def tick(self):
        if not self.lock.acquire(blocking=False):
            return
        try:
            if not self.closing:
                now = self.evolution.gw.clock()
                if self.entitlements and (self.last_reconcile is None or now - self.last_reconcile >= 30):
                    self.last_reconcile = now
                    self.entitlements.reconcile()
                self.queue_risk_handoff()
                self._tick()
        finally:
            self.lock.release()

    def queue_risk_handoff(self):
        engine = self.evolution
        with engine.gw.transaction() as db:
            hold = engine._state(db, "fleet_risk_hold")
        if not hold or hold.get("mailbox_task_id"):
            return
        try:
            task_id = engine.push.risk_handoff(hold["vm_id"], hold["job_id"])
        except (APIError, OSError):
            return
        if task_id:
            with engine.gw.transaction() as db:
                if engine._state(db, "fleet_risk_hold") == hold:
                    engine._save_state(db, "fleet_risk_hold", {**hold, "mailbox_task_id": task_id})
                    engine.gw._event(db, "evolution.vm_handoff_queued",
                                     payload={"job_id": hold["job_id"], "task_id": task_id})

    def _tick(self):
        engine = self.evolution
        now = engine.gw.clock()
        paused = night_schedule_paused(self.runtime)
        with engine.gw.transaction() as db:
            risk_held = engine._state(db, "fleet_risk_hold") is not None
            rows = db.execute("""SELECT * FROM evolution_jobs WHERE action=?
                AND status IN ('awaiting_approval','queued','running') ORDER BY seq""", (WARMUP_REVIEW.id,)).fetchall()
            chosen = None
            for row in rows:
                spec = json.loads(row["result"])
                status = row["status"]
                if status == "running":
                    if self.live_job == row["job_id"] or now < min(spec["expires_at"], row["started_at"] + 1800):
                        return
                    self.finish(db, row, spec, now, "TIMED_OUT", False)
                elif (status == "awaiting_approval" and now >= spec["approve_by"]) or now >= spec["expires_at"]:
                    self.finish(db, row, spec, now, "EXPIRED", False)
                elif status == "queued" and now >= spec["run_at"]:
                    if paused and self.night_job(spec):
                        continue
                    if risk_held and not spec["dry_run"]:
                        continue
                    readonly = spec.get("operator_dry_run") is True and spec.get("dry_run") is True and not row["approval_id"]
                    independent = row["approval_id"] and independently_reviewed(row["requested_by"], row["reviewed_by"])
                    if readonly or (independent and row["decided_at"] is not None):
                        chosen = chosen or (row, spec)
            if chosen is None:
                return
            row, spec = chosen
            if engine.goals is not None:
                engine.goals.follow_warmup(db, spec, row["job_id"])
            db.execute("UPDATE evolution_jobs SET status='running',started_at=? WHERE job_id=? AND status='queued'",
                       (now, row["job_id"]))
        if spec["dry_run"]:
            self.execute(row, spec)
        else:
            self.live_job = row["job_id"]
            self.live_cancel = Event()
            self.live_pool.submit(self.execute, row, spec, self.live_cancel)

    @staticmethod
    def night_job(spec):
        return spec.get("mode") == "night" or spec.get("window_policy") == "night_only"

    def execute(self, row, spec, cancel=None):
        engine = self.evolution
        result, proxy, output = "PREFLIGHT_UNAVAILABLE", False, None
        try:
            result, proxy = self.preflight(spec["vm"], live=not spec["dry_run"])
            if proxy and not spec["dry_run"]:
                if self.entitlements is None:
                    raise APIError(503, "VM_GUEST_AGENT_REQUIRED")
                prompt = None
                if spec.get("dispatch_id"):
                    with engine.gw.transaction() as db:
                        task = db.execute("SELECT prompt FROM v2_dispatch_tasks WHERE id=?", (spec["dispatch_id"],)).fetchone()
                        db.execute("UPDATE v2_dispatch_tasks SET started_at=?,status='running' WHERE id=?",
                                   (row["started_at"] or engine.gw.clock(),spec["dispatch_id"]))
                    if task is None:
                        raise APIError(409, "DISPATCH_TASK_UNAVAILABLE")
                    prompt = "Text-only approved task. No shell, file access or settings changes. " + task["prompt"]
                result, proxy, output = self.entitlements.live(spec["vm"], row["job_id"], spec["intent"], cancel,
                                                       timeout=spec["timeout_s"], prompt=prompt,
                                                       endpoint=self.endpoints(socks_only=True).get(spec["vm"]))
        except APIError as exc:
            result = exc.code
        except (ValueError, OSError):
            result, proxy = "PREFLIGHT_UNAVAILABLE", False
        finally:
            try:
                finished = engine.gw.clock()
                with engine.gw.transaction() as db:
                    self.finish(db, row, spec, finished, result, proxy, output)
                    elapsed = db.execute("SELECT elapsed_ms FROM v2_dispatch_tasks WHERE id=?",
                                         (spec["dispatch_id"],)).fetchone() if spec.get("dispatch_id") else None
                if result == "AG_PASSED" and elapsed and elapsed[0] is not None and self.dispatch_receipt:
                    self.dispatch_receipt("antigravity",elapsed[0],True,finished)
                if not spec["dry_run"]:
                    self.queue_risk_handoff()
            finally:
                if not spec["dry_run"]:
                    with self.lock:
                        self.live_job = None

    def finish(self, db, row, spec, now, result, proxy, output=None):
        engine = self.evolution
        hold = engine._state(db, "fleet_risk_hold")
        interrupted = result
        if hold is not None and hold["job_id"] == row["job_id"]:
            result = "RISK_PAUSED"
        elif result == "RISK_PAUSED":
            engine._save_state(db, "fleet_risk_hold", {"job_id": row["job_id"], "vm_id": spec["vm"], "at": now})
        item = {**spec, "finished": now, "result": result, "proxy_verified": proxy}
        if interrupted != result:
            item["interrupted_by"] = interrupted
        if engine.goals is not None:
            engine.goals.follow_warmup(db, spec, row["job_id"], result)
        db.execute("""UPDATE evolution_jobs SET status='completed',result=?,finished_at=?,
                    push_status=CASE WHEN push_status='pending' THEN 'cancelled' ELSE push_status END WHERE job_id=?""",
                   (json.dumps(item, ensure_ascii=False), now, row["job_id"]))
        if self.entitlements is not None and spec.get("intent") == "probe" and not spec["dry_run"]:
            blocked = {"VM_GUEST_CREDENTIAL_MISSING", "VM_GUEST_PROBE_VERSION_REQUIRED",
                       "CBF_HELD", "CBF_LEASE_HELD", "SKIPPED_OFFLINE"}
            phase = {"PROBE_PASSED": "COMPLETED", "RISK_PAUSED": "RISK_PAUSED",
                     "DISPATCH_CANCELLED": "CANCELLED"}.get(result, "BLOCKED" if result in blocked else "FAILED")
            db.execute("INSERT OR IGNORE INTO v2_vm_health_steps(job_id,phase,observed,detail) VALUES (?,?,?,?)",
                       (row["job_id"], phase, now, result))
        if self.entitlements is not None:
            self.entitlements.warmup_receipt(db, spec, now, result, proxy)
        if spec.get("dispatch_id"):
            success = result == "AG_PASSED"
            status = "succeeded" if success else "cancelled" if result == "DISPATCH_CANCELLED" else "failed"
            db.execute("""UPDATE v2_dispatch_tasks SET status=?,finished_at=?,code=?,output=?,live=?,
                elapsed_ms=CASE WHEN started_at IS NULL THEN NULL ELSE 1000*(?-started_at) END
                WHERE id=?""", (status, now, None if success else result, output, success, now, spec["dispatch_id"]))
        engine._admit(db, {"event_id": "warmup:" + row["job_id"], "kind": "evolution_result", "occurred_at": utc_iso(now),
            "phase": "三机托管预检" if spec["dry_run"] else "独立审批单机执行",
            "summary": spec["vm"] + " · " + result,
            "decision": "只读预检，dry_run=True" if spec["dry_run"] else "单机独立复核与关机回执",
            "scope": ["18767"], "evidence": [{"label": "排期与独立审批回执", "href": "/warmup"}],
            "outcome": "verified" if result in {"DRY_RUN_PASSED", "PROBE_PASSED", "AG_PASSED", "LIVE_PASSED"} else "failed"},
            "warmup", "system:evolution")
