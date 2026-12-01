#!/usr/bin/env python
"""PAI Stage-0 可执行断言 C01–C19。

任务与样例数据写入本次检查专用临时目录。
退出码 0 表示全部通过；输出同时写入 evidence/verify.log。

运行：py checks/verify.py
"""
import json
import re
import shutil
import sys
import tempfile
import threading
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "worker"))
import pai_worker as pw  # noqa: E402

EVIDENCE = ROOT / "evidence"
LINES = []
PASSED = []
FAILED = []
STATE = {}


def emit(text=""):
    print(text)
    LINES.append(text)


def check(cid, title, fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - 断言失败要全部继续跑完
        FAILED.append(cid)
        emit(f"FAIL {cid} {title}: {exc!r}")
        traceback.print_exc()
    else:
        PASSED.append(cid)
        emit(f"PASS {cid} {title}")


def make_payload(kind="demo.check", scope=("repo:demo-repo",), params=None,
                 credential_ref=None, request_key=None, max_attempts=1):
    params = dict(params or {})
    params.setdefault("timeout_s", 5)
    return {
        "schema": pw.SCHEMA_TASK,
        "request_key": request_key or ("req-" + uuid.uuid4().hex),
        "action": {
            "kind": kind,
            "target_scope": list(scope),
            "params": params,
            "inputs_digest": pw.digest_text("OK"),
        },
        "max_attempts": max_attempts,
        "credential_ref": credential_ref,
    }


def new_task(engine, **kwargs):
    task, dedup = engine.create(make_payload(**kwargs))
    return task, dedup


def task_dir(engine, task_id):
    return engine.store.task_dir(task_id)


def terminal_events(engine, task_id):
    return [event for event in engine.ledger(task_id)
            if event["type"] == "state.transition"
            and event["to"] in pw.TERMINAL]


# ---------------------------------------------------------------- C01–C19
def c01_create(engine):
    task, dedup = new_task(engine, request_key="req-c01-create")
    assert dedup is False
    assert task["state"] == "CREATED" and task["revision"] == 1
    assert task["schema"] == pw.SCHEMA_TASK
    assert (task_dir(engine, task["task_id"]) / "task.json").exists()
    ledger = engine.ledger(task["task_id"])
    assert len(ledger) == 1
    assert ledger[0]["type"] == "task.created" and ledger[0]["to"] == "CREATED"
    STATE["c01"] = task


def c02_idempotent_create(engine):
    first, dedup = new_task(engine, request_key="req-c02-idem")
    second, dedup2 = new_task(engine, request_key="req-c02-idem")
    assert dedup is False and dedup2 is True
    assert second["task_id"] == first["task_id"]
    assert len(engine.ledger(first["task_id"])) == 1
    assert not (task_dir(engine, first["task_id"]) / "result.json").exists()


def c03_illegal_transition(engine):
    task = STATE["c01"]
    before = len(engine.ledger(task["task_id"]))
    try:
        engine.claim(task["task_id"])
    except pw.TransitionError as exc:
        assert exc.code == "ILLEGAL_TRANSITION", exc.code
    else:
        raise AssertionError("CREATED->RUNNING 应被拒绝")
    assert engine.get(task["task_id"])["state"] == "CREATED"
    assert len(engine.ledger(task["task_id"])) == before


def c04_success_and_acceptance(engine, broker):
    task, _ = new_task(engine, request_key="req-c04-happy",
                       params={"expect": "OK"})
    engine.enqueue(task["task_id"])
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "succeeded" and done["state"] == "SUCCEEDED"
    result = json.loads((task_dir(engine, done["task_id"]) / "result.json").read_text(
        encoding="utf-8"))
    assert result["exit_code"] == 0 and result["matched"] is True
    assert result["schema"] == pw.SCHEMA_RESULT
    assert engine.ledger(done["task_id"])[-1]["to"] == "SUCCEEDED"
    accepted = engine.accept(done["task_id"], "human:synthetic-reviewer",
                             "accepted", "结果与日志一致")
    assert accepted["acceptance"]["status"] == "ACCEPTED"
    assert accepted["state"] == "SUCCEEDED"
    assert (task_dir(engine, done["task_id"]) / "acceptance.json").exists()
    STATE["c04"] = accepted


def c05_failure(engine, broker):
    task, _ = new_task(engine, request_key="req-c05-fail",
                       params={"expect": "MISMATCH"})
    engine.enqueue(task["task_id"])
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "failed" and done["state"] == "FAILED"
    assert done["error"]["code"] == "CHECK_MISMATCH"
    assert not (task_dir(engine, done["task_id"]) / "result.json").exists()
    try:
        engine.accept(done["task_id"], "human:synthetic-reviewer", "accepted", "")
    except pw.TransitionError as exc:
        assert exc.code == "NOT_ACCEPTABLE", exc.code
    else:
        raise AssertionError("失败任务不得人工验收")


def c06_cancel(engine):
    task, _ = new_task(engine, request_key="req-c06-cancel")
    engine.enqueue(task["task_id"])
    status, cancelled = engine.request_cancel(task["task_id"])
    assert status == "cancelled" and cancelled["state"] == "CANCELLED"
    assert cancelled["cancel"]["reason_code"] == "USER_CANCELLED"
    assert not (task_dir(engine, task["task_id"]) / "result.json").exists()
    assert len(terminal_events(engine, task["task_id"])) == 1
    status2, again = engine.request_cancel(task["task_id"])
    assert status2 == "ignored" and again["state"] == "CANCELLED"
    assert any(event["type"] == "cancel.ignored"
               for event in engine.ledger(task["task_id"]))


def c07_cancel_race(engine):
    for round_no in range(8):
        task, _ = new_task(engine, request_key=f"req-c07-race-{round_no}")
        engine.enqueue(task["task_id"])
        running = engine.claim(task["task_id"])
        base_revision = running["revision"]
        barrier = threading.Barrier(2)
        outcome = {}

        def do_complete():
            barrier.wait()
            try:
                outcome["complete"] = engine.complete(
                    task["task_id"], base_revision,
                    {"exit_code": 0, "matched": True, "duration_ms": 0})
            except Exception as exc:  # noqa: BLE001
                outcome["complete"] = repr(exc)

        def do_cancel():
            barrier.wait()
            try:
                outcome["cancel"] = engine.request_cancel(
                    task["task_id"], reason_code="RACE_TEST")
            except Exception as exc:  # noqa: BLE001
                outcome["cancel"] = repr(exc)

        workers = [threading.Thread(target=do_complete),
                   threading.Thread(target=do_cancel)]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()
        final = engine.get(task["task_id"])
        ledger = engine.ledger(task["task_id"])
        terminals = terminal_events(engine, task["task_id"])
        assert len(terminals) == 1, (round_no, final["state"],
                                     [event["to"] for event in terminals])
        assert final["state"] in ("SUCCEEDED", "CANCELLED")
        result_file = task_dir(engine, task["task_id"]) / "result.json"
        if final["state"] == "CANCELLED":
            assert not result_file.exists(), round_no
            assert isinstance(outcome["complete"], tuple), outcome
            assert outcome["complete"][0] == "superseded", outcome
        else:
            assert result_file.exists(), round_no
            assert any(event["type"] == "cancel.ignored" for event in ledger)


def _approved_high_risk(engine, request_key, params=None):
    task, _ = new_task(engine, kind="system.write_outside_workspace",
                       request_key=request_key,
                       params=params or {"timeout_s": 5,
                                         "write_paths": ["runs/"]})
    engine.enqueue(task["task_id"])
    awaiting, approval = engine.request_approval(task["task_id"])
    assert awaiting["state"] == "AWAITING_APPROVAL"
    assert approval["action_digest"] == pw.action_digest(task["action"])
    return task, approval


def c08_high_risk_without_approval(engine, broker):
    task, _ = new_task(engine, kind="system.exec_remote",
                       request_key="req-c08-noapproval",
                       params={"timeout_s": 5})
    engine.enqueue(task["task_id"])
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "failed" and done["state"] == "FAILED"
    assert done["error"]["code"] == "APPROVAL_REQUIRED"
    assert not (task_dir(engine, done["task_id"]) / "effect-journal.jsonl").exists()


def c09_approval_bound_success(engine, broker):
    task, approval = _approved_high_risk(engine, "req-c09-approve")
    granted = engine.grant_approval(task["task_id"],
                                    "human:synthetic-reviewer",
                                    approved=True, expires_in_s=300)
    assert granted["state"] == "QUEUED"
    assert granted["approval_ref"] == approval["approval_id"]
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "succeeded" and done["state"] == "SUCCEEDED"
    journal = task_dir(engine, task["task_id"]) / "effect-journal.jsonl"
    lines = journal.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["simulated"] is True
    assert entry["approval_id"] == approval["approval_id"]


def c10_action_mismatch(engine, broker):
    task, _ = _approved_high_risk(engine, "req-c10-mismatch")
    engine.grant_approval(task["task_id"], approved=True, expires_in_s=300)
    revised = dict(task["action"])
    revised["target_scope"] = ["repo:other"]
    engine.revise_action(task["task_id"], revised)
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "failed"
    assert done["error"]["code"] == "APPROVAL_ACTION_MISMATCH"
    assert not (task_dir(engine, done["task_id"]) / "effect-journal.jsonl").exists()


def c11_approval_replay(engine):
    task, _ = _approved_high_risk(engine, "req-c11-replay")
    engine.grant_approval(task["task_id"], approved=True, expires_in_s=300)
    snapshot = engine.get(task["task_id"])
    ok, code = engine.verify_approval(snapshot)
    assert ok is True and code == "OK", code
    ok2, code2 = engine.verify_approval(snapshot)
    assert ok2 is False and code2 == "APPROVAL_REPLAY", code2


def c12_approval_expired(engine, broker):
    task, _ = _approved_high_risk(engine, "req-c12-expired")
    engine.grant_approval(task["task_id"], approved=True, expires_in_s=-10)
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "failed"
    assert done["error"]["code"] == "APPROVAL_EXPIRED"
    assert not (task_dir(engine, done["task_id"]) / "effect-journal.jsonl").exists()


def c13_scope_exceeded(engine, broker):
    task, _ = _approved_high_risk(engine, "req-c13-scope")
    engine.grant_approval(
        task["task_id"], approved=True, expires_in_s=300,
        scope_override={"resources": ["repo:demo-repo"], "max_seconds": 1,
                        "max_attempts": 1, "write_paths": []})
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "failed"
    assert done["error"]["code"] == "APPROVAL_SCOPE_EXCEEDED"
    assert not (task_dir(engine, done["task_id"]) / "effect-journal.jsonl").exists()


def c14_credential_not_persisted(engine, broker):
    task, _ = new_task(engine, request_key="req-c14-cred",
                       credential_ref="cred://vault/demo-alias")
    engine.enqueue(task["task_id"])
    outcome, done = engine.run(task["task_id"], broker)
    assert outcome == "succeeded" and done["state"] == "SUCCEEDED"
    persisted = json.loads((task_dir(engine, task["task_id"]) / "task.json").read_text(
        encoding="utf-8"))
    assert persisted["credential_ref"] == "cred://vault/demo-alias"
    result = json.loads((task_dir(engine, task["task_id"]) / "result.json").read_text(
        encoding="utf-8"))
    assert result["credential_audit_id"].startswith("ba_")
    tokens = broker.all_tokens_for_test()
    assert tokens and all(token.startswith("sk-synth-") for token in tokens)
    for path in engine.store.runs.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for token in tokens:
            assert token not in text, f"票据落盘: {path}"


def c15_secret_field_injected(engine):
    def action_with(params):
        return {"kind": "demo.check", "target_scope": ["repo:demo-repo"],
                "params": params, "inputs_digest": pw.digest_text("OK")}

    cases = [
        ({"request_key": "req-c15-param",
          "action": action_with({"timeout_s": 5, "expect": "OK",
                                 "api_key": "sk-synth-injected"})},
         "SECRET_FIELD_FORBIDDEN"),
        ({"request_key": "req-c15-top",
          "action": action_with({"timeout_s": 5, "expect": "OK"}),
          "token": "sk-synth-injected"},
         "SECRET_FIELD_FORBIDDEN"),
        (make_payload(request_key="req-c15-ref",
                      credential_ref="sk-synth-plain-inject"),
         "BAD_CREDENTIAL_REF"),
    ]
    for payload, expected in cases:
        try:
            engine.create(payload)
        except pw.ContractViolation as exc:
            assert exc.code == expected, (expected, exc.code)
        else:
            raise AssertionError(f"{expected} 未触发")


def c16_secret_scan(engine):
    patterns = [
        re.compile(r"sk-[A-Za-z0-9]{8,}"),
        re.compile(r"AKIA[0-9A-Z]{16}"),
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
        re.compile(r"(?i)(api[_-]?key|password|secret)\s*[:=]\s*"
                   r"[\"'][^\"']{6,}[\"']"),
    ]
    hits = []
    for path in engine.store.runs.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in patterns:
            for match in pattern.finditer(text):
                hits.append((str(path.relative_to(engine.store.root)),
                             pattern.pattern, match.group(0)[:24]))
    assert not hits, hits


def c17_acceptance_gate(engine, broker):
    failed, _ = new_task(engine, request_key="req-c17-fail",
                         params={"expect": "MISMATCH"})
    engine.enqueue(failed["task_id"])
    engine.run(failed["task_id"], broker)
    try:
        engine.accept(failed["task_id"], "human:synthetic-reviewer",
                      "accepted", "")
    except pw.TransitionError as exc:
        assert exc.code == "NOT_ACCEPTABLE", exc.code
    else:
        raise AssertionError("失败任务不得验收")
    try:
        engine.accept(STATE["c04"]["task_id"], "human:synthetic-reviewer",
                      "accepted", "")
    except pw.TransitionError as exc:
        assert exc.code == "ALREADY_DECIDED", exc.code
    else:
        raise AssertionError("重复验收应被拒绝")
    fresh, _ = new_task(engine, request_key="req-c17-reject")
    engine.enqueue(fresh["task_id"])
    engine.run(fresh["task_id"], broker)
    rejected = engine.accept(fresh["task_id"], "human:synthetic-reviewer",
                             "rejected", "与预期不符")
    assert rejected["acceptance"]["status"] == "REJECTED"
    assert rejected["state"] == "SUCCEEDED"
    assert (task_dir(engine, fresh["task_id"]) / "acceptance.json").exists()


def c18_event_and_revision_contract(engine):
    bump_types = {"state.transition", "approval.granted",
                  "action.revised", "acceptance.recorded"}
    for directory in engine.store.runs.iterdir():
        if not directory.is_dir() or directory.name.startswith("_"):
            continue
        task_id = directory.name
        ledger = engine.ledger(task_id)
        ids = [event["event_id"] for event in ledger]
        assert len(ids) == len(set(ids)), task_id
        seqs = [event["seq"] for event in ledger]
        assert seqs == list(range(1, len(seqs) + 1)), task_id
        task = engine.get(task_id)
        bumps = [event for event in ledger if event["type"] in bump_types]
        assert task["revision"] == 1 + len(bumps), (
            task_id, task["revision"], len(bumps))


def c19_task_id_scope(engine):
    marker_id = "tsk_0000000000000001"
    outside = engine.store.root / "foreign" / marker_id
    outside.mkdir(parents=True)
    (outside / "task.json").write_text('{"state":"SUCCEEDED"}', encoding="utf-8")
    for candidate in (f"../foreign/{marker_id}", str(outside), marker_id + "\\n"):
        try:
            engine.get(candidate)
        except pw.ContractViolation as exc:
            assert exc.code == "BAD_TASK_ID"
        else:
            raise AssertionError("out-of-scope task ID accepted")


# ---------------------------------------------------------------- 入口
def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="pai-state-machine-") as directory:
        test_root = Path(directory)
        shutil.copytree(ROOT / "demo-repo", test_root / "demo-repo")
        return run_checks(test_root)


def run_checks(test_root):
    engine = pw.Engine(test_root)
    broker = pw.Broker()

    emit(f"# PAI Stage-0 verify @ {datetime.now(timezone.utc).isoformat()}")
    emit(f"# test root: {test_root}")
    emit(f"# python: {sys.version.split()[0]} ({sys.executable})")
    emit("# command: python checks/verify.py")
    emit()
    check("C01", "创建：task.json，CREATED，revision=1，单条 created 事件",
          lambda: c01_create(engine))
    check("C02", "幂等创建：同 request_key 返回原 task_id，不新增事件",
          lambda: c02_idempotent_create(engine))
    check("C03", "非法迁移 CREATED->RUNNING 拒绝且状态/日志不变",
          lambda: c03_illegal_transition(engine))
    check("C04", "成功路径与人工验收 ACCEPTED", lambda: c04_success_and_acceptance(
        engine, broker))
    check("C05", "失败路径：CHECK_MISMATCH、无 result.json、不可验收",
          lambda: c05_failure(engine, broker))
    check("C06", "取消：CANCELLED、终态事件 1 条、二次取消 ignored",
          lambda: c06_cancel(engine))
    check("C07", "取消/成功竞态 8 轮：终态事件恰 1 条、无双重结果",
          lambda: c07_cancel_race(engine))
    check("C08", "高风险缺审批：APPROVAL_REQUIRED，无 effect journal",
          lambda: c08_high_risk_without_approval(engine, broker))
    check("C09", "审批绑定成功：AWAITING_APPROVAL->QUEUED->SUCCEEDED",
          lambda: c09_approval_bound_success(engine, broker))
    check("C10", "动作错绑：改 target_scope 后 APPROVAL_ACTION_MISMATCH",
          lambda: c10_action_mismatch(engine, broker))
    check("C11", "审批重放：nonce 二次使用 APPROVAL_REPLAY",
          lambda: c11_approval_replay(engine))
    check("C12", "审批过期：APPROVAL_EXPIRED", lambda: c12_approval_expired(
        engine, broker))
    check("C13", "越权范围：APPROVAL_SCOPE_EXCEEDED",
          lambda: c13_scope_exceeded(engine, broker))
    check("C14", "凭证只留句柄与 audit id，票据未落盘",
          lambda: c14_credential_not_persisted(engine, broker))
    check("C15", "密钥字段注入被契约拒绝",
          lambda: c15_secret_field_injected(engine))
    check("C16", "runs/ 全量泄露扫描 0 命中", lambda: c16_secret_scan(engine))
    check("C17", "验收门禁：失败不可验收、重复验收拒绝、rejected 留痕",
          lambda: c17_acceptance_gate(engine, broker))
    check("C18", "事件 id 唯一、seq 连续、revision 单调",
          lambda: c18_event_and_revision_contract(engine))

    check("C19", "拒绝借任务 ID 读取工作区外的任务", lambda: c19_task_id_scope(engine))

    summary = {"suite": "pai-stage0", "passed": len(PASSED),
               "failed": len(FAILED), "failed_ids": FAILED}
    emit()
    emit(json.dumps(summary, ensure_ascii=False))
    exit_code = 0 if not FAILED else 1
    emit(f"# exit: {exit_code}")
    (EVIDENCE / "verify.log").write_text("\n".join(LINES) + "\n",
                                         encoding="utf-8")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())