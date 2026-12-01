"""Fenced, authenticated text tasks on the 18767 control plane."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
from threading import RLock
from time import monotonic, perf_counter
from uuid import uuid4

import httpx

from .dispatch_runner import codex_binary, command_codex, command_ag
from .grokbot_mailbox import GrokBotMailbox
from .local_bridge_hub import LocalBridgeHub
from .quota_router import CODEX_HOMES, checked_quota_path
from .service import APIError
from .studio_security import CancelToken, detect_privacy_text
from .v40_antigravity_cli import inspect_installed_cli

SCHEMA = """CREATE TABLE IF NOT EXISTS v2_dispatch_tasks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, engine TEXT NOT NULL, slot TEXT NOT NULL,
    cwd TEXT NOT NULL, prompt TEXT NOT NULL, timeout_s INTEGER NOT NULL,
    status TEXT NOT NULL, created_at REAL NOT NULL, started_at REAL, finished_at REAL,
    output TEXT, code TEXT, attempts TEXT NOT NULL DEFAULT '[]', live INTEGER NOT NULL DEFAULT 0,
    elapsed_ms REAL, job_id TEXT, approval_id TEXT, vm_id TEXT
)"""
ENGINES = ("codex", "grokbot", "antigravity", "api")
TASK_PATH = re.compile(r"/api/dispatch/tasks/(dt_[a-f0-9]{32})(/cancel)?")
GROK_TASK = re.compile(r"tsk_[a-f0-9]{16}")
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out"}
CWD = (".", "core", "tools", "studio-web")
READONLY = "Return a text answer. Do not issue commands, edit files, access credentials, or access other systems."


def checkpoint(cancel, deadline):
    if cancel.is_set():
        raise APIError(409, "DISPATCH_CANCELLED")
    if monotonic() >= deadline:
        raise APIError(504, "DISPATCH_TIMEOUT")


class CommandDispatcher:
    def __init__(self, service, warmup, entitlements, repository, runtime):
        self.service, self.gw, self.aggregation = service, service.gateway, service.aggregation
        self.warmup, self.entitlements = warmup, entitlements
        self.repo, self.runtime = Path(repository).resolve(), Path(runtime)
        self.lock = RLock()
        self.active = {}
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="commands")
        self.binary = codex_binary()
        self.agy = inspect_installed_cli(respect_vm_only=False)
        self.local_ag = self.agy.available and {"--print", "--output-format", "--sandbox", "--mode", "--settings"} <= self.agy.supported_flags
        default_grok = Path.home() / ".grokbot" / "codex-grok-bridge"
        self.grok_mailbox = GrokBotMailbox(os.environ.get("JJH_GROKBOT_INBOX") or default_grok)
        with self.gw.transaction() as db:
            db.execute(SCHEMA)
            db.execute("""UPDATE v2_dispatch_tasks SET status='failed',code='DISPATCH_INTERRUPTED',finished_at=?
                WHERE status IN ('queued','running') AND job_id IS NULL""", (self.gw.clock(),))
        self.aggregation.attach_dispatch(self.gw)
        self.bridges = LocalBridgeHub(self.gw)

    def close(self):
        with self.lock:
            for token in self.active.values():
                token.set()
        self.pool.shutdown(wait=True, cancel_futures=False)

    @staticmethod
    def grok_config():
        from tools.jjh_grokbot_bridge import load_client_config
        try:
            cfg = load_client_config()
        except ValueError:
            raise APIError(503, "GROKBOT_TOKEN_REQUIRED",
                "Set GROKBOT_TOKEN or store the bridge token in grokbot-token.dpapi.") from None
        except OSError:
            raise APIError(503, "GROKBOT_CONFIG_UNAVAILABLE") from None
        if cfg["base_url"] != "http://127.0.0.1:18767":
            raise APIError(409, "GROKBOT_NOT_LOOPBACK")
        return cfg

    def candidates(self, slot):
        states = {r["slot_id"]: r["status"] for r in self.aggregation.overview()["slots"]}
        eligible = [key for key, home in CODEX_HOMES.items() if (Path(home) / "auth.json").is_file()
                    and states[key] not in {"offline", "cooldown"}]
        if slot != "auto":
            return [slot] if slot in eligible else []
        return self.bridges.ranked(sorted(eligible, key=lambda key: states[key] != "active"))

    def executors(self):
        grok, hint = True, None
        try:
            self.grok_config()
        except APIError as exc:
            grok = self.grok_mailbox.available()
            hint = "本机文件通道 · 状态以回执为准" if grok else exc.detail or exc.code
        models = [row["id"] for row in self.service.models()["data"] if row["id"] in ("deepseek", "bailian")]
        slots = self.candidates("auto")
        return {"executors": [
            {"id": "codex", "ready": bool(self.binary and slots), "slots": slots},
            {"id": "grokbot", "ready": grok, "hint": hint},
            {"id": "antigravity", "ready": self.local_ag, "local": self.local_ag,
             "eligible_vms": len(self.entitlements.order(self.entitlements.rows()))},
            {"id": "api", "ready": bool(models), "models": models}],
            "cwd_allowlist": list(CWD), "default_timeout_s": 180, "bridges": self.bridges.projection()}

    def submit(self, actor, token, body):
        engine, prompt = body.get("engine"), body.get("prompt")
        cwd, slot = body.get("cwd", "."), body.get("slot", "auto")
        pro, timeout = body.get("pro_only", False), body.get("timeout_s", 180)
        if (set(body) - {"engine", "prompt", "cwd", "slot", "pro_only", "timeout_s"}
                or engine not in ENGINES or not isinstance(prompt, str) or not prompt.strip()
                or len(prompt.encode("utf-8")) > 4096 or cwd not in CWD
                or type(timeout) is not int or not 30 <= timeout <= 180 or type(pro) is not bool
                or (slot not in (("auto", *CODEX_HOMES) if engine == "codex" else (("auto","deepseek","bailian") if engine == "api" else ("auto",))))
                or (pro and engine != "antigravity")):
            raise APIError(400, "DISPATCH_INVALID_TASK")
        if self.service.sensitive(prompt, (token,)) or detect_privacy_text(prompt):
            raise APIError(403, "DISPATCH_PRIVATE_TASK")
        work = checked_quota_path(self.repo / cwd)
        if not work.is_dir() or not work.is_relative_to(self.repo):
            raise APIError(400, "DISPATCH_CWD_NOT_ALLOWED")
        if not self.service.connectivity.connected():
            raise APIError(503, "offline_mode")
        if engine == "grokbot" and not self.grok_mailbox.available():
            self.grok_config()
        if engine == "codex" and (not self.binary or not self.candidates(slot)):
            raise APIError(503, "CODEX_SLOT_UNAVAILABLE")
        picked = None
        if engine == "antigravity" and (pro or not self.local_ag):
            raise APIError(409, "VM_HEALTH_PROBE_REQUIRED")

        ident = "dt_" + uuid4().hex
        cancel = CancelToken()
        with self.lock, self.gw.transaction() as db:
            if len(self.active) >= 12:
                raise APIError(429, "DISPATCH_BUSY")
            job = self.warmup.request_manual(actor, picked, "live", intent="antigravity",
                dispatch_id=ident, timeout=max(timeout, 45), db=db) if picked else None
            status = "awaiting_approval" if job else "queued"
            db.execute("""INSERT INTO v2_dispatch_tasks
                (id,owner,engine,slot,cwd,prompt,timeout_s,status,created_at,job_id,approval_id,vm_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ident,actor,engine,slot,cwd,prompt.strip(),timeout,status,self.gw.clock(),
                 job["job_id"] if job else None,job["approval_id"] if job else None,picked))
            if not job:
                self.active[ident] = cancel
        if not job:
            self.pool.submit(self.execute, ident, engine, slot, work, prompt, actor, token, cancel, timeout)
        return self.get(actor, ident)

    def _public(self, row):
        view = {key:row[key] for key in ("id", "engine","slot","cwd","status","created_at","started_at",
                                         "finished_at","elapsed_ms","output","code","approval_id","vm_id")}
        view["attempts"] = json.loads(row["attempts"])
        if row["approval_id"]:
            view["approval_link"] = self.warmup.evolution.push.link(row["approval_id"])
        if row["job_id"] and view["status"] not in TERMINAL and row["warmup_status"]:
            view["status"] = {"rejected":"cancelled"}.get(row["warmup_status"],row["warmup_status"])
        return view

    def get(self, actor, ident):
        result = self.list(actor, ident)
        if not result:
            raise APIError(404, "DISPATCH_TASK_NOT_FOUND")
        return result[0]

    def list(self, actor, ident=None):
        with self.gw.transaction() as db:
            rows = db.execute("""SELECT t.*, j.status AS warmup_status FROM v2_dispatch_tasks t
                LEFT JOIN evolution_jobs j ON t.job_id=j.job_id WHERE t.owner=? AND (? IS NULL OR t.id=?)
                ORDER BY t.created_at DESC LIMIT 30""",(actor,ident,ident)).fetchall()
        return [self._public(row) for row in rows]

    def cancel(self, actor, ident):
        with self.lock, self.gw.transaction() as db:
            task = db.execute("SELECT * FROM v2_dispatch_tasks WHERE id=? AND owner=?", (ident,actor)).fetchone()
            if not task:
                raise APIError(404, "DISPATCH_TASK_NOT_FOUND")
            linked = task["job_id"]
            if task["status"] not in TERMINAL and not linked:
                if ident in self.active:
                    self.active[ident].set()
                db.execute("UPDATE v2_dispatch_tasks SET status='cancelled',code='DISPATCH_CANCELLED',finished_at=? WHERE id=?",
                           (self.gw.clock(), ident))
        if linked:
            self.warmup.cancel(linked)
        return self.get(actor, ident)

    @staticmethod
    def task_prompt(work, prompt):
        markers = ", ".join(name for name in ("README.md","pyproject.toml","package.json","AGENTS.md")
                            if (work / name).is_file()) or "(none)"
        return READONLY + "\nVerified files in the selected directory: " + markers + "\nTask: " + prompt


    def grokbot(self, ident, prompt, cancel, deadline):
        from contextlib import suppress
        from tools.jjh_grokbot_bridge import inspect_quota_file

        try:
            cfg = self.grok_config()
        except APIError:
            if not self.grok_mailbox.available():
                raise
            task = self.grok_mailbox.submit("18767 本机文本任务", [READONLY, prompt],
                                           ["返回 UTF-8 纯文本答复与配对任务 ID。"])
            return self.grok_mailbox.response(task, cancel, deadline)
        quota = inspect_quota_file(Path(cfg["quota_snapshot_path"]), capture=False)
        if not quota["ok"]:
            raise APIError(409, "GROKBOT_QUOTA_UNAVAILABLE")
        payload = {"project_id":cfg["project_id"], "title":"18767 text task",
                   "task_description":READONLY+" "+prompt, "bridge_request_id":str(uuid4()),
                   "requested_model":"grok", "execution_backend":"antigravity_cli",
                   "acceptance_criteria":["Return a text answer only."], "grok_quota_snapshot":quota.get("snapshot")}
        with httpx.Client(base_url=cfg["base_url"],trust_env=False,follow_redirects=False,
                          headers={"Authorization":"Bearer "+cfg["grokbot_token"]}) as http:
            def request(method, path, **kw):
                checkpoint(cancel,deadline)
                resp = http.request(method,path,timeout=max(.05,min(2,deadline-monotonic())),**kw)
                if resp.status_code>=400:
                    raise APIError(502, "GROKBOT_BRIDGE_DENIED")
                return resp.json()

            upstream = request("POST","/v2/admin/antigravity/tasks",json=payload,
                               headers={"Idempotency-Key":"18767-"+ident})["task_id"]
            if not isinstance(upstream,str) or not GROK_TASK.fullmatch(upstream):
                raise APIError(502, "GROKBOT_BRIDGE_INVALID")
            try:
                while True:
                    result = request("GET",f"/v2/tasks/{upstream}/summary")
                    state = result.get("state")
                    if state in {"completed","succeeded","delivered","done"}:
                        return json.dumps(result,ensure_ascii=False)
                    if state in {"failed","rejected","cancelled"}:
                        raise APIError(502, "GROKBOT_TASK_FAILED")
                    cancel.wait(.5)
            finally:
                if cancel.is_set() or monotonic()>=deadline:
                    with suppress(httpx.HTTPError):
                        http.post(f"/v2/tasks/{upstream}/cancel",json={},timeout=1)

    def execute(self, ident, engine, slot, work, prompt, actor, token, cancel, timeout):
        start, deadline = perf_counter(), monotonic()+timeout
        tries = []
        output, code, status, live, target = None, None, "failed", False, slot
        try:
            with self.gw.transaction() as db:
                db.execute("UPDATE v2_dispatch_tasks SET status='running',started_at=? WHERE id=? AND status='queued'",
                           (self.gw.clock(),ident))
            checkpoint(cancel,deadline)
            if engine == "codex":
                for selected in self.candidates(slot):
                    checkpoint(cancel,deadline)
                    target = selected
                    attempt_start = perf_counter()
                    try:
                        operation = lambda: command_codex(self.binary, CODEX_HOMES[selected], work,
                                                          self.task_prompt(work,prompt), cancel, deadline, self.runtime)
                        output = self.bridges.invoke(selected, operation, cancel, deadline)
                        live = True
                        break
                    except APIError as exc:
                        code = exc.code
                        if code in {"CODEX_RATE_LIMIT","CODEX_CLI_FAILED"}:
                            live = True
                            if code == "CODEX_RATE_LIMIT":
                                from .intelligence.contextual_router import Context
                                self.aggregation.record_call(selected, Context(), elapsed=perf_counter()-attempt_start,
                                                             failed=True, status=429, sample=False)
                        if code in {"DISPATCH_TIMEOUT","DISPATCH_CANCELLED"}:
                            raise
                    finally:
                        previous = tries[-1]["slot"] if tries else None
                        selected_ms = round((perf_counter()-attempt_start)*1000,3)
                        tries.append({"slot":selected,"status":"succeeded" if output else "failed",
                                      "code":None if output else code,"ms":selected_ms,
                                      "operation":"task","trace_id":ident.removeprefix("dt_"),
                                      "switched_from": previous if previous and previous != selected else None,
                                      "slot_switch": bool(previous and previous != selected)})
                if not output:
                    raise APIError(502,code or "CODEX_SLOT_UNAVAILABLE")
            elif engine == "api":
                http, doc = self.service.complete({"model":slot,"messages":[{"role":"user","content":prompt}],
                                                  "max_tokens":256,"temperature":0}, actor, token,
                                                 cancel=cancel,deadline=deadline)
                if http != 200:
                    raise APIError(http,doc.get("error",{}).get("code","DISPATCH_API_FAILED"))
                choice = doc["choices"][0]
                output = choice["message"]["content"]
                if not output.strip() or choice["finish_reason"] != "stop":
                    raise APIError(502,"DISPATCH_API_INCOMPLETE")
            elif engine == "grokbot":
                target = "grokbot"
                attempt_started = perf_counter()
                try:
                    output = self.bridges.invoke(target, lambda: self.grokbot(ident,prompt,cancel,deadline), cancel, deadline)
                    live = True
                except APIError as exc:
                    code = exc.code
                    raise
                finally:
                    previous = tries[-1]["slot"] if tries else None
                    tries.append({"slot": target, "status": "succeeded" if output else "failed",
                                  "code": None if output else code,
                                  "ms": round((perf_counter()-attempt_started)*1000,3),
                                  "operation": "task", "trace_id": ident.removeprefix("dt_"),
                                  "switched_from": previous if previous and previous != target else None,
                                  "slot_switch": bool(previous and previous != target)})
            else:
                output = command_ag(self.agy,work,self.task_prompt(work,prompt),cancel,deadline,self.runtime)
                live = True
            checkpoint(cancel,deadline)
            if self.service.sensitive(output,(token,)):
                raise APIError(409,"DISPATCH_OUTPUT_REDACTED")
            output, status, code = output[:16000], "succeeded", None
        except (APIError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            output = None
            code = exc.code if isinstance(exc,APIError) else "DISPATCH_FAILED"
            status = "cancelled" if cancel.is_set() else "timed_out" if code=="DISPATCH_TIMEOUT" else "failed"
        finally:
            ms = round((perf_counter()-start)*1000,3)
            with self.lock, self.gw.transaction() as db:
                now = self.gw.clock()
                changed = db.execute("""UPDATE v2_dispatch_tasks SET status=?,finished_at=?,output=?,code=?,slot=?,
                    attempts=?,elapsed_ms=?,live=? WHERE id=? AND status IN ('queued','running')""",
                    (status,now,output,code,target,json.dumps(tries),ms,live,ident)).rowcount
                if changed and tries:
                    http_status = {"succeeded":200, "timed_out":504, "cancelled":499}.get(status, 502)
                    self.bridges.record(db, ident.removeprefix("dt_"), target, ms, http_status, status, tries, now)
                self.active.pop(ident,None)
            if changed and tries:
                self.bridges.committed(now, ident.removeprefix("dt_"), tries)
            if changed and live:
                self.aggregation.record_dispatch(target if engine=="codex" else engine, ms, status=="succeeded", now)
