"""Allowlisted local inspections and an independently approved backup action."""
from contextlib import closing
from html.parser import HTMLParser
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from . import evolution_vm_read as vmware_snapshots
from .approval_identity import independently_reviewed
from .vmware_manager import NAMES
from .service import APIError
from .intelligence.safety_conformal import BASELINE_CHAIN


LOG = logging.getLogger("jjh.evolution")


class _Assets(HTMLParser):
    def __init__(self):
        super().__init__()
        self.references = []

    def handle_starttag(self, tag, attrs):
        fields = dict(attrs)
        if tag == "script":
            self.references.append(fields.get("src", ""))
        elif tag == "link" and fields.get("rel") == "stylesheet":
            self.references.append(fields.get("href", ""))


class EvolutionHost:
    def __init__(self, gateway, repository, root, listen_host, path_guard=None, vm_manager=None, archive_root=None):
        self.gw = gateway
        self.repository = Path(repository)
        self.root = Path(root)
        self.archive_root = Path(archive_root) if archive_root is not None else self.root / "archives"
        self.listen_host = listen_host
        self.clones = Path(vm_manager).parent / "Clones" if vm_manager else None
        self.path_guard = path_guard or (lambda path: path)

    def observe(self, now):
        with self.gw.transaction() as db:
            integrity = db.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
            expired = db.execute("SELECT count(*) FROM v231_leases WHERE state='leased' AND deadline<=?",
                                 (now,)).fetchone()[0]
        assets = self.verify_assets()
        return {
            "sqlite_integrity": (100 if integrity else 0, "PRAGMA quick_check", "/v24/#health"),
            "lease_health": (0 if expired else 100, f"超期租约 {expired} 条", "/v24/#health"),
            "loopback": (100 if self.listen_host in ("127.0.0.1", "::1") else 0,
                         f"监听地址 {self.listen_host}", "/v24/#health"),
            "local_assets": (assets["value"], assets["detail"], "/v24/"),
        }

    def execute(self, action, job_id):
        if action == "rehearse_restore":
            with closing(sqlite3.connect(":memory:")) as target:
                self._copy_db(target)
                self._verify_copy(target)
            return {"value": 100, "detail": "内存恢复副本完整性与审计表均通过核验。"}
        if action == "verify_fleet":
            return self.verify_fleet()
        if action == "verify_assets":
            return self.verify_assets()
        if action == "archive_runtime":
            return self.archive_runtime(job_id)
        raise APIError(409, "EVOLUTION_ACTION_UNAVAILABLE")

    def verify_assets(self):
        web_root = self.repository / "core" / "web"
        parser = _Assets()
        parser.feed((web_root / "v24.html").read_text(encoding="utf-8-sig"))
        paths = set()
        valid = bool(parser.references)
        for ref in parser.references:
            url = urlsplit(ref)
            if url.scheme or url.netloc or not re.fullmatch(r"/v24\.(js|css)", url.path):
                valid = False
                continue
            paths.add(url.path)
            if not (web_root / url.path[1:]).is_file():
                valid = False
        valid = valid and paths == {"/v24.js", "/v24.css"}
        return {"value": 100 if valid else 0,
                "detail": "JS、CSS 均为本机资源。" if valid else "存在无法验证的脚本或样式引用。"}

    @staticmethod
    def _vmread(*args):
        # Only the two Workstation read commands reachable through verify_fleet are used.
        try:
            result = subprocess.run(
                [str(Path(os.environ.get("ProgramFiles", r"${PROGRAM_FILES}"))
                     / "VMware/VMware Workstation/vmrun.exe"), "-T", "ws", *map(str, args)],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise APIError(504, "EVOLUTION_FLEET_PROBE_TIMEOUT", args[0]) from exc
        except OSError as exc:
            raise APIError(503, "EVOLUTION_FLEET_PROBE_UNAVAILABLE", args[0]) from exc
        if result.returncode:
            excerpt = vmware_snapshots.decode(result.stderr or result.stdout).strip()[:300]
            raise APIError(502, "EVOLUTION_FLEET_PROBE_FAILED", excerpt)
        return vmware_snapshots.decode(result.stdout)

    def fleet_evidence(self):
        if self.clones is None:
            raise APIError(503, "EVOLUTION_FLEET_PROBE_UNAVAILABLE")
        running = {os.path.normcase(os.path.realpath(path.strip()))
                   for path in vmware_snapshots.counted_lines(self._vmread("list"), "Total running VMs")}
        off, intact = set(), set()
        for name in NAMES:
            vmx = (self.clones / name / (name + ".vmx")).resolve(strict=True)
            rows = vmware_snapshots.parse_tree(self._vmread("listSnapshots", vmx, "showTree"))
            vmware_snapshots.metadata(vmx, rows)
            suspended = re.search(r'^\s*checkpoint\.vmState\s*=\s*"[^"]+"',
                                  vmware_snapshots.decode(vmx.read_bytes()), re.M | re.I)
            current = next((item for item in rows if item["current"]), None)
            if os.path.normcase(str(vmx)) not in running and not suspended:
                off.add(name)
            if current and tuple(current["path"]) == BASELINE_CHAIN:
                intact.add(name)
        return off, intact

    def verify_fleet(self):
        off, intact = self.fleet_evidence()
        verified = sorted(off & intact)
        return {"value": round(100 * len(verified) / len(NAMES)),
                "detail": f"{len(verified)}/{len(NAMES)} 台关机且当前快照链符合基线"
                          + (f"（{', '.join(verified)}）" if verified else "。")}

    def _copy_db(self, target):
        source = self.gw.store.db_path.resolve().as_uri() + "?mode=ro"
        deadline = monotonic() + 20

        def check_time(*_):
            if monotonic() > deadline:
                raise APIError(504, "EVOLUTION_BACKUP_TIMEOUT")

        with closing(sqlite3.connect(source, uri=True, timeout=3)) as db:
            db.backup(target, pages=128, sleep=0.1, progress=check_time)

    @staticmethod
    def _verify_copy(db, job_id=None, *, expected_statuses=("running",)):
        if [row[0] for row in db.execute("PRAGMA integrity_check")] != ["ok"]:
            raise APIError(503, "EVOLUTION_BACKUP_VERIFICATION_FAILED")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='v24_events' AND type='table'").fetchone() is None:
            raise APIError(503, "EVOLUTION_BACKUP_VERIFICATION_FAILED")
        if job_id:
            vote = db.execute("""SELECT requested_by,reviewed_by,status FROM evolution_jobs
                WHERE job_id=? AND action='archive_runtime'
                  AND approval_id IS NOT NULL AND decided_at IS NOT NULL""", (job_id,)).fetchone()
            if not vote or vote[2] not in expected_statuses or not independently_reviewed(vote[0], vote[1]):
                raise APIError(503, "EVOLUTION_BACKUP_APPROVAL_MISMATCH")

    def archive_runtime(self, job_id):
        if not re.fullmatch(r"evj_[0-9a-f]{32}", job_id):
            raise APIError(409, "EVOLUTION_JOB_INVALID")
        with self.gw.transaction() as db:
            self._verify_copy(db, job_id)
        return self._write_archive(job_id, expected_status="running")

    def archive_approved_queue(self, job_id):
        if not re.fullmatch(r"evj_[a-f0-9]{32}", job_id):
            raise APIError(409, "EVOLUTION_JOB_INVALID")
        return self._write_archive(job_id, expected_status="queued")

    def _write_archive(self, job_id, *, expected_status):
        folder = self.path_guard(self.archive_root)
        if os.name == "nt" and folder.drive.casefold() == "d:":
            minimum = max(10 * 1024**3, self.gw.store.db_path.stat().st_size * 3)
            if min(shutil.disk_usage(drive).free for drive in ("${DATA_DRIVE}/", "${STUDIO_DRIVE}/")) < minimum:
                raise APIError(503, "EVOLUTION_BACKUP_DISK_SPACE")
        folder.mkdir(parents=True, exist_ok=True)
        output = self.path_guard(folder / (job_id + ".sqlite3"))
        if not output.exists():
            temp = self.path_guard(folder / (job_id + "." + uuid4().hex + ".tmp"))
            try:
                with temp.open("xb"):
                    pass
                with closing(sqlite3.connect(str(temp), timeout=3)) as target:
                    self._copy_db(target)
                    if target.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                        raise APIError(503, "EVOLUTION_BACKUP_VERIFICATION_FAILED")
                    self._verify_copy(target, job_id, expected_statuses=(expected_status,))
                try:
                    os.link(temp, output)
                except FileExistsError:
                    # Another fenced attempt already produced this job's recovery artifact.
                    # Verify that copy below before reporting success.
                    LOG.info("Verifying existing recovery artifact for %s", job_id)
            finally:
                temp.unlink(missing_ok=True)
        with closing(sqlite3.connect(output.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=3)) as target:
            self._verify_copy(target, job_id, expected_statuses=("queued", expected_status))
        output.chmod(0o444)
        return {"value": 100, "detail": "审批关联的磁盘备份已写入，独立重开后完整性核验通过。",
                "artifact": "archives/" + output.name}
