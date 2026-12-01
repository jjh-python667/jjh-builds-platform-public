#!/usr/bin/env python
"""PAI SQLite 集成 · 可执行断言 S01–S12。

目的：验证「显式 SQLite 后端」满足核心验收：
1. 显式选项才启用（默认仍是文件后端）；
2. CLI 提交 / 执行 / 查询跨进程可用；
3. 成功结果、任务状态、审计事件、运行日志在同一事务提交或回滚；
4. 幂等键与高风险审批语义在新后端保持不变；
5. 数据库路径边界、缺少任务等错误路径明确。

所有用例只在本仓库内的临时目录中运行：不迁移真实数据、不联网、不装包。
运行：python checks/verify_sqlite.py
退出码 0 = 全部通过；输出同时写入 evidence/sqlite-integration.log。
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import traceback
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


# ---------------------------------------------------------------- 工具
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


def cli_cmd(root, args, backend="sqlite", db=None):
    command = [sys.executable, "-X", "utf8", str(CLI), "--root", str(root)]
    if backend is not None:
        command += ["--backend", backend]
    if db is not None:
        command += ["--db", str(db)]
    elif backend == "sqlite":
        command += ["--db", str(db_default(root))]
    return command + list(args)


def run_cli(root, *args, backend="sqlite", db=None, timeout=180):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        cli_cmd(root, args, backend, db), capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, cwd=str(ROOT),
        timeout=timeout)
    payload = None
    for line in reversed((proc.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    return proc.returncode, payload, (proc.stderr or "")


def spawn_cli(root, *args, backend="sqlite", db=None):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.Popen(
        cli_cmd(root, args, backend, db), stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
        errors="replace", env=env, cwd=str(ROOT))


def finish_cli(proc, timeout=180):
    stdout, stderr = proc.communicate(timeout=timeout)
    payload = None
    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    return proc.returncode, payload, stderr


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


def immediate_children(root):
    """列出 runs/ 下的直接子项（sqlite 后端应只有数据库文件）。"""
    runs = Path(root) / "runs"
    if not runs.is_dir():
        return []
    return sorted(p for p in runs.iterdir())


# ---------------------------------------------------------------- 引擎级 fixture
def engine_payload(root, request_key, kind="asset.validate", params=None,
                   target_scope=None):
    params = dict(params or {})
    if "timeout_s" not in params:
        params["timeout_s"] = 5
    if kind == "asset.validate":
        record_path = Path(root) / "demo-repo" / "asset-record.json"
        params.setdefault("asset_path", "demo-repo/asset-record.json")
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
        "max_attempts": 1,
        "credential_ref": None,
    }


def open_engine(root):
    db = db_default(root)
    store = pai_storage.SqliteStore(root, db)
    engine = pw.Engine(root, store=store)
    return engine, db


def create_queued(root, request_key):
    """建任务并推进到 RUNNING（revision=3），供事务/崩溃用例使用。"""
    engine, db = open_engine(root)
    task, _ = engine.create(engine_payload(root, request_key))
    engine.enqueue(task["task_id"])
    running = engine.claim(task["task_id"])
    assert running["state"] == "RUNNING" and running["revision"] == 3, running
    return engine, db, task["task_id"]


# ---------------------------------------------------------------- S01
def s01_cli_cross_process():
    root = case_root("S01")
    db = db_default(root)
    code, out, err = run_cli(root, "submit", "--request-key", "sqlite-s01-提交")
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    assert out["state"] == "QUEUED" and out["dedup"] is False, out
    assert db.exists(), "SQLite 数据库未创建"
    assert not (root / "runs" / task_id).exists(), "sqlite 后端不应再落任务文件"

    code, status, err = run_cli(root, "status", "--task", task_id)
    assert code == 0 and status["state"] == "QUEUED", (code, status, err)
    assert status["ledger_events"] == 2, status

    code, ran, err = run_cli(root, "run", "--task", task_id)
    assert code == 0, (code, ran, err)
    assert ran["outcome"] == "succeeded" and ran["state"] == "SUCCEEDED", ran

    code, status, err = run_cli(root, "status", "--task", task_id)
    assert code == 0, (code, status, err)
    assert status["state"] == "SUCCEEDED" and status["revision"] == 4, status
    assert status["result_present"] and status["summary_present"], status
    assert status["report_present"] and status["ledger_events"] == 4, status

    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 0, (code, result, err)
    assert result["result"]["exit_code"] == 0, result
    assert result["asset_summary"]["field_valid"] == 10, result

    code, listed, err = run_cli(root, "list")
    assert code == 0 and listed["count"] == 1, (code, listed, err)

    code, replay, err = run_cli(root, "submit", "--run",
                                "--request-key", "sqlite-s01-提交")
    assert code == 0 and replay["dedup"] is True, (code, replay, err)
    assert replay["outcome"] == "reused_succeeded", replay
    assert replay["task_id"] == task_id, replay


# ---------------------------------------------------------------- S02
def s02_db_audit_consistency():
    root = case_root("S02")
    code, out, err = run_cli(root, "submit", "--run",
                             "--request-key", "sqlite-s02-审计")
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    db = db_default(root)

    assert db_rows(db, "PRAGMA journal_mode")[0][0].lower() == "wal"
    task = db_task(db, task_id)
    assert task["state"] == "SUCCEEDED" and task["revision"] == 4, task
    events = db_events(db, task_id)
    assert [event["seq"] for event in events] == [1, 2, 3, 4], events
    assert len({event["event_id"] for event in events}) == 4, events
    assert events[-1]["type"] == "state.transition", events[-1]
    assert events[-1]["to"] == "SUCCEEDED", events[-1]
    assert events[-1]["revision"] == task["revision"] == 4, events[-1]
    result = db_artifact(db, task_id, "result.json")
    assert result is not None and result["task_id"] == task_id, result
    assert result["state"] == "SUCCEEDED", result
    assert result["attempt"] == task["attempt"], result
    assert db_artifact(db, task_id, "asset-summary.json")["field_valid"] == 10
    assert db_artifact(db, task_id, "asset-report.json")["ok"] is True
    logs = db_log(db, task_id)
    assert any("|ASSET_OK|" in line for line in logs), logs
    assert any("|SUCCEEDED|" in line for line in logs), logs
    assert len(logs) == 5, logs


# ---------------------------------------------------------------- S03
def s03_transaction_rollback_on_error():
    root = case_root("S03")
    engine, db, task_id = create_queued(root, "sqlite-s03-rollback")
    revision = engine.get(task_id)["revision"]
    before_events = engine.ledger(task_id)
    original = engine.store.write_task

    def boom(_task):
        raise RuntimeError("injected failure after result write")

    engine.store.write_task = boom
    try:
        engine.complete(task_id, revision,
                        {"exit_code": 0, "matched": True, "duration_ms": 0})
    except RuntimeError as exc:
        assert "injected failure" in str(exc), exc
    else:
        raise AssertionError("注入失败没有向外传播")
    finally:
        engine.store.write_task = original
        engine.close()

    # 重新打开：同一事务里的 result 写入、状态变更、事件与日志都应被回滚。
    engine2, _ = open_engine(root)
    try:
        task = engine2.get(task_id)
        assert task["state"] == "RUNNING", task
        assert task["revision"] == revision, task
        assert engine2.store.read_artifact(task_id, "result.json") is None
        assert engine2.ledger(task_id) == before_events
        assert len(engine2.store.read_log(task_id)) == 3
        # 失败恢复后再执行能正常提交，四个产物同时可见。
        outcome, done = engine2.complete(
            task_id, revision, {"exit_code": 0, "matched": True, "duration_ms": 1})
        assert outcome == "succeeded", done
        assert engine2.store.read_artifact(task_id, "result.json") is not None
        assert engine2.get(task_id)["state"] == "SUCCEEDED"
        assert len(engine2.ledger(task_id)) == 4
        assert any("|SUCCEEDED|" in line
                   for line in engine2.store.read_log(task_id))
    finally:
        engine2.close()


# ---------------------------------------------------------------- S04
def s04_transaction_rollback_on_process_crash():
    root = case_root("S04")
    engine, db, task_id = create_queued(root, "sqlite-s04-crash")
    revision = engine.get(task_id)["revision"]
    engine.close()

    # 子进程在「result 已写入同一事务、任务状态尚未提交」的位置硬退出；
    # 重开数据库后不得看到半提交状态。
    script = (
        "import os, sys\n"
        "sys.path.insert(0, sys.argv[5])\n"
        "import pai_worker as pw, pai_storage\n"
        "store = pai_storage.SqliteStore(sys.argv[1], sys.argv[2])\n"
        "engine = pw.Engine(sys.argv[1], store=store)\n"
        "engine.store.write_task = lambda task: os._exit(7)\n"
        "engine.complete(sys.argv[3], int(sys.argv[4]),"
        " {'exit_code': 0, 'matched': True, 'duration_ms': 0})\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script, str(root), str(db), task_id,
         str(revision), str(WORKER)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        timeout=120)
    assert proc.returncode == 7, (proc.returncode, proc.stdout, proc.stderr)

    engine2, _ = open_engine(root)
    try:
        task = engine2.get(task_id)
        assert task["state"] == "RUNNING", task
        assert task["revision"] == revision, task
        assert engine2.store.read_artifact(task_id, "result.json") is None
        assert len(engine2.ledger(task_id)) == 3
    finally:
        engine2.close()


# ---------------------------------------------------------------- S05
def s05_approval_semantics_preserved():
    root = case_root("S05")
    engine, db = open_engine(root)

    def high_risk(request_key):
        task, _ = engine.create(engine_payload(
            root, request_key, kind="system.write_outside_workspace",
            params={"write_paths": ["runs/"]}))
        engine.enqueue(task["task_id"])
        return task["task_id"]

    try:
        unapproved = high_risk("sqlite-s05-no-approved")
        outcome, done = engine.run(unapproved, pw.Broker())
        assert outcome == "failed" and done["error"]["code"] == "APPROVAL_REQUIRED", \
            done

        approved = high_risk("sqlite-s05-approved")
        _, approval = engine.request_approval(approved)
        engine.grant_approval(approved, approved=True, expires_in_s=300)
        outcome, done = engine.run(approved, pw.Broker())
        assert outcome == "succeeded", done
        journal = engine.store.read_artifact_lines(approved,
                                                   "effect-journal.jsonl")
        assert len(journal) == 1, journal
        assert journal[0]["approval_id"] == approval["approval_id"], journal
        assert db_artifact(db, approved, "result.json")["approval_id"] == \
            approval["approval_id"]

        # nonce 单次使用：同一审批第二次校验必须 APPROVAL_REPLAY。
        snapshot = engine.get(approved)
        ok, code = engine.verify_approval(snapshot)
        assert ok is False and code == "APPROVAL_REPLAY", code
        nonces = db_rows(db, "SELECT COUNT(*) AS n FROM nonces")
        assert nonces[0]["n"] == 1, nonces

        expired = high_risk("sqlite-s05-expired")
        engine.request_approval(expired)
        engine.grant_approval(expired, approved=True, expires_in_s=-10)
        outcome, done = engine.run(expired, pw.Broker())
        assert outcome == "failed" and done["error"]["code"] == "APPROVAL_EXPIRED", \
            done

        mismatch = high_risk("sqlite-s05-action-mismatch")
        engine.request_approval(mismatch)
        engine.grant_approval(mismatch, approved=True, expires_in_s=300)
        revised = dict(engine.get(mismatch)["action"])
        revised["target_scope"] = ["repo:other"]
        engine.revise_action(mismatch, revised)
        outcome, done = engine.run(mismatch, pw.Broker())
        assert outcome == "failed" and \
            done["error"]["code"] == "APPROVAL_ACTION_MISMATCH", done

        rejected = high_risk("sqlite-s05-rejected")
        engine.request_approval(rejected)
        engine.grant_approval(rejected, approved=False)
        final = engine.get(rejected)
        assert final["state"] == "FAILED", final
        assert final["error"]["code"] == "APPROVAL_REJECTED", final
        approvals = db_rows(db, "SELECT COUNT(*) AS n FROM approvals")
        assert approvals[0]["n"] == 4, approvals
    finally:
        engine.close()


# ---------------------------------------------------------------- S06
def s06_failure_path_audit():
    record = json.loads(json.dumps(BASE_RECORD))
    record["fields"].pop("swap_gib")
    root = case_root("S06", record)
    code, out, err = run_cli(root, "submit", "--run",
                             "--request-key", "sqlite-s06-fail")
    assert code == 1, (code, out, err)
    task_id = out["task_id"]
    assert out["state"] == "FAILED", out
    assert out["error"]["code"] == "ASSET_VALIDATION_FAILED", out
    db = db_default(root)
    assert db_artifact(db, task_id, "result.json") is None
    report = db_artifact(db, task_id, "asset-report.json")
    assert report["ok"] is False and report["issue_count"] == 1, report
    events = db_events(db, task_id)
    assert len(events) == 4 and events[-1]["to"] == "FAILED", events
    assert any("|ASSET_INVALID|" in line for line in db_log(db, task_id))
    code, result, err = run_cli(root, "result", "--task", task_id)
    assert code == 1 and result["ok"] is False, (code, result, err)
    assert "result" not in result, result


# ---------------------------------------------------------------- S07
def s07_cancel_cross_process():
    root = case_root("S07")
    code, out, err = run_cli(root, "submit", "--request-key", "sqlite-s07-cancel")
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    code, cancelled, err = run_cli(root, "cancel", "--task", task_id)
    assert code == 0 and cancelled["outcome"] == "cancelled", (code, cancelled, err)
    assert cancelled["state"] == "CANCELLED", cancelled
    code, ran, err = run_cli(root, "run", "--task", task_id)
    assert code == 2, (code, ran, err)
    code, again, err = run_cli(root, "cancel", "--task", task_id)
    assert code == 0 and again["outcome"] == "ignored", (code, again, err)
    db = db_default(root)
    events = db_events(db, task_id)
    assert len(events) == 4, events
    terminals = [event for event in events
                 if event["type"] == "state.transition"
                 and event["to"] == "CANCELLED"]
    assert len(terminals) == 1, terminals
    assert db_artifact(db, task_id, "result.json") is None


# ---------------------------------------------------------------- S08
def s08_concurrent_run_cross_process():
    root = case_root("S08")
    db = db_default(root)
    code, out, err = run_cli(root, "submit", "--request-key", "sqlite-s08-race")
    assert code == 0, (code, out, err)
    task_id = out["task_id"]

    first = spawn_cli(root, "run", "--task", task_id)
    second = spawn_cli(root, "run", "--task", task_id)
    code_a, out_a, err_a = finish_cli(first)
    code_b, out_b, err_b = finish_cli(second)
    results = sorted([code_a, code_b])
    assert results == [0, 2], (results, out_a, out_b, err_a, err_b)
    winner = out_a if code_a == 0 else out_b
    assert winner["outcome"] == "succeeded", winner
    events = db_events(db, task_id)
    assert len(events) == 4, events
    succeeded = [event for event in events if event["to"] == "SUCCEEDED"]
    assert len(succeeded) == 1, events
    assert db_task(db, task_id)["revision"] == 4
    assert db_artifact(db, task_id, "result.json") is not None


# ---------------------------------------------------------------- S09
def s09_idempotent_create_cross_process():
    root = case_root("S09")
    db = db_default(root)
    procs = [spawn_cli(root, "submit", "--request-key",
                       "sqlite-s09-concurrent")
             for _ in range(4)]
    outputs = [finish_cli(proc) for proc in procs]
    codes = [code for code, _, _ in outputs]
    assert codes == [0, 0, 0, 0], outputs
    task_ids = {out["task_id"] for _, out, _ in outputs}
    assert len(task_ids) == 1, task_ids
    task_id = task_ids.pop()
    dedup_flags = sorted(out["dedup"] for _, out, _ in outputs)
    assert dedup_flags == [False, True, True, True], dedup_flags
    tasks = db_rows(db, "SELECT COUNT(*) AS n FROM tasks")
    assert tasks[0]["n"] == 1, tasks
    events = db_events(db, task_id)
    assert [event["type"] for event in events] == ["task.created",
                                                   "state.transition"], events
    assert events[-1]["to"] == "QUEUED", events


# ---------------------------------------------------------------- S10
def s10_backend_is_explicit_and_default_unchanged():
    root = case_root("S10")
    # 默认（不传 --backend）仍是文件后端：任务文件在，SQLite 库不存在。
    code, out, err = run_cli(root, "submit", "--run", "--request-key",
                             "sqlite-s10-default", backend=None)
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    assert (root / "runs" / task_id / "task.json").exists()
    assert not db_default(root).exists(), "默认后端不应创建 SQLite 文件"
    code, status, err = run_cli(root, "status", "--task", task_id, backend=None)
    assert code == 0 and status["state"] == "SUCCEEDED", (code, status, err)
    # 显式 sqlite 后端使用同一 root 的独立数据库。
    code, out2, err = run_cli(root, "submit", "--run", "--request-key",
                              "sqlite-s10-sqlite")
    assert code == 0, (code, out2, err)
    assert db_default(root).exists()
    assert out2["paths"]["db"].endswith("pai.sqlite3"), out2
    assert out2["task_id"] != task_id, out2


# ---------------------------------------------------------------- S11
def s11_db_path_boundary():
    root = case_root("S11")
    outside_db = ROOT / "escape.sqlite3"
    if outside_db.exists():
        outside_db.unlink()
    code, out, err = run_cli(root, "status", "--task", "tsk_0000000000000000",
                             db=outside_db)
    assert code == 2 and out["code"] == "BAD_DB", (code, out, err)
    assert not outside_db.exists(), "越界 db 文件不应被创建"
    # --db 与文件后端同用：明确拒绝，而非静默忽略。
    code, out, err = run_cli(root, "list", backend="file", db=outside_db)
    assert code == 2 and out["code"] == "DB_REQUIRES_SQLITE", (code, out, err)
    # Windows 扩展长度前缀（\\?\）会让 Path.is_relative_to 误判；归一化后
    # 工作区内的 db 仍应被接受（并发启库偶发返回该前缀，见 RECOVERY.md）。
    # 直接单测归一化本身，避免依赖 Path.resolve() 在不同 Python 版本上的差异：
    # 3.12 上已带前缀的输入 resolve 后会保留前缀，3.9 会剥掉。
    import pai_cli
    assert pai_cli._normalized_path(Path("\\\\?\\C:\\work\\x.db")) == \
        Path("C:\\work\\x.db")
    assert pai_cli._normalized_path(Path("\\\\?\\UNC\\server\\share\\x.db")) == \
        Path("\\\\server\\share\\x.db")
    wrapped = "\\\\?\\" + str(db_default(root))
    code, out, err = run_cli(root, "list", db=wrapped)
    assert code == 0 and out["ok"] is True, (code, out, err)


# ---------------------------------------------------------------- S12
def s12_missing_and_bad_task_id():
    root = case_root("S12")
    code, out, err = run_cli(root, "status", "--task", "tsk_0000000000000000")
    assert code == 3 and out["code"] == "TASK_NOT_FOUND", (code, out, err)
    code, out, err = run_cli(root, "status", "--task", "../escape")
    assert code == 2 and out["code"] == "BAD_TASK_ID", (code, out, err)


# ---------------------------------------------------------------- 入口
def main():
    global CASES_DIR
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="pai-sqlite-check-") as work:
        CASES_DIR = Path(work)
        return run_checks()


def run_checks():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    emit(f"# PAI SQLite integration verify @ {pw.iso(pw.utcnow())}")
    emit(f"# cwd: {ROOT}")
    emit(f"# python: {sys.version.split()[0]} ({sys.executable})")
    emit(f"# sqlite: {sqlite3.sqlite_version}")
    emit("# command: python checks/verify_sqlite.py")
    emit()
    check("S01", "CLI 跨进程：submit -> run -> status/result/list，幂等重放", s01_cli_cross_process)
    check("S02", "SQLite 审计一致性：任务/事件/结果/日志同库可核对", s02_db_audit_consistency)
    check("S03", "同事务：complete 中途异常 -> result/状态/事件/日志整体回滚", s03_transaction_rollback_on_error)
    check("S04", "崩溃一致性：进程在事务中途硬退出 -> 重开无半提交", s04_transaction_rollback_on_process_crash)
    check("S05", "审批语义保留：缺审批 fail-closed、绑定成功、nonce 重放、过期、错绑、拒绝", s05_approval_semantics_preserved)
    check("S06", "失败路径：FAILED、无 result、审计报告与事件落库", s06_failure_path_audit)
    check("S07", "取消跨进程：CANCELLED、不可执行、二次取消 ignored", s07_cancel_cross_process)
    check("S08", "跨进程并发执行：恰一个成功，终态事件唯一", s08_concurrent_run_cross_process)
    check("S09", "跨进程并发幂等创建：同 request_key 恰一个任务", s09_idempotent_create_cross_process)
    check("S10", "后端显式：默认文件后端不变，显式 sqlite 才启用", s10_backend_is_explicit_and_default_unchanged)
    check("S11", "db 路径边界与 --db/--backend 组合校验", s11_db_path_boundary)
    check("S12", "任务不存在/非法任务 ID 的退出码与错误码", s12_missing_and_bad_task_id)

    summary = {"suite": "pai-sqlite", "passed": len(PASSED),
               "failed": len(FAILED), "failed_ids": FAILED}
    emit()
    emit(json.dumps(summary, ensure_ascii=False))
    exit_code = 0 if not FAILED else 1
    emit(f"# exit: {exit_code}")
    (EVIDENCE / "sqlite-integration.log").write_text(
        "\n".join(LINES) + "\n", encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())