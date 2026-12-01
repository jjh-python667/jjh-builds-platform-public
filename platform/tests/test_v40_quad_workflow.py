"""V4.0 Stages 1-4 Quad-Workflow, D-Drive Browser/Chrome/Cage, Stability & DeepSeek Harness Tests.

Covers end-to-end verification under real D-drive containment:
* Stage 1 Chain #1 (Pass): GrokBot dispatches Task #1 -> Operator approves -> Antigravity claims
  real manual handoff -> runs real D-drive desktop Edge A/B Cookie + localStorage isolation
  & reopen persistence -> delivers real on-disk proof & SHA-256 -> Codex independently reproduces
  in a separate D-drive workspace and approves -> GrokBot queries the exact same Task ID
  via GET /v2/tasks/{id}/summary and receives redacted approval summary.
* Stage 1 Chain #2 (Failure): Quota insufficient / stale gate (fail-closed under Task ID),
  fake-success CLI/manual denial & empty reply blocking, path escape rejection, and Codex
  review rejection ('rejected') -> GrokBot traces exact failure reason & next_action by Task ID.
* Stage 2 Browser / Chrome / ClaudeCage: group/search/archive/restore/duplicate launch,
  restart runtime reconciliation (running -> closed when process gone), Windows GPO UserDataDir
  override propagation, honest Chrome not-installed disclosure + contract test, and real host
  ClaudeCage 0.1.7 MIT + Windows Home Hyper-V / account_locked blockers.
* Stage 3 Stability, D-Drive Bridge Roundtrip & SQLite Ops: idempotency conflicts, late stale-gen
  fencing, crash recovery UNKNOWN -> reconciliation, cross-project 404 isolation, secret
  sanitization, isolated D-drive codex-grok-bridge v0.2 + pwsh lock roundtrip without mutating
  host inboxes, and v24_ops backup/restore + schema 0010 verification.
* Stage 4 DeepSeek Harness: real ${PROVIDER_HOME}\\DeepSeek Harness.exe + Node 24 zstd + session
  count probing, honest BLOCKED autonomous CLI + quota=unknown + retest_command, session.v4
  parsing (confirmed vs display_name_only vs unconfirmed, tool denials & incomplete protection),
  and manual session handoff -> Codex independent review.
"""
from datetime import datetime, timedelta, timezone
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock

from core import v24_ops, v40_schema
from core.d_runtime import DEFAULT_D_RUNTIME_ROOT, validate_d_managed_path
from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v40_bridges import DEFAULT_BRIDGE_ROOT, inspect_host_bridge
from core.v40_browser import detect_installed_browsers
from core.v40_deepseek_harness import inspect_deepseek_harness, parse_deepseek_session_events


REPO_ROOT = Path(__file__).resolve().parent.parent
SUBJECTS = (
    "grokbot",
    "codex",
    "deepseek",
    "claude-cage",
    "mock-agent",
    "chatgpt-review",
    "operator",
)
TOKENS = {s: (s.replace("-", "_") + "quadwf" * 8)[:40] for s in SUBJECTS}
CANDIDATE_TOKEN = ("antigravity_cand_" + "quadwf" * 8)[:40]
CODEX_REVIEWER_TOKEN = ("codex_reviewer_" + "quadwf" * 8)[:40]


def _close_platform(plat):
    try:
        plat.close()
    except Exception:
        pass


class _QuadTestMixin:
    def _start_server(self, clock_fn=None):
        temp = TemporaryDirectory(prefix="jjh-quad-")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        clk = clock_fn or (lambda: 2000.0)
        plat = Platform(root)
        self.addCleanup(_close_platform, plat)
        tokens = {
            **TOKENS,
            "antigravity-candidate": CANDIDATE_TOKEN,
            "codex-reviewer": CODEX_REVIEWER_TOKEN,
        }
        gw = PlatformV24(
            plat,
            tokens=tokens,
            clock=clk,
            timeout=30,
            lock_ttl=120,
            enable_v40=True,
        )
        op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
        srv = LocalServer(0, plat, op_key, rev_key, platform_v24=gw)
        self.addCleanup(srv.server_close)
        thr = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
        thr.start()
        self.addCleanup(thr.join)
        self.addCleanup(srv.shutdown)
        return root, plat, gw, srv

    def _http(self, port: int, method: str, path: str, expected_status: int, *, token: str = "", body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", port, timeout=60)
        hdrs = dict(headers or {})
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if body is not None:
            hdrs["Content-Type"] = "application/json"
        try:
            conn.request(method, path, json.dumps(body) if body is not None else None, hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            self.assertEqual(resp.status, expected_status, f"{method} {path} -> {resp.status}: {raw}")
            ctype = resp.getheader("Content-Type") or ""
            return json.loads(raw) if "application/json" in ctype and raw else raw
        finally:
            conn.close()


class V40QuadChainE2ETests(unittest.TestCase, _QuadTestMixin):
    def test_chain1_pass_grokbot_to_edge_to_codex_independent_repro_to_grokbot_summary(self):
        root, _plat, gw, srv = self._start_server()
        port = srv.server_port
        self.assertEqual(root.drive.upper(), "D:")
        validate_d_managed_path(root, require_drive="D:")

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        bridge_req_id = "11111111-2222-4333-8444-555555555555"

        # 1. GrokBot submits Task #1 (JJH Browser Edge A/B isolation & persistence)
        created = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-chain1-task-01"},
            body={
                "project_id": "demo",
                "title": "Stage1 Task #1: JJH Browser Desktop Edge A/B Isolation",
                "task_description": "Run real D-drive desktop Edge A/B Cookie & localStorage isolation + reopen persistence check",
                "execution_backend": "antigravity_manual_handoff",
                "requested_model": "antigravity-manual-operator",
                "bridge_request_id": bridge_req_id,
                "acceptance_criteria": [
                    "Profile A and B isolate Cookie and localStorage on localhost",
                    "Data persists after close/reopen on D drive only",
                ],
                "input_refs": ["tools/jjh-browser-desktop-smoke.mjs"],
                "grok_quota_snapshot": {
                    "pool": "GrokBot Premium",
                    "used_percent": 38.0,
                    "checked_at": now_iso,
                    "source": "quad_test_fresh_snapshot",
                },
            },
        )
        tid = created["task_id"]
        self.assertEqual(created["state"], "awaiting_approval")
        self.assertTrue(created["quota_gate"]["allowed"])
        self.assertEqual(created["task_package"]["bridge_request_id"], bridge_req_id)

        # GrokBot cannot self-approve or claim its own task
        self._http(
            port,
            "POST",
            f"/v2/tasks/{tid}/approval",
            403,
            token=TOKENS["grokbot"],
            body={"approved": True, "revision": created["revision"]},
        )
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/claim",
            403,
            token=TOKENS["grokbot"],
            body={"note": "illegal claim"},
        )

        # 2. Reviewer/Operator pre-execution approval uses reviewer scope (approval.decide)
        approved = self._http(
            port,
            "POST",
            f"/v2/tasks/{tid}/approval",
            200,
            token=TOKENS["chatgpt-review"],
            body={"approved": True, "revision": created["revision"]},
        )
        self.assertEqual(approved["state"], "queued")

        # Codex reviewer cannot claim execution step (only reviews!)
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/claim",
            403,
            token=CODEX_REVIEWER_TOKEN,
            body={"note": "reviewer must not claim"},
        )

        # 3. Antigravity candidate claims manual handoff
        claim = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/claim",
            200,
            token=CANDIDATE_TOKEN,
            body={"note": "Claimed Task #1 for real D-drive Edge desktop verification"},
        )
        self.assertEqual(claim["handoff_mode"], "real_manual_handoff")
        self.assertEqual(claim["handoff_label"], "真实人工交接")
        ws_root = Path(claim["workspace_root"])
        validate_d_managed_path(ws_root, require_drive="D:")

        # 4. Execute REAL Task #1 target: D-drive desktop Edge A/B smoke inside task workspace
        receipt_iso = self._http(
            port,
            "POST",
            "/v2/admin/browser/verify-isolation",
            200,
            token=TOKENS["operator"],
            body={"project_id": "demo", "browser_type": "edge", "desktop_mode": True},
        )
        self.assertTrue(receipt_iso["cookie_isolated"])
        self.assertTrue(receipt_iso["reopen_persisted"])
        self.assertEqual(Path(receipt_iso["effective_data_dirs"]["profile_a"]).drive.upper(), "D:")
        self.assertEqual(Path(receipt_iso["effective_data_dirs"]["profile_b"]).drive.upper(), "D:")

        proof_path = ws_root / "edge_isolation_proof.json"
        proof_path.write_text(json.dumps(receipt_iso, ensure_ascii=False, indent=2), encoding="utf-8")
        proof_sha = hashlib.sha256(proof_path.read_bytes()).hexdigest()

        # 5. Antigravity delivers real artifact & test receipt via HTTP
        deliv = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/deliver",
            200,
            token=CANDIDATE_TOKEN,
            body={
                "attempt_id": claim["attempt_id"],
                "generation": claim["generation"],
                "summary": "Edge desktop A/B Cookie & localStorage isolation + close/reopen persistence verified strictly on D drive.",
                "artifact_paths": ["edge_isolation_proof.json"],
                "command_logs": [f"edge verify-isolation mode={receipt_iso['mode']} profileA={receipt_iso['effective_data_dirs']['profile_a']}"],
                "repro_commands": [
                    "py -3 -X utf8 -B tools/launch_d_platform.py --exec node tools/jjh-browser-desktop-smoke.mjs"
                ],
                "expected_results": [
                    "Profile A Cookie/localStorage isolated from Profile B and persisted across close/reopen"
                ],
                "actual_model": "gemini-3-pro-antigravity-manual",
                "model_evidence_source": "manual_delivery_receipt",
                "test_receipt": {
                    "runner": "jjh-browser-edge-desktop-smoke",
                    "exit_code": 0,
                    "executed": 2,
                    "passed": 2,
                    "failed": 0,
                    "skipped": 0,
                    "log_text": json.dumps(receipt_iso, ensure_ascii=False),
                },
            },
        )
        self.assertEqual(deliv["verifier_status"], "SUCCESS")
        self.assertEqual(deliv["task_state"], "awaiting_review")
        self.assertEqual(deliv["review_decision"], "pending_independent_acceptance")
        self.assertEqual(deliv["review_decision_label"], "待独立验收")

        # 6. Enforce separation of duties before Codex review
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{tid}",
            403,
            token=CANDIDATE_TOKEN,
            body={"decision": "approved", "summary": "self review forbidden"},
        )
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{tid}",
            403,
            token=TOKENS["grokbot"],
            body={"decision": "approved", "summary": "requester review forbidden"},
        )

        # 7. Codex independent reviewer fetches packet, independently re-runs & verifies artifacts, and approves
        pkt = self._http(
            port,
            "GET",
            f"/v2/admin/antigravity/tasks/{tid}/review-packet",
            200,
            token=CODEX_REVIEWER_TOKEN,
        )
        self.assertTrue(pkt["exists"])
        self.assertEqual(pkt["review_decision"], "pending_independent_acceptance")
        self.assertEqual(pkt["handoff_label"], "真实人工交接")
        matched_art = [a for a in pkt["artifacts"] if a["path"] == "edge_isolation_proof.json"]
        self.assertEqual(len(matched_art), 1)
        self.assertEqual(matched_art[0]["sha256"], proof_sha)

        # Clean isolated D-drive Codex reproduction run
        from core.v40_browser import JJHBrowserManager

        repro_dir = root / "codex-independent-repro"
        repro_dir.mkdir(parents=True, exist_ok=True)
        validate_d_managed_path(repro_dir, require_drive="D:")
        repro_mgr = JJHBrowserManager(gw, profiles_root=repro_dir)
        repro_res = repro_mgr.verify_session_isolation(
            TOKENS["operator"],
            project_id="demo",
            browser_type="edge",
            desktop_mode=True,
        )
        self.assertTrue(repro_res["cookie_isolated"])
        self.assertTrue(repro_res["reopen_persisted"])

        rev = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{tid}",
            200,
            token=CODEX_REVIEWER_TOKEN,
            body={
                "decision": "approved",
                "summary": "Codex 独立复核已在独立 D 盘目录重跑桌面 Edge 双配置持久化，哈希与隔离均验证通过。",
                "repro_run_log": {
                    "repro_dir": str(repro_dir),
                    "artifact_sha256_verified": proof_sha,
                    "cookie_isolated": repro_res["cookie_isolated"],
                    "reopen_persisted": repro_res["reopen_persisted"],
                },
            },
        )
        self.assertEqual(rev["decision"], "approved")
        self.assertEqual(rev["task_state"], "succeeded")

        # 8. GrokBot queries the exact same Task ID via authorized sanitized summary
        summary = self._http(
            port,
            "GET",
            f"/v2/tasks/{tid}/summary",
            200,
            token=TOKENS["grokbot"],
        )
        self.assertEqual(summary["task_id"], tid)
        self.assertEqual(summary["state"], "succeeded")
        self.assertEqual(summary["handoff_label"], "真实人工交接")
        self.assertEqual(summary["grokbot_channel_status"], "真实 GrokBot 待验证")
        self.assertEqual(summary["independent_review"]["status"], "approved")
        self.assertEqual(summary["independent_review"]["reviewer_subject"], "codex-reviewer")
        self.assertEqual(summary["bridge_reply_envelope"]["bridge_request_id"], bridge_req_id)
        self.assertGreaterEqual(len(summary["artifacts"]), 1)

    def test_chain2_failure_paths_quota_blocked_cli_fake_success_and_codex_rejection(self):
        root, _plat, _gw, srv = self._start_server()
        port = srv.server_port
        now_dt = datetime.now(timezone.utc)
        fresh_iso = now_dt.isoformat().replace("+00:00", "Z")
        stale_iso = (now_dt - timedelta(seconds=1200)).isoformat().replace("+00:00", "Z")

        # 1a. Quota < 10% remaining -> Task created as blocked/failed, queryable by original task_id
        q_high = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-chain2-quota-low"},
            body={
                "project_id": "demo",
                "title": "Quota Gate Test (94% used)",
                "task_description": "Should fail closed preserving last 10% quota",
                "grok_quota_snapshot": {
                    "pool": "GrokBot Premium",
                    "used_percent": 94.0,
                    "checked_at": fresh_iso,
                    "source": "quad_test",
                },
            },
        )
        self.assertEqual(q_high["state"], "failed")
        self.assertFalse(q_high["quota_gate"]["allowed"])
        sum_q = self._http(port, "GET", f"/v2/tasks/{q_high['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertEqual(sum_q["state"], "failed")
        self.assertEqual(sum_q["failure_category"], "QUOTA_GATE_BLOCKED")
        self.assertIn("preserve_last_10_percent", sum_q["failure_reason"])
        self.assertTrue(sum_q["next_action"])
        # Cannot claim quota-blocked task
        self._http(port, "POST", f"/v2/admin/antigravity/tasks/{q_high['task_id']}/claim", 409, token=CANDIDATE_TOKEN, body={})

        # 1b. Stale quota snapshot (> 900s) -> also blocked fail-closed
        q_stale = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-chain2-quota-stale"},
            body={
                "project_id": "demo",
                "title": "Quota Gate Stale Test",
                "task_description": "Should fail closed when checked_at > 900s",
                "grok_quota_snapshot": {
                    "pool": "GrokBot Premium",
                    "used_percent": 20.0,
                    "checked_at": stale_iso,
                    "source": "quad_test",
                },
            },
        )
        self.assertEqual(q_stale["state"], "failed")
        sum_stale = self._http(port, "GET", f"/v2/tasks/{q_stale['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertIn("quota_snapshot_stale_or_future", sum_stale["failure_reason"])

        # 2. Fake-success & path escape & empty reply blocking under original task_id
        t2 = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-chain2-fake-success"},
            body={
                "project_id": "demo",
                "title": "Fake Success Defense Task",
                "task_description": "Reject exit 0 with permission denial / path escape",
                "max_attempts": 1,
            },
        )
        self._http(port, "POST", f"/v2/tasks/{t2['task_id']}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": t2["revision"]})
        c2 = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{t2['task_id']}/claim", 200, token=CANDIDATE_TOKEN, body={})
        ndjson_denied = "\n".join([
            json.dumps({"event": "init", "conversation_id": "fake-01", "init": {"cwd": c2["workspace_root"], "permission_mode": "manual", "tools": ["write_file"]}}),
            json.dumps({"event": "result", "result": {"conversation_id": "fake-01", "status": "SUCCESS", "response": "Done", "denied_actions": [{"action": "write_file", "display_name": "Write blocked"}]}}),
        ])
        d2 = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{t2['task_id']}/deliver",
            200,
            token=CANDIDATE_TOKEN,
            body={
                "attempt_id": c2["attempt_id"],
                "generation": c2["generation"],
                "summary": "Claimed success despite denial",
                "artifact_paths": [r"${WINDIR}\win.ini"],
                "raw_ndjson": ndjson_denied,
                "process_exit_code": 0,
                "provider_status": "SUCCESS",
            },
        )
        self.assertIn(d2["verifier_status"], ("FAILED", "BLOCKED"))
        self.assertNotEqual(d2["task_state"], "awaiting_review")
        self.assertNotEqual(d2["task_state"], "succeeded")
        # Second claim respects max_attempts=1 retry limit
        self._http(port, "POST", f"/v2/admin/antigravity/tasks/{t2['task_id']}/claim", 409, token=CANDIDATE_TOKEN, body={})
        sum2 = self._http(port, "GET", f"/v2/tasks/{t2['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertEqual(sum2["independent_review"]["status"], "not_ready")
        self.assertTrue(sum2["failure_reason"])
        self.assertTrue(sum2["next_action"])

        # 3. Codex independent review rejection ('rejected') traceable via GrokBot /summary
        t3 = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-chain2-codex-reject"},
            body={
                "project_id": "demo",
                "title": "Codex Rejection Traceability Task",
                "task_description": "Valid delivery then rejected by Codex reviewer",
            },
        )
        self._http(port, "POST", f"/v2/tasks/{t3['task_id']}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": t3["revision"]})
        c3 = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{t3['task_id']}/claim", 200, token=CANDIDATE_TOKEN, body={})
        ws3 = Path(c3["workspace_root"])
        (ws3 / "deliverable.txt").write_text("incomplete output", encoding="utf-8")
        d3 = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{t3['task_id']}/deliver",
            200,
            token=CANDIDATE_TOKEN,
            body={
                "attempt_id": c3["attempt_id"],
                "generation": c3["generation"],
                "summary": "Initial handoff delivery",
                "artifact_paths": ["deliverable.txt"],
                "test_receipt": {"runner": "manual", "exit_code": 0, "executed": 1, "passed": 1, "failed": 0, "skipped": 0, "log_text": "1 test ok"},
            },
        )
        self.assertEqual(d3["verifier_status"], "SUCCESS")

        rej = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{t3['task_id']}",
            200,
            token=CODEX_REVIEWER_TOKEN,
            body={
                "decision": "rejected",
                "summary": "独立复核驳回：缺少持久化重启截图及完整对照组哈希。",
                "next_action": "补充持久化重开日志并重新提交人工交付。",
            },
        )
        self.assertEqual(rej["decision"], "rejected")
        self.assertEqual(rej["task_state"], "rework")
        sum3 = self._http(port, "GET", f"/v2/tasks/{t3['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertEqual(sum3["independent_review"]["status"], "rejected")
        self.assertEqual(sum3["failure_category"], "REJECTED_BY_REVIEWER")
        self.assertIn("独立复核驳回", sum3["independent_review"]["review_summary"])
        self.assertEqual(sum3["next_action"], "补充持久化重开日志并重新提交人工交付。")


class V40Stage2BrowserChromeCageTests(unittest.TestCase, _QuadTestMixin):
    def test_browser_group_search_archive_restore_duplicate_launch_restart_reconcile(self):
        root, plat, gw, _srv = self._start_server()
        mgr = gw.v40.browser
        p1 = mgr.create_profile(
            TOKENS["operator"],
            {
                "project_id": "demo",
                "name": "Alpha Account",
                "group_name": "social-ops",
                "tags": ["alpha", "edge"],
                "browser_type": "edge",
                "backend_mode": "local_chromium",
            },
        )
        p2 = mgr.create_profile(
            TOKENS["operator"],
            {
                "project_id": "demo",
                "name": "Beta Searchable",
                "group_name": "qa-team",
                "tags": ["beta"],
                "browser_type": "edge",
                "backend_mode": "local_chromium",
            },
        )
        # Filter by group, tag, query q
        self.assertEqual([p["profile_id"] for p in mgr.list_profiles(TOKENS["operator"], group_name="social-ops")], [p1["profile_id"]])
        self.assertEqual([p["profile_id"] for p in mgr.list_profiles(TOKENS["operator"], tag="beta")], [p2["profile_id"]])
        self.assertEqual([p["profile_id"] for p in mgr.list_profiles(TOKENS["operator"], q="Searchable")], [p2["profile_id"]])

        # Archive & restore
        arch = mgr.update_profile(TOKENS["operator"], p2["profile_id"], {"archived": True})
        self.assertTrue(arch["archived"])
        self.assertEqual(len(mgr.list_profiles(TOKENS["operator"], include_archived=False)), 1)
        rest = mgr.update_profile(TOKENS["operator"], p2["profile_id"], {"archived": False})
        self.assertFalse(rest["archived"])

        # Launch real headless Edge -> duplicate launch blocked -> verify D-drive effective_data_dir -> restart reconcile
        launched = mgr.launch_profile(TOKENS["operator"], p1["profile_id"], headless=True)
        self.assertEqual(launched["runtime_status"], "running")
        self.assertEqual(Path(launched["data_dir"]).drive.upper(), "D:")
        with self.assertRaisesRegex(APIError, "PROFILE_ALREADY_RUNNING"):
            mgr.launch_profile(TOKENS["operator"], p1["profile_id"], headless=True)

        closed = mgr.close_profile(TOKENS["operator"], p1["profile_id"])
        self.assertEqual(closed["runtime_status"], "closed")

        # Simulate stale running PID stored across unexpected shutdown -> recover() must reconcile to closed
        with gw.transaction() as conn:
            conn.execute(
                "UPDATE v40_browser_profiles SET runtime_status='running', last_pid=999999 WHERE profile_id=?",
                (p1["profile_id"],),
            )
        rec = gw.v40.recover()
        self.assertIn(p1["profile_id"], rec["browser_reconciled"]["reconciled_profiles"])
        after_crash = mgr.get_profile(TOKENS["operator"], p1["profile_id"])
        self.assertEqual(after_crash["runtime_status"], "closed")
        self.assertIsNone(after_crash["last_pid"])

    def test_browser_gpo_policy_override_and_chrome_honest_not_installed_vs_contract(self):
        _root, _plat, gw, _srv = self._start_server()
        detected = detect_installed_browsers()
        self.assertTrue(detected["edge"]["installed"])
        self.assertFalse(detected["chrome"]["installed"])

        # Simulate Windows GPO UserDataDir policy override -> fail-closed against false isolation claims
        with mock.patch("core.v40_browser._check_windows_policy_userdata_override", return_value={"overridden": True, "detail": "HKLM UserDataDir=${roaming_app_data}\\Edge", "check_access_denied": False}):
            overridden_prof = gw.v40.browser.create_profile(
                TOKENS["operator"],
                {"project_id": "demo", "name": "Policy Override Edge", "browser_type": "edge", "backend_mode": "local_chromium"},
            )
            self.assertTrue(overridden_prof["policy_override_detected"])
            with self.assertRaisesRegex(APIError, "BROWSER_POLICY_OVERRIDE_DETECTED"):
                gw.v40.browser.launch_profile(TOKENS["operator"], overridden_prof["profile_id"], headless=True)

    def test_claude_cage_real_binary_license_and_blockers(self):
        _root, _plat, gw, _srv = self._start_server()
        det = gw.v40.cage.detect()
        self.assertEqual(det["real_execution"], "BLOCKED")
        self.assertTrue(det["installed_binary"])
        self.assertIn("0.1.7", str(det["provenance"].get("installed_version") or ""))
        self.assertIn("MIT", str(det["provenance"].get("license_status") or ""))
        reasons_joined = " | ".join(det["missing_requirements"])
        self.assertTrue("Hyper-V" in reasons_joined or "hostCheckPassed" in str(det["provenance"].get("host_guest_os_check")))
        acct_err = (det["provenance"].get("account_status") or {}).get("error") or {}
        self.assertIn(acct_err.get("code"), ("account_locked", "service_unavailable"))

        ws = gw.v40.cage.create_workspace(
            TOKENS["operator"], "demo", {"name": "real-cage-probe", "backend_mode": "real_cage"}
        )
        with self.assertRaisesRegex(APIError, "CAGE_BACKEND_BLOCKED"):
            gw.v40.cage.start_workspace(TOKENS["operator"], ws["cage_workspace_id"])
        after_ws = gw.v40.cage.get_workspace_status(TOKENS["operator"], ws["cage_workspace_id"])
        self.assertEqual(after_ws["status"], "blocked")


class V40Stage3StabilityBackupAndBridgeTests(unittest.TestCase, _QuadTestMixin):
    def test_duplicate_submit_stale_fencing_crash_recovery_cross_project_and_redaction(self):
        root, plat, gw, srv = self._start_server()
        port = srv.server_port

        # Create second project where grokbot is NOT a member -> cross-project 404 isolation
        proj_b = gw.create_project(TOKENS["operator"], {"project_id": "proj-b", "name": "Project B"})
        self.assertEqual(proj_b["project_id"], "proj-b")
        secret_tok = "sk-<REDACTED>"
        task_b = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["operator"],
            headers={"Idempotency-Key": "quad-stage3-projb-01"},
            body={
                "project_id": "proj-b",
                "title": "ProjB Secret Task",
                "task_description": f"Do not expose {secret_tok}",
            },
        )
        # Idempotent replay returns 200 with same task_id; conflict returns 409
        replay_b = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            200,
            token=TOKENS["operator"],
            headers={"Idempotency-Key": "quad-stage3-projb-01"},
            body={
                "project_id": "proj-b",
                "title": "ProjB Secret Task",
                "task_description": f"Do not expose {secret_tok}",
            },
        )
        self.assertEqual(replay_b["task_id"], task_b["task_id"])
        self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            409,
            token=TOKENS["operator"],
            headers={"Idempotency-Key": "quad-stage3-projb-01"},
            body={
                "project_id": "proj-b",
                "title": "ProjB Conflicting",
                "task_description": "Changed description",
            },
        )
        # Cross-project access denied (404) for grokbot on proj-b summary & review-packet
        self._http(port, "GET", f"/v2/tasks/{task_b['task_id']}/summary", 404, token=TOKENS["grokbot"])
        self._http(port, "GET", f"/v2/admin/antigravity/tasks/{task_b['task_id']}/review-packet", 404, token=TOKENS["grokbot"])

        # Secret redaction check for operator querying proj-b summary
        op_sum = self._http(port, "GET", f"/v2/tasks/{task_b['task_id']}/summary", 200, token=TOKENS["operator"])
        self.assertNotIn(secret_tok, json.dumps(op_sum, ensure_ascii=False))

        # Grant chatgpt-review on proj-b to test approval while keeping codex-reviewer independent; grokbot remains non-member
        gw.add_project_member(TOKENS["operator"], "proj-b", {"subject_id": "chatgpt-review", "role": "operator"})

        # Stale attempt fencing: claim gen #1, simulate crash -> UNKNOWN -> recover -> allow_retry -> claim gen #2 -> deliver gen #1 fails 409 LEASE_FENCED
        self._http(port, "POST", f"/v2/tasks/{task_b['task_id']}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": task_b["revision"]})
        c1 = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{task_b['task_id']}/claim", 200, token=CANDIDATE_TOKEN, body={})
        with gw.transaction() as conn:
            conn.execute("UPDATE v231_leases SET owner_pid=999999 WHERE attempt_id=?", (c1["attempt_id"],))
        rec = gw.v40.recover()
        self.assertIn(c1["attempt_id"], rec["recovered_unknown_attempts"])
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/reconcile/{c1['attempt_id']}",
            200,
            token=TOKENS["operator"],
            body={"resolution": "allow_retry", "note": "retry after crash"},
        )
        c2 = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{task_b['task_id']}/claim", 200, token=CANDIDATE_TOKEN, body={})
        self.assertGreater(c2["generation"], c1["generation"])

        # Stale attempt gen #1 rejected with 409 LEASE_FENCED
        (Path(c2["workspace_root"]) / "out.txt").write_text("stale", encoding="utf-8")
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{task_b['task_id']}/deliver",
            409,
            token=CANDIDATE_TOKEN,
            body={
                "attempt_id": c1["attempt_id"],
                "generation": c1["generation"],
                "summary": "late stale delivery",
                "artifact_paths": ["out.txt"],
                "test_receipt": {"runner": "manual", "exit_code": 0, "executed": 1, "passed": 1, "failed": 0, "skipped": 0, "log_text": "ok"},
            },
        )

    def test_d_drive_isolated_bridge_roundtrip_and_v24_ops_backup_restore(self):
        root, plat, gw, srv = self._start_server()
        port = srv.server_port
        before_host = inspect_host_bridge()

        # Run D-drive isolated codex-grok-bridge roundtrip over HTTP
        smoke = self._http(port, "POST", "/v2/admin/bridge/smoke", 200, token=TOKENS["operator"])
        self.assertTrue(smoke["ok"])
        self.assertEqual(Path(smoke["sandbox_dir"]).drive.upper(), "D:")
        self.assertNotIn("ownerToken", json.dumps(smoke))
        # Confirm host live ${USER_PROFILE}\.grokbot\codex-grok-bridge inbox counts were NEVER modified
        after_host = inspect_host_bridge()
        self.assertEqual(before_host["inbox_counts"], after_host["inbox_counts"])

        # Backup + Restore verification strictly on D drive
        created = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-stage3-backup-01"},
            body={"project_id": "demo", "title": "Backup Survival Task", "task_description": "Survive v24_ops backup/restore"},
        )
        backup_dir = root / "d-backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        backup_file = backup_dir / "quad-demo-backup.sqlite3"
        b_res = v24_ops.backup_database(root, backup_file)
        self.assertEqual(b_res["integrity"], "ok")
        self.assertEqual(Path(b_res["backup"]).drive.upper(), "D:")

        restore_target = root / "d-restored-root"
        restore_target.mkdir(parents=True, exist_ok=True)
        r_res = v24_ops.restore_database(b_res["backup"], restore_target, source_state_dir=root)
        self.assertTrue(r_res["restore_ready"])
        self.assertEqual(r_res["status"], "OK")
        rest_plat = Platform(restore_target)
        self.addCleanup(_close_platform, rest_plat)
        rest_gw = PlatformV24(rest_plat, bootstrap=False, clock=lambda: 2000.0, enable_v40=True)
        self.assertEqual(v40_schema.inspect_status(rest_plat.engine.store._conn, restore_target)["current_step"], "0010")
        rest_sum = rest_gw.v40.get_task_summary_for_requester(TOKENS["grokbot"], created["task_id"])
        self.assertEqual(rest_sum["title"], "Backup Survival Task")


class V40DeepSeekHarnessTests(unittest.TestCase, _QuadTestMixin):
    def test_deepseek_real_probe_honest_blocked_and_session_parser_to_codex_review(self):
        # 1. Real ${PROVIDER_HOME}\DeepSeek Harness.exe + Node 24 zstd + session probe
        probe = inspect_deepseek_harness()
        self.assertTrue(probe["installed"])
        self.assertTrue(probe["node_zstd_supported"])
        self.assertFalse(probe["headless_cli_supported"])
        self.assertEqual(probe["real_auto_execution"], "BLOCKED")
        self.assertTrue(str(probe["quota_status"]).startswith("unknown"))
        self.assertTrue(probe["retest_command"])

        # 2. session.v4 event parser tests (confirmed, display_name_only, unconfirmed, fake-success defense)
        ev_confirmed = [
            {"type": "session", "id": "dsh-sess-01", "cwd": r"${TEMP_ROOT}\ws", "data": {"requested_model": "deepseek-chat"}},
            {"type": "turn/start", "data": {"turn": 1, "requested_model": "deepseek-chat"}},
            {"type": "assistant/message", "data": {"message": {"content": [{"type": "text", "text": "Implemented module cleanly."}], "metadata": {"model_id": "deepseek-reasoner"}}}},
            {"type": "turn/end", "data": {"reason": {"kind": "completed"}, "model_id": "deepseek-reasoner", "usage": {"input_tokens": 120, "output_tokens": 45, "total_tokens": 165}}},
        ]
        p_ok = parse_deepseek_session_events(ev_confirmed)
        self.assertEqual(p_ok["model_confirmation_status"], "confirmed")
        self.assertEqual(p_ok["actual_model"], "deepseek-reasoner")
        self.assertEqual(p_ok["completeness_status"], "complete")
        self.assertEqual(p_ok["outcome_status"], "SUCCESS")

        ev_denied = [
            {"type": "session", "id": "dsh-sess-denied", "cwd": r"${TEMP_ROOT}\ws", "data": {}},
            {"type": "turn/start", "data": {"turn": 1}},
            {"type": "approval/asked", "data": {"id": "apr-1", "toolName": "write_file", "reason": "outside dir"}},
            {"type": "approval/decided", "data": {"id": "apr-1", "approved": False}},
            {"type": "turn/end", "data": {"reason": {"kind": "completed"}}},
        ]
        p_denied = parse_deepseek_session_events(ev_denied)
        self.assertEqual(p_denied["outcome_status"], "BLOCKED")
        self.assertEqual(p_denied["completeness_status"], "incomplete")
        self.assertEqual(p_denied["model_confirmation_status"], "unconfirmed")

        # 3. Platform HTTP flow: probe_real -> BLOCKED; manual_session_handoff -> Codex review -> approved
        _root, _plat, _gw, srv = self._start_server()
        port = srv.server_port

        t_probe = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-ds-probe-01"},
            body={
                "project_id": "demo",
                "title": "DeepSeek Probe Task",
                "task_description": "Attempt autonomous DeepSeek Harness probe (must report BLOCKED honestly)",
                "execution_backend": "deepseek_harness",
            },
        )
        self._http(port, "POST", f"/v2/tasks/{t_probe['task_id']}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": t_probe["revision"]})
        blocked_res = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{t_probe['task_id']}/deepseek",
            200,
            token=TOKENS["operator"],
            body={"mode": "probe_real"},
        )
        self.assertEqual(blocked_res["verifier_status"], "BLOCKED")
        self.assertTrue(str(blocked_res["quota_status"]).startswith("unknown"))
        self.assertFalse(blocked_res["deepseek_probe"]["headless_cli_supported"])
        self.assertEqual(blocked_res["deepseek_probe"]["real_auto_execution"], "BLOCKED")
        sum_blocked = self._http(port, "GET", f"/v2/tasks/{t_probe['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertIn(sum_blocked["failure_reason"], ("OS_ISOLATION_NOT_VERIFIED", "REQUIRED_ACTION_DENIED"))

        # Full DeepSeek manual session handoff -> Codex review -> GrokBot query
        t_hand = self._http(
            port,
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            headers={"Idempotency-Key": "quad-ds-manual-02"},
            body={
                "project_id": "demo",
                "title": "DeepSeek Session Manual Handoff",
                "task_description": "Verify manual DeepSeek session import with confirmed model + Codex review",
                "execution_backend": "deepseek_harness",
            },
        )
        self._http(port, "POST", f"/v2/tasks/{t_hand['task_id']}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": t_hand["revision"]})
        c_hand = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{t_hand['task_id']}/claim", 200, token=CANDIDATE_TOKEN, body={"note": "DeepSeek session manual handoff"})
        (Path(c_hand["workspace_root"]) / "ds_result.md").write_text("# DeepSeek Harness Deliverable\nVerified.", encoding="utf-8")
        ds_deliv = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{t_hand['task_id']}/deepseek",
            200,
            token=CANDIDATE_TOKEN,
            body={
                "mode": "manual_session_handoff",
                "session_events": ev_confirmed,
                "artifact_paths": ["ds_result.md"],
                "summary": "DeepSeek session v4 events verified and delivered to D workspace.",
                "test_receipt": {"runner": "deepseek_session_verify", "exit_code": 0, "executed": 1, "passed": 1, "failed": 0, "skipped": 0, "log_text": "1 ok"},
            },
        )
        self.assertEqual(ds_deliv["verifier_status"], "SUCCESS")
        self.assertEqual(ds_deliv["model_provenance"]["model_confirmation_status"], "confirmed")
        self.assertEqual(ds_deliv["model_provenance"]["actual_model"], "deepseek-reasoner")
        self.assertEqual(ds_deliv["task_state"], "awaiting_review")

        ds_rev = self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{t_hand['task_id']}",
            200,
            token=CODEX_REVIEWER_TOKEN,
            body={"decision": "approved", "summary": "DeepSeek 人工会话交付与模型来源核验通过。"},
        )
        self.assertEqual(ds_rev["task_state"], "succeeded")
        ds_sum = self._http(port, "GET", f"/v2/tasks/{t_hand['task_id']}/summary", 200, token=TOKENS["grokbot"])
        self.assertEqual(ds_sum["state"], "succeeded")
        self.assertEqual(ds_sum["independent_review"]["status"], "approved")

    def test_edge_desktop_http_passes_and_maps_step_failure_without_500(self):
        root, _plat, gw, srv = self._start_server()
        port = srv.server_port

        # Passing real D-drive Desktop Edge isolation run over HTTP
        ok_res = self._http(
            port,
            "POST",
            "/v2/admin/browser/verify-isolation",
            200,
            token=TOKENS["operator"],
            body={"project_id": "demo", "browser_type": "edge", "desktop_mode": True},
        )
        self.assertEqual(ok_res["mode"], "desktop_devtools")
        self.assertTrue(ok_res["cookie_isolated"])
        self.assertTrue(ok_res["localStorage_isolated"])
        self.assertTrue(ok_res["reopen_persisted"])

        # Negative path: simulate Node/Edge net::ERR_ABORTED containing a bearer token -> HTTP 502 (never 500!) & scrubbed detail
        orig_run = subprocess.run

        def failing_node(cmd, *a, **kw):
            if cmd and str(cmd[0]) == "node":
                raise subprocess.CalledProcessError(
                    1,
                    cmd,
                    output='{"phase":"desktop_cdp_probe"}',
                    stderr="Error: net::ERR_ABORTED Authorization: Bearer <REDACTED>",
                )
            return orig_run(cmd, *a, **kw)

        with mock.patch("core.v40_browser.subprocess.run", side_effect=failing_node):
            err_body = self._http(
                port,
                "POST",
                "/v2/admin/browser/verify-isolation",
                502,
                token=TOKENS["operator"],
                body={"project_id": "demo", "browser_type": "edge", "desktop_mode": True},
            )
        self.assertEqual(err_body["error"], "BROWSER_ISOLATION_STEP_FAILED")
        self.assertIn("ERR_ABORTED", err_body.get("detail", ""))
        self.assertNotIn("leaked_secret_token_998877", json.dumps(err_body))

        audit_rows = gw.admin_audit(TOKENS["operator"], limit=20, project="demo")
        self.assertTrue(any(r.get("type") == "v40.browser_isolation_failed" for r in audit_rows))
        self.assertTrue(str(root).lower().startswith("d:"))

    def test_grokbot_bridge_cli_quota_gate_submit_status_and_redacted_summary(self):
        import contextlib
        import io
        from tools import jjh_grokbot_bridge

        root, _plat, gw, srv = self._start_server()
        port = srv.server_port
        sec_dir = root / "secrets"
        sec_dir.mkdir(parents=True, exist_ok=True)
        cfg_file = sec_dir / "grokbot-client.json"
        stale_q = root / "stale-quota.json"
        high_q = root / "high-quota.json"
        fresh_q = root / "fresh-quota.json"

        now_cst = datetime.now(timezone.utc)
        stale_q.write_text(
            json.dumps(
                {
                    "pool": "GrokBot Premium",
                    "used_percent": 15.0,
                    "checked_at": (now_cst - timedelta(seconds=1800)).isoformat(),
                    "source": "quad_test_stale",
                }
            ),
            encoding="utf-8",
        )
        high_q.write_text(
            json.dumps(
                {
                    "pool": "GrokBot Premium",
                    "used_percent": 92.5,
                    "checked_at": now_cst.isoformat(),
                    "source": "quad_test_high",
                }
            ),
            encoding="utf-8",
        )
        fresh_q.write_text(
            json.dumps(
                {
                    "pool": "GrokBot Premium",
                    "used_percent": 31.0,
                    "checked_at": now_cst.isoformat(),
                    "source": "quad_test_fresh",
                }
            ),
            encoding="utf-8",
        )
        cfg_file.write_text(
            json.dumps(
                {
                    "base_url": f"http://127.0.0.1:{port}",
                    "project_id": "demo",
                    "grokbot_token": TOKENS["grokbot"],
                    "quota_snapshot_path": str(fresh_q),
                }
            ),
            encoding="utf-8",
        )

        # 1. Stale & exhausted quota fail-closed before dispatch
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_stale = jjh_grokbot_bridge.main(["quota", "--config", str(cfg_file), "--quota-file", str(stale_q)])
        self.assertEqual(rc_stale, 3)
        self.assertEqual(json.loads(buf.getvalue())["quota_gate"]["reason"], "quota_snapshot_stale_or_future")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_high = jjh_grokbot_bridge.main(["submit", "--config", str(cfg_file), "--quota-file", str(high_q)])
        self.assertEqual(rc_high, 3)
        self.assertEqual(json.loads(buf.getvalue())["quota_gate"]["reason"], "preserve_last_10_percent")

        # 2. Fresh quota -> Submit task -> Idempotent replay -> Status -> Approve/Deliver/Review -> Summary
        bridge_uuid = "11111111-2222-4333-8444-555555555555"
        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc1 = jjh_grokbot_bridge.main(
                [
                    "submit",
                    "--config",
                    str(cfg_file),
                    "--quota-file",
                    str(fresh_q),
                    "--bridge-request-id",
                    bridge_uuid,
                    "--title",
                    "验证 JJH Browser 的两个 Edge 配置是否隔离",
                ]
            )
        self.assertEqual(rc1, 0)
        sub_out = json.loads(buf1.getvalue())
        self.assertNotIn(TOKENS["grokbot"], buf1.getvalue())
        tid = sub_out["task_id"]
        self.assertTrue(tid.startswith("tsk_"))
        self.assertEqual(sub_out["bridge_request_id"], bridge_uuid)

        # Replay with identical request + bridge_request_id hits exact idempotency key -> same task_id
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = jjh_grokbot_bridge.main(
                [
                    "submit",
                    "--config",
                    str(cfg_file),
                    "--quota-file",
                    str(fresh_q),
                    "--bridge-request-id",
                    bridge_uuid,
                    "--title",
                    "验证 JJH Browser 的两个 Edge 配置是否隔离",
                ]
            )
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf2.getvalue())["task_id"], tid)

        # Status before approval
        buf_st = io.StringIO()
        with contextlib.redirect_stdout(buf_st):
            rc_st = jjh_grokbot_bridge.main(["status", "--config", str(cfg_file), "--task-id", tid])
        self.assertEqual(rc_st, 0)
        self.assertEqual(json.loads(buf_st.getvalue())["state"], "awaiting_approval")

        # Complete flow: Approve -> Claim -> Real artifact on D -> Deliver -> Codex Review -> Query Summary
        det_rev = self._http(port, "GET", f"/v2/tasks/{tid}", 200, token=TOKENS["operator"])["revision"]
        self._http(port, "POST", f"/v2/tasks/{tid}/approval", 200, token=TOKENS["chatgpt-review"], body={"approved": True, "revision": det_rev})
        clm = self._http(port, "POST", f"/v2/admin/antigravity/tasks/{tid}/claim", 200, token=CANDIDATE_TOKEN, body={"note": "Manual Edge test"})
        (Path(clm["workspace_root"]) / "edge_bridge_proof.txt").write_text("isolated=true", encoding="utf-8")
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/deliver",
            200,
            token=CANDIDATE_TOKEN,
            body={
                "attempt_id": clm["attempt_id"],
                "generation": clm["generation"],
                "summary": "Verified Edge A/B isolation on D drive.",
                "artifact_paths": ["edge_bridge_proof.txt"],
                "test_receipt": {"runner": "edge", "exit_code": 0, "executed": 1, "passed": 1, "failed": 0, "skipped": 0, "log_text": "ok"},
            },
        )
        self._http(
            port,
            "POST",
            f"/v2/admin/antigravity/review/{tid}",
            200,
            token=CODEX_REVIEWER_TOKEN,
            body={"decision": "approved", "summary": "Codex 独立复核通过。"},
        )

        buf_sum = io.StringIO()
        with contextlib.redirect_stdout(buf_sum):
            rc_sum = jjh_grokbot_bridge.main(["summary", "--config", str(cfg_file), "--task-id", tid])
        self.assertEqual(rc_sum, 0)
        sum_out = json.loads(buf_sum.getvalue())
        self.assertNotIn(TOKENS["grokbot"], buf_sum.getvalue())
        self.assertEqual(sum_out["state"], "succeeded")
        self.assertEqual(sum_out["independent_review"]["status"], "approved")
        self.assertEqual(sum_out["grokbot_channel_status"], "真实 GrokBot 待验证")


if __name__ == "__main__":
    unittest.main()
