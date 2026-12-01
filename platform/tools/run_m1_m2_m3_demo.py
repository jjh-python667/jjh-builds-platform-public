"""Reproducible end-to-end demonstration and interactive server launcher for
JJH Builds V4.0 M1 (Platform Closed-Loop + Execution & Conversation Panel),
M2 (JJH Browser Integration), and M3 (ClaudeCage Verification & Boundary).

Usage:
  1. Run complete automated M1 + M2 + M3 verification & generate JSON report:
     py -3 -X utf8 -B tools/run_m1_m2_m3_demo.py

  2. Start pre-seeded local loopback server for interactive browser walkthrough:
     py -3 -X utf8 -B tools/run_m1_m2_m3_demo.py --serve --port 8765
"""
import argparse
import json
from pathlib import Path
from secrets import token_urlsafe
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.http_api import LocalServer
from core.service import Platform
from core.v24_platform import PlatformV24


DEMO_TOKENS = {
    "operator": "jjh_v40_operator_demo_token_1234567890abcd",
    "chatgpt-review": "jjh_v40_reviewer_demo_token_1234567890abcd",
    "codex-reviewer": "jjh_v40_codex_reviewer_token_1234567890abcd",
    "grokbot": "jjh_v40_grokbot_demo_token_1234567890abcde",
    "codex": "jjh_v40_codex_demo_token_1234567890abcdefg",
    "deepseek": "jjh_v40_deepseek_demo_token_1234567890abcd",
    "claude-cage": "jjh_v40_claudecage_demo_token_1234567890ab",
    "mock-agent": "jjh_v40_mockagent_demo_token_1234567890abc",
    "antigravity-candidate": "jjh_v40_antigravity_cand_token_1234567890a",
}


def seed_and_verify(state_dir: Path, *, run_browser_smoke: bool = True) -> dict:
    state_dir.mkdir(parents=True, exist_ok=True)
    platform = Platform(state_dir)
    gw = PlatformV24(
        platform,
        tokens=DEMO_TOKENS,
        timeout=30,
        lock_ttl=300,
        enable_v40=True,
    )
    cp = gw.v40

    # 1. M1: Create project 'jjh-v40-lab' and add members
    try:
        proj = gw.create_project(
            DEMO_TOKENS["operator"],
            {
                "project_id": "jjh-v40-lab",
                "name": "JJH V4.0 Engineering Lab",
                "description": "M1/M2/M3 闭环验收与浏览器隔离演练项目",
            },
        )
    except Exception:
        proj = gw._project_view(DEMO_TOKENS["operator"], "jjh-v40-lab")

    for subj, role in (("grokbot", "member"), ("chatgpt-review", "operator"), ("codex", "viewer")):
        gw.add_project_member(DEMO_TOKENS["operator"], "jjh-v40-lab", {"subject_id": subj, "role": role})

    # 2. M1 Task 1: Import the real previous failed headless CLI session (9f236495-521b-4309-bf03-acefa2800f2e)
    hist_task, _ = cp.create_task(
        DEMO_TOKENS["grokbot"],
        project_id="demo",
        title="[M1 必测验收] 上次命令行失败会话复盘 (9f236495)",
        task_description="复盘 agy 命令行独立会话 9f236495-521b-4309-bf03-acefa2800f2e：核验执行步骤、写入拒绝原因及实际模型未确认状态",
        requested_model="default",
        idempotency_key="demo-hist-9f236495",
    )
    hist_import = cp.import_task_transcript(
        DEMO_TOKENS["operator"],
        hist_task["task_id"],
        {"source": "previous_cli_session"},
    )

    # 3. M1 Task 2: Full closed-loop lifecycle (Create -> Approve -> MOCK Execute -> Verify Evidence -> Accept)
    closed_task, _ = cp.create_task(
        DEMO_TOKENS["grokbot"],
        project_id="demo",
        title="[M1 闭环演示] 独立工作区 Python 计算模块与单元测试",
        task_description="在独立工作区创建 mini_calc 包与单元测试，附带脱敏测试 Bearer <REDACTED>",
        requested_model="gemini-2.5-pro",
        idempotency_key="demo-closed-loop-01",
    )
    cp.approve_task(
        DEMO_TOKENS["chatgpt-review"],
        closed_task["task_id"],
        approved=True,
        note="独立复核人批准执行",
    )
    closed_exec = cp.run_mock_attempt(
        DEMO_TOKENS["operator"],
        closed_task["task_id"],
        behavior="normal",
        requested_model="gemini-2.5-pro",
        actual_model="gemini-2.5-pro-preview-05-06",
        model_evidence_source="result.model_id",
    )
    closed_final = cp.accept_delivery(
        DEMO_TOKENS["chatgpt-review"],
        closed_task["task_id"],
        accepted=True,
        note="SHA-256 证据包与宿主独立 unittest 全部核验通过，准予结项",
    )
    md_export, _ = cp.export_task_timeline(DEMO_TOKENS["operator"], closed_task["task_id"], fmt="markdown")

    # 4. M1 Task 3: Multi-turn model fallback task left in awaiting_review for interactive UI inspection
    review_task, _ = cp.create_task(
        DEMO_TOKENS["grokbot"],
        project_id="demo",
        title="[M1 待复核演示] 多轮模型切换与回退记录",
        task_description="演示第 1 轮仅返回展示名称、第 2 轮回退至已确认模型的分轮核验记录",
        requested_model="claude-3-7-sonnet",
        idempotency_key="demo-fallback-review-01",
    )
    cp.approve_task(DEMO_TOKENS["chatgpt-review"], review_task["task_id"], approved=True)
    fallback_exec = cp.run_mock_attempt(
        DEMO_TOKENS["operator"],
        review_task["task_id"],
        behavior="normal",
        requested_model="claude-3-7-sonnet",
        multi_turn_models=[
            {
                "requested_model": "claude-3-7-sonnet",
                "actual_model": None,
                "model_display_name": "Claude 3.7 Sonnet (Display Name Only)",
                "evidence_source": "init.model_display_name",
                "reply": "第 1 轮配额受限，触发自动回退策略。",
            },
            {
                "requested_model": "gemini-2.5-pro",
                "actual_model": "gemini-2.5-pro-002",
                "evidence_source": "result.model_id",
                "reply": "第 2 轮切换至 gemini-2.5-pro-002 完成代码生成与单元测试。",
            },
        ],
    )

    # 5. M2: Create JJH Browser profiles & non-sensitive template + run session isolation verification
    prof_a = cp.browser.create_profile(
        DEMO_TOKENS["operator"],
        {
            "project_id": "demo",
            "name": "Project Demo - 研发测试配置 A",
            "purpose": "用于本地控制台与自建站点回归测试",
            "group_name": "dev-qa",
            "tags": ["localhost", "edge", "isolated"],
            "browser_type": "edge",
            "backend_mode": "local_chromium",
            "homepage_url": "http://127.0.0.1:8765/v24/",
            "bookmarks": [
                {"title": "JJH Control Center", "url": "http://127.0.0.1:8765/v24/", "folder": "Platform"},
            ],
        },
    )
    tpl_export = cp.browser.export_template_from_profile(DEMO_TOKENS["operator"], prof_a["profile_id"])
    tpl_created = cp.browser.create_template(DEMO_TOKENS["operator"], tpl_export["template"])
    prof_b = cp.browser.create_profile_from_template(
        DEMO_TOKENS["operator"], tpl_created["template_id"], "Project Demo - 研发测试配置 B (模板派生)"
    )

    iso_receipt = None
    if run_browser_smoke:
        iso_receipt = cp.browser.verify_session_isolation(
            DEMO_TOKENS["operator"], project_id="demo", browser_type="edge", desktop_mode=False
        )

    # 6. M3: Create ClaudeCage mock workspace and blocked real workspace
    cage_mock = cp.cage.create_workspace(
        DEMO_TOKENS["operator"],
        "demo",
        {"name": "Demo Mock Cage Sandbox", "backend_mode": "mock_cage"},
    )
    cage_mock_started = cp.cage.start_workspace(DEMO_TOKENS["operator"], cage_mock["cage_workspace_id"])
    cage_real = cp.cage.create_workspace(
        DEMO_TOKENS["operator"],
        "demo",
        {"name": "Demo Real Cage (Blocked Verification)", "backend_mode": "real_cage"},
    )

    report = {
        "m1_historical_cli_acceptance": {
            "task_id": hist_task["task_id"],
            "attempt_id": hist_import["attempt_id"],
            "conversation_id": hist_import["conversation_id"],
            "turns_count": hist_import["turns_count"],
            "verifier_status": hist_import["verifier_status"],
            "completeness_status": hist_import["completeness_status"],
            "actual_model": hist_import["model_provenance"]["actual_model"],
            "model_confirmation_status": hist_import["model_provenance"]["model_confirmation_status"],
            "model_confirmation_label": hist_import["model_provenance"]["model_confirmation_label"],
        },
        "m1_closed_loop": {
            "project_id": proj["project_id"],
            "task_id": closed_task["task_id"],
            "attempt_id": closed_exec["attempt_id"],
            "verifier_status": closed_exec["verifier_status"],
            "bundle_sha256": closed_exec["bundle_sha256"],
            "model_confirmation_status": closed_exec["model_provenance"]["model_confirmation_status"],
            "final_task_state": closed_final["state"],
            "markdown_export_bytes": len(md_export),
            "secret_redacted_in_export": "[REDACTED_TOKEN]" in md_export.decode("utf-8"),
        },
        "m1_multi_turn_fallback": {
            "task_id": review_task["task_id"],
            "attempt_id": fallback_exec["attempt_id"],
            "turns": fallback_exec["model_provenance"]["turns"],
            "fallback_count": fallback_exec["model_provenance"]["fallback_or_switch_count"],
        },
        "m2_jjh_browser": {
            "profile_a_id": prof_a["profile_id"],
            "profile_b_id": prof_b["profile_id"],
            "template_id": tpl_created["template_id"],
            "session_isolation_receipt": iso_receipt,
        },
        "m3_claude_cage": {
            "detection": cp.cage.detect(),
            "mock_workspace": {"id": cage_mock_started["cage_workspace_id"], "status": cage_mock_started["status"]},
            "real_workspace": {"id": cage_real["cage_workspace_id"], "status": cage_real["status"], "blocker": cage_real["blocker_reason"]},
        },
    }
    return {"platform": platform, "gw": gw, "report": report}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="Keep loopback HTTP server running for interactive walkthrough")
    parser.add_argument("--port", type=int, default=8765, help="Loopback TCP port (default: 8765)")
    parser.add_argument("--state-dir", type=Path, default=None, help="Optional state directory")
    parser.add_argument(
        "--report-out",
        type=Path,
        default=ROOT / "docs" / "audits" / "v40-evidence" / "m1-m2-m3-acceptance-report.json",
    )
    args = parser.parse_args()

    if args.state_dir:
        ctx = seed_and_verify(args.state_dir, run_browser_smoke=not args.serve)
        platform, gw, report = ctx["platform"], ctx["gw"], ctx["report"]
        args.report_out.parent.mkdir(parents=True, exist_ok=True)
        args.report_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if args.serve:
            op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
            with LocalServer(args.port, platform, op_key, rev_key, platform_v24=gw) as srv:
                print(f"JJH Builds V4.0 Control Center running at: http://127.0.0.1:{srv.server_port}/v24/", flush=True)
                print(f"  Operator Token (admin.read/write): {DEMO_TOKENS['operator']}", flush=True)
                print(f"  Reviewer Token (approval.decide):  {DEMO_TOKENS['chatgpt-review']}", flush=True)
                print(f"  Codex Reviewer Token (decide):     {DEMO_TOKENS['codex-reviewer']}", flush=True)
                print(f"  Submitter Token (task.submit):     {DEMO_TOKENS['grokbot']}", flush=True)
                try:
                    srv.serve_forever()
                except KeyboardInterrupt:
                    pass
        platform.close()
        return 0

    with TemporaryDirectory(prefix="jjh-v40-demo-") as tmp:
        ctx = seed_and_verify(Path(tmp) / "state", run_browser_smoke=True)
        platform, gw, report = ctx["platform"], ctx["gw"], ctx["report"]
        try:
            op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
            with LocalServer(0, platform, op_key, rev_key, platform_v24=gw) as srv:
                t = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
                t.start()
                qa = gw.v40.browser.run_authorized_qa_check(
                    DEMO_TOKENS["operator"],
                    project_id="demo",
                    url=f"http://127.0.0.1:{srv.server_port}/v24/",
                    expected_lang="en",
                )
                report["m2_jjh_browser"]["localhost_qa_check"] = qa
                srv.shutdown()
                t.join(timeout=5)
            args.report_out.parent.mkdir(parents=True, exist_ok=True)
            args.report_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
        finally:
            platform.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
