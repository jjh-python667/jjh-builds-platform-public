#!/usr/bin/env python
"""PAI SQLite 恢复 · 可执行断言 R01–R10。

目的：验证「显式 recover --task」这一人工运维动作满足：

1. 只有显式 SQLite 后端才有 recover；默认文件后端行为不变、拒绝越界操作；
2. 只恢复「lease 已过期 + RUNNING + 低风险动作 + 无审批/凭证绑定」的任务；
   健康租约、终态、非 RUNNING、风险任务全部拒绝，且拒绝时零修改；
3. 恢复在同一事务里完成：FAILED / WORKER_INTERRUPTED、revision 前进、清 lease、
   写审计事件与日志；不写结果、不重跑、不消费审批、不动幂等索引；
4. 旧执行者的迟到写入被 revision/state 栅栏挡住：迟到完成被拒、附属证据不再落库；
5. 子进程故障后重开库：结果不泄漏、审计与幂等记录唯一、审批保持；
6. 重复 recover 与并发 recover 幂等：恰一次生效、不产生重复终态/审计。

所有用例只在本仓库内的临时目录中运行：不迁移真实数据、不联网、不装包。
运行：python checks/verify_recovery.py
退出码 0 = 全部通过；输出同时写入 evidence/sqlite-recovery.log。
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "worker"
CLI = WORKER / "pai_cli.py"
sys.path.insert(0, str(WORKER))
import pai_storage  # noqa: E402
import pai_worker as pw  # noqa: E402

CASES_DIR = None
EVIDENCE = ROOT / "evidence"
BASE_RECORD = json.loads(
    (ROOT / "demo-repo" / "asset-record.json").read_text(encoding="utf-8"))
# 2026-01-01 的固定“过去时钟”：在真实当前时间下，这类任务 claim 出来的 lease
# 必然已过期，于是不用真的等 30 秒再测 recover。
PAST = datetime(2026, 1, 1, tzinfo=timezone.utc)
LINES, PASSED, FAILED = [], [], []


def emit(text=""):
    print(text)
    LINES.append(text)


def check(cid, title, fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - 断言失败要继续跑完
        FAILED.append(cid)
        emit(f"FAIL {cid} {title}: {exc!r}")
        traceback.print_exc()
    else:
        PASSED.append(cid)
        emit(f"PASS {cid} {title}")


# ---------------------------------------------------------------- 临时工作区
def case_root(name, record=None):
    root = CASES_DIR / name
    (root / "demo-repo").mkdir(parents=True, exist_ok=True)
    if record is None:
        record = BASE_RECORD
    if record is not False:
        (root / "demo-repo" / "asset-record.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def db_default(root):
    return Path(root) / "runs" / "pai.sqlite3"


# ---------------------------------------------------------------- CLI 调用
def cli_cmd(root, args, backend="sqlite", db=None):
    command = [sys.executable, "-X", "utf8", str(CLI), "--root", str(root)]
    if backend is not None:
        command += ["--backend", backend]
    if db is not None:
        command += ["--db", str(db)]
    elif backend == "sqlite":
        command += ["--db", str(db_default(root))]
    return command + list(args)


def _payload(stdout):
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                continue
    return None


def run_cli(root, *args, backend="sqlite", db=None, timeout=180):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cli_cmd(root, args, backend, db), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, cwd=str(ROOT),
        timeout=timeout)
    return proc.returncode, _payload(proc.stdout), (proc.stderr or "")


def spawn_cli(root, *args, backend="sqlite", db=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.Popen(
        cli_cmd(root, args, backend, db), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=env, cwd=str(ROOT))


def finish_cli(proc, timeout=180):
    stdout, stderr = proc.communicate(timeout=timeout)
    return proc.returncode, _payload(stdout), stderr


# ---------------------------------------------------------------- 直接读库
def db_rows(db, sql, params=()):
    con = sqlite3.connect(str(db), timeout=10)
    try:
        con.row_factory = sqlite3.Row
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


def db_task(db, task_id):
    rows = db_rows(db, "SELECT body FROM tasks WHERE task_id = ?", (task_id,))
    return json.loads(rows[0]["body"]) if rows else None


def db_events(db, task_id):
    rows = db_rows(db, "SELECT body FROM events WHERE task_id = ? ORDER BY seq",
                   (task_id,))
    return [json.loads(row["body"]) for row in rows]


def db_artifact(db, task_id, name):
    rows = db_rows(db, "SELECT body FROM artifacts WHERE task_id = ? AND name = ?",
                   (task_id, name))
    return json.loads(rows[0]["body"]) if rows else None


def db_log(db, task_id):
    rows = db_rows(db, "SELECT line FROM logs WHERE task_id = ? ORDER BY seq",
                   (task_id,))
    return [row["line"] for row in rows]


def task_counts(db, task_id):
    def count(table):
        return db_rows(db, f"SELECT COUNT(*) AS n FROM {table} "
                           "WHERE task_id = ?", (task_id,))[0]["n"]

    return {
        "events": len(db_events(db, task_id)),
        "logs": len(db_log(db, task_id)),
        "artifacts": count("artifacts"),
        "artifact_lines": count("artifact_lines"),
    }


def global_rows(db):
    """恢复只应改目标任务的 tasks 行 + 事件 + 日志；全局表快照用于证明零副作用。"""
    def rows(table, columns="*"):
        return [dict(row) for row in
                db_rows(db, f"SELECT {columns} FROM {table} ORDER BY 1")]

    return {
        "tasks": rows("tasks"),
        "idem": rows("idem"),
        "approvals": rows("approvals"),
        "nonces": rows("nonces"),
        "counts": {
            table: db_rows(db, f"SELECT COUNT(*) AS n FROM {table}")[0]["n"]
            for table in ("tasks", "events", "artifacts", "artifact_lines",
                          "logs", "idem", "approvals", "nonces")
        },
    }


def snapshot(db, task_id):
    task = db_task(db, task_id)
    return {
        "state": task["state"],
        "revision": task["revision"],
        "lease": task.get("lease"),
        "error": task.get("error"),
        "recovery": task.get("recovery"),
        "result_ref": task.get("result_ref"),
        "updated_at": task.get("updated_at"),
        "counts": task_counts(db, task_id),
        "global": global_rows(db),
    }


def assert_refused_without_change(root, task_id, code, before, *,
                                  expected_exit=2, expected_revision=None):
    """调用 recover，断言被拒绝、退出码/错误码正确、数据库快照逐字段不变。"""
    code_exit, payload, stderr = run_cli(root, "recover", "--task", task_id)
    assert code_exit == expected_exit, (code_exit, payload, stderr)
    assert payload and payload.get("code") == code, (payload, code)
    assert payload["ok"] is False, payload
    after = snapshot(db_default(root), task_id)
    assert after == before, {
        "field": [key for key in before if before[key] != after[key]],
        "before": before, "after": after,
    }
    if expected_revision is not None:
        assert after["revision"] == expected_revision, after
    return payload


# ---------------------------------------------------------------- 引擎 fixture
def engine_payload(root, request_key, kind="asset.validate", params=None,
                   target_scope=None, credential_ref=None, max_attempts=1):
    params = dict(params or {})
    params.setdefault("timeout_s", 5)
    if kind == "asset.validate":
        params.setdefault("asset_path", "demo-repo/asset-record.json")
        record_path = Path(root) / "demo-repo" / "asset-record.json"
        inputs_digest = pw.digest_text(record_path.read_text(encoding="utf-8"))
    else:
        inputs_digest = pw.digest_text("OK")
    return {
        "schema": pw.SCHEMA_TASK,
        "request_key": request_key,
        "action": {
            "kind": kind,
            "target_scope": list(target_scope or ["repo:demo-repo"]),
            "params": params,
            "inputs_digest": inputs_digest,
        },
        "max_attempts": max_attempts,
        "credential_ref": credential_ref,
    }


def open_engine(root, when=None):
    db = db_default(root)
    store = pai_storage.SqliteStore(root, db)
    engine = pw.Engine(root, clock=(lambda: when) if when is not None else None,
                       store=store)
    return engine, db


def queued_task(root, request_key, when=PAST, **kwargs):
    engine, _ = open_engine(root, when)
    try:
        task, _ = engine.create(engine_payload(root, request_key, **kwargs))
        engine.enqueue(task["task_id"])
        return task["task_id"]
    finally:
        engine.close()


def running_task(root, request_key, when=PAST, **kwargs):
    """建任务并推进到 RUNNING（revision=3）；when=PAST 时 lease 在真实时间下已过期。"""
    task_id = queued_task(root, request_key, when, **kwargs)
    engine, _ = open_engine(root, when)
    try:
        task = engine.claim(task_id)
    finally:
        engine.close()
    assert task["state"] == "RUNNING" and task["revision"] == 3, task
    return task_id


def idem_row(root):
    return [dict(row) for row in
            db_rows(db_default(root), "SELECT * FROM idem ORDER BY key_hash")]


# ---------------------------------------------------------------- 子进程脚本
# 子进程 1：claim + 执行（写附属证据）后，在 complete 处硬退出，模拟 Worker 中断。
CRASH_SCRIPT = r"""
import os, sys
sys.path.insert(0, sys.argv[1])
import pai_worker as pw, pai_storage
from datetime import datetime, timezone
root, db, task_id = sys.argv[2], sys.argv[3], sys.argv[4]
past = datetime(2026, 1, 1, tzinfo=timezone.utc)
store = pai_storage.SqliteStore(root, db)
class Crash(pw.Engine):
    def complete(self, task_id, expected_revision, result):
        os._exit(9)
engine = Crash(root, clock=lambda: past, store=store)
engine.run(task_id, pw.Broker())
"""

# 子进程 2：claim 后暂停在「附属证据写入之前」，等父进程完成 recover 再继续，
# 用来验证旧执行者迟到的证据写入与迟到完成都被栅栏挡住。
LATE_SCRIPT = r"""
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import pai_worker as pw, pai_storage
from datetime import datetime, timezone
root, db, task_id, marker, release, out = sys.argv[2:8]
past = datetime(2026, 1, 1, tzinfo=timezone.utc)
store = pai_storage.SqliteStore(root, db)
class Slow(pw.Engine):
    def _execute_asset(self, task, elapsed, expected_revision):
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("claimed")
        deadline = time.time() + 90
        while not os.path.exists(release):
            if time.time() > deadline:
                raise SystemExit(10)
            time.sleep(0.05)
        return super()._execute_asset(task, elapsed, expected_revision)
engine = Slow(root, clock=lambda: past, store=store)
try:
    outcome, final = engine.run(task_id, pw.Broker())
except pw.TransitionError as exc:
    payload = {"outcome": "refused", "code": exc.code,
               "detail": exc.detail,
               "state": engine.get(task_id)["state"]}
    exit_code = 8
except BaseException as exc:  # noqa: BLE001 - 把意外错误带出给父进程判断
    payload = {"outcome": "error", "type": type(exc).__name__,
               "detail": str(exc)}
    exit_code = 9
else:
    payload = {"outcome": outcome, "state": final["state"]}
    exit_code = 0 if outcome == "succeeded" else 1
with open(out, "w", encoding="utf-8") as handle:
    json.dump(payload, handle, ensure_ascii=False)
raise SystemExit(exit_code)
"""


def wait_for_file(path, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if Path(path).exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"等待子进程标记超时：{path}")


# ---------------------------------------------------------------- R01
def r01_cli_explicit_boundary():
    # 文件后端：recover 明确拒绝，既有任务文件逐字节不变，也不创建 SQLite 库。
    root = case_root("R01-file")
    engine = pw.Engine(root, clock=lambda: PAST)
    try:
        task, _ = engine.create(engine_payload(root, "recover-r01-file"))
        engine.enqueue(task["task_id"])
        engine.claim(task["task_id"])
        task_id = task["task_id"]
    finally:
        engine.close()
    task_file = root / "runs" / task_id / "task.json"
    before_bytes = task_file.read_bytes()
    code, payload, err = run_cli(root, "recover", "--task", task_id,
                                 backend=None)
    assert code == 2 and payload["code"] == "RECOVER_REQUIRES_SQLITE", \
        (code, payload, err)
    assert task_file.read_bytes() == before_bytes, "文件后端任务被改动"
    assert not db_default(root).exists(), "文件后端不应创建 SQLite 库"

    # SQLite 显式后端：不存在任务 -> 3；非法 task ID -> 2。首次打开会按需创建空库与
    # schema，但不得写入任何任务数据（tasks/events 计数为 0）。
    root = case_root("R01-sqlite")
    code, payload, err = run_cli(root, "recover", "--task", "tsk_0000000000000000")
    assert code == 3 and payload["code"] == "TASK_NOT_FOUND", (code, payload, err)
    code, payload, err = run_cli(root, "recover", "--task", "../escape")
    assert code == 2 and payload["code"] == "BAD_TASK_ID", (code, payload, err)
    assert db_rows(db_default(root), "SELECT COUNT(*) AS n FROM tasks")[0]["n"] == 0
    assert db_rows(db_default(root), "SELECT COUNT(*) AS n FROM events")[0]["n"] == 0

    # 两套后端数据互不可见：文件后端任务在 SQLite 后端里同样是“不存在”。
    file_task = None
    root_file = case_root("R01-isolation-file")
    engine = pw.Engine(root_file, clock=lambda: PAST)
    try:
        task, _ = engine.create(engine_payload(root_file, "recover-r01-isolation"))
        engine.enqueue(task["task_id"])
        engine.claim(task["task_id"])
        file_task = task["task_id"]
    finally:
        engine.close()
    code, payload, err = run_cli(root_file, "recover", "--task", file_task)
    assert code == 3 and payload["code"] == "TASK_NOT_FOUND", (code, payload, err)


# ---------------------------------------------------------------- R02
def r02_healthy_or_broken_lease_refused():
    root = case_root("R02-healthy")
    # 先建过期 RUNNING，再把租约改成“一小时后到期”，避免用例依赖墙钟：
    # 即使整套测试跑很久，这个租约也仍是健康的。
    task_id = running_task(root, "recover-r02-healthy")
    engine, db = open_engine(root)
    try:
        task = engine.get(task_id)
        task["lease"] = {
            "owner": "worker:local",
            "expires_at": pw.iso(pw.utcnow() + timedelta(hours=1)),
        }
        engine.store.write_task(task)
    finally:
        engine.close()
    task = db_task(db, task_id)
    assert task["state"] == "RUNNING" and task["lease"], task
    before = snapshot(db, task_id)
    assert_refused_without_change(root, task_id, "LEASE_NOT_EXPIRED", before)

    # 缺 expires_at / 坏 expires_at 都无法证明“已过期”：拒绝且零修改。
    root = case_root("R02-broken")
    for name, lease in {
        "missing": {"owner": "worker:local"},
        "malformed": {"owner": "worker:local", "expires_at": "not-a-time"},
        "empty": {"owner": "worker:local", "expires_at": ""},
    }.items():
        task_id = running_task(root, "recover-r02-" + name)
        engine, db = open_engine(root)
        try:
            task = engine.get(task_id)
            task["lease"] = dict(lease)
            engine.store.write_task(task)   # 直接改库构造坏租约，不推进 revision
        finally:
            engine.close()
        before = snapshot(db, task_id)
        assert_refused_without_change(root, task_id, "LEASE_NOT_EXPIRED", before)


# ---------------------------------------------------------------- R03
def r03_terminal_and_non_running_refused():
    root = case_root("R03")

    # QUEUED：还没 claim，不是中断的 RUNNING。
    code, payload, err = run_cli(root, "submit", "--request-key", "recover-r03-queued")
    assert code == 0, (code, payload, err)
    queued = payload["task_id"]
    before = snapshot(db_default(root), queued)
    assert_refused_without_change(root, queued, "RECOVER_NOT_RUNNING", before)

    # AWAITING_APPROVAL：同样不是 RUNNING。
    engine, _ = open_engine(root)
    try:
        waiting, _ = engine.create(engine_payload(
            root, "recover-r03-awaiting",
            kind="system.write_outside_workspace",
            params={"write_paths": ["runs/"]}))
        engine.enqueue(waiting["task_id"])
        engine.request_approval(waiting["task_id"])
        waiting_id = waiting["task_id"]
    finally:
        engine.close()
    before = snapshot(db_default(root), waiting_id)
    assert before["state"] == "AWAITING_APPROVAL", before
    assert_refused_without_change(root, waiting_id, "RECOVER_NOT_RUNNING", before)

    # 三个终态：SUCCEEDED / CANCELLED / FAILED 一律 TERMINAL_IMMUTABLE。
    code, payload, err = run_cli(root, "submit", "--run",
                                 "--request-key", "recover-r03-succeeded")
    assert code == 0, (code, payload, err)
    succeeded = payload["task_id"]

    code, payload, err = run_cli(root, "submit", "--request-key",
                                 "recover-r03-cancelled")
    assert code == 0, (code, payload, err)
    cancelled = payload["task_id"]
    code, payload, err = run_cli(root, "cancel", "--task", cancelled)
    assert code == 0 and payload["state"] == "CANCELLED", (code, payload, err)

    broken = json.loads(json.dumps(BASE_RECORD))
    broken["fields"].pop("swap_gib")
    root_broken = case_root("R03-failed", broken)
    code, payload, err = run_cli(root_broken, "submit", "--run",
                                 "--request-key", "recover-r03-failed")
    assert code == 1 and payload["state"] == "FAILED", (code, payload, err)
    failed_id = payload["task_id"]

    for root_ctx, task_id in ((root, succeeded), (root, cancelled),
                              (root_broken, failed_id)):
        db = db_default(root_ctx)
        before = snapshot(db, task_id)
        assert before["state"] in pw.TERMINAL, before
        assert_refused_without_change(root_ctx, task_id,
                                      "TERMINAL_IMMUTABLE", before)

    # 库级调用方的异常类型契约：终态拒绝与 _guard 一致，抛 TransitionError
    # （CLI 把 ContractViolation/TransitionError 都映射成退出码 2，但库级调用方
    #  只需要捕获 TransitionError 就能覆盖状态机拒绝）。
    engine, _ = open_engine(root)
    try:
        try:
            engine.recover_interrupted(succeeded)
        except pw.TransitionError as exc:
            assert exc.code == "TERMINAL_IMMUTABLE", exc.code
        else:
            raise AssertionError("终态任务的 recover 应抛 TransitionError")
    finally:
        engine.close()


# ---------------------------------------------------------------- R04
def r04_risk_tasks_refused_and_approval_preserved():
    root = case_root("R04")

    # 审批绑定：APPPROVED 且已 claim 成 RUNNING（lease 过期）——仍必须拒绝，
    # 且 approval 行逐字节不变、nonce 未被消耗。
    engine, db = open_engine(root, PAST)
    try:
        task, _ = engine.create(engine_payload(
            root, "recover-r04-approval",
            kind="system.write_outside_workspace",
            params={"write_paths": ["runs/"]}))
        task_id = task["task_id"]
        engine.enqueue(task_id)
        _, approval = engine.request_approval(task_id)
        engine.grant_approval(task_id, approved=True, expires_in_s=300)
        engine.claim(task_id)
        assert engine.get(task_id)["state"] == "RUNNING"
        approval_before = [dict(row) for row in db_rows(
            db, "SELECT approval_id, task_id, body FROM approvals "
                "ORDER BY approval_id")]
    finally:
        engine.close()
    before = snapshot(db, task_id)
    assert before["state"] == "RUNNING" and before["revision"] == 5, before
    assert_refused_without_change(root, task_id, "RECOVER_APPROVAL_BOUND", before)
    after = snapshot(db, task_id)
    assert after["global"]["approvals"] == approval_before, "审批被改动"
    assert after["global"]["counts"]["nonces"] == 0, "恢复尝试消耗了 nonce"

    # 凭证绑定：低风险动作但带 credential_ref（票据只在 broker 内存）——拒绝。
    task_id = running_task(root, "recover-r04-credential", kind="demo.noop",
                           credential_ref="cred://vault/demo")
    before = snapshot(db, task_id)
    assert_refused_without_change(root, task_id, "RECOVER_CREDENTIAL_BOUND", before)

    # 高风险动作本身（即便没有 approval_ref）：保守白名单之外，拒绝。
    task_id = queued_task(root, "recover-r04-unsafe", kind="demo.noop")
    engine, db = open_engine(root, PAST)
    try:
        task = engine.get(task_id)
        revised = dict(task["action"])
        revised["kind"] = "system.write_outside_workspace"
        revised["params"] = {"timeout_s": 5, "write_paths": ["runs/"]}
        engine.revise_action(task_id, revised)
        engine.claim(task_id)
        assert engine.get(task_id)["action"]["kind"] == "system.write_outside_workspace"
    finally:
        engine.close()
    before = snapshot(db, task_id)
    assert before["state"] == "RUNNING" and before["revision"] == 4, before
    assert_refused_without_change(root, task_id, "RECOVER_UNSAFE_ACTION", before)


# ---------------------------------------------------------------- R05
def r05_recover_atomic_and_result_gate():
    root = case_root("R05")
    db = db_default(root)
    key = "recover-r05-key"
    task_id = running_task(root, key)
    before = snapshot(db, task_id)
    assert before["state"] == "RUNNING" and before["counts"] == {
        "events": 3, "logs": 3, "artifacts": 0, "artifact_lines": 0}, before

    code, payload, err = run_cli(root, "recover", "--task", task_id,
                                 "--expected-revision", "3")
    assert code == 0, (code, payload, err)
    assert payload["outcome"] == "recovered", payload
    assert payload["previous_revision"] == 3 and payload["revision"] == 4, payload
    assert payload["state"] == "FAILED" and payload["lease"] is None, payload
    assert payload["error"]["code"] == "WORKER_INTERRUPTED", payload
    assert payload["error"]["source"] == "recover", payload
    assert payload["recovery"]["previous_revision"] == 3, payload
    assert payload["audit"]["event_seq"] == 4, payload

    task = db_task(db, task_id)
    assert task["state"] == "FAILED" and task["revision"] == 4, task
    assert task["lease"] is None and task["result_ref"] is None, task
    assert task["error"]["code"] == "WORKER_INTERRUPTED", task
    assert task["recovery"]["previous_revision"] == 3, task

    events = db_events(db, task_id)
    assert [event["seq"] for event in events] == [1, 2, 3, 4], events
    assert events[-1]["type"] == "state.transition", events[-1]
    assert events[-1]["from"] == "RUNNING" and events[-1]["to"] == "FAILED", events[-1]
    assert events[-1]["revision"] == 4, events[-1]
    assert events[-1]["actor"] == "human:manual-recover", events[-1]
    logs = db_log(db, task_id)
    assert len(logs) == 4 and "|WORKER_INTERRUPTED|recovered|" in logs[-1], logs
    assert db_artifact(db, task_id, "result.json") is None, "恢复不应产生结果"

    # 既有全局表只有目标任务的 tasks 行变化：idem / approvals / nonces 原样。
    after = snapshot(db, task_id)
    assert after["global"]["idem"] == before["global"]["idem"], "幂等索引被改动"
    assert after["global"]["approvals"] == before["global"]["approvals"]
    assert after["global"]["nonces"] == before["global"]["nonces"]

    # 结果门禁：FAILED 任务即使有日志/事件也不发布结果。
    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 1 and result["ok"] is False and "result" not in result, \
        (code, result, err)

    # status 暴露只读现场：失败码、清空后的 lease、恢复记录。
    code, status_payload, err = run_cli(root, "status", "--task", task_id)
    assert code == 0 and status_payload["state"] == "FAILED", (code, status_payload, err)
    assert status_payload["error"]["code"] == "WORKER_INTERRUPTED", status_payload
    assert status_payload["lease"] is None, status_payload
    assert status_payload["recovery"]["previous_revision"] == 3, status_payload

    # 同 key 仍指向旧记录（dedup，不新建任务）；--run 不重跑。
    counts = after["global"]["counts"]
    code, replay, err = run_cli(root, "submit", "--request-key", key)
    assert code == 0 and replay["dedup"] is True, (code, replay, err)
    assert replay["task_id"] == task_id and replay["state"] == "FAILED", replay
    code, replay, err = run_cli(root, "submit", "--run", "--request-key", key)
    assert code == 1 and replay["outcome"] == "reused_failed", (code, replay, err)
    assert replay["task_id"] == task_id, replay
    assert global_rows(db)["counts"] == counts, "同 key 重放产生了新记录"

    # 也不允许对已恢复任务直接“再跑一次”：终态不可逆，零重跑。
    code, ran, err = run_cli(root, "run", "--task", task_id)
    assert code == 2 and ran["code"] == "TERMINAL_IMMUTABLE", (code, ran, err)
    assert snapshot(db, task_id) == after, "run 拒绝路径改动了记录"

    # 正常人工重新提交使用新 key：新任务独立成功。
    code, fresh, err = run_cli(root, "submit", "--run",
                               "--request-key", key + "-retry")
    assert code == 0 and fresh["state"] == "SUCCEEDED", (code, fresh, err)
    assert fresh["task_id"] != task_id, fresh
    assert global_rows(db)["counts"]["tasks"] == counts["tasks"] + 1


# ---------------------------------------------------------------- R06
def r06_duplicate_recover_and_revision_cas():
    root = case_root("R06")
    db = db_default(root)
    task_id = running_task(root, "recover-r06-dup")
    code, payload, err = run_cli(root, "recover", "--task", task_id)
    assert code == 0 and payload["revision"] == 4, (code, payload, err)
    after_first = snapshot(db, task_id)

    # 重复 recover：终态拒绝，不产生第二条审计/日志，状态与 revision 不变。
    for _ in range(2):
        code, payload, err = run_cli(root, "recover", "--task", task_id)
        assert code == 2 and payload["code"] == "TERMINAL_IMMUTABLE", \
            (code, payload, err)
        assert snapshot(db, task_id) == after_first, "重复 recover 改动了记录"
    assert db_task(db, task_id)["error"]["code"] == "WORKER_INTERRUPTED"

    # expected-revision CAS 不匹配：REVISION_CONFLICT，零修改。
    other = running_task(root, "recover-r06-cas")
    before = snapshot(db, other)
    code, payload, err = run_cli(root, "recover", "--task", other,
                                 "--expected-revision", "99")
    assert code == 2 and payload["code"] == "REVISION_CONFLICT", (code, payload, err)
    assert snapshot(db, other) == before, "CAS 失败仍改动了任务"

    # 防御性一致性：RUNNING 任务若被外部塞进 result.json，说明库不一致，
    # 交给人工检查（RECOVER_RESULT_PRESENT），不自动覆盖。
    tampered = running_task(root, "recover-r06-result-present")
    engine, _ = open_engine(root)
    try:
        engine.store.write_artifact(tampered, "result.json",
                                    {"task_id": tampered, "state": "RUNNING"})
    finally:
        engine.close()
    before = snapshot(db, tampered)
    assert before["counts"]["artifacts"] == 1, before
    assert_refused_without_change(root, tampered, "RECOVER_RESULT_PRESENT", before)

    # 损坏的记录：非法 JSON，以及“合法 JSON 但不是任务对象”。退出码仍是 2、
    # 无 traceback、不改写该行，也不给该任务新增事件/日志。
    for name, body in {"bad-json": "{not-json", "not-task": "[]"}.items():
        corrupt_root = case_root("R06-corrupt-" + name)
        corrupt_id = running_task(corrupt_root, "recover-r06-corrupt-" + name)
        before = task_counts(db_default(corrupt_root), corrupt_id)
        con = sqlite3.connect(str(db_default(corrupt_root)), timeout=10)
        try:
            con.execute("UPDATE tasks SET body = ? WHERE task_id = ?",
                        (body, corrupt_id))
            con.commit()
        finally:
            con.close()
        code, payload, err = run_cli(corrupt_root, "recover", "--task", corrupt_id)
        assert code == 2 and payload["code"] == "RECOVER_STORE_UNAVAILABLE", \
            (name, code, payload, err)
        assert "Traceback" not in err, (name, err)
        con = sqlite3.connect(str(db_default(corrupt_root)), timeout=10)
        try:
            saved = con.execute("SELECT body FROM tasks WHERE task_id = ?",
                                (corrupt_id,)).fetchone()[0]
        finally:
            con.close()
        assert saved == body, (name, "拒绝路径改写了损坏记录")
        assert task_counts(db_default(corrupt_root), corrupt_id) == before, \
            (name, "损坏记录场景新增了事件/日志")

    # 数据库文件本身损坏（不是 SQLite 库）：建库期错误也必须以退出码 2 收尾，
    # 不能 traceback + 退出码 1。
    broken_root = case_root("R06-broken-db")
    db_path = db_default(broken_root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b"this is not a sqlite database")
    code, payload, err = run_cli(broken_root, "recover",
                                 "--task", "tsk_0000000000000000")
    assert code == 2 and payload["code"] == "STORE_UNAVAILABLE", (code, payload, err)
    assert "Traceback" not in err, err
    assert db_path.read_bytes() == b"this is not a sqlite database", "损坏库被改写"


# ---------------------------------------------------------------- R07
def r07_crash_reopen_recover_idempotent():
    root = case_root("R07")
    db = db_default(root)
    key = "recover-r07-crash"
    task_id = queued_task(root, key)

    # 同一库里放一个“审批见证”任务：它不应被 recover 触碰。
    engine, _ = open_engine(root, PAST)
    try:
        witness, _ = engine.create(engine_payload(
            root, "recover-r07-witness",
            kind="system.write_outside_workspace",
            params={"write_paths": ["runs/"]}))
        witness_id = witness["task_id"]
        engine.enqueue(witness_id)
        engine.request_approval(witness_id)
        engine.grant_approval(witness_id, approved=True, expires_in_s=300)
        witness_before = db_task(db, witness_id)
        approvals_before = [dict(row) for row in db_rows(
            db, "SELECT approval_id, task_id, body FROM approvals "
                "ORDER BY approval_id")]
    finally:
        engine.close()
    assert witness_before["state"] == "QUEUED" and witness_before["approval_ref"], \
        witness_before

    # 子进程：claim + 写附属证据后，在 complete 处硬退出（模拟 Worker 崩溃）。
    proc = subprocess.run(
        [sys.executable, "-c", CRASH_SCRIPT, str(WORKER), str(root), str(db),
         task_id],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120)
    assert proc.returncode == 9, (proc.returncode, proc.stdout, proc.stderr)

    # 重开库：状态仍 RUNNING、revision 未变、没有结果；附属证据是“终态事务前”
    # 写的孤儿产物（不会被发布），这正是 recover 必须处理的中断现场。
    task = db_task(db, task_id)
    assert task["state"] == "RUNNING" and task["revision"] == 3, task
    assert db_artifact(db, task_id, "result.json") is None, "崩溃后出现半提交结果"
    assert db_artifact(db, task_id, "asset-summary.json") is not None, \
        "预期执行器在终态事务前写过附属证据"
    assert len(db_events(db, task_id)) == 3, db_events(db, task_id)

    # 崩溃现场即使有附属证据，也不是“结果”：CLI 结果门禁拒绝发布。
    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 1 and result["ok"] is False and "result" not in result, \
        (code, result, err)
    code, status_payload, err = run_cli(root, "status", "--task", task_id)
    assert code == 0 and status_payload["state"] == "RUNNING", \
        (code, status_payload, err)
    assert status_payload["summary_present"] is True, status_payload
    assert status_payload["result_present"] is False, status_payload

    code, payload, err = run_cli(root, "recover", "--task", task_id)
    assert code == 0 and payload["state"] == "FAILED", (code, payload, err)
    recovered = snapshot(db, task_id)
    assert recovered["revision"] == 4 and recovered["lease"] is None, recovered
    assert len(db_events(db, task_id)) == 4, db_events(db, task_id)
    assert db_artifact(db, task_id, "result.json") is None, "恢复产生了结果"

    # 迟到完成（旧执行者持有 revision=3）：TERMINAL_IMMUTABLE，且不写结果/事件/日志。
    engine, _ = open_engine(root)
    try:
        try:
            engine.complete(task_id, 3,
                            {"exit_code": 0, "matched": True, "duration_ms": 0})
        except pw.TransitionError as exc:
            assert exc.code == "TERMINAL_IMMUTABLE", exc.code
        else:
            raise AssertionError("迟到完成没有被拒绝")
    finally:
        engine.close()
    assert snapshot(db, task_id) == recovered, "迟到完成污染了最终记录"
    assert db_artifact(db, task_id, "result.json") is None

    # 重复 recover：拒绝且不新增审计。
    code, payload, err = run_cli(root, "recover", "--task", task_id)
    assert code == 2 and payload["code"] == "TERMINAL_IMMUTABLE", (code, payload, err)
    assert snapshot(db, task_id) == recovered, "重复 recover 改动了记录"

    # 结果门禁：CLI 不发布 FAILED 任务的结果。
    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 1 and result["ok"] is False and "result" not in result, \
        (code, result, err)

    # 幂等与审计：同 key 仍只指向旧记录；恢复审计恰一条。
    assert len(idem_row(root)) == 2, idem_row(root)
    logs = db_log(db, task_id)
    assert sum("|WORKER_INTERRUPTED|recovered|" in line for line in logs) == 1, logs
    code, replay, err = run_cli(root, "submit", "--run", "--request-key", key)
    assert code == 1 and replay["dedup"] is True, (code, replay, err)
    assert replay["task_id"] == task_id and replay["outcome"] == "reused_failed", replay
    assert len(global_rows(db)["tasks"]) == 2, "同 key 恢复后新建了任务"

    # 审批保持：见证任务与其审批行逐字节不变，nonce 未被消耗。
    assert db_task(db, witness_id) == witness_before, "审批见证任务被改动"
    assert [dict(row) for row in db_rows(
        db, "SELECT approval_id, task_id, body FROM approvals ORDER BY approval_id")] \
        == approvals_before, "审批被改动"
    assert global_rows(db)["counts"]["nonces"] == 0, "审批 nonce 被消耗"

    # 正常人工重新提交用新 key：新任务可成功。
    code, fresh, err = run_cli(root, "submit", "--run", "--request-key", key + "-new")
    assert code == 0 and fresh["state"] == "SUCCEEDED", (code, fresh, err)
    assert fresh["task_id"] != task_id, fresh


# ---------------------------------------------------------------- R08
def r08_late_executor_fenced_out():
    root = case_root("R08")
    db = db_default(root)
    task_id = queued_task(root, "recover-r08-late")
    marker = CASES_DIR / "R08-marker.txt"
    release = CASES_DIR / "R08-release.txt"
    out_file = CASES_DIR / "R08-executor.json"
    for path in (marker, release, out_file):
        if path.exists():
            path.unlink()

    proc = subprocess.Popen(
        [sys.executable, "-c", LATE_SCRIPT, str(WORKER), str(root), str(db),
         task_id, str(marker), str(release), str(out_file)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        encoding="utf-8", errors="replace", cwd=str(ROOT))
    try:
        wait_for_file(marker)
        # 旧执行者已 claim（revision=3）但还没写任何证据；此时 recover 抢占。
        assert db_task(db, task_id)["state"] == "RUNNING", db_task(db, task_id)
        assert task_counts(db, task_id) == {
            "events": 3, "logs": 3, "artifacts": 0, "artifact_lines": 0}, \
            task_counts(db, task_id)

        code, payload, err = run_cli(root, "recover", "--task", task_id)
        assert code == 0 and payload["revision"] == 4, (code, payload, err)
        recovered = snapshot(db, task_id)

        release.write_text("go", encoding="utf-8")
        stdout, stderr = proc.communicate(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
    assert proc.returncode == 8, (proc.returncode, stdout, stderr)
    executor = json.loads(out_file.read_text(encoding="utf-8"))
    assert executor["outcome"] == "refused", executor
    assert executor["code"] == "TERMINAL_IMMUTABLE", executor
    assert executor["state"] == "FAILED", executor

    # 关键断言：旧执行者恢复后既没写成附属证据，也没写成结果/事件/日志。
    after = snapshot(db, task_id)
    assert after == recovered, {
        "field": [key for key in recovered if recovered[key] != after[key]],
        "before": recovered, "after": after,
    }
    assert after["counts"] == {"events": 4, "logs": 4, "artifacts": 0,
                               "artifact_lines": 0}, after["counts"]
    assert db_artifact(db, task_id, "result.json") is None
    assert db_artifact(db, task_id, "asset-summary.json") is None
    assert not any("|ASSET_OK|" in line for line in db_log(db, task_id))
    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 1 and result["ok"] is False and "result" not in result, \
        (code, result, err)

    # 栅栏只拦“失权的旧执行者”：同一数据库里新的合法执行仍能正常写证据并成功，
    # 证明 R08 的“零写入”不是栅栏把所有写入都关死了。
    code, fresh, err = run_cli(root, "submit", "--run",
                               "--request-key", "recover-r08-fresh")
    assert code == 0 and fresh["state"] == "SUCCEEDED", (code, fresh, err)
    fresh_id = fresh["task_id"]
    assert fresh_id != task_id, fresh
    assert db_artifact(db, fresh_id, "asset-summary.json") is not None, \
        "正常执行器的证据写入被误伤"
    assert db_artifact(db, fresh_id, "result.json") is not None, fresh


# ---------------------------------------------------------------- R09
def r09_concurrent_recover_exactly_once():
    root = case_root("R09")
    db = db_default(root)
    task_id = running_task(root, "recover-r09-race")

    first = spawn_cli(root, "recover", "--task", task_id)
    second = spawn_cli(root, "recover", "--task", task_id)
    code_a, out_a, err_a = finish_cli(first)
    code_b, out_b, err_b = finish_cli(second)
    assert sorted([code_a, code_b]) == [0, 2], \
        (code_a, code_b, out_a, out_b, err_a, err_b)
    winner, loser = (out_a, out_b) if code_a == 0 else (out_b, out_a)
    assert winner["outcome"] == "recovered" and loser["code"] == \
        "TERMINAL_IMMUTABLE", (winner, loser)

    task = db_task(db, task_id)
    assert task["state"] == "FAILED" and task["revision"] == 4, task
    events = db_events(db, task_id)
    assert [event["seq"] for event in events] == [1, 2, 3, 4], events
    assert sum(1 for event in events if event["to"] == "FAILED") == 1, events
    logs = db_log(db, task_id)
    assert sum("|WORKER_INTERRUPTED|recovered|" in line for line in logs) == 1, logs
    assert global_rows(db)["counts"]["events"] == 4


# ---------------------------------------------------------------- R10
def r10_file_backend_unchanged():
    root = case_root("R10")
    # 默认文件后端：既有提交/执行路径不变（recover 之外的一切照旧）。
    code, payload, err = run_cli(root, "submit", "--run",
                                 "--request-key", "recover-r10-file",
                                 backend=None)
    assert code == 0 and payload["state"] == "SUCCEEDED", (code, payload, err)
    task_id = payload["task_id"]
    task_file = root / "runs" / task_id / "task.json"
    ledger = root / "runs" / task_id / "ledger.jsonl"
    assert task_file.exists() and ledger.exists(), "默认文件后端布局被改动"
    assert not db_default(root).exists(), "默认后端不应建 SQLite 库"
    task_bytes = task_file.read_bytes()
    ledger_bytes = ledger.read_bytes()

    # 在文件后端造一个“过期 RUNNING”，recover 必须拒绝且文件逐字节不变。
    engine = pw.Engine(root, clock=lambda: PAST)
    try:
        task, _ = engine.create(engine_payload(root, "recover-r10-running"))
        engine.enqueue(task["task_id"])
        engine.claim(task["task_id"])
        running_id = task["task_id"]
    finally:
        engine.close()
    running_file = root / "runs" / running_id / "task.json"
    running_before = running_file.read_bytes()
    code, payload, err = run_cli(root, "recover", "--task", running_id,
                                 backend=None)
    assert code == 2 and payload["code"] == "RECOVER_REQUIRES_SQLITE", \
        (code, payload, err)
    assert running_file.read_bytes() == running_before, "拒绝路径改动了文件后端任务"
    assert task_file.read_bytes() == task_bytes and ledger.exists()
    assert ledger.read_bytes() == ledger_bytes


# ---------------------------------------------------------------- 入口
def main():
    global CASES_DIR
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="pai-recovery-check-") as work:
        CASES_DIR = Path(work)
        return run_checks()


def run_checks():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    emit(f"# PAI SQLite recovery verify @ {pw.iso(pw.utcnow())}")
    emit(f"# cwd: {ROOT}")
    emit(f"# python: {sys.version.split()[0]} ({sys.executable})")
    emit(f"# sqlite: {sqlite3.sqlite_version}")
    emit("# command: python checks/verify_recovery.py")
    emit()
    check("R01", "CLI 显式边界：文件后端拒绝、不存在/坏 ID、零修改",
          r01_cli_explicit_boundary)
    check("R02", "租约判定：健康/缺失/坏租约一律拒绝且零修改",
          r02_healthy_or_broken_lease_refused)
    check("R03", "状态判定：QUEUED/AWAITING_APPROVAL 与三种终态一律拒绝",
          r03_terminal_and_non_running_refused)
    check("R04", "风险判定：审批绑定/凭证绑定/高风险动作拒绝，审批保持",
          r04_risk_tasks_refused_and_approval_preserved)
    check("R05", "恢复原子性：FAILED/INTERRUPTED、revision+1、清 lease、审计、结果门禁、同 key",
          r05_recover_atomic_and_result_gate)
    check("R06", "重复 recover 与 expected-revision CAS：拒绝且不重复审计",
          r06_duplicate_recover_and_revision_cas)
    check("R07", "子进程崩溃后重开库：恢复、迟到完成、幂等与审计、审批保持",
          r07_crash_reopen_recover_idempotent)
    check("R08", "迟到执行者栅栏：recover 后附属证据与完成写入被丢弃",
          r08_late_executor_fenced_out)
    check("R09", "并发双 recover：恰一次生效、一次拒绝、审计唯一",
          r09_concurrent_recover_exactly_once)
    check("R10", "默认文件后端兼容：布局与字节不变，recover 拒绝",
          r10_file_backend_unchanged)

    summary = {"suite": "pai-recovery", "passed": len(PASSED),
               "failed": len(FAILED), "failed_ids": FAILED}
    emit()
    emit(json.dumps(summary, ensure_ascii=False))
    exit_code = 0 if not FAILED else 1
    emit(f"# exit: {exit_code}")
    (EVIDENCE / "sqlite-recovery.log").write_text(
        "\n".join(LINES) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())