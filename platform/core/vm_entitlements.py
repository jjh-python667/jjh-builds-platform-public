"""Evidence-only entitlement ledger and fenced VMware Tools workflow."""
from contextlib import suppress
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import os
import shutil
import subprocess
from time import monotonic, sleep
from uuid import uuid4

from .aggregation_probes import read_object
from .approval_identity import independently_reviewed
from .evolution_model import WARMUP_REVIEW, utc_iso
from .evolution_vm_read import counted_lines, decode
from .intelligence.safety_conformal import PROTECTED_FLEET
from .quota_probes import safe_pct, safe_timestamp
from .quota_router import checked_quota_path
from .service import APIError
from .vm_guest_cipher import GuestCredentialCipher
from .vm_guest_health import invoke, probe_hash

VMRUN = Path(os.environ.get("ProgramFiles", r"${PROGRAM_FILES}")) / "VMware/VMware Workstation/vmrun.exe"
LEASE = "v2_vm_live_lease"
SCHEMA = """CREATE TABLE IF NOT EXISTS v2_vm_entitlements (
    vm_id TEXT PRIMARY KEY, vmx_path TEXT, power_state TEXT NOT NULL,
    has_pro INTEGER, plan_tier TEXT NOT NULL, quota_status TEXT NOT NULL,
    quota_remaining_pct REAL, quota_reset_at TEXT, proxy_verified INTEGER NOT NULL,
    evidence_source TEXT NOT NULL, observed_at TEXT, last_error TEXT,
    last_warmup_at TEXT, last_warmup_result TEXT
)"""


class VMware:
    def __init__(self, clones, executable=VMRUN):
        self.clones = clones
        self.executable = executable

    def path(self, name):
        if name not in PROTECTED_FLEET or self.clones is None:
            raise APIError(404, "VM_NOT_REGISTERED")
        path = checked_quota_path(self.clones / name / (name + ".vmx"))
        if not path.is_file():
            raise APIError(503, "VMX_UNAVAILABLE")
        return path

    def run(self, *args, timeout=5):
        if not self.executable.is_file():
            raise APIError(503, "VMRUN_UNAVAILABLE")
        try:
            result = subprocess.run([str(self.executable), "-T", "ws", *map(str, args)], shell=False,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired:
            raise APIError(504, "VMRUN_TIMEOUT") from None
        except OSError:
            raise APIError(503, "VMRUN_UNAVAILABLE") from None
        if result.returncode:
            raise APIError(502, "VMRUN_COMMAND_FAILED")
        return decode(result.stdout).strip()

    def running(self):
        return {os.path.normcase(os.path.realpath(path.strip()))
                for path in counted_lines(self.run("list"), "Total running VMs")}

    def is_running(self, vmx):
        return os.path.normcase(str(vmx)) in self.running()


class VMEntitlements:
    def __init__(self, evolution, safety, network, runtime, *, vmware=None):
        self.engine, self.safety, self.network = evolution, safety, network
        self.runtime = Path(runtime)
        self.vm = vmware or VMware(evolution.host.clones)
        with evolution.gw.transaction() as db:
            db.execute(SCHEMA)
            db.execute("CREATE TABLE IF NOT EXISTS v2_guest_credentials (vm_id TEXT PRIMARY KEY, sealed BLOB NOT NULL)")
            db.execute("""CREATE TABLE IF NOT EXISTS v2_vm_health_steps (
                seq INTEGER PRIMARY KEY, job_id TEXT NOT NULL, phase TEXT NOT NULL, observed REAL NOT NULL,
                detail TEXT, UNIQUE(job_id, phase))""")
            db.execute("""CREATE TABLE IF NOT EXISTS v2_vm_guest_evidence (
                job_id TEXT PRIMARY KEY, vm_id TEXT NOT NULL, observed REAL NOT NULL,
                cleanup_verified INTEGER, body TEXT, credential_revision BLOB)""")
            records = db.execute("SELECT vm_id,sealed FROM v2_guest_credentials").fetchall()
            try:
                self.guest_cipher = GuestCredentialCipher(self.runtime, db, records)
            except (OSError, TypeError, ValueError):
                raise APIError(503, "GUEST_CREDENTIAL_CIPHER_UNAVAILABLE") from None
            for name in PROTECTED_FLEET:
                db.execute("""INSERT OR IGNORE INTO v2_vm_entitlements
                    (vm_id,power_state,plan_tier,quota_status,proxy_verified,evidence_source)
                    VALUES (?,'unknown','待核验','unknown',0,'none')""", (name,))

    def credential_status(self, name, fields=None, *, for_guest=False):
        if not isinstance(name, str) or name not in PROTECTED_FLEET:
            raise APIError(400, "VM_NOT_REGISTERED")
        def valid(pair):
            return isinstance(pair, dict) and set(pair) == {"username", "password"} and all(
                isinstance(v, str) and 0 < len(v) <= 512 and chr(0) not in v for v in pair.values()
            ) and bool(pair["username"].strip())
        with self.engine.gw.transaction() as db:
            if fields is not None:
                if not valid(fields):
                    raise APIError(400, "INVALID_GUEST_CREDENTIALS")
                try:
                    sealed = self.guest_cipher.seal(json.dumps([name, fields]).encode("utf-8"))
                    if json.loads(self.guest_cipher.open(sealed)) != [name, fields]:
                        raise ValueError
                except (ValueError, OSError):
                    raise APIError(503, "GUEST_CREDENTIAL_STORAGE_FAILED") from None
                db.execute("INSERT INTO v2_guest_credentials VALUES (?,?) ON CONFLICT(vm_id) DO UPDATE SET sealed=excluded.sealed",
                           (name, sealed))
            record = db.execute("SELECT sealed FROM v2_guest_credentials WHERE vm_id=?", (name,)).fetchone()
            state = "BLOCKED"
            login = "BLOCKED"
            if record:
                try:
                    owner, pair = json.loads(self.guest_cipher.open(record[0]))
                    state = "REAL" if owner == name and valid(pair) else "FAILED"
                except (TypeError, ValueError, OSError):
                    state = "FAILED"
                revision = sha256(record[0]).digest() if state == "REAL" else None
                if revision and not for_guest:
                    now = self.engine.gw.clock()
                    observed = db.execute("""SELECT body FROM v2_vm_guest_evidence
                        WHERE vm_id=? AND credential_revision=? AND observed BETWEEN ? AND ? AND cleanup_verified=1
                        AND json_extract(body,'$.probe_result')='PROBE_PASSED'
                        ORDER BY observed DESC LIMIT 1""",
                        (name, revision, now - 86400, now)).fetchone()
                    if observed and json.loads(observed["body"]):
                        login = "REAL"
        if for_guest:
            if state != "REAL":
                raise APIError(409, "VM_GUEST_CREDENTIAL_" + ("MISSING" if state == "BLOCKED" else "UNREADABLE"))
            return pair, revision
        return {"vm_id": name, "storage": state, "guest_login": login,
                "missing": ["username", "password"] if record is None else []}

    def rows(self):
        with self.engine.gw.transaction() as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM v2_vm_entitlements ORDER BY vm_id")]
            evidence = {row["vm_id"]: row for row in db.execute("""SELECT vm_id,body,cleanup_verified
                FROM (SELECT *, ROW_NUMBER() OVER (PARTITION BY vm_id ORDER BY observed DESC) AS ordinal
                      FROM v2_vm_guest_evidence) WHERE ordinal=1""")}
            host = {row["vm"]: row for row in db.execute("""SELECT json_extract(result,'$.vm') AS vm,
                json_extract(result,'$.proxy_verified') AS ok, finished_at FROM evolution_jobs
                WHERE action=? AND status='completed' AND json_extract(result,'$.dry_run')=1
                  AND json_extract(result,'$.result') IN ('DRY_RUN_PASSED','PROXY_UNVERIFIED')
                ORDER BY seq""", (WARMUP_REVIEW.id,))}
        for row in rows:
            row.pop("vmx_path")  # Local paths stay in the ledger.
            stamp = safe_timestamp(row["observed_at"])
            now = datetime.fromtimestamp(self.engine.gw.clock(), timezone.utc)
            reset = safe_timestamp(row["quota_reset_at"])
            if not stamp or (now-stamp).total_seconds() > 86400 or (reset and reset <= now):
                row.update(quota_status="unknown", quota_remaining_pct=None)
            if not stamp or (now-stamp).total_seconds() > 86400:
                row.update(has_pro=None, plan_tier="待核验")
            elif row["has_pro"] is not None:
                row["has_pro"] = bool(row["has_pro"])
            row["proxy_verified"] = bool(row["proxy_verified"])
            measured = host.get(row["vm_id"])
            row["host_proxy_verified"] = bool(measured["ok"]) if measured else None
            if measured:
                row["proxy_verified"] = row["host_proxy_verified"]
            row["host_proxy_observed_at"] = utc_iso(measured["finished_at"]) if measured and measured["finished_at"] else None
            row["guest_egress_verified"] = None
            row["cleanup_verified"] = None
            recent = evidence.get(row["vm_id"])
            if recent:
                doc = json.loads(recent["body"])
                row["guest_egress_verified"] = doc.get("guest_egress_verified") if doc else None
                row["cleanup_verified"] = None if recent["cleanup_verified"] is None else bool(recent["cleanup_verified"])
        return rows

    @staticmethod
    def order(rows, pro_only=False):
        ranks = {(True, "available"): 0, (True, "low"): 1, (False, "available"): 2, (False, "low"): 3}
        return sorted((row for row in rows if (row["has_pro"], row["quota_status"]) in ranks
                       and (not pro_only or row["has_pro"] is True)),
                      key=lambda row: (ranks[row["has_pro"], row["quota_status"]], row["vm_id"]))

    def update_evidence(self, name, data, source):
        stamp = safe_timestamp(data.get("observed_at"))
        now = datetime.fromtimestamp(self.engine.gw.clock(), timezone.utc)
        if not stamp or not -120 <= (now-stamp).total_seconds() <= 86400:
            raise APIError(409, "VM_ENTITLEMENT_EVIDENCE_STALE")
        plan = data.get("plan_tier")
        pro = {"Pro": True, "Free": False}.get(plan) if isinstance(plan, str) else None
        pct = safe_pct(data.get("quota_remaining_pct"))
        reset = safe_timestamp(data.get("quota_reset_at"))
        status = "unknown" if pct is None or (reset and reset <= now) else (
            "exhausted" if pct == 0 else "low" if pct < 20 else "available")
        with self.engine.gw.transaction() as db:
            db.execute("""UPDATE v2_vm_entitlements SET has_pro=?,plan_tier=?,quota_status=?,quota_remaining_pct=?,
                quota_reset_at=?,evidence_source=?,observed_at=?,last_error=NULL WHERE vm_id=?
                AND (observed_at IS NULL OR observed_at<=?)""",
                (pro, plan if pro is not None else "待核验", status, pct,
                 reset.isoformat() if reset else None, source, stamp.isoformat(), name, stamp.isoformat()))

    def sync(self):
        try:
            running = self.vm.running()
        except APIError:
            running = None
        for name in PROTECTED_FLEET:
            try:
                vmx = self.vm.path(name)
                power = "unknown" if running is None else "on" if os.path.normcase(str(vmx)) in running else "off"
                with self.engine.gw.transaction() as db:
                    db.execute("UPDATE v2_vm_entitlements SET vmx_path=?,power_state=? WHERE vm_id=?",
                               (str(vmx), power, name))
            except (OSError, ValueError, APIError):
                continue
            path = self.runtime / "entitlements" / (name + ".json")
            if path.is_file():
                with suppress(OSError, ValueError, APIError):
                    evidence = read_object(path, limit=8192)
                    if evidence.get("vm_id") == name:
                        self.update_evidence(name, evidence, "host_receipt")
        return self.rows()

    def probe_version(self):
        try:
            dll = self.vm.executable.with_name("vix.dll")
            return probe_hash() if dll.is_file() else None
        except (AttributeError, OSError):
            return None

    def step(self, job, phase, detail=None):
        with self.engine.gw.transaction() as db:
            db.execute("""INSERT OR IGNORE INTO v2_vm_health_steps(job_id,phase,observed,detail)
                       VALUES (?,?,?,?)""", (job, phase, self.engine.gw.clock(), detail))

    def history(self, name, job_id=None):
        if not isinstance(name, str) or name not in PROTECTED_FLEET:
            raise APIError(400, "VM_NOT_REGISTERED")
        with self.engine.gw.transaction() as db:
            job = db.execute("""SELECT job_id,status,requested_by,reviewed_by,decided_at,approval_id
                FROM evolution_jobs WHERE action=? AND json_extract(result,'$.vm')=?
                AND json_extract(result,'$.intent')='probe' AND json_extract(result,'$.dry_run')=0
                AND (? IS NULL OR job_id=?) ORDER BY seq DESC LIMIT 1""",
                (WARMUP_REVIEW.id, name, job_id, job_id)).fetchone()
            if job_id and not job:
                raise APIError(404, "VM_HEALTH_JOB_NOT_FOUND")
            job = dict(job) if job else {}
            steps = [dict(row) for row in db.execute("""SELECT phase,observed,detail
                    FROM v2_vm_health_steps WHERE job_id=? ORDER BY seq""", (job.get("job_id"),))]
            evidence = db.execute("""SELECT observed,cleanup_verified,body FROM v2_vm_guest_evidence
                    WHERE vm_id=? AND (? IS NULL OR job_id=?) ORDER BY observed DESC LIMIT 1""",
                    (name, job_id, job_id)).fetchone()
        return {"vm_id": name, "probe_ready": self.probe_version() is not None,
                "credential_ready": self.credential_status(name)["storage"] == "REAL",
                "approval_ready": bool(job.get("status") in {"queued", "running"}
                                       and job.get("decided_at") is not None and job.get("approval_id")
                                       and independently_reviewed(job["requested_by"], job.get("reviewed_by"))),
                "job_id": job.get("job_id"), "approval_id": job.get("approval_id"),
                "status": steps[-1]["phase"] if steps else (job.get("status", "BLOCKED").upper()),
                "steps": steps, "cleanup_verified": None if not evidence or evidence["cleanup_verified"] is None
                    else bool(evidence["cleanup_verified"]),
                "evidence": json.loads(evidence["body"]) if evidence and evidence["body"] else None}

    def reconcile(self):
        try:
            running = self.vm.running()
        except APIError:
            return
        for name in PROTECTED_FLEET:
            try:
                power = "on" if os.path.normcase(str(self.vm.path(name))) in running else "off"
            except (OSError, ValueError, APIError):
                continue
            with self.engine.gw.transaction() as db:
                cur = db.execute("UPDATE v2_vm_entitlements SET power_state=? WHERE vm_id=? AND power_state<>?",
                                 (power, name, power))
                if cur.rowcount:
                    db.execute("""INSERT INTO v2_vm_health_steps(job_id,phase,observed,detail) VALUES (?,?,?,?)""",
                               (uuid4().hex, "POWER_RECONCILED", self.engine.gw.clock(), name + ":" + power))

    def recover_interrupted_warmups(self):
        """Reclaim startup state only when VMware confirms that no VM is running."""
        with self.engine.gw.transaction() as db:
            jobs = db.execute("""SELECT job_id,result FROM evolution_jobs
                WHERE action=? AND status='running'""", (WARMUP_REVIEW.id,)).fetchall()
            lease = self.engine._state(db, LEASE)
        if not jobs and lease is None:
            return

        try:
            inventory_empty = not self.vm.running()
        except (APIError, OSError):
            inventory_empty = False
        with self.engine.gw.transaction() as db:
            if not inventory_empty:
                self.engine.gw._event(db, "evolution.warmup_recovery_held",
                                      payload={"reason": "VM_INVENTORY_NOT_EMPTY_OR_UNVERIFIED"})
                return
            now = self.engine.gw.clock()
            for row in jobs:
                result = {**json.loads(row["result"]), "result": "INTERRUPTED", "finished": now}
                if self.engine.goals is not None:
                    self.engine.goals.follow_warmup(db, result, row["job_id"], "INTERRUPTED")
                db.execute("""UPDATE evolution_jobs SET status='failed',finished_at=?,claim=NULL,result=?
                    WHERE job_id=? AND status='running'""",
                    (now, json.dumps(result, ensure_ascii=False), row["job_id"]))
                db.execute("INSERT OR IGNORE INTO v2_vm_health_steps(job_id,phase,observed,detail) VALUES (?,?,?,?)",
                           (row["job_id"], "INTERRUPTED", now, "STARTUP_VM_INVENTORY_EMPTY"))
            if lease is not None and self.engine._state(db, LEASE) == lease:
                self.engine._save_state(db, LEASE, None)
            self.engine.gw._event(db, "evolution.warmup_recovered",
                                  payload={"job_ids": [row["job_id"] for row in jobs], "lease_released": lease is not None})

    def probe_running(self, name):
        # Even observation requires guest login and temporary writes. Use the independently reviewed queue.
        self.vm.path(name)
        return False

    def warmup_receipt(self, db, spec, now, result, proxy):
        name = spec["vm"]
        if spec["dry_run"]:
            if result in {"DRY_RUN_PASSED", "PROXY_UNVERIFIED"}:
                db.execute("UPDATE v2_vm_entitlements SET proxy_verified=? WHERE vm_id=?", (proxy, name))
            return
        db.execute("""UPDATE v2_vm_entitlements SET last_warmup_at=?,last_warmup_result=?,
            last_error=? WHERE vm_id=?""", (utc_iso(now), result, None if result == "PROBE_PASSED" else result, name))

    def live(self, name, job_id, intent, cancel, *, timeout=180, prompt=None, endpoint=None):
        vmx = self.vm.path(name)
        state = self.safety.state()
        if state.barrier != 1 or not self.network.connected() or self.vm.running():
            raise APIError(409, "CBF_HELD")
        if any(vmx.parent.glob("*.lck")) or any(vmx.parent.glob("*.vmss")):
            raise APIError(409, "VM_LOCAL_LOCK_CONFLICT")
        if os.name == "nt" and min(shutil.disk_usage(path).free for path in ("${DATA_DRIVE}/", "${STUDIO_DRIVE}/")) < 10 * 1024**3:
            raise APIError(503, "VM_INSUFFICIENT_DISK_SPACE")
        lease = {"vm_id": name, "job_id": job_id}
        # Decryption uses its own transaction. Recheck review and acquire the lease before boot.
        pair, credential_revision = self.credential_status(name, for_guest=True)
        with self.engine.gw.transaction() as db:
            if self.engine._state(db, LEASE) is not None:
                raise APIError(409, "CBF_LEASE_HELD")
            approved = db.execute("""SELECT status,action,result,requested_by,reviewed_by,decided_at,approval_id
                FROM evolution_jobs WHERE job_id=?""", (job_id,)).fetchone()
            if (not approved or approved["status"] != "running" or approved["action"] != WARMUP_REVIEW.id
                    or not approved["approval_id"] or not approved["reviewed_by"] or approved["decided_at"] is None
                    or not independently_reviewed(approved["requested_by"], approved["reviewed_by"])):
                raise APIError(403, "EVOLUTION_APPROVAL_REQUIRED")
            spec = json.loads(approved["result"])
            if spec.get("dry_run") is not False or spec.get("vm") != name or spec.get("intent") != intent:
                raise APIError(403, "EVOLUTION_APPROVAL_REQUIRED")
            version = self.probe_version()
            if not version or spec.get("probe_version") != version:
                raise APIError(409, "VM_GUEST_PROBE_VERSION_REQUIRED")
            if intent != "probe" or prompt is not None or endpoint is None:
                raise APIError(409, "VM_HEALTH_PROBE_REQUIRED")
            self.engine._save_state(db, LEASE, lease)
        self.safety.observe(state.off - {name}, state.intact)
        deadline = monotonic() + min(timeout, 180) - 35
        attempted = confirmed_start = False
        try:
            if cancel.is_set():
                raise APIError(409, "DISPATCH_CANCELLED")
            if not self.network.connected() or self.vm.running():
                raise APIError(409, "CBF_HELD")
            self.step(job_id, "STARTING")
            attempted = True
            self.vm.run("start", vmx, "nogui", timeout=min(20, max(1, deadline-monotonic())))
            confirmed_start = True
            tools_deadline = min(deadline, monotonic() + 55)
            while monotonic() < tools_deadline and not cancel.is_set() and self.network.connected():
                with suppress(APIError):
                    if self.vm.run("checkToolsState", vmx).lower() == "running":
                        break
                sleep(1)
            else:
                raise APIError(504, "DISPATCH_CANCELLED" if cancel.is_set() else "VM_TOOLS_NOT_READY")
            if cancel.is_set() or not self.network.connected():
                raise APIError(409, "DISPATCH_CANCELLED" if cancel.is_set() else "SKIPPED_OFFLINE")
            self.step(job_id, "PROBING")
            probe = invoke(self.vm.executable.with_name("vix.dll"), vmx, pair, endpoint,
                           min(72, max(1, deadline-monotonic()-10)))
            self.step(job_id, "COLLECTING", probe["code"])
            evidence = probe["evidence"]
            if evidence is not None:
                evidence = {**evidence, "probe_result": probe["code"]}
            with self.engine.gw.transaction() as db:
                observed = self.engine.gw.clock()
                db.execute("""INSERT INTO v2_vm_guest_evidence VALUES (?,?,?,?,?,?)""",
                           (job_id, name, observed, probe["cleanup_verified"],
                            json.dumps(evidence, ensure_ascii=True), credential_revision))
                if probe["code"] == "RISK_PAUSED":
                    self.engine._save_state(db, "fleet_risk_hold", {"job_id": job_id, "vm_id": name, "at": observed})
                    self.engine.gw._event(db, "evolution.vm_handoff_required",
                                          payload={"job_id": job_id, "vm_id": name, "code": "RISK_PAUSED"})
            if cancel.is_set():
                raise APIError(409, "DISPATCH_CANCELLED")
            return probe["code"], True, None
        finally:
            shut = not attempted
            if attempted:
                with suppress(Exception):
                    self.step(job_id, "CLOSING")
                with suppress(APIError, OSError):
                    self.vm.run("stop", vmx, "soft", timeout=15)
                until = monotonic() + 15
                while monotonic() < until:
                    try:
                        if confirmed_start and os.path.normcase(str(vmx)) not in self.vm.running():
                            shut = True
                            break
                    except (APIError, OSError):
                        pass
                    sleep(.5)
            if shut:
                with self.engine.gw.transaction() as db:
                    if self.engine._state(db, LEASE) == lease:
                        self.engine._save_state(db, LEASE, None)
                    db.execute("UPDATE v2_vm_entitlements SET power_state='off' WHERE vm_id=?", (name,))
                with suppress(APIError, OSError):
                    if not self.vm.running():
                        self.safety.observe(state.off, state.intact)
            else:
                raise APIError(503, "VM_SOFT_OFF_UNVERIFIED_LEASE_HELD")

    def require_live_review(self, name):
        if name not in PROTECTED_FLEET:
            raise APIError(403, "VM_NOT_REGISTERED")
        if self.safety.state().barrier != 1 or self.vm.running():
            raise APIError(409, "CBF_HELD")
        if self.credential_status(name)["storage"] != "REAL":
            raise APIError(409, "VM_GUEST_CREDENTIAL_REQUIRED")
