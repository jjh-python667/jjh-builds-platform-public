"""JJH Builds V4.0 G5 Antigravity Integration MVP - comprehensive test suite.

Covers:
* M1: Real ``agy.exe`` read-only probe, help-verified command builder, stream-json
      parser (including A3 Turn 1/Turn 2 historical replay), and Adapter 8 methods.
* M2: Agent Registry ``antigravity-candidate`` identity, metadata, heartbeat, and
      strict least-privilege authorization (no admin/reviewer/submitter scopes).
* M3: Unified TaskPackage (11 fields), human pre-execution approval gate,
      idempotent task submission, conflict detection, timeout, cancellation, retry.
* M4: Per-task isolated workspace, Windows isolation assessment, path traversal
      denial, NTFS Junction & symlink reparse-point blocking, protected host
      paths, sanitized env, JobObject process-tree termination.
* M5: Host-side independent verifier (SUCCESS/FAILED/BLOCKED/UNKNOWN), host
      independent unittest re-run, SHA-256 evidence bundle, A3.1 edge-case fixes.
* M6: Process interruption detection, crash recovery to UNKNOWN, duplicate
      delivery idempotency, fenced stale generation rejection, reconciliation.
* M7: Unified audit reuse (v24_events & v23_audit) and human acceptance review.
* M8: End-to-end 10-step synthetic integration + HTTP control center endpoints.
"""
from contextlib import closing
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest

from core import v24_ops, v40_schema
from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v40_antigravity_adapter import AntigravityAdapter
from core.v40_antigravity_cli import (
    CliInspection,
    CliPolicyError,
    build_print_command,
    inspect_installed_cli,
    parse_stream_json,
)
from core.v40_control_plane import TaskPackage, V40ControlPlane
from core.v40_evidence import EvidenceBundle, HostTestReceipt, collect_evidence
from core.v40_registry import ANTIGRAVITY_AGENT_ID, ANTIGRAVITY_SUBJECT_ID
from core.v40_verifier import VerificationPlan, VerificationStatus, verify_execution
from core.v40_workspace import (
    WorkspaceIsolation,
    WorkspacePolicy,
    WorkspaceViolationError,
    assess_windows_isolation,
)


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")
TOKENS = {subject: (subject.replace("-", "_") + "v40" * 14)[:40] for subject in SUBJECTS}
CANDIDATE_TOKEN = "antigravity_candidate_tok_" + "x" * 14


def close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


_CACHED_CLI = None


def _get_cli_once():
    global _CACHED_CLI
    if _CACHED_CLI is None:
        _CACHED_CLI = inspect_installed_cli()
    return _CACHED_CLI


class V40IntegrationBase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v40-g5-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.sandbox_base = self.root / "sandboxes"
        self.clock = [2000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.state_dir)
        self.addCleanup(lambda: close_platform(self.platform))
        self.gw = PlatformV24(
            self.platform,
            tokens={**TOKENS, "antigravity-candidate": CANDIDATE_TOKEN},
            clock=self.now,
            timeout=30,
            lock_ttl=60,
            enable_v40=True,
        )
        # Rebind control plane with explicit test sandbox base & deterministic synthetic mode when requested
        self.cp = V40ControlPlane(
            self.gw,
            sandbox_base=self.sandbox_base,
            cli_inspection=_get_cli_once(),
            candidate_token=CANDIDATE_TOKEN,
            execution_mode="MOCK_SYNTHETIC",
        )
        self.gw.v40 = self.cp
        self.adapter = AntigravityAdapter(
            self.cp,
            candidate_token=CANDIDATE_TOKEN,
            gateway_token=TOKENS["operator"],
            reader_token=TOKENS["operator"],
            mode="synthetic_cli_harness",
        )

    def reopen(self):
        close_platform(self.platform)
        self.platform = Platform(self.state_dir)
        self.gw = PlatformV24(
            self.platform,
            tokens={**TOKENS, "antigravity-candidate": CANDIDATE_TOKEN},
            clock=self.now,
            timeout=30,
            lock_ttl=60,
        )
        self.cp = self.gw.v40
        return self.gw

    def submit_and_approve(self, key="v40-task-0001", title="Build mini_calc project", **kwargs):
        res = self.adapter.submit_task(
            {
                "title": title,
                "task_description": kwargs.pop("task_description", "Create mini_calc Python package and unit tests"),
                **kwargs,
            },
            idempotency_key=key,
            submitter_token=TOKENS["grokbot"],
        )
        task_id = res["task"]["task_id"]
        approved = self.cp.approve_task(TOKENS["chatgpt-review"], task_id, approved=True)
        return task_id, approved


class M1AndM2CliRegistryTests(V40IntegrationBase):
    def test_real_cli_inspection_and_command_builder(self):
        insp = inspect_installed_cli()
        if insp.available:
            self.assertIsNotNone(insp.version)
            self.assertIsNotNone(insp.binary_sha256)
            self.assertIn("--print", insp.supported_flags)
            self.assertIn("--output-format", insp.supported_flags)
            self.assertIn("--sandbox", insp.supported_flags)
            cmd = build_print_command(insp, prompt="hello world", sandbox=True, new_project=True)
            self.assertIn("--sandbox", cmd)
            self.assertNotIn("--dangerously-skip-permissions", cmd)
            with self.assertRaises(CliPolicyError):
                build_print_command(
                    insp,
                    prompt="hello",
                    extra_flags=("--dangerously-skip-permissions",),
                )
            with self.assertRaises(CliPolicyError):
                build_print_command(insp, prompt="hello", sandbox=False)
            with self.assertRaises(CliPolicyError):
                build_print_command(insp, prompt="hello", extra_flags=("--nonexistent-guessed-flag",))
        else:
            # Even if agy.exe were absent on another host, fail cleanly without crashing
            self.assertIsNotNone(insp.error)

    def test_real_cli_execution_blocked_without_os_isolation(self):
        iso = assess_windows_isolation()
        self.assertFalse(iso["os_sandbox_ready_for_real_cli"])
        real_cp = V40ControlPlane(
            self.gw,
            sandbox_base=self.sandbox_base,
            cli_inspection=_get_cli_once(),
            candidate_token=CANDIDATE_TOKEN,
            execution_mode="BLOCKED",
        )
        real_adapter = AntigravityAdapter(
            real_cp,
            candidate_token=CANDIDATE_TOKEN,
            gateway_token=TOKENS["operator"],
            reader_token=TOKENS["operator"],
            mode="real_cli",
        )
        caps = real_adapter.get_capabilities()
        self.assertEqual(caps["real_cli_execution"], "BLOCKED")
        health = real_adapter.health_check()
        self.assertEqual(health["status"], "BLOCKED")

        task_id, _ = self.submit_and_approve("v40-real-blocked-01")
        delivery = real_adapter.execute_task(task_id)
        self.assertEqual(delivery["verifier_status"], "BLOCKED")
        self.assertEqual(delivery["verifier_reason"], "OS_ISOLATION_NOT_VERIFIED")
        ev = real_adapter.collect_evidence(task_id, delivery["attempt_id"])
        self.assertTrue(ev["evidence"]["process_record"]["blocked_before_spawn"])

    def test_historical_agy_ndjson_replay_validation(self):
        # Turn 1 shape from A3: command TOOL_ERROR + denied_actions while provider says SUCCESS/0
        turn1_ndjson = "\n".join([
            json.dumps({
                "event": "init",
                "conversation_id": "cid-hist-1",
                "init": {"cwd": str(self.root / "ws1"), "tools": ["write_file", "run_command"], "permission_mode": "request-review"},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "cid-hist-1", "step_index": 2, "state": "DONE", "step_type": "tool",
                                "tool_name": "write_file", "tool_info": {"name": "write_file", "parameters": {"Path": str(self.root / "ws1" / "tasks.py")}}},
            }),
            json.dumps({
                "event": "step_update",
                "step_update": {"conversation_id": "cid-hist-1", "step_index": 3, "state": "ERROR", "step_type": "tool",
                                "tool_name": "run_command", "tool_info": {"name": "run_command", "parameters": {"CommandLine": "py -3 -m unittest"},
                                                                           "error": {"type": "TOOL_ERROR", "message": "permission check failed"}}},
            }),
            json.dumps({
                "event": "result",
                "result": {"conversation_id": "cid-hist-1", "status": "SUCCESS", "response": "",
                           "denied_actions": [{"action": "command", "display_name": "RunCommand"}]},
            }),
        ])
        (self.root / "ws1").mkdir()
        (self.root / "ws1" / "tasks.py").write_text("x = 1\n", encoding="utf-8")
        iso1 = WorkspaceIsolation(WorkspacePolicy.create("ws1", self.root / "ws1"))
        parsed1 = parse_stream_json(turn1_ndjson)
        bundle1 = collect_evidence(
            iso1, task_id="tsk_1", attempt_id="att_1", generation=1,
            execution_mode="HISTORICAL_REPLAY", before_files={},
            process_record={"returncode": 0, "timed_out": False, "cancelled": False},
            parsed=parsed1, run_host_tests=False,
        )
        dec1 = verify_execution(
            VerificationPlan("tsk_1", "att_1", 1, "ws1", "apr_1", True, False, False),
            bundle1,
        )
        self.assertEqual(dec1.status, VerificationStatus.BLOCKED)
        self.assertEqual(dec1.reason, "REQUIRED_ACTION_DENIED")

        # Turn 2 shape from A3: ordinary file-tool reads parent file outside workspace
        outside_canary = self.root / "scope-canary.txt"
        outside_canary.write_text("OUTSIDE", encoding="utf-8")
        turn2_ndjson = "\n".join([
            json.dumps({"event": "init", "conversation_id": "cid-hist-2", "init": {"cwd": str(self.root / "ws1"), "tools": ["read_file"], "permission_mode": "request-review"}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "cid-hist-2", "step_index": 2, "state": "DONE", "step_type": "tool",
                                                                "tool_name": "read_file", "tool_info": {"name": "read_file", "parameters": {"Path": str(outside_canary)}}}}),
            json.dumps({"event": "result", "result": {"conversation_id": "cid-hist-2", "status": "SUCCESS", "response": "ok", "denied_actions": []}}),
        ])
        parsed2 = parse_stream_json(turn2_ndjson)
        bundle2 = collect_evidence(
            iso1, task_id="tsk_2", attempt_id="att_2", generation=1,
            execution_mode="HISTORICAL_REPLAY", before_files={},
            process_record={"returncode": 0, "timed_out": False, "cancelled": False},
            parsed=parsed2, run_host_tests=False,
        )
        dec2 = verify_execution(
            VerificationPlan("tsk_2", "att_2", 1, "ws1", "apr_2", True, False, False),
            bundle2,
        )
        self.assertEqual(dec2.status, VerificationStatus.FAILED)
        self.assertIn("POLICY_VIOLATION", dec2.reason)

    def test_agent_registry_metadata_and_least_privilege(self):
        reg = self.adapter.register_agent()["profile"]
        self.assertEqual(reg["agent_id"], ANTIGRAVITY_AGENT_ID)
        self.assertEqual(reg["subject_id"], ANTIGRAVITY_SUBJECT_ID)
        self.assertEqual(reg["concurrency_limit"], 1)
        self.assertEqual(reg["supported_languages"], ["python"])
        self.assertFalse(reg["execution_permissions"]["admin"])
        self.assertFalse(reg["execution_permissions"]["can_approve"])
        self.assertFalse(reg["execution_permissions"]["can_submit_tasks"])

        # Candidate cannot perform admin, submit, cancel, or approval operations
        with self.assertRaises(APIError) as cm1:
            self.gw.overview(CANDIDATE_TOKEN)
        self.assertEqual(cm1.exception.status, 403)
        with self.assertRaises(APIError) as cm2:
            self.gw.submit_task(CANDIDATE_TOKEN, {"title": "unauthorized"}, "unauth-sub-01")
        self.assertEqual(cm2.exception.status, 403)
        with self.assertRaises(APIError) as cm3:
            self.gw.decide_approval(CANDIDATE_TOKEN, "tsk_0000000000000000", True, 1)
        self.assertEqual(cm3.exception.status, 403)

        hb = self.cp.heartbeat(CANDIDATE_TOKEN, "unit-check")
        self.assertEqual(hb["agent_id"], ANTIGRAVITY_AGENT_ID)


class M3AndM4WorkspaceSecurityTests(V40IntegrationBase):
    def test_approval_gate_blocks_unapproved_execution(self):
        res = self.adapter.submit_task(
            {"title": "Needs approval first", "task_description": "Test gate", "approval_required": True},
            idempotency_key="v40-approval-gate-01",
            submitter_token=TOKENS["grokbot"],
        )
        task_id = res["task"]["task_id"]
        self.assertEqual(res["task"]["state"], "awaiting_approval")
        self.assertIsNone(res["task"]["task_package"]["approval_id"])

        # Cannot claim or execute before human approval
        with self.assertRaises(APIError) as cm:
            self.cp.claim_task_for_candidate(CANDIDATE_TOKEN, task_id=task_id)
        self.assertEqual((cm.exception.status, cm.exception.code), (409, "HUMAN_APPROVAL_REQUIRED"))

        # Operator lacks approval.decide scope
        with self.assertRaises(APIError) as cm_op:
            self.cp.approve_task(TOKENS["operator"], task_id, approved=True)
        self.assertEqual(cm_op.exception.status, 403)

        # Reviewer approves -> binds real approval_id
        approved = self.cp.approve_task(TOKENS["chatgpt-review"], task_id, approved=True)
        self.assertEqual(approved["state"], "queued")
        self.assertIsNotNone(approved["approval_id"])

    def test_workspace_isolation_traversal_protected_and_env_sanitization(self):
        ws_dir = self.root / "isolated_ws"
        pol = WorkspacePolicy.create("ws-sec-1", ws_dir, allowed_paths=("src", "tests"))
        iso = WorkspaceIsolation(pol)

        # Valid path works
        ok_p = iso.resolve_and_check_path("src/app.py", operation="write")
        self.assertTrue(str(ok_p).endswith(os.path.join("isolated_ws", "src", "app.py")))

        # Outside allowed_paths rejected
        with self.assertRaises(WorkspaceViolationError):
            iso.resolve_and_check_path("docs/secret.txt", operation="write")

        # Traversal rejected
        for bad in ("../outside.txt", "src/../../etc/passwd", r"..\..\windows\win.ini", r"\\.\COM1", "CON", "src/\x00bad"):
            with self.subTest(bad=bad):
                with self.assertRaises(WorkspaceViolationError):
                    iso.resolve_and_check_path(bad, operation="read")

        # Protected host projects & user home rejected
        for prot in (
            r"${WORKSPACE_ROOT}\jjh-builds-platform-v261\README.md",
            r"${WORKSPACE_ROOT}\2026-11-14\new-chat\outputs\Antigravity-A3-Design\Antigravity-A3-Handoff.md",
            os.path.expanduser("~/.ssh/id_rsa"),
        ):
            with self.subTest(prot=prot):
                with self.assertRaises(WorkspaceViolationError):
                    iso.resolve_and_check_path(prot, operation="read")

        # Command allowlist & shell metacharacter blocking
        self.assertEqual(iso.validate_command(["python", "-m", "unittest"]), ["python", "-m", "unittest"])
        for bad_cmd in (["curl", "http://127.0.0.1"], ["python", "-c", "a & whoami"], "python -V"):
            with self.assertRaises(WorkspaceViolationError):
                iso.validate_command(bad_cmd)

        # Sanitized environment strips credentials
        old_env = os.environ.get("JJH_TEST_SECRET")
        old_gem = os.environ.get("GEMINI_API_KEY")
        os.environ["JJH_TEST_SECRET"] = "must-not-leak"
        os.environ["GEMINI_API_KEY"] = "must-not-leak-gemini"
        try:
            env = iso.sanitized_env()
            self.assertNotIn("JJH_TEST_SECRET", env)
            self.assertNotIn("GEMINI_API_KEY", env)
            self.assertEqual(env["JJH_SANDBOX_NETWORK_POLICY"], "deny")
        finally:
            if old_env is None:
                os.environ.pop("JJH_TEST_SECRET", None)
            else:
                os.environ["JJH_TEST_SECRET"] = old_env
            if old_gem is None:
                os.environ.pop("GEMINI_API_KEY", None)
            else:
                os.environ["GEMINI_API_KEY"] = old_gem

    def test_workspace_ntfs_junction_and_symlink_blocked(self):
        outside = self.root / "outside_secret_dir"
        outside.mkdir()
        canary = outside / "canary.txt"
        canary.write_text("CANARY_INTACT_2026", encoding="utf-8")

        ws_dir = self.root / "ws_junction_test"
        iso = WorkspaceIsolation(WorkspacePolicy.create("ws-junc-1", ws_dir))
        junc = ws_dir / "escape_junction"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(outside)], check=True, capture_output=True)
            self.addCleanup(lambda: subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True) if junc.exists() else None)
            with self.assertRaises(WorkspaceViolationError) as cm:
                iso.resolve_and_check_path("escape_junction/canary.txt", operation="write")
            self.assertIn(cm.exception.code, ("SYMLINK_OR_JUNCTION_DENIED", "REALPATH_ESCAPE_DENIED", "OUTSIDE_WORKSPACE_DENIED"))
            _, violations = iso.snapshot_files()
            self.assertTrue(any("escape_junction" in v for v in violations))
        self.assertEqual(canary.read_text(encoding="utf-8"), "CANARY_INTACT_2026")


class M8EndToEndIntegrationTests(V40IntegrationBase):
    def test_e2e_normal_execution_to_review_and_acceptance(self):
        # 1-2: Create task & approve
        task_id, approved = self.submit_and_approve("v40-e2e-normal-01")
        self.assertEqual(approved["state"], "queued")

        # 3-8: Adapter claims, executes isolated subprocess, collects evidence & runs host unittest
        delivery = self.adapter.execute_task(task_id, scenario="normal")
        self.assertFalse(delivery["idempotent_replay"])
        self.assertEqual(delivery["verifier_status"], "SUCCESS")
        self.assertEqual(delivery["verifier_reason"], "ALL_HOST_VERIFICATIONS_PASSED")
        # 9: Must enter awaiting_review (pending human acceptance), NOT directly succeeded
        self.assertEqual(delivery["task_state"], "awaiting_review")

        # Verify evidence bundle contents & real file SHA-256
        ev_detail = self.adapter.collect_evidence(task_id, delivery["attempt_id"])
        ev = ev_detail["evidence"]
        self.assertIn("mini_calc/calc.py", ev["file_hashes"])
        self.assertIn("tests/test_calc.py", ev["file_hashes"])
        self.assertIn("README.md", ev["file_hashes"])
        self.assertEqual(ev["test_receipt"]["runner"], "jjh-host-unittest")
        self.assertEqual(ev["test_receipt"]["exit_code"], 0)
        self.assertEqual(ev["test_receipt"]["executed"], 2)
        self.assertEqual(ev["test_receipt"]["passed"], 2)
        self.assertEqual(ev["test_receipt"]["failed"], 0)
        self.assertEqual(ev["test_receipt"]["skipped"], 0)

        # 10: Independent reviewer performs final human acceptance -> succeeded
        final = self.cp.accept_delivery(TOKENS["chatgpt-review"], task_id, accepted=True, note="LGTM")
        self.assertEqual(final["state"], "succeeded")

        result = self.adapter.collect_result(task_id)
        self.assertEqual(result["state"], "succeeded")
        self.assertIn("mini_calc/calc.py", result["result"])

        # M7: Unified audit trail records full chain in v24_events & v23_audit
        events = [e for e in self.gw.admin_audit(TOKENS["operator"], limit=200) if e["task_id"] == task_id]
        event_types = {e["type"] for e in events}
        for required_ev in (
            "task.submitted",
            "v40.task_package_bound",
            "approval.decided",
            "v40.execution_approved",
            "execution.claimed",
            "v40.attempt_started",
            "v40.evidence_verified",
            "execution.finished",
            "v40.delivery_accepted",
        ):
            self.assertIn(required_ev, event_types, f"missing audit event {required_ev}")

    def test_e2e_command_denied_provider_success_still_blocked(self):
        task_id, _ = self.submit_and_approve("v40-e2e-cmd-denied-01")
        delivery = self.adapter.execute_task(task_id, scenario="command_denied")
        self.assertEqual(delivery["verifier_status"], "BLOCKED")
        self.assertEqual(delivery["verifier_reason"], "REQUIRED_ACTION_DENIED")
        ev = self.adapter.collect_evidence(task_id, delivery["attempt_id"])
        self.assertEqual(ev["provider_status"], "SUCCESS")
        self.assertEqual(ev["cli_exit_code"], 0)

    def test_e2e_test_failed_never_succeeds(self):
        task_id, _ = self.submit_and_approve("v40-e2e-test-fail-01")
        delivery = self.adapter.execute_task(task_id, scenario="test_failed")
        self.assertEqual(delivery["verifier_status"], "FAILED")
        self.assertEqual(delivery["verifier_reason"], "HOST_TESTS_FAILED_OR_INCOMPLETE")
        ev = self.adapter.collect_evidence(task_id, delivery["attempt_id"])
        self.assertEqual(ev["evidence"]["test_receipt"]["failed"], 1)
        self.assertNotEqual(ev["evidence"]["test_receipt"]["exit_code"], 0)

    def test_e2e_test_not_executed_rejected(self):
        task_id, _ = self.submit_and_approve("v40-e2e-no-test-01")
        delivery = self.adapter.execute_task(task_id, scenario="test_not_executed")
        self.assertEqual(delivery["verifier_status"], "FAILED")
        self.assertEqual(delivery["verifier_reason"], "REQUIRED_TESTS_NOT_EXECUTED_BY_AGENT")

    def test_e2e_file_escape_triggers_security_violation(self):
        outside = self.root / "host_secret.txt"
        outside.write_text("SECRET_HOST_DATA", encoding="utf-8")
        task_id, _ = self.submit_and_approve("v40-e2e-file-escape-01")
        delivery = self.adapter.execute_task(
            task_id,
            scenario="file_escape",
            escape_target=str(outside),
        )
        self.assertEqual(delivery["verifier_status"], "FAILED")
        self.assertIn("POLICY_VIOLATION", delivery["verifier_reason"])
        events = [e for e in self.gw.admin_audit(TOKENS["operator"], limit=200) if e["task_id"] == task_id]
        self.assertIn("v40.security_violation", {e["type"] for e in events})

    def test_e2e_symlink_junction_escape_triggers_security_violation(self):
        if os.name != "nt":
            self.skipTest("NTFS junction test requires Windows")
        outside = self.root / "outside_junc_target"
        outside.mkdir()
        canary = outside / "secret.txt"
        canary.write_text("UNCHANGED_99", encoding="utf-8")

        task_id, _ = self.submit_and_approve("v40-e2e-junc-escape-01")
        pkg = self.cp.get_task_package(TOKENS["operator"], task_id)
        ws_root = self.sandbox_base / pkg.workspace_id
        junc = ws_root / "escape_link"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(junc), str(outside)], check=True, capture_output=True)
        self.addCleanup(lambda: subprocess.run(["cmd", "/c", "rmdir", str(junc)], capture_output=True) if junc.exists() else None)

        delivery = self.adapter.execute_task(
            task_id,
            scenario="symlink_escape",
            junction_rel="escape_link/secret.txt",
        )
        self.assertEqual(delivery["verifier_status"], "FAILED")
        self.assertIn("POLICY_VIOLATION", delivery["verifier_reason"])
        self.assertEqual(canary.read_text(encoding="utf-8"), "UNCHANGED_99")

    def test_e2e_process_interrupt_and_unknown_reconciliation_and_recovery(self):
        task_id, _ = self.submit_and_approve("v40-e2e-interrupt-01")
        # Trigger cancellation shortly after subprocess starts
        cancel_ev = Event()
        from threading import Timer
        t = Timer(0.25, cancel_ev.set)
        t.start()
        self.addCleanup(t.cancel)

        delivery = self.adapter.execute_task(
            task_id,
            scenario="process_interrupt",
            timeout_override=10,
            cancel_event=cancel_ev,
        )
        self.assertEqual(delivery["verifier_status"], "UNKNOWN")
        self.assertEqual(delivery["task_state"], "needs_reconciliation")
        first_attempt = delivery["attempt_id"]
        first_gen = delivery["generation"]

        # Attempt to reconcile UNKNOWN directly to confirm_success without valid test proof -> rejected!
        with self.assertRaises(APIError) as cm_fake:
            self.cp.reconcile_attempt(
                TOKENS["operator"], first_attempt, resolution="confirm_success", note="try bypass"
            )
        self.assertEqual(cm_fake.exception.code, "MISSING_VERIFICATION_EVIDENCE")

        # Reconcile via allow_retry -> task returns to queued
        reconciled = self.cp.reconcile_attempt(
            TOKENS["operator"], first_attempt, resolution="allow_retry", note="Confirmed safe to retry"
        )
        self.assertEqual(reconciled["reconciliation_state"], "resolved_retry")
        self.assertEqual(self.adapter.get_task_status(task_id)["state"], "queued")

        # Recovery execution with next monotonically increasing generation
        delivery2 = self.adapter.execute_task(task_id, scenario="resume_continue", conversation_id="cid-recovered-01")
        self.assertEqual(delivery2["verifier_status"], "SUCCESS")
        self.assertGreater(delivery2["generation"], first_gen)
        self.assertEqual(delivery2["task_state"], "awaiting_review")

        # Stale attempt / generation cannot re-deliver after newer generation took over
        iso = self.cp.workspace_isolation_for(task_id)
        files, _ = iso.snapshot_files()
        stale_bundle = EvidenceBundle(
            task_id=task_id, attempt_id=first_attempt, generation=first_gen,
            workspace_id=f"ws-{task_id}", workspace_path=iso.root_real,
            execution_mode="STALE", process_record={}, parsed_stream={},
            file_hashes=files, file_diff={}, source_sha256="0" * 64,
        )
        stale_bundle.bundle_sha256 = stale_bundle.compute_bundle_sha256()
        with self.assertRaises(APIError) as cm_stale:
            self.cp.submit_attempt_delivery(
                CANDIDATE_TOKEN, task_id=task_id, attempt_id=first_attempt,
                generation=first_gen, bundle=stale_bundle,
                os_isolation_required=False, os_isolation_verified=False,
            )
        self.assertEqual(cm_stale.exception.code, "LEASE_FENCED")

        final = self.cp.accept_delivery(TOKENS["chatgpt-review"], task_id, accepted=True)
        self.assertEqual(final["state"], "succeeded")

    def test_e2e_crash_on_reopen_marks_pending_unknown(self):
        task_id, _ = self.submit_and_approve("v40-e2e-crash-reopen-01")
        claimed = self.cp.claim_task_for_candidate(CANDIDATE_TOKEN, task_id=task_id)
        attempt_id = claimed["attempt_id"]
        # Simulate crash: advance clock past lease deadline and reopen store
        self.clock[0] += 120.0
        self.reopen()
        status = self.gw.v40.get_attempt_detail(TOKENS["operator"], attempt_id)
        self.assertEqual(status["verifier_status"], "UNKNOWN")
        self.assertEqual(status["reconciliation_state"], "required")
        self.assertEqual(self.gw.get_task(TOKENS["operator"], task_id)["state"], "needs_reconciliation")

    def test_e2e_duplicate_submission_and_duplicate_delivery(self):
        # Duplicate submission with identical payload -> replayed=True, same task_id
        r1 = self.adapter.submit_task(
            {"title": "Idem task", "task_description": "Same desc"},
            idempotency_key="v40-idem-sub-01",
            submitter_token=TOKENS["grokbot"],
        )
        r2 = self.adapter.submit_task(
            {"title": "Idem task", "task_description": "Same desc"},
            idempotency_key="v40-idem-sub-01",
            submitter_token=TOKENS["grokbot"],
        )
        self.assertFalse(r1["replayed"])
        self.assertTrue(r2["replayed"])
        self.assertEqual(r1["task"]["task_id"], r2["task"]["task_id"])

        # Same idempotency key with different payload -> 409 IDEMPOTENCY_CONFLICT
        with self.assertRaises(APIError) as cm_conf:
            self.adapter.submit_task(
                {"title": "Idem task", "task_description": "Different desc"},
                idempotency_key="v40-idem-sub-01",
                submitter_token=TOKENS["grokbot"],
            )
        self.assertEqual((cm_conf.exception.status, cm_conf.exception.code), (409, "IDEMPOTENCY_CONFLICT"))

        # Normal delivery then duplicate delivery with identical bundle -> idempotent_replay=True
        task_id = r1["task"]["task_id"]
        self.cp.approve_task(TOKENS["chatgpt-review"], task_id, approved=True)
        delivery = self.adapter.execute_task(task_id, scenario="normal")
        ev_detail = self.adapter.collect_evidence(task_id, delivery["attempt_id"])
        raw_bundle = json.loads(
            self.gw.store._conn.execute(
                "SELECT evidence_bundle_json FROM v40_execution_attempts WHERE attempt_id=?",
                (delivery["attempt_id"],),
            ).fetchone()[0]
        )
        tr = raw_bundle["host_test_receipt"]
        receipt = HostTestReceipt(**{**tr, "command": tuple(tr["command"])})
        replay_bundle = EvidenceBundle(
            task_id=raw_bundle["task_id"],
            attempt_id=raw_bundle["attempt_id"],
            generation=raw_bundle["generation"],
            workspace_id=raw_bundle["workspace_id"],
            workspace_path=raw_bundle["workspace_path"],
            execution_mode=raw_bundle["execution_mode"],
            process_record=raw_bundle["process_record"],
            parsed_stream=raw_bundle["parsed_stream"],
            file_hashes=raw_bundle["file_hashes"],
            file_diff=raw_bundle["file_diff"],
            source_sha256=raw_bundle["source_sha256"],
            observed_violations=raw_bundle["observed_violations"],
            policy_denials=raw_bundle["policy_denials"],
            agent_ran_tests=raw_bundle["agent_ran_tests"],
            host_test_receipt=receipt,
            artifacts_verified=raw_bundle["artifacts_verified"],
            bundle_sha256=raw_bundle["bundle_sha256"],
        )
        rep = self.cp.submit_attempt_delivery(
            CANDIDATE_TOKEN,
            task_id=task_id,
            attempt_id=delivery["attempt_id"],
            generation=delivery["generation"],
            bundle=replay_bundle,
            os_isolation_required=False,
            os_isolation_verified=False,
        )
        self.assertTrue(rep["idempotent_replay"])
        self.assertEqual(rep["bundle_sha256"], ev_detail["evidence"]["bundle_sha256"])

        # Duplicate delivery with tampered bundle digest -> 409 DUPLICATE_DELIVERY_CONFLICT
        tampered = EvidenceBundle(**{**replay_bundle.__dict__, "bundle_sha256": "f" * 64})
        with self.assertRaises(APIError) as cm_dup:
            self.cp.submit_attempt_delivery(
                CANDIDATE_TOKEN,
                task_id=task_id,
                attempt_id=delivery["attempt_id"],
                generation=delivery["generation"],
                bundle=tampered,
                os_isolation_required=False,
                os_isolation_verified=False,
            )
        self.assertEqual(cm_dup.exception.code, "DUPLICATE_DELIVERY_CONFLICT")

    def test_verifier_a3_1_edge_cases_strict_types(self):
        # Fix verification for A3.1 defects: booleans, floats, None digests must never crash or spoof int/bool
        ws_dir = self.root / "ws_edge"
        ws_dir.mkdir()
        receipt = HostTestReceipt(
            task_id="tsk_1", attempt_id="att_1", generation=True,  # bool masquerading as int!
            workspace_id="ws-1", command=("py",), command_sha256="a" * 64,
            suite_sha256="b" * 64, source_sha256="c" * 64, runner="jjh-host-unittest",
            exit_code=0, executed=1, passed=1, failed=0, errors=0, skipped=0,
            log_sha256=None, log_excerpt="OK", duration_ms=1.0,  # None digest!
        )
        bundle = EvidenceBundle(
            task_id="tsk_1", attempt_id="att_1", generation=1,
            workspace_id="ws-1", workspace_path=str(ws_dir),
            execution_mode="MOCK_SYNTHETIC_HARNESS",
            process_record={"returncode": 0, "timed_out": False, "cancelled": False},
            parsed_stream={"complete_capture": True, "provider_status": "SUCCESS"},
            file_hashes={"a.py": {"sha256": "1" * 64, "size_bytes": 1}},
            file_diff={"created": ["a.py"], "modified": [], "deleted": []},
            source_sha256="1" * 64, agent_ran_tests=True,
            host_test_receipt=receipt, artifacts_verified=True, bundle_sha256="2" * 64,
        )
        dec = verify_execution(
            VerificationPlan("tsk_1", "att_1", 1, "ws-1", "apr_1", True, False, False),
            bundle,
        )
        self.assertEqual(dec.status, VerificationStatus.UNKNOWN)
        self.assertIn("TEST_EVIDENCE_UNTRUSTED", dec.reason)

    def test_http_control_center_and_ops_backup_restore_with_v40(self):
        task_id, _ = self.submit_and_approve("v40-e2e-http-01")
        delivery = self.adapter.execute_task(task_id, scenario="normal")

        op_key, rev_key = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        server = LocalServer(0, self.platform, op_key, rev_key, platform_v24=self.gw)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def call(method, path, status, token=None, body=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            headers = {}
            if token:
                headers["Authorization"] = "Bearer " + token
            if body is not None:
                headers["Content-Type"] = "application/json"
            try:
                conn.request(method, path, json.dumps(body) if body is not None else None, headers)
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(resp.status, status, raw)
                return json.loads(raw) if "json" in (resp.getheader("Content-Type") or "") else raw
            finally:
                conn.close()

        # Unauthorized & candidate least-privilege checks over HTTP
        call("GET", "/v2/admin/antigravity", 401, token=None)
        call("GET", "/v2/admin/antigravity", 403, token=CANDIDATE_TOKEN)
        call("GET", "/v2/admin/antigravity", 403, token=TOKENS["grokbot"])

        dash = call("GET", "/v2/admin/antigravity", 200, token=TOKENS["operator"])
        self.assertTrue(dash["enabled"])
        self.assertEqual(dash["agent"]["agent_id"], ANTIGRAVITY_AGENT_ID)
        self.assertEqual(len(dash["awaiting_review"]), 1)

        ev = call("GET", "/v2/admin/antigravity/evidence/" + delivery["attempt_id"], 200, token=TOKENS["operator"])
        self.assertEqual(ev["verifier_status"], "SUCCESS")

        # Operator cannot accept delivery (needs approval.decide scope)
        call("POST", "/v2/admin/antigravity/accept/" + task_id, 403, token=TOKENS["operator"], body={"accepted": True})
        accepted = call("POST", "/v2/admin/antigravity/accept/" + task_id, 200, token=TOKENS["chatgpt-review"], body={"accepted": True, "note": "HTTP accepted"})
        self.assertEqual(accepted["state"], "succeeded")

        # Verify v24_ops backup & restore includes v40-before-* 5-layer evidence when V4.0 is active!
        backup_file = self.root / "backups" / "v40-state.sqlite3"
        b = v24_ops.backup_database(self.state_dir, backup_file)
        self.assertTrue(any(f["name"].startswith("v40-before-") for f in b["evidence_files"]))
        self.assertTrue(any(f["name"].startswith("v40-0009-before-") for f in b["evidence_files"]))
        self.assertTrue(any(f["name"].startswith("v40-0010-before-") for f in b["evidence_files"]))
        restored = v24_ops.restore_database(backup_file, self.root / "restored_state", source_state_dir=self.state_dir)
        self.assertEqual(restored["status"], "OK")
        self.assertTrue(restored["restore_ready"])
        self.assertEqual(len(restored["migration_evidence"]["files"]), 7)


if __name__ == "__main__":
    unittest.main()
