#!/usr/bin/env python
"""PAI 本地任务 CLI（PAI-202611-015）：提交资产校验任务、返回 task ID、查询落盘状态。

边界
----
* 只读写本仓库：`--root` 省略时为本仓库根，指定时必须位于本仓库内；
* 可提交的低风险动作仅 `asset.validate` / `demo.check` / `demo.noop`，不接受命令字符串；
* 不联网、不读环境变量里的凭据、不写工作区外路径、不改系统设置；
* 每个子命令是一个独立进程，默认后端仍从 `runs/<task_id>/` 落盘文件读取任务状态，
  因此「重新启动 CLI 后读结果」自然成立（见 PAI-202611-015.md 的跨进程实测）；
* 显式 `--backend sqlite --db <path>` 启用单文件 SQLite 后端：任务状态、结果、
  审计事件与运行日志在同一事务提交；`--db` 必须位于 `--root` 工作区内；
* 并发边界：文件后端仅进程内 `threading.RLock` + 单调 `revision` 的 CAS，两个 CLI
  进程同时写同一 `runs/` 不保证互斥（与旧版一致）；SQLite 后端用 `BEGIN IMMEDIATE`
  串行化同库写入，跨进程提交/执行/查询可用。

退出码
------
0 = 成功（含查询成功）；1 = 任务 FAILED；2 = 参数/契约/迁移错误；3 = 任务不存在。
"""
import argparse
import json
import sqlite3
import sys
import uuid
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_DIR = Path(__file__).resolve().parent
if str(WORKER_DIR) not in sys.path:
    sys.path.insert(0, str(WORKER_DIR))

import asset_validate  # noqa: E402
import pai_storage  # noqa: E402
import pai_worker as pw  # noqa: E402

EXIT_OK = 0
EXIT_TASK_FAILED = 1
EXIT_CONTRACT = 2
EXIT_NOT_FOUND = 3


def emit(payload, code=EXIT_OK):
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except UnicodeEncodeError:          # 极端老控制台兜底，不改变内容
        sys.stdout.write(json.dumps(payload, ensure_ascii=True,
                                    sort_keys=True) + "\n")
        sys.stdout.flush()
    return code


def fail(code, message, extra=None, exit_code=EXIT_CONTRACT):
    payload = {"ok": False, "code": code, "message": message}
    if extra:
        payload.update(extra)
    return emit(payload, exit_code)


def _normalized_path(path):
    """去掉 Windows 扩展长度前缀（`\\\\?\\` / `\\\\?\\UNC\\`）。

    `Path.resolve()` 在 Windows 上（尤其是父目录正被其他进程创建时）偶发返回
    扩展长度形式；它会让 `is_relative_to` 把同一路径误判成“在 root 之外”。
    这里统一归一化后再做边界比较，不改变真实目标路径。
    """
    text = str(path)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[8:]
    elif text.startswith("\\\\?\\"):
        text = text[4:]
    return Path(text)


def resolve_root(root_arg):
    root = _normalized_path(Path(root_arg).resolve()) if root_arg \
        else _normalized_path(REPO_ROOT.resolve())
    base = _normalized_path(REPO_ROOT.resolve())
    if not (root == base or root.is_relative_to(base)):
        raise SystemExit(fail("BAD_ROOT", "root 必须位于本仓库内",
                              {"root": str(root)}) or EXIT_CONTRACT)
    return root


def resolve_db_path(root, db_arg):
    """SQLite 数据库路径必须落在 --root 工作区内，且不能是目录。"""
    db_path = Path(db_arg) if db_arg else (root / "runs" / "pai.sqlite3")
    if not db_path.is_absolute():
        db_path = root / db_path
    db_path = _normalized_path(db_path.resolve())
    if not (db_path == root or db_path.is_relative_to(root)):
        raise SystemExit(fail("BAD_DB", "db 必须位于 --root 工作区内",
                              {"db": str(db_path)}) or EXIT_CONTRACT)
    if db_path.is_dir():
        raise SystemExit(fail("BAD_DB", "db 不能是目录",
                              {"db": str(db_path)}) or EXIT_CONTRACT)
    return db_path


def build_store(root, args):
    """默认仍是文件后端；只有显式 --backend sqlite 才切换。"""
    backend = args.backend
    db_arg = getattr(args, "db", None)
    if backend == "file":
        if db_arg:
            raise SystemExit(fail(
                "DB_REQUIRES_SQLITE", "--db 只能与 --backend sqlite 一起使用",
                {"backend": backend}) or EXIT_CONTRACT)
        return pai_storage.FileStore(root)
    return pai_storage.SqliteStore(root, resolve_db_path(root, db_arg))


def task_paths(root, task_id, store):
    if store is not None and store.kind == "sqlite":
        return {
            "db": str(store.db_path),
            "tables": ["tasks", "events", "artifacts", "logs", "approvals"],
        }
    task_dir = root / "runs" / task_id
    return {
        "task": str(task_dir / "task.json"),
        "ledger": str(task_dir / "ledger.jsonl"),
        "log": str(task_dir / "run.log"),
        "result": str(task_dir / "result.json"),
        "summary": str(task_dir / "asset-summary.json"),
        "report": str(task_dir / "asset-report.json"),
        "acceptance": str(task_dir / "acceptance.json"),
    }


def build_payload(root, record_rel, request_key, timeout_s):
    scope_dir = record_rel.split("/")[0]
    params = {"timeout_s": timeout_s}
    if record_rel:
        params["asset_path"] = record_rel
    try:
        # 提交时只读一次；摘要 = 对同一份内容解码归一后的文本摘要（沿用既有算法）。
        record_file = asset_validate.resolve_asset_path(root, record_rel)
        record_text = asset_validate.decode_asset_bytes(
            asset_validate.read_asset_bytes(record_file))
        inputs_digest = pw.digest_text(record_text)
    except (asset_validate.AssetPathError, asset_validate.AssetRecordInvalid,
            OSError):
        # 记录不可用（缺失/超限/被拒/不可读/非 UTF-8）时仍允许提交：
        # 执行器会以明确错误码失败，或按内容摘要不一致拒绝执行。
        inputs_digest = pw.digest_text("unresolved:" + record_rel)
    return {
        "schema": pw.SCHEMA_TASK,
        "request_key": request_key,
        "action": {
            "kind": "asset.validate",
            "target_scope": [f"repo:{scope_dir}"],
            "params": params,
            "inputs_digest": inputs_digest,
        },
        "max_attempts": 1,
        "credential_ref": None,
    }


def cmd_submit(args, root, engine):
    record_rel = (args.record or asset_validate.DEFAULT_ASSET_PATH)
    record_rel = record_rel.replace("\\", "/")
    request_key = args.request_key or ("asset-" + uuid.uuid4().hex)
    payload = build_payload(root, record_rel, request_key, args.timeout_s)
    try:
        task, dedup = engine.create(payload)
        if not dedup:
            task = engine.enqueue(task["task_id"])
    except pw.ContractViolation as exc:
        return fail(exc.code, exc.detail or "contract", {"exit": EXIT_CONTRACT})
    except pw.TransitionError as exc:
        return fail(exc.code, exc.detail or "transition", {"exit": EXIT_CONTRACT})

    payload_out = {
        "ok": True,
        "cmd": "submit",
        "task_id": task["task_id"],
        "state": task["state"],
        "revision": task["revision"],
        "dedup": dedup,
        "request_key": request_key,
        "asset_path": record_rel,
        "paths": task_paths(root, task["task_id"], engine.store),
    }
    if args.run:
        if task["state"] in pw.TERMINAL:
            # 幂等重放：同 request_key 已到终态，不重新执行，直接回报既有状态。
            payload_out.update({
                "outcome": "reused_" + task["state"].lower(),
                "result_present": engine.store.artifact_exists(
                    task["task_id"], "result.json"),
            })
            return emit(payload_out, EXIT_OK
                        if task["state"] == "SUCCEEDED" else EXIT_TASK_FAILED)
        try:
            outcome, final = engine.run(task["task_id"], pw.Broker())
        except pw.TransitionError as exc:
            return fail(exc.code, exc.detail or "transition", payload_out, EXIT_CONTRACT)
        payload_out.update({
            "outcome": outcome,
            "state": final["state"],
            "revision": final["revision"],
            "result_present": engine.store.artifact_exists(
                final["task_id"], "result.json"),
            "error": final.get("error"),
        })
        if outcome == "succeeded":
            return emit(payload_out, EXIT_OK)
        return emit(payload_out, EXIT_TASK_FAILED)
    return emit(payload_out, EXIT_OK)


def cmd_run(args, root, engine):
    try:
        outcome, final = engine.run(args.task, pw.Broker())
    except pw.ContractViolation as exc:
        return task_lookup_error(exc, args.task)
    except pw.TransitionError as exc:
        return fail(exc.code, exc.detail or "transition", {"task_id": args.task})
    payload = {
        "ok": True,
        "cmd": "run",
        "task_id": final["task_id"],
        "outcome": outcome,
        "state": final["state"],
        "revision": final["revision"],
        "attempt": final["attempt"],
        "error": final.get("error"),
        "paths": task_paths(root, final["task_id"], engine.store),
    }
    return emit(payload, EXIT_OK if outcome == "succeeded" else EXIT_TASK_FAILED)


def task_lookup_error(exc, task_id):
    if exc.code == "TASK_NOT_FOUND":
        return fail(exc.code, "task 不存在", {"task_id": task_id}, EXIT_NOT_FOUND)
    return fail(exc.code, "task ID 格式错误")


def cmd_status(args, root, engine):
    try:
        task = engine.get(args.task)
    except pw.ContractViolation as exc:
        return task_lookup_error(exc, args.task)
    paths = task_paths(root, task["task_id"], engine.store)
    payload = {
        "ok": True,
        "cmd": "status",
        "task_id": task["task_id"],
        "state": task["state"],
        "revision": task["revision"],
        "attempt": task["attempt"],
        "max_attempts": task["max_attempts"],
        "created_at": task["created_at"],
        "updated_at": task["updated_at"],
        "action_kind": task["action"]["kind"],
        "asset_path": task["action"]["params"].get("asset_path",
                                                   asset_validate.DEFAULT_ASSET_PATH),
        "inputs_digest": task["action"]["inputs_digest"],
        "error": task.get("error"),
        "cancel": task.get("cancel"),
        "lease": task.get("lease"),
        "recovery": task.get("recovery"),
        "acceptance": task["acceptance"]["status"],
        "result_present": engine.store.artifact_exists(task["task_id"],
                                                       "result.json"),
        "summary_present": engine.store.artifact_exists(task["task_id"],
                                                        "asset-summary.json"),
        "report_present": engine.store.artifact_exists(task["task_id"],
                                                       "asset-report.json"),
        "ledger_events": len(engine.ledger(task["task_id"])),
        "paths": paths,
    }
    return emit(payload, EXIT_OK)


def cmd_result(args, root, engine):
    try:
        task = engine.get(args.task)
    except pw.ContractViolation as exc:
        return task_lookup_error(exc, args.task)
    result = engine.store.read_artifact(task["task_id"], "result.json")
    summary = engine.store.read_artifact(task["task_id"], "asset-summary.json")
    payload = {
        "ok": True,
        "cmd": "result",
        "task_id": task["task_id"],
        "state": task["state"],
        "revision": task["revision"],
        "result_present": result is not None,
        "summary_present": summary is not None,
        "report_present": engine.store.artifact_exists(task["task_id"],
                                                       "asset-report.json"),
        "paths": task_paths(root, task["task_id"], engine.store),
    }
    expected_ref = f"runs/{task['task_id']}/result.json"
    if (task["state"] != "SUCCEEDED" or task["result_ref"] != expected_ref
            or result is None):
        payload["ok"] = False
        return emit(payload, EXIT_TASK_FAILED)
    payload["result"] = result
    if summary is not None:
        payload["asset_summary"] = summary
    return emit(payload, EXIT_OK)


def cmd_cancel(args, root, engine):
    try:
        outcome, task = engine.request_cancel(args.task, args.reason)
    except pw.ContractViolation as exc:
        return task_lookup_error(exc, args.task)
    payload = {
        "ok": True,
        "cmd": "cancel",
        "task_id": task["task_id"],
        "outcome": outcome,
        "state": task["state"],
        "revision": task["revision"],
        "cancel": task.get("cancel"),
        "paths": task_paths(root, task["task_id"], engine.store),
    }
    return emit(payload, EXIT_OK)


def recover_refusal(engine, task_id, code):
    """拒绝路径只回受信字段（状态/revision），不回显租约原文或任务参数。

    这里是**事务外**的第二次读取，只用于给人看的现场提示；恢复是否被拒绝以
    `code` 为准，并发下上报的 state/revision 可能与拒绝瞬间略有出入。
    """
    extra = {"task_id": task_id}
    try:
        task = engine.get(task_id)
    except (pw.ContractViolation, ValueError, TypeError, KeyError,
            sqlite3.Error):
        task = None
    if task is not None:
        extra.update({"state": task["state"], "revision": task["revision"]})
    return fail(code, "recover 被拒绝（未做任何修改）", extra)


def cmd_recover(args, root, engine):
    """显式人工恢复：只支持 SQLite 后端；不自动触发、不重跑、不消费审批。"""
    if engine.store.kind != "sqlite":
        return fail("RECOVER_REQUIRES_SQLITE",
                    "recover 只支持显式 --backend sqlite",
                    {"backend": engine.store.kind})
    try:
        task, event = engine.recover_interrupted(
            args.task, expected_revision=args.expected_revision)
    except pw.ContractViolation as exc:
        if exc.code == "TASK_NOT_FOUND":
            return task_lookup_error(exc, args.task)
        return recover_refusal(engine, args.task, exc.code)
    except pw.TransitionError as exc:
        return recover_refusal(engine, args.task, exc.code)
    except sqlite3.Error as exc:
        # ProgrammingError / InterfaceError 属于调用方式或程序 bug，不伪装成存储故障。
        if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError)):
            raise
        # 锁超时、库文件不是数据库等：拒绝并保持 0/2/3 退出码契约，
        # 不回显底层异常文本（其中可能含路径/记录内容）。
        return fail("RECOVER_STORE_UNAVAILABLE",
                    "存储不可用或记录损坏，未做任何修改",
                    {"task_id": args.task})
    except (ValueError, TypeError, KeyError):
        # tasks.body 不是合法 JSON，或结构不是任务对象：记录损坏，拒绝。
        return fail("RECOVER_STORE_UNAVAILABLE",
                    "存储不可用或记录损坏，未做任何修改",
                    {"task_id": args.task})
    payload = {
        "ok": True,
        "cmd": "recover",
        "outcome": "recovered",
        "task_id": task["task_id"],
        "previous_revision": task["recovery"]["previous_revision"],
        "state": task["state"],
        "revision": task["revision"],
        "lease": task.get("lease"),
        "error": task.get("error"),
        "recovery": task.get("recovery"),
        "audit": {"event_seq": event["seq"], "event_type": event["type"]},
        "paths": task_paths(root, task["task_id"], engine.store),
    }
    return emit(payload, EXIT_OK)


def cmd_list(args, root, engine):
    tasks = []
    for task_id in engine.store.list_task_ids():
        try:
            task = engine.get(task_id)
        except (pw.ContractViolation, ValueError):
            continue
        tasks.append({
            "task_id": task["task_id"],
            "state": task["state"],
            "revision": task["revision"],
            "created_at": task["created_at"],
            "action_kind": task["action"]["kind"],
        })
    tasks.sort(key=lambda item: item["created_at"])
    if args.limit:
        tasks = tasks[-args.limit:]
    return emit({"ok": True, "cmd": "list", "count": len(tasks),
                 "tasks": tasks}, EXIT_OK)


def build_parser():
    # --root/--backend/--db 在主命令与子命令上都要可用；子命令用 SUPPRESS，
    # 避免默认值覆盖主命令已解析的值。
    parent_main = argparse.ArgumentParser(add_help=False)
    parent_main.add_argument("--root", default=None,
                             help="工作区根（默认本仓库根；必须在仓库内）")
    parent_main.add_argument("--backend", choices=("file", "sqlite"),
                             default="file",
                             help="存储后端：file（默认，既有 runs/ 文件）或 sqlite")
    parent_main.add_argument("--db", default=None,
                             help="SQLite 数据库路径（仅 --backend sqlite；"
                                  "默认 <root>/runs/pai.sqlite3）")
    parent_sub = argparse.ArgumentParser(add_help=False)
    parent_sub.add_argument("--root", default=argparse.SUPPRESS,
                            help=argparse.SUPPRESS)
    parent_sub.add_argument("--backend", default=argparse.SUPPRESS,
                            help=argparse.SUPPRESS)
    parent_sub.add_argument("--db", default=argparse.SUPPRESS,
                            help=argparse.SUPPRESS)
    parser = argparse.ArgumentParser(
        prog="pai_cli.py", description="PAI 本地资产校验任务 CLI",
        parents=[parent_main])
    subs = parser.add_subparsers(dest="command", required=True)

    submit = subs.add_parser("submit", parents=[parent_sub],
                             help="提交资产校验任务并返回 task ID")
    submit.add_argument("--record", default=None,
                        help=f"记录相对路径，默认 {asset_validate.DEFAULT_ASSET_PATH}")
    submit.add_argument("--request-key", default=None,
                        help="幂等键；同键重复提交返回同一 task_id")
    submit.add_argument("--timeout-s", type=int, default=10)
    submit.add_argument("--run", action="store_true", help="提交后立即在本进程执行")
    submit.set_defaults(handler=cmd_submit)

    run = subs.add_parser("run", parents=[parent_sub], help="执行已排队任务")
    run.add_argument("--task", required=True)
    run.set_defaults(handler=cmd_run)

    status = subs.add_parser("status", parents=[parent_sub], help="查询落盘状态")
    status.add_argument("--task", required=True)
    status.set_defaults(handler=cmd_status)

    result = subs.add_parser("result", parents=[parent_sub], help="读取结果与摘要")
    result.add_argument("--task", required=True)
    result.set_defaults(handler=cmd_result)

    cancel = subs.add_parser("cancel", parents=[parent_sub], help="取消任务")
    cancel.add_argument("--task", required=True)
    cancel.add_argument("--reason", default="USER_CANCELLED")
    cancel.set_defaults(handler=cmd_cancel)

    recover = subs.add_parser(
        "recover", parents=[parent_sub],
        help="人工把已过期 RUNNING 的低风险任务标为 FAILED/WORKER_INTERRUPTED"
             "（仅 --backend sqlite；显式调用，不自动重跑）")
    recover.add_argument("--task", required=True)
    recover.add_argument("--expected-revision", type=int, default=None,
                         help="可选 CAS：任务当前 revision 必须等于该值")
    recover.set_defaults(handler=cmd_recover)

    lst = subs.add_parser("list", parents=[parent_sub], help="列出任务")
    lst.add_argument("--limit", type=int, default=20)
    lst.set_defaults(handler=cmd_list)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    root = resolve_root(args.root)
    try:
        store = build_store(root, args)
    except sqlite3.Error as exc:
        if isinstance(exc, (sqlite3.ProgrammingError, sqlite3.InterfaceError)):
            raise
        # 建库期也可能失败（锁超时、db 文件不是数据库等）：保持 0/2/3 契约，
        # 不再以 traceback + 退出码 1 结束。
        return fail("STORE_UNAVAILABLE",
                    "存储不可用（未做任何修改）",
                    {"backend": getattr(args, "backend", None)})
    engine = pw.Engine(root, store=store)
    try:
        return args.handler(args, root, engine)
    finally:
        engine.close()


if __name__ == "__main__":
    sys.exit(main())
