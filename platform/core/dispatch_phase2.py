"""Operator-only dispatch with isolated candidate workspaces and recorded test evidence."""
from contextlib import closing
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from threading import Lock, Thread
from time import monotonic
from uuid import uuid4

from . import dispatch_bailian as bailian
from .ai_project_memory import _plain, _sensitive_path, contains_secret, ProjectMemory
from .dispatch_runner import codex_binary, run_codex, verify_isolation
from .quota_router import CODEX_HOMES
from .service import APIError

PROJECT_ROOT = Path(r"${PROJECTS_ROOT}")
SECRET_ROOT = Path(r"${SECRETS_ROOT}")
USAGE_LOG = Path(r"${CODEX_ROOT}\harness\usage.log")
VBOX = Path(r"${PROGRAM_FILES}\Oracle\VirtualBox\VBoxManage.exe")
NAME = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{0,39}")
JOB_ID = re.compile(r"[0-9a-f]{32}")
IGNORED_DIRS = {".git", "__pycache__", ".pytest_cache", ".venv", "node_modules", "history", "logs"}
RESERVED = {".codex", ".agents", ".mcp.json", ".gitmodules", ".gitattributes", "_DISPATCH_TOKEN.json".lower()}
REPAIR_LIMIT = 3
BUDGET_MICROS = 250_000_000
CALL_MICROS = 10_000
BUSY = frozenset(("queued", "running"))

RULES = """# 项目协作规则

- 开工前读 HANDOFF.md，保留现有代码和未完成工作。
- 虚拟机仅在获准项目目录读写源码。在 Z: 盘避免重型装包、编译或 Git 推送。
- 登录会话、密钥、代理凭据留在宿主机专用目录。
- 交付写清文件、验证和后续事项，完成后在最后一行单独写 [READY_FOR_HOST]。
- 交接归档放 history/，结构化记忆放 memories/，运行流水放 logs/run_ledger.log。
"""
HANDOFF = "# 最新交接\n\n当前目标：待填写。\n\n测试与结果：待填写。\n\n下一步：待填写。\n"
IGNORE = ".env\n.env.*\n*.pem\n*.key\n*.pfx\nsecrets/\ncredentials/\nauth.json\nlogs/\nhistory/\n__pycache__/\n.venv/\nnode_modules/\n"


def plain_dir(path):
    try:
        if not all(_plain(p.lstat(), directory=True) for p in (*path.parents, path)):
            raise ValueError()
        return path.resolve(strict=True)
    except (ValueError, OSError):
        raise APIError(409, "DISPATCH_PROJECT_UNSAFE") from None


def codex_profiles():
    available = []
    for slot, folder in CODEX_HOMES.items():
        try:
            plain_dir(Path(folder))
        except APIError:
            continue
        available.append(slot)
    return available


def active_slots(settings, proxies):
    """Return the ordered VM-only slots. A disabled or incomplete slot never enters rotation."""
    slots = []
    if not isinstance(settings, list) or not isinstance(proxies, dict):
        return slots
    from ipaddress import ip_address
    for row in settings:
        if not isinstance(row, dict) or row.get("enabled") is not True:
            continue
        name = row.get("vm")
        if not isinstance(name, str) or not re.fullmatch(r"VM-acc[0-9]{1,12}", name) or name in slots:
            continue
        proxy = proxies.get(name)
        if not isinstance(proxy, dict):
            continue
        try:
            port = proxy["port"]
            address = ip_address(proxy["host"])
            if type(port) is int and 0 < port < 65536 and address.is_global and not address.is_multicast:
                slots.append(name)
        except (ValueError, TypeError, KeyError):
            continue
    return slots


class HandoffWatch:
    """Per-dispatch, single-consumption readiness. The caller owns the notification and any action."""
    def __init__(self, initial_hash):
        self.initial_hash = initial_hash
        self.previous = None
        self.consumed = False

    def poll(self, note, signature, git_changed, now):
        marker = note.splitlines()
        key = (sha256(note.encode()).hexdigest(), signature)
        if self.consumed or not git_changed or key[0] == self.initial_hash or not marker or marker[-1] != "[READY_FOR_HOST]":
            self.previous = None
            return False
        if self.previous is None or self.previous[0] != key:
            self.previous = (key, now)
            return False
        if now - self.previous[1] < 3:
            return False
        self.consumed = True
        return True


def vm_is_idle():
    try:
        read = subprocess.run([str(VBOX), "list", "runningvms"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=5, check=True)
    except (OSError, subprocess.SubprocessError):
        raise APIError(503, "DISPATCH_VM_STATUS_UNAVAILABLE") from None
    if read.stdout.strip():
        raise APIError(409, "DISPATCH_VM_ACTIVE")


def scan(root, destination=None):
    total = count = 0
    hashes = {}
    def raise_walk(error):
        raise error
    for current, dirs, files in os.walk(root, followlinks=False, onerror=raise_walk):
        base = Path(current)
        dirs.sort()
        for directory in dirs[:]:
            path = base / directory
            relative = path.relative_to(root).as_posix()
            if not _plain(path.lstat(), directory=True):
                raise APIError(409, "DISPATCH_PROJECT_UNSAFE")
            if directory.casefold() in IGNORED_DIRS:
                dirs.remove(directory)
            elif _sensitive_path(relative) or directory.casefold() in RESERVED:
                raise APIError(409, "DISPATCH_SECRET_DETECTED")
        for name in sorted(files):
            path = base / name
            relative = path.relative_to(root).as_posix()
            info = path.lstat()
            if (not _plain(info) or _sensitive_path(relative) or name.casefold() in RESERVED):
                raise APIError(409, "DISPATCH_SECRET_DETECTED")
            count += 1
            total += info.st_size
            if count > 800 or total > 20_000_000 or info.st_size > 2_000_000:
                raise APIError(409, "DISPATCH_PROJECT_TOO_LARGE")
            with path.open("rb") as handle:
                data = handle.read(2_000_001)
            if len(data) != info.st_size or contains_secret(data.decode("utf-8", "ignore")):
                raise APIError(409, "DISPATCH_SECRET_DETECTED")
            hashes[relative] = sha256(data).hexdigest()
            if destination:
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as out:
                    out.write(data)
    return hashes


def git(root, *args):
    exe = shutil.which("git")
    if not exe or root in Path(exe).resolve().parents:
        raise APIError(503, "DISPATCH_GIT_UNAVAILABLE")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="")
    command = [exe, "-c", "core.hooksPath=" + os.devnull,
               "-c", "core.fsmonitor=false", "-c", "commit.gpgsign=false",
               "-c", "user.name=JJH Builds", "-c", "user.email=dispatch@jjh.invalid", *args]
    try:
        return subprocess.run(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, check=True, timeout=12, text=True,
                              encoding="utf-8", errors="replace").stdout.strip()
    except (OSError, subprocess.SubprocessError):
        raise APIError(409, "DISPATCH_GIT_STEP_FAILED") from None


def init_repo(root):
    git(root, "init", "-b", "main")
    git(root, "add", "--all")
    git(root, "commit", "--no-verify", "-m", "JJH checkpoint")
    return git(root, "rev-parse", "HEAD")


class Dispatch:
    def __init__(self, runtime, *, projects=PROJECT_ROOT, secrets=SECRET_ROOT, usage=USAGE_LOG,
                 guard=vm_is_idle, runner=run_codex, planner=bailian.complete, isolation=verify_isolation,
                 quota_router=None):
        self.projects = projects
        self.secrets = secrets
        self.home = Path(runtime) / "phase2-dispatch"
        self.usage = usage
        self.guard = guard
        self.runner = runner
        self.isolation = isolation
        self.planner = planner
        self.quota_router = quota_router
        self.lock = Lock()
        self.init_lock = Lock()
        self.ready = False

    def _db(self):
        self.home.mkdir(parents=True, exist_ok=True)
        plain_dir(self.home)
        db = sqlite3.connect(self.home / "dispatch.sqlite3", timeout=5)
        db.row_factory = sqlite3.Row
        with self.init_lock:
            if self.ready:
                return db
            self._init_db(db)
            self.ready = True
        return db

    @staticmethod
    def _init_db(db):
        with db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, mode TEXT NOT NULL, state TEXT NOT NULL,
                stage TEXT NOT NULL, repairs INTEGER NOT NULL DEFAULT 0, code TEXT NOT NULL DEFAULT '',
                checks INTEGER NOT NULL DEFAULT 0, checkpoint TEXT NOT NULL DEFAULT '',
                commit_id TEXT NOT NULL DEFAULT '', created TEXT NOT NULL, elapsed INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS spending (
                id INTEGER PRIMARY KEY, month TEXT NOT NULL, micros INTEGER NOT NULL)""")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(jobs)")}
            if "slot" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN slot TEXT NOT NULL DEFAULT ''")
            if "request_hash" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN request_hash TEXT NOT NULL DEFAULT ''")
            db.execute("UPDATE jobs SET state='interrupted', code='DISPATCH_RESTART' WHERE state IN ('queued','running')")

    def _slots(self):
        slots_path = self.secrets / "vm_slots.json"
        proxies_path = self.secrets / "vm_proxies.json"
        try:
            if not self.secrets.exists():
                return []
            plain_dir(self.secrets)
            for path in (slots_path, proxies_path):
                item = path.lstat()
                if not _plain(item) or item.st_size > 16_384:
                    return []
            return active_slots(json.loads(slots_path.read_text(encoding="utf-8-sig")),
                                json.loads(proxies_path.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError, APIError):
            return []

    def _reserve(self, micros):
        month = datetime.now().strftime("%Y-%m")
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            voted = db.execute("SELECT COALESCE(SUM(micros),0) FROM spending WHERE month=?", (month,)).fetchone()[0]
            if not 0 < micros <= CALL_MICROS or voted + micros > BUDGET_MICROS:
                raise APIError(409, "DISPATCH_BUDGET_BLOCKED")
            db.execute("INSERT INTO spending(month,micros) VALUES (?,?)", (month, micros))
        if not self.usage.parent.exists():
            self.usage.parent.mkdir()
        plain_dir(self.usage.parent)
        if self.usage.exists() and not _plain(self.usage.lstat()):
            raise APIError(409, "DISPATCH_USAGE_PATH_UNSAFE")
        with self.usage.open("a", encoding="utf-8") as out:
            out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} | bailian | reserved | {micros / 1_000_000:.6f}\n")

    def _project(self, name):
        if not isinstance(name, str) or not NAME.fullmatch(name) or name.casefold() in {
            "con", "nul", "prn", "aux", *(f"com{i}" for i in range(1,10)), *(f"lpt{i}" for i in range(1,10))
        }:
            raise APIError(400, "DISPATCH_PROJECT_INVALID")
        return plain_dir(self.projects) / name

    def project_status(self, name):
        root = plain_dir(self._project(name))
        report = ProjectMemory(root).diff_context()
        return {"clean": not report["status"] and not report["truncated"],
                "sensitive": report["sensitive"], "truncated": report["truncated"]}

    def _new(self, name):
        path = self._project(name)
        self.guard()
        try:
            path.mkdir()
        except FileExistsError:
            raise APIError(409, "DISPATCH_PROJECT_EXISTS") from None
        for file, data in ((".gitignore", IGNORE), ("AGENTS.md", RULES), ("HANDOFF.md", HANDOFF)):
            with (path / file).open("x", encoding="utf-8") as out:
                out.write(data)
        return {"project": name, "checkpoint": init_repo(path)}

    def _update(self, job, **values):
        fields = ", ".join(k + "=?" for k in values)
        with closing(self._db()) as db, db:
            db.execute(f"UPDATE jobs SET {fields} WHERE id=?", (*values.values(), job))

    def _job(self, job, *, request_hash=None):
        with closing(self._db()) as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job,)).fetchone()
        if row is None:
            raise APIError(404, "DISPATCH_JOB_NOT_FOUND")
        result = dict(row)
        saved_hash = result.pop("request_hash")
        if request_hash is not None and request_hash != saved_hash:
            raise APIError(409, "DISPATCH_REQUEST_CONFLICT")
        return result

    def _archive(self, work, receipt, elapsed, fee):
        for directory in ("history", "logs"):
            (work / directory).mkdir()
        handoff = work / "HANDOFF.md"
        with (work / "history" / "handoff.md").open("xb") as out:
            out.write(handoff.read_bytes())
        handoff.write_text(HANDOFF, encoding="utf-8")
        with (work / "logs" / "run_ledger.log").open("x", encoding="utf-8") as out:
            actor = "Mock" if receipt["mode"] == "mock" else "Codex"
            out.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} | {actor} | candidate_verified | "
                      f"{receipt['commit_id'] or '-'} | {elapsed} | {fee / 1_000_000:.6f}\n")

    def _run(self, job, name, mode, requirement, requested_slot):
        began = monotonic()
        actual = mode != "mock"
        fee = 0
        codex_options = {}
        try:
            self._update(job, state="running", stage="preflight")
            work = self.home / job / "work"
            work.mkdir(parents=True)
            if actual:
                self.guard()
                root = plain_dir(self._project(name))
                report = self.project_status(name)
                if not report["clean"] or report["sensitive"]:
                    raise APIError(409, "DISPATCH_PROJECT_DIRTY")
                baseline = scan(root, work)
                if scan(root) != baseline:
                    raise APIError(409, "DISPATCH_SOURCE_CHANGED")
                checkpoint = init_repo(work)
                self._update(job, checkpoint=checkpoint, stage="planning")
                settings = bailian.read_config(self.secrets / "bailian.env")
                if settings.get("ALLOW_CODEX") != "1" or not codex_binary():
                    raise APIError(409, "DISPATCH_CODEX_ENABLE_REQUIRED")
                if requested_slot is not None:
                    profiles = codex_profiles()
                    exclude = [slot for slot in CODEX_HOMES if slot not in profiles or requested_slot not in ("auto", slot)]
                    selected = self.quota_router.select_best_slot("codex", exclude_slots=exclude)
                    if not selected:
                        raise APIError(409, "DISPATCH_SLOT_UNAVAILABLE")
                    codex_options["codex_home"] = selected["codex_home"]
                    self._update(job, slot=selected["slot_id"])
                self.isolation(work, **codex_options)
                def reserve(value):
                    nonlocal fee
                    self._reserve(value)
                    fee += value
                plan = self.planner(settings, requirement, reserve)
                if contains_secret(plan["plan"] + plan["acceptance"]):
                    raise APIError(409, "DISPATCH_SECRET_DETECTED")
            else:
                baseline = {}
                checkpoint = ""
                plan = {"plan": "生成合成项目说明", "acceptance": "核对合成输出"}
            self._update(job, stage="coding")
            note = work / "HANDOFF.md"
            note.write_text(f"# 交接\n\n{plan['plan']}\n\n验收：{plan['acceptance']}\n", encoding="utf-8")
            if not actual:
                (work / "result.txt").write_text("SYNTHETIC TASK RESULT\n", encoding="ascii")
                result = {"passed": True, "checks": 1}
            else:
                prior_code = ""
                for attempt in range(REPAIR_LIMIT + 1):
                    self.guard()
                    self._update(job, repairs=attempt, stage="testing" if attempt else "coding")
                    prompt = (
                        "Implement only this approved software project request inside the current isolated candidate. "
                        "Avoid production changes, credentials, Git remotes, account changes and VM commands. "
                        "Run targeted tests and report the actual outcome. Avoid writing generated caches.\n"
                        f"Request: {requirement}\nPlan: {plan['plan']}\nAcceptance: {plan['acceptance']}\n"
                        f"Prior result: {prior_code}"
                    )
                    result = self.runner(work, prompt, None, **codex_options)
                    prior_code = result["code"]
                    self._update(job, checks=result["checks"])
                    if result.get("quota") and requested_slot is not None:
                        self.quota_router.report(selected["slot_id"], **result["quota"], reason="dispatch_rate_limited",
                                                 source="dispatch")
                        raise APIError(409, "DISPATCH_RATE_LIMITED")
                    if result["passed"]:
                        break
            if not result["passed"]:
                raise APIError(409, "DISPATCH_TEST_RECEIPT_MISSING")
            commit_id = ""
            if actual:
                after = scan(work)
                if {k:v for k,v in after.items() if k != "HANDOFF.md"} == {
                    k:v for k,v in baseline.items() if k != "HANDOFF.md"
                }:
                    raise APIError(409, "DISPATCH_NO_SOURCE_CHANGE")
                for name, value in after.items():
                    if name.endswith(".py") and value != baseline.get(name):
                        compile((work / name).read_bytes(), name, "exec")
                ProjectMemory(work).diff_context()
                git(work, "add", "--all")
                git(work, "commit", "--no-verify", "-m", "JJH candidate " + job)
                commit_id = git(work, "rev-parse", "HEAD")
            elapsed = int(monotonic() - began)
            self._archive(work, {"mode": mode, "commit_id": commit_id}, elapsed, fee)
            self._update(job, state="candidate_ready", stage="complete", checks=result["checks"],
                         commit_id=commit_id, elapsed=elapsed)
        except APIError as error:
            self._update(job, state="blocked", stage="stopped", code=error.code, elapsed=int(monotonic() - began))
        except (OSError, ValueError, SyntaxError, sqlite3.Error):
            self._update(job, state="failed", stage="stopped", code="DISPATCH_LOCAL_ERROR",
                         elapsed=int(monotonic() - began))
        finally:
            self.lock.release()

    def project_names(self):
        names = []
        if self.projects.exists():
            parent = plain_dir(self.projects)
            for path in parent.iterdir():
                if NAME.fullmatch(path.name) and _plain(path.lstat(), directory=True):
                    names.append(path.name)
        return sorted(names)

    def inventory(self):
        try:
            configured = bool(bailian.read_config(self.secrets / "bailian.env").get("BAILIAN_API_KEY"))
        except APIError:
            configured = False
        with closing(self._db()) as db:
            rows = [dict(r) for r in db.execute("SELECT * FROM jobs ORDER BY rowid DESC LIMIT 12")]
            total = db.execute("SELECT COALESCE(SUM(micros),0) FROM spending WHERE month=?",
                               (datetime.now().strftime("%Y-%m"),)).fetchone()[0]
        for row in rows:
            row.pop("request_hash")
        return {"projects": self.project_names(), "jobs": rows, "bailian_configured": configured,
                "codex_cli_found": bool(codex_binary()), "harness": "T2_BLOCKED",
                "vm_collaboration": "WAITING_FOR_ISOLATION", "enabled_vm_count": len(self._slots()), "spent_cny": total / 1_000_000, "budget_cny": 250}

    def execute(self, route, body):
        if route == "status":
            return self.inventory()
        if route == "projects":
            return {"projects": self.project_names(), "codex_slots": codex_profiles()}
        if route.startswith("jobs/") and JOB_ID.fullmatch(route[5:]):
            return self._job(route[5:])
        if route == "project/status" and set(body) == {"project"}:
            return self.project_status(body["project"])
        if route == "project/create" and set(body) == {"project"}:
            if not self.lock.acquire(blocking=False):
                raise APIError(409, "DISPATCH_BUSY")
            try:
                return self._new(body["project"])
            finally:
                self.lock.release()
        if route == "withdraw" and set(body) == {"job_id"} and isinstance(body["job_id"], str) and JOB_ID.fullmatch(body["job_id"]):
            if not self.lock.acquire(blocking=False):
                raise APIError(409, "DISPATCH_BUSY")
            try:
                if self._job(body["job_id"])["state"] not in BUSY:
                    self._update(body["job_id"], state="withdrawn", stage="stopped")
                return self._job(body["job_id"])
            finally:
                self.lock.release()
        if route == "bailian/test" and not body:
            if not self.lock.acquire(blocking=False):
                raise APIError(409, "DISPATCH_BUSY")
            try:
                note = self.planner(bailian.read_config(self.secrets / "bailian.env"), "Connection test.", self._reserve)
                return {"model": note["model"], "connected": True}
            finally:
                self.lock.release()
        required = {"project", "mode", "requirement"}
        if route != "start" or not required <= set(body) <= required | {"slot", "request_id"}:
            raise APIError(400, "DISPATCH_REQUEST_INVALID")
        mode, name, requirement = body["mode"], body["project"], body["requirement"]
        if mode not in ("mock", "host") or not isinstance(requirement, str) or not 1 <= len(requirement.strip()) <= 700:
            raise APIError(400, "DISPATCH_REQUEST_INVALID")
        if contains_secret(requirement):
            raise APIError(400, "DISPATCH_SECRET_DETECTED")
        requested_slot = body.get("slot")
        request_id = body.get("request_id")
        if "slot" in body and (not isinstance(requested_slot, str) or requested_slot not in ("auto", *CODEX_HOMES)
                               or mode != "host" or self.quota_router is None):
            raise APIError(400, "DISPATCH_SLOT_UNSUPPORTED")
        if "request_id" in body and (not isinstance(request_id, str) or not JOB_ID.fullmatch(request_id)):
            raise APIError(400, "DISPATCH_REQUEST_INVALID")
        fingerprint = sha256(json.dumps([mode, name, requirement, requested_slot]).encode()).hexdigest()
        if request_id:
            try:
                return self._job(request_id, request_hash=fingerprint)
            except APIError as error:
                if error.code != "DISPATCH_JOB_NOT_FOUND":
                    raise
        if mode == "host":
            self._project(name)
        else:
            name = "synthetic"
        if not self.lock.acquire(blocking=False):
            raise APIError(409, "DISPATCH_BUSY")
        job = request_id or uuid4().hex
        try:
            with closing(self._db()) as db, db:
                inserted = db.execute(
                    "INSERT OR IGNORE INTO jobs(id,project,mode,state,stage,created,request_hash) VALUES (?,?,?,?,?,?,?)",
                    (job, name, mode, "queued", "preflight", datetime.now().isoformat(timespec="seconds"), fingerprint),
                ).rowcount
            if inserted:
                receipt = self._job(job)
                Thread(target=self._run, args=(job, name, mode, requirement, requested_slot), daemon=True).start()
        except BaseException:
            self.lock.release()
            raise
        if not inserted:
            self.lock.release()
            return self._job(job, request_hash=fingerprint)
        return receipt

