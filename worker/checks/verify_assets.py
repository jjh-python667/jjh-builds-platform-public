#!/usr/bin/env python
"""PAI-202611-016 资产校验执行器 · 可执行断言 A01–A22。

只读写本仓库：每个用例在自己的 `runs/_cases/<case>/` 隔离工作区里跑，
不碰 `demo-repo/` 原件，不联网，不执行外部命令。
A18–A22 是 H01（输入摘要绑定）与 H02（错误证据脱敏/读取边界）回归。
退出码 0 = 全部通过；输出同时写入 `evidence/verify-assets.log`。

运行：python checks/verify_assets.py
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import traceback
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
import asset_validate as av  # noqa: E402
import pai_worker as pw  # noqa: E402

CASES_DIR = None
EVIDENCE = ROOT / "evidence"
BASE_RECORD = json.loads((ROOT / av.DEFAULT_ASSET_PATH).read_text(encoding="utf-8"))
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


# ---------------------------------------------------------------- 工作区
def clone_record():
    return json.loads(json.dumps(BASE_RECORD))


def case_root(name, record=None):
    root = CASES_DIR / name
    (root / "demo-repo").mkdir(parents=True)
    if record is not None:
        (root / "demo-repo" / "asset-record.json").write_text(
            json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


def record_inputs_digest(root, record_rel):
    """fixture 的 inputs_digest 必须等于真实内容的字节摘要（不再是无关常量）。"""
    rel = av.DEFAULT_ASSET_PATH if record_rel is None else record_rel
    if not isinstance(rel, str):
        return pw.digest_text("unresolved:non-string")
    rel = rel.replace("\\", "/")
    try:
        path = av.resolve_asset_path(root, rel)
        return pw.digest_text(av.decode_asset_bytes(av.read_asset_bytes(path)))
    except (av.AssetPathError, av.AssetRecordInvalid, OSError):
        return pw.digest_text("unresolved:" + rel)


def payload(root, record_rel=av.DEFAULT_ASSET_PATH, request_key=None,
            timeout_s=10):
    params = {"timeout_s": timeout_s}
    if record_rel is not None:
        params["asset_path"] = record_rel
    return {
        "schema": pw.SCHEMA_TASK,
        "request_key": request_key or ("asset-" + uuid.uuid4().hex),
        "action": {
            "kind": "asset.validate",
            "target_scope": ["repo:demo-repo"],
            "params": params,
            "inputs_digest": record_inputs_digest(root, record_rel),
        },
        "max_attempts": 1,
        "credential_ref": None,
    }


def submit_and_run(root, record_rel=av.DEFAULT_ASSET_PATH, request_key=None):
    engine = pw.Engine(root)
    task, dedup = engine.create(payload(root, record_rel, request_key))
    engine.enqueue(task["task_id"])
    outcome, done = engine.run(task["task_id"], pw.Broker())
    return engine, task, dedup, outcome, done


def task_dir(root, task_id):
    return root / "runs" / task_id


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def codes_of(report):
    return sorted({issue["code"] for issue in report["issues"]})


# ---------------------------------------------------------------- A01–A17
def a01_valid_success():
    root = case_root("A01", clone_record())
    engine, task, dedup, outcome, done = submit_and_run(root)
    assert dedup is False
    assert outcome == "succeeded", done.get("error")
    assert done["state"] == "SUCCEEDED"
    td = task_dir(root, done["task_id"])
    for name in ("task.json", "ledger.jsonl", "run.log", "result.json",
                 "asset-summary.json", "asset-report.json"):
        assert (td / name).exists(), name
    result = load_json(td / "result.json")
    report = load_json(td / "asset-report.json")
    summary = load_json(td / "asset-summary.json")
    assert result["exit_code"] == 0 and result["matched"] is True
    assert result["asset"]["field_valid"] == 10
    assert report["ok"] is True and report["issue_count"] == 0
    assert summary["schema"] == av.SCHEMA_SUMMARY
    assert summary["mask_policy"] == av.MASK_POLICY
    assert summary["field_total"] == 10 and summary["field_valid"] == 10
    assert summary["capacity"]["cpu_vcpu"] == 2
    assert summary["capacity"]["memory_visible_gib"] == 1.7
    assert summary["capacity"]["swap_gib"] == 0
    assert summary["capacity"]["root_disk_used_pct"] == 8
    assert summary["capacity"]["net_bandwidth_mbps"] == 3
    assert summary["redaction"]["identifier_scan"] == "clean"
    log_text = (td / "run.log").read_text(encoding="utf-8")
    assert "|ASSET_OK|" in log_text


def a02_missing_field():
    record = clone_record()
    record["fields"].pop("swap_gib")
    root = case_root("A02", record)
    engine, task, _, outcome, done = submit_and_run(root)
    assert outcome == "failed"
    assert done["error"]["code"] == "ASSET_VALIDATION_FAILED"
    td = task_dir(root, done["task_id"])
    report = load_json(td / "asset-report.json")
    assert report["ok"] is False
    assert codes_of(report) == ["E_MISSING_FIELD"]
    assert report["issues"][0]["field"] == "swap_gib"
    assert not (td / "result.json").exists()
    assert not (td / "asset-summary.json").exists()
    assert "|ASSET_INVALID|" in (td / "run.log").read_text(encoding="utf-8")


def a03_wrong_unit():
    record = clone_record()
    record["fields"]["memory_allocated_gib"]["unit"] = "MiB"
    root = case_root("A03", record)
    _, _, _, outcome, done = submit_and_run(root)
    assert outcome == "failed"
    report = load_json(task_dir(root, done["task_id"]) / "asset-report.json")
    assert codes_of(report) == ["E_UNIT_MISMATCH"]
    assert report["issues"][0]["field"] == "memory_allocated_gib"
    assert "expected='GiB'" in report["issues"][0]["detail"]


def a04_wrong_type():
    record = clone_record()
    record["fields"]["root_disk_used_pct"]["value"] = "8%"
    root = case_root("A04", record)
    _, _, _, outcome, done = submit_and_run(root)
    assert outcome == "failed"
    report = load_json(task_dir(root, done["task_id"]) / "asset-report.json")
    assert codes_of(report) == ["E_TYPE"]


def a05_out_of_range():
    record = clone_record()
    record["fields"]["root_disk_used_pct"]["value"] = 180
    root = case_root("A05", record)
    _, _, _, outcome, done = submit_and_run(root)
    assert outcome == "failed"
    report = load_json(task_dir(root, done["task_id"]) / "asset-report.json")
    assert codes_of(report) == ["E_RANGE"]


def a06_redaction_violation():
    secret_id = "i-0123456789abcdef0"
    record = clone_record()
    record["fields"]["instance_id"] = {"value": secret_id, "unit": "text"}
    root = case_root("A06", record)
    _, _, _, outcome, done = submit_and_run(root)
    assert outcome == "failed"
    td = task_dir(root, done["task_id"])
    report_text = (td / "asset-report.json").read_text(encoding="utf-8")
    report = json.loads(report_text)
    assert "E_REDACTION_VIOLATION" in codes_of(report)
    # 拒绝的同时不得把违规值抄进产物
    assert secret_id not in report_text
    assert not (td / "result.json").exists()

    dirty_value = clone_record()
    dirty_value["fields"]["os"] = {"value": "Ubuntu 22.04 @ 10.0.0.7", "unit": "text"}
    root2 = case_root("A06b", dirty_value)
    _, _, _, outcome2, done2 = submit_and_run(root2)
    assert outcome2 == "failed"
    report2 = load_json(task_dir(root2, done2["task_id"]) / "asset-report.json")
    assert "E_REDACTION_VIOLATION" in codes_of(report2)
    assert "10.0.0.7" not in (task_dir(root2, done2["task_id"]) /
                              "asset-report.json").read_text(encoding="utf-8")


def a07_path_rejected_at_contract():
    root = case_root("A07", clone_record())
    engine = pw.Engine(root)
    bad_paths = [
        "../../etc/passwd",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "worker/pai_worker.py",
        "demo-repo/../pai_worker.py",
        "demo-repo\\..\\pai_worker.py",
        "demo-repo/asset-record.txt",
        "inputs/../../escape.json",
        "demo-repo//asset-record.json",
        "",
        42,
    ]
    for candidate in bad_paths:
        try:
            engine.create(payload(root, candidate))
        except pw.ContractViolation as exc:
            assert exc.code == "BAD_ASSET_PATH", (candidate, exc.code)
        else:
            raise AssertionError(f"路径未被拒绝: {candidate!r}")
    created = [p for p in (root / "runs").iterdir()
               if p.is_dir() and p.name.startswith("tsk_")]
    assert not created, created
    assert not (root / "inputs").exists()
    # 省略 asset_path 是合法用法：执行层落到默认 demo-repo/asset-record.json
    _, _, _, outcome, done = submit_and_run(root, None,
                                            request_key="req-a07-default")
    assert outcome == "succeeded", done.get("error")
    assert done["action"]["params"].get(
        "asset_path", av.DEFAULT_ASSET_PATH) == av.DEFAULT_ASSET_PATH


def a08_missing_file_at_execution():
    root = case_root("A08", clone_record())
    _, _, _, outcome, done = submit_and_run(root, "demo-repo/missing.json")
    assert outcome == "failed"
    assert done["error"]["code"] == "ASSET_RECORD_NOT_FOUND"
    td = task_dir(root, done["task_id"])
    assert not (td / "result.json").exists()
    assert "|ASSET_PATH_REJECTED|" in (td / "run.log").read_text(encoding="utf-8")


def a09_no_arbitrary_command():
    root = case_root("A09", clone_record())
    engine = pw.Engine(root)
    for key in ("cmd", "shell", "command", "script", "args", "exec"):
        assert key not in pw.PARAM_KEYS, key
        bad = payload(root)
        bad["action"]["params"][key] = "rm -rf /"
        try:
            engine.create(bad)
        except pw.ContractViolation as exc:
            assert exc.code == "UNKNOWN_PARAM", (key, exc.code)
        else:
            raise AssertionError(f"命令参数未被拒绝: {key}")
    # asset_path 只接受 .json，杜绝把可执行文件当输入
    for suffix in (".exe", ".bat", ".ps1", ".py", ".dll"):
        bad = payload(root, "demo-repo/payload" + suffix)
        try:
            engine.create(bad)
        except pw.ContractViolation as exc:
            assert exc.code == "BAD_ASSET_PATH", (suffix, exc.code)
        else:
            raise AssertionError(f"可执行后缀未被拒绝: {suffix}")
    # 非资产动作不得夹带 asset_path
    demo = payload(root)
    demo["action"]["kind"] = "demo.check"
    try:
        engine.create(demo)
    except pw.ContractViolation as exc:
        assert exc.code == "UNKNOWN_PARAM", exc.code
    else:
        raise AssertionError("demo.check 不应接受 asset_path")


def a10_queue_cancel():
    root = case_root("A10", clone_record())
    engine = pw.Engine(root)
    task, _ = engine.create(payload(root))
    engine.enqueue(task["task_id"])
    status, cancelled = engine.request_cancel(task["task_id"])
    assert status == "cancelled" and cancelled["state"] == "CANCELLED"
    td = task_dir(root, task["task_id"])
    assert not (td / "result.json").exists()
    assert not (td / "asset-summary.json").exists()
    try:
        engine.run(task["task_id"], pw.Broker())
    except pw.TransitionError as exc:
        assert exc.code == "TERMINAL_IMMUTABLE", exc.code
    else:
        raise AssertionError("已取消任务不应被执行")
    terminal = [event for event in engine.ledger(task["task_id"])
                if event["type"] == "state.transition"
                and event["to"] in pw.TERMINAL]
    assert len(terminal) == 1, terminal
    status2, again = engine.request_cancel(task["task_id"])
    assert status2 == "ignored" and again["state"] == "CANCELLED"


def a11_duplicate_submit():
    root = case_root("A11", clone_record())
    engine = pw.Engine(root)
    first, dedup1 = engine.create(payload(root, request_key="req-016-dup"))
    second, dedup2 = engine.create(payload(root, request_key="req-016-dup"))
    assert dedup1 is False and dedup2 is True
    assert second["task_id"] == first["task_id"]
    assert len(engine.ledger(first["task_id"])) == 1
    engine.enqueue(first["task_id"])
    engine.run(first["task_id"], pw.Broker())
    events_before = len(engine.ledger(first["task_id"]))
    third, dedup3 = engine.create(payload(root, request_key="req-016-dup"))
    assert dedup3 is True and third["task_id"] == first["task_id"]
    assert third["state"] == "SUCCEEDED"
    assert len(engine.ledger(first["task_id"])) == events_before
    try:
        engine.run(first["task_id"], pw.Broker())
    except pw.TransitionError as exc:
        assert exc.code == "TERMINAL_IMMUTABLE", exc.code
    else:
        raise AssertionError("终态任务不应重复执行")
    # 同 key 换了记录内容也返回原任务：幂等键优先，避免静默重放
    changed = clone_record()
    changed["fields"]["cpu_vcpu"]["value"] = 8
    root2 = case_root("A11b", changed)
    engine2 = pw.Engine(root2)
    a, _ = engine2.create(payload(root2, request_key="req-016-dup2"))
    engine2.enqueue(a["task_id"])
    engine2.run(a["task_id"], pw.Broker())
    b, dedup_b = engine2.create(payload(root2, request_key="req-016-dup2"))
    assert dedup_b is True and b["task_id"] == a["task_id"]
    assert b["action"]["params"]["asset_path"] == av.DEFAULT_ASSET_PATH


def a12_bad_json_and_oversize():
    root = case_root("A12", clone_record())
    (root / "demo-repo" / "broken.json").write_text("{not json", encoding="utf-8")
    _, _, _, outcome, done = submit_and_run(root, "demo-repo/broken.json")
    assert outcome == "failed"
    report = load_json(task_dir(root, done["task_id"]) / "asset-report.json")
    assert codes_of(report) == ["E_BAD_JSON"]

    big = "{" + " " * (av.ASSET_MAX_BYTES + 10) + "}"
    (root / "demo-repo" / "big.json").write_text(big, encoding="utf-8")
    _, _, _, outcome2, done2 = submit_and_run(root, "demo-repo/big.json")
    assert outcome2 == "failed"
    assert done2["error"]["code"] == "ASSET_TOO_LARGE"
    assert not (task_dir(root, done2["task_id"]) / "result.json").exists()


def a13_in_process_concurrency():
    root = case_root("A13", clone_record())
    engine = pw.Engine(root)
    results, errors = [], []
    barrier = threading.Barrier(8)

    def worker():
        try:
            barrier.wait()
            task, dedup = engine.create(payload(root, request_key="req-016-race"))
            results.append((task["task_id"], dedup))
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors, errors
    assert len({task_id for task_id, _ in results}) == 1, results
    assert sum(1 for _, dedup in results if dedup is False) == 1, results
    task_id = results[0][0]
    assert len(engine.ledger(task_id)) == 1


def run_cli(args, timeout=180):
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "worker" / "pai_cli.py")] + args,
        cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
        errors="replace", env=env, timeout=timeout)
    payload_out = None
    for line in (proc.stdout or "").splitlines()[::-1]:
        line = line.strip()
        if line.startswith("{"):
            try:
                payload_out = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    return proc.returncode, payload_out, (proc.stderr or "")


def a14_cli_cross_process():
    root = case_root("A14", clone_record())
    code, out, err = run_cli(["--root", str(root), "submit", "--run",
                              "--request-key", "req-016-cli"])
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    assert out["state"] == "SUCCEEDED" and out["result_present"] is True

    code, status, err = run_cli(["status", "--root", str(root), "--task", task_id])
    assert code == 0, (code, status, err)
    assert status["state"] == "SUCCEEDED" and status["result_present"] is True
    assert status["summary_present"] is True and status["report_present"] is True
    assert status["ledger_events"] == 4

    code, result, err = run_cli(["result", "--root", str(root), "--task", task_id])
    assert code == 0 and result["result"]["exit_code"] == 0
    assert result["asset_summary"]["field_valid"] == 10

    code, again, _ = run_cli(["--root", str(root), "submit", "--run",
                              "--request-key", "req-016-cli"])
    assert code == 0 and again["dedup"] is True
    assert again["outcome"] == "reused_succeeded"
    assert again["task_id"] == task_id

    code, cancelled, _ = run_cli(["cancel", "--root", str(root), "--task", task_id])
    assert code == 0 and cancelled["outcome"] == "ignored"
    code, _, _ = run_cli(["run", "--root", str(root), "--task", task_id])
    assert code == 2, code


def a15_demo_regression():
    root = case_root("A15", clone_record())
    (root / "demo-repo" / "input.txt").write_text("OK\n", encoding="utf-8")
    engine = pw.Engine(root)
    broker = pw.Broker()

    def demo_task(kind, params, key):
        task, _ = engine.create({
            "schema": pw.SCHEMA_TASK, "request_key": key,
            "action": {"kind": kind, "target_scope": ["repo:demo-repo"],
                       "params": dict({"timeout_s": 5}, **params),
                       "inputs_digest": pw.digest_text("OK")},
            "max_attempts": 1, "credential_ref": None})
        engine.enqueue(task["task_id"])
        return engine.run(task["task_id"], broker)

    outcome, done = demo_task("demo.check", {"expect": "OK"}, "req-a15-ok")
    assert outcome == "succeeded" and done["state"] == "SUCCEEDED"
    outcome2, done2 = demo_task("demo.check", {"expect": "NOPE"}, "req-a15-bad")
    assert outcome2 == "failed" and done2["error"]["code"] == "CHECK_MISMATCH"
    outcome3, done3 = demo_task("demo.noop", {}, "req-a15-noop")
    assert outcome3 == "succeeded"
    # 高风险动作未获批仍 fail-closed
    task, _ = engine.create({
        "schema": pw.SCHEMA_TASK, "request_key": "req-a15-risk",
        "action": {"kind": "system.exec_remote", "target_scope": ["repo:demo"],
                   "params": {"timeout_s": 5},
                   "inputs_digest": pw.digest_text("OK")},
        "max_attempts": 1, "credential_ref": None})
    engine.enqueue(task["task_id"])
    outcome4, done4 = engine.run(task["task_id"], broker)
    assert outcome4 == "failed" and done4["error"]["code"] == "APPROVAL_REQUIRED"


def a16_event_revision_contract():
    root = case_root("A16", clone_record())
    engine = pw.Engine(root)
    ok, _ = engine.create(payload(root, request_key="req-a16-ok"))
    engine.enqueue(ok["task_id"])
    engine.run(ok["task_id"], pw.Broker())
    bad_root = case_root("A16b", None)
    bad_engine = pw.Engine(bad_root)
    bad, _ = bad_engine.create(payload(bad_root, "demo-repo/none.json",
                                       request_key="req-a16-bad"))
    bad_engine.enqueue(bad["task_id"])
    bad_engine.run(bad["task_id"], pw.Broker())
    cancelled, _ = engine.create(payload(root, request_key="req-a16-cancel"))
    engine.enqueue(cancelled["task_id"])
    engine.request_cancel(cancelled["task_id"])

    bump_types = {"state.transition", "approval.granted", "action.revised",
                  "acceptance.recorded"}
    seen = 0
    for target_root, target_engine in ((root, engine), (bad_root, bad_engine)):
        for directory in (target_root / "runs").iterdir():
            if not directory.is_dir() or directory.name.startswith("_"):
                continue
            seen += 1
            ledger = target_engine.ledger(directory.name)
            ids = [event["event_id"] for event in ledger]
            assert len(ids) == len(set(ids)), directory.name
            assert [e["seq"] for e in ledger] == list(range(1, len(ledger) + 1))
            task = target_engine.get(directory.name)
            bumps = [e for e in ledger if e["type"] in bump_types]
            assert task["revision"] == 1 + len(bumps), (
                directory.name, task["revision"], len(bumps))
    assert seen == 3, seen


def a17_cli_root_outside():
    outside = ROOT.anchor
    code, out, err = run_cli(["--root", outside, "status", "--task", "tsk_x"])
    assert code == 2, (code, out, err)
    assert out is not None and out["ok"] is False
    assert out["code"] == "BAD_ROOT", out
    code2, out2, _ = run_cli(["--root", str(ROOT.parent), "list"])
    assert code2 == 2 and out2["code"] == "BAD_ROOT", (code2, out2)


# ---------------------------------------------------------------- A18–A22（H01/H02 回归）
HARDEN_MARKER = "PAI-FORGED-" + uuid.uuid4().hex[:8].upper()


def _trusted_field(field):
    """错误证据的 field 只能是受信键名/固定占位符/数字下标。"""
    if field is None:
        return True
    parts = re.split(r"/|\[[0-9]+\]", field)
    return all(part == "" or part in av.TRUSTED_PATH_KEYS or
               part == av.SAFE_PATH_SEGMENT for part in parts)


def a18_inputs_digest_binding():
    """H01：提交登记的输入摘要必须与执行时读到的同一份内容一致。"""
    root = case_root("A18", clone_record())
    code, out, err = run_cli(["--root", str(root), "submit",
                              "--request-key", "req-a18-run"])
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    task = load_json(task_dir(root, task_id) / "task.json")
    record_path = root / "demo-repo" / "asset-record.json"
    # 文本摘要与既有 read_text 语义一致（UTF-8 解码 + 通用换行归一）。
    assert task["action"]["inputs_digest"] == pw.digest_text(
        record_path.read_text(encoding="utf-8"))
    # 提交后把文件换成另一份同样合法的记录：执行必须失败，而不是静默校验新内容。
    changed = clone_record()
    changed["fields"]["cpu_vcpu"]["value"] = 8
    record_path.write_text(json.dumps(changed, ensure_ascii=False),
                           encoding="utf-8")
    code, runout, err = run_cli(["run", "--root", str(root),
                                 "--task", task_id])
    assert code == 1, (code, runout, err)
    assert runout["state"] == "FAILED", runout
    assert runout["error"]["code"] == "INPUTS_DIGEST_MISMATCH", runout
    td = task_dir(root, task_id)
    for name in ("result.json", "asset-summary.json", "asset-report.json"):
        assert not (td / name).exists(), name
    assert "INPUTS_DIGEST_MISMATCH" in (td / "run.log").read_text(
        encoding="utf-8")
    assert "Traceback" not in (err or "")


def a19_non_utf8_is_task_failure():
    """H01：非 UTF-8 记录提交不 traceback，执行给明确任务失败。"""
    root = case_root("A19", clone_record())
    (root / "demo-repo" / "gbk.json").write_bytes(
        b'{"schema": "\xd6\xd0\xce\xc4"}')
    code, out, err = run_cli(["--root", str(root), "submit", "--record",
                              "demo-repo/gbk.json",
                              "--request-key", "req-a19-run"])
    assert code == 0, (code, out, err)
    assert "Traceback" not in (err or "")
    code, runout, err = run_cli(["run", "--root", str(root),
                                 "--task", out["task_id"]])
    assert code == 1, (code, runout, err)
    assert runout["error"]["code"] == "ASSET_VALIDATION_FAILED", runout
    report = load_json(task_dir(root, out["task_id"]) / "asset-report.json")
    assert codes_of(report) == ["E_BAD_ENCODING"], report
    assert "Traceback" not in (err or "")


def a20_error_evidence_redacted():
    """H02：未知键/违规键路径/非法 schema/错误 unit/withheld 均不回显。"""
    marker = HARDEN_MARKER
    record = clone_record()
    record["unlisted-" + marker] = {"value": marker, "unit": "text"}
    record["schema"] = marker + "/v1"
    record["fields"]["unlisted_" + marker] = {"value": marker, "unit": "text"}
    record["fields"]["password_" + marker] = {"value": "x", "unit": "text"}
    record["fields"]["memory_allocated_gib"]["unit"] = "MiB-" + marker
    record["fields"]["os"]["value"] = "Ubuntu @ " + marker + " 127.0.0.1"
    record["redaction"]["withheld"] = [marker, "127.0.0.1"]
    root = case_root("A20", record)
    code, out, err = run_cli(["--root", str(root), "submit", "--run",
                              "--request-key", "req-a20-run"])
    assert code == 1, (code, out, err)
    task_id = out["task_id"]
    td = task_dir(root, task_id)
    report = load_json(td / "asset-report.json")
    assert report["ok"] is False and report["schema"] == av.SCHEMA_REPORT
    codes = set(codes_of(report))
    needed = {"E_REDACTION_VIOLATION", "E_UNIT_MISMATCH", "E_BAD_SCHEMA",
              "E_UNKNOWN_TOP_FIELD", "E_UNKNOWN_FIELD"}
    assert needed <= codes, (needed, codes)
    assert set(report) <= {"schema", "ok", "asset_path", "inputs_digest",
                           "issue_count", "issues", "checked_at"}, set(report)
    for issue in report["issues"]:
        assert set(issue) == {"code", "field", "detail"}, issue
        assert issue["code"].startswith("E_"), issue
        assert _trusted_field(issue["field"]), issue
    texts = {
        "report": (td / "asset-report.json").read_text(encoding="utf-8"),
        "task": (td / "task.json").read_text(encoding="utf-8"),
        "ledger": (td / "ledger.jsonl").read_text(encoding="utf-8"),
        "log": (td / "run.log").read_text(encoding="utf-8"),
        "cli": json.dumps(out, ensure_ascii=False) + (err or ""),
    }
    for name, text in texts.items():
        assert marker not in text, name
        assert "127.0.0.1" not in text, name
    code, status, _ = run_cli(["status", "--root", str(root),
                               "--task", task_id])
    assert code == 0
    status_text = json.dumps(status, ensure_ascii=False)
    assert marker not in status_text and "127.0.0.1" not in status_text
    code, result, _ = run_cli(["result", "--root", str(root),
                               "--task", task_id])
    assert code == 1 and result["ok"] is False
    assert marker not in json.dumps(result, ensure_ascii=False)


def a21_summary_free_text_redacted():
    """H02：withheld 自由文本只留数量+哈希；redaction=null 不抛 traceback。"""
    marker = HARDEN_MARKER
    record = clone_record()
    record["redaction"]["withheld"] = [marker, "login"]
    root = case_root("A21", record)
    code, out, err = run_cli(["--root", str(root), "submit", "--run",
                              "--request-key", "req-a21-run"])
    assert code == 0, (code, out, err)
    task_id = out["task_id"]
    td = task_dir(root, task_id)
    summary_text = (td / "asset-summary.json").read_text(encoding="utf-8")
    summary = json.loads(summary_text)
    assert marker not in summary_text
    assert summary["redaction"]["withheld_count"] == 2
    assert summary["redaction"]["withheld_digest"].startswith("sha256:")
    assert "withheld_declared" not in summary["redaction"]
    assert summary["redaction"]["identifier_scan"] == "clean"
    for name, text in {
        "task": (td / "task.json").read_text(encoding="utf-8"),
        "ledger": (td / "ledger.jsonl").read_text(encoding="utf-8"),
        "log": (td / "run.log").read_text(encoding="utf-8"),
        "cli": json.dumps(out, ensure_ascii=False) + (err or ""),
    }.items():
        assert marker not in text, name
    code, result, _ = run_cli(["result", "--root", str(root),
                               "--task", task_id])
    assert code == 0
    result_text = json.dumps(result, ensure_ascii=False)
    assert marker not in result_text
    assert result["asset_summary"]["redaction"]["withheld_count"] == 2
    # redaction: null 是合法记录：应正常出摘要，而不是 AttributeError traceback。
    null_redaction = clone_record()
    null_redaction["redaction"] = None
    root2 = case_root("A21b", null_redaction)
    code, out2, err2 = run_cli(["--root", str(root2), "submit", "--run",
                                "--request-key", "req-a21b-run"])
    assert code == 0, (code, out2, err2)
    summary2 = load_json(task_dir(root2, out2["task_id"]) /
                         "asset-summary.json")
    assert summary2["redaction"]["withheld_count"] == 0


def _make_junction(link, target):
    if os.name != "nt":
        return False
    comspec = os.environ.get("ComSpec", "cmd.exe")
    try:
        proc = subprocess.run(
            [comspec, "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def a22_link_depth_and_read_limits():
    """H02/H01：链接越界、深嵌套、读取上限都只给明确错误，不 traceback。"""
    root = case_root("A22", clone_record())
    other = root / "worker"          # 工作区内、但不在允许目录里的位置
    other.mkdir(parents=True)
    (other / "asset-record.json").write_text(
        json.dumps(clone_record(), ensure_ascii=False), encoding="utf-8")
    link = root / "demo-repo" / "linked"
    linked = _make_junction(link, other)
    try:
        if linked:
            try:
                av.resolve_asset_path(
                    root, "demo-repo/linked/asset-record.json")
            except av.AssetPathError as exc:
                assert exc.code == "BAD_ASSET_PATH", exc.code
                assert exc.detail == "outside-allowed-dir", exc.detail
            else:
                raise AssertionError("指向工作区其它位置的链接未被拒绝")
            code, out, err = run_cli(
                ["--root", str(root), "submit", "--record",
                 "demo-repo/linked/asset-record.json",
                 "--request-key", "req-a22-link"])
            assert code == 0, (code, out, err)
            code, runout, err = run_cli(["run", "--root", str(root),
                                         "--task", out["task_id"]])
            assert code == 1, (code, runout, err)
            assert runout["error"]["code"] == "BAD_ASSET_PATH", runout
            assert not (task_dir(root, out["task_id"]) /
                        "result.json").exists()
        else:
            # 平台不允许建链接：直接验证允许目录包含性判定。
            root_path = root.resolve()
            roots = av._allowed_roots(root_path)
            assert av._within_allowed(
                (root_path / "demo-repo" / "asset-record.json").resolve(),
                roots)
            assert not av._within_allowed(
                (root_path / "worker" / "asset-record.json").resolve(), roots)
    finally:
        if linked:
            try:
                os.rmdir(str(link))
            except OSError:
                pass
    # 解析器层深嵌套：明确任务失败，不抛 traceback。
    (root / "demo-repo" / "deep.json").write_text(
        '{"deep":' + "[" * 5000 + "]" * 5000 + "}", encoding="utf-8")
    code, out, err = run_cli(["--root", str(root), "submit", "--run",
                              "--record", "demo-repo/deep.json",
                              "--request-key", "req-a22-deep"])
    assert code == 1, (code, out, err)
    assert out["error"]["code"] == "ASSET_VALIDATION_FAILED", out
    deep_report = load_json(task_dir(root, out["task_id"]) /
                            "asset-report.json")
    assert "E_TOO_DEEP" in codes_of(deep_report), deep_report
    assert "Traceback" not in (err or "")
    # 扫描层深嵌套（JSON 可解析）：同样给出明确错误而非递归崩溃。
    nested = {"leaf": "x"}
    for _ in range(40):
        nested = {"level": nested}
    scan_record = clone_record()
    scan_record["extra"] = nested
    scan_root = case_root("A22b", scan_record)
    code, out, err = run_cli(["--root", str(scan_root), "submit", "--run",
                              "--request-key", "req-a22-scan"])
    assert code == 1, (code, out, err)
    scan_report = load_json(task_dir(scan_root, out["task_id"]) /
                            "asset-report.json")
    assert "E_TOO_DEEP" in codes_of(scan_report), scan_report
    assert "Traceback" not in (err or "")
    # 有界读取自身也拒绝超限文件，不依赖 stat 预检。
    oversize = root / "demo-repo" / "oversize.json"
    oversize.write_text(" " * (av.ASSET_MAX_BYTES + 1), encoding="utf-8")
    try:
        av.read_asset_bytes(oversize)
    except av.AssetPathError as exc:
        assert exc.code == "ASSET_TOO_LARGE", exc.code
    else:
        raise AssertionError("超限文件未被有界读取拒绝")


# ---------------------------------------------------------------- 入口
def main():
    global CASES_DIR
    with tempfile.TemporaryDirectory(dir=ROOT, prefix="pai-asset-check-") as directory:
        CASES_DIR = Path(directory)
        return run_checks()


def run_checks():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    emit(f"# PAI-202611-016 verify-assets @ {pw.iso(pw.utcnow())}")
    emit(f"# cwd: {ROOT}")
    emit(f"# python: {sys.version.split()[0]} ({sys.executable})")
    emit("# command: python checks/verify_assets.py")
    emit()
    check("A01", "有效记录：SUCCEEDED + result/summary/report/run.log 落盘且摘要脱敏", a01_valid_success)
    check("A02", "缺必填字段 swap_gib -> E_MISSING_FIELD，无 result/summary", a02_missing_field)
    check("A03", "错误单位 GiB->MiB -> E_UNIT_MISMATCH", a03_wrong_unit)
    check("A04", "错误类型 \"8%\" -> E_TYPE", a04_wrong_type)
    check("A05", "越界 180% -> E_RANGE", a05_out_of_range)
    check("A06", "实例 ID / 内网地址 -> E_REDACTION_VIOLATION 且不回显原值", a06_redaction_violation)
    check("A07", "路径穿越/绝对路径/非允许目录 -> 契约层 BAD_ASSET_PATH，不建任务", a07_path_rejected_at_contract)
    check("A08", "记录文件缺失 -> 执行层 ASSET_RECORD_NOT_FOUND", a08_missing_file_at_execution)
    check("A09", "命令参数与可执行后缀不可注入 -> UNKNOWN_PARAM / BAD_ASSET_PATH", a09_no_arbitrary_command)
    check("A10", "排队取消：CANCELLED、终态 1 条、不可再执行、二次取消 ignored", a10_queue_cancel)
    check("A11", "重复提交：同 request_key 同 task_id、不新增事件、不重跑", a11_duplicate_submit)
    check("A12", "坏 JSON -> E_BAD_JSON；超体积 -> ASSET_TOO_LARGE", a12_bad_json_and_oversize)
    check("A13", "同 request_key 8 线程并发 -> 恰 1 个任务、1 条 created 事件", a13_in_process_concurrency)
    check("A14", "CLI 跨进程：submit/status/result/幂等重放/终态拦截", a14_cli_cross_process)
    check("A15", "原 demo 行为不变：demo.check 成功/失败、demo.noop、高风险 fail-closed", a15_demo_regression)
    check("A16", "资产任务事件 id 唯一、seq 连续、revision 单调", a16_event_revision_contract)
    check("A17", "CLI --root 越出仓库 -> BAD_ROOT，退出码 2", a17_cli_root_outside)
    check("A18", "H01：提交摘要与执行内容不一致 -> INPUTS_DIGEST_MISMATCH，不静默重读",
          a18_inputs_digest_binding)
    check("A19", "H01：非 UTF-8 提交/执行 -> 明确任务失败，无 traceback",
          a19_non_utf8_is_task_failure)
    check("A20", "H02：失败报告/CLI/任务状态/日志不回显伪造标记与回环地址",
          a20_error_evidence_redacted)
    check("A21", "H02：withheld 自由文本只留 count+digest；redaction=null 不崩溃",
          a21_summary_free_text_redacted)
    check("A22", "H02：链接越界/深嵌套/读取上限 -> 明确拒绝，无 traceback",
          a22_link_depth_and_read_limits)

    summary = {"suite": "pai-assets", "passed": len(PASSED), "failed": len(FAILED),
               "failed_ids": FAILED}
    emit()
    emit(json.dumps(summary, ensure_ascii=False))
    exit_code = 0 if not FAILED else 1
    emit(f"# exit: {exit_code}")
    (EVIDENCE / "verify-assets.log").write_text("\n".join(LINES) + "\n",
                                                encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
