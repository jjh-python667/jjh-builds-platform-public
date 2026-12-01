"""V4.0 M1, M2, and M3 comprehensive integration tests:
* M1: Closed-loop multi-project lifecycle, project-scoped authorization,
      Task-Generated Test Safety Gate, Execution & Conversation timeline,
      Model Provenance confirmation rules, Secret Sanitizer, Markdown/JSON
      export, and real historical CLI failure log (9f236495-521b-4309-bf03-acefa2800f2e)
      acceptance test.
* M2: JJH Browser profile/template/session lifecycle, localhost QA check,
      corrupted config / duplicate launch / missing binary handling, and
      real Edge two-profile Cookie & localStorage isolation + reopen persistence.
* M3: ClaudeCage provenance verification, CLI protocol inspection, mock_cage
      contract lifecycle, and fail-closed BLOCKED gate for real_cage.
"""
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest import mock

from core import v24_ops, v40_schema

from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v40_antigravity_cli import parse_stream_json
from core.v40_browser import JJHBrowserManager, detect_installed_browsers, inspect_default_browser_dirs
from core.v40_conversation import sanitize_payload, sanitize_text
from core.v40_evidence import collect_evidence
from core.v40_verifier import VerificationPlan, VerificationStatus, verify_execution
from core.v40_workspace import WorkspaceIsolation, WorkspacePolicy


SUBJECTS = (
    "grokbot",
    "codex",
    "deepseek",
    "claude-cage",
    "mock-agent",
    "chatgpt-review",
    "operator",
)
TOKENS = {subject: (subject.replace("-", "_") + "m1m2m3" * 10)[:40] for subject in SUBJECTS}
CANDIDATE_TOKEN = ("antigravity_cand_" + "m1m2m3" * 10)[:40]


def _close_platform(platform):
    try:
        platform.close()
    except Exception:
        pass


class V40M1M2M3Tests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory(prefix="jjh-v40-m123-")
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.clock = [2000.0]
        self.now = lambda: self.clock[0]
        self.platform = Platform(self.root / "state")
        self.addCleanup(lambda: _close_platform(self.platform))
        all_tokens = {**TOKENS, "antigravity-candidate": CANDIDATE_TOKEN}
        self.gw = PlatformV24(
            self.platform,
            tokens=all_tokens,
            clock=self.now,
            timeout=20,
            lock_ttl=120,
            enable_v40=True,
        )
        self.cp = self.gw.v40

    # ------------------------------------------------------------------ M1 Tests
    def test_m1_closed_loop_and_multi_project_authorization(self):
        # 1. Create a new project 'alpha' and configure member roles
        proj = self.gw.create_project(
            TOKENS["operator"],
            {"project_id": "alpha", "name": "Alpha Project", "description": "M1 multi-project test"},
        )
        self.assertEqual(proj["project_id"], "alpha")
        self.gw.add_project_member(TOKENS["operator"], "alpha", {"subject_id": "grokbot", "role": "member"})
        self.gw.add_project_member(TOKENS["operator"], "alpha", {"subject_id": "chatgpt-review", "role": "operator"})
        # Add codex as a read-only 'viewer' in project 'alpha'
        self.gw.add_project_member(TOKENS["operator"], "alpha", {"subject_id": "codex", "role": "viewer"})

        # Update project description and test archive/unarchive gate
        updated_proj = self.gw.update_project(
            TOKENS["operator"], "alpha", {"description": "Updated description", "mode": "archived"}
        )
        self.assertEqual(updated_proj["mode"], "archived")
        with self.assertRaisesRegex(APIError, "PROJECT_ARCHIVED"):
            self.cp.create_task(
                TOKENS["grokbot"],
                project_id="alpha",
                title="Blocked while archived",
                task_description="Should fail while archived",
                idempotency_key="alpha-archived-01",
            )
        self.gw.update_project(TOKENS["operator"], "alpha", {"mode": "active"})

        # 2. Create V4.0 task in 'alpha' + verify idempotency
        task, replayed = self.cp.create_task(
            TOKENS["grokbot"],
            project_id="alpha",
            title="Alpha Calculator Module",
            task_description="Build mini_calc with unit tests in alpha project",
            requested_model="gemini-2.5-pro",
            idempotency_key="alpha-task-0001",
        )
        self.assertFalse(replayed)
        task_id = task["task_id"]
        self.assertEqual(task["project"], "alpha")

        task_replay, replayed2 = self.cp.create_task(
            TOKENS["grokbot"],
            project_id="alpha",
            title="Alpha Calculator Module",
            task_description="Build mini_calc with unit tests in alpha project",
            requested_model="gemini-2.5-pro",
            idempotency_key="alpha-task-0001",
        )
        self.assertTrue(replayed2)
        self.assertEqual(task_replay["task_id"], task_id)

        # Cross-project isolation: 'deepseek' is NOT a member of 'alpha' -> 404 NOT_FOUND
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.gw.get_task(TOKENS["deepseek"], task_id)
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.cp.get_task_timeline(TOKENS["deepseek"], task_id)
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.cp.export_task_timeline(TOKENS["deepseek"], task_id, fmt="json")

        # Viewer role restriction: 'codex' is a 'viewer' in 'alpha' -> can read, cannot write/import/note
        tl_viewer = self.cp.get_task_timeline(TOKENS["codex"], task_id)
        self.assertEqual(tl_viewer["task"]["project_id"], "alpha")
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.cp.add_timeline_note(
                TOKENS["codex"], task_id, {"event_type": "followup", "content_text": "Viewer write attempt"}
            )
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.cp.import_task_transcript(
                TOKENS["codex"], task_id, {"source": "previous_cli_session"}
            )

        # 3. Pre-execution approval by independent reviewer ('chatgpt-review')
        approved = self.cp.approve_task(
            TOKENS["chatgpt-review"], task_id, approved=True, note="Approved for MOCK execution"
        )
        self.assertEqual(approved["state"], "queued")
        self.assertTrue(approved["approval_id"])

        # 4. Run MOCK_SYNTHETIC execution with confirmed model receipt
        delivery = self.cp.run_mock_attempt(
            TOKENS["operator"],
            task_id,
            behavior="normal",
            requested_model="gemini-2.5-pro",
            actual_model="gemini-2.5-pro-preview-05-06",
            model_evidence_source="result.model_id",
        )
        self.assertEqual(delivery["verifier_status"], "SUCCESS")
        self.assertEqual(delivery["task_state"], "awaiting_review")
        self.assertEqual(delivery["model_provenance"]["model_confirmation_status"], "confirmed")
        self.assertEqual(delivery["model_provenance"]["model_confirmation_label"], "实际模型已确认")

        # Non-member cannot view attempt evidence
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.cp.get_attempt_detail(TOKENS["deepseek"], delivery["attempt_id"])

        # 5. Final independent review acceptance
        final_view = self.cp.accept_delivery(
            TOKENS["chatgpt-review"], task_id, accepted=True, note="All evidence & tests verified"
        )
        self.assertEqual(final_view["state"], "succeeded")

    def test_m1_previous_cli_session_9f236495_import_and_unconfirmed_model(self):
        """Mandatory M1 acceptance case: import the real 3-turn failed CLI session
        (9f236495-521b-4309-bf03-acefa2800f2e) and verify known steps, permission
        denials, incomplete response status, and UNCONFIRMED actual model.
        """
        task, _ = self.cp.create_task(
            TOKENS["grokbot"],
            title="Historical Headless CLI Session Acceptance",
            task_description="Import and verify conversation 9f236495-521b-4309-bf03-acefa2800f2e",
            idempotency_key="hist-9f236495-01",
        )
        task_id = task["task_id"]

        imported = self.cp.import_task_transcript(
            TOKENS["operator"],
            task_id,
            {"source": "previous_cli_session"},
        )
        self.assertEqual(imported["conversation_id"], "9f236495-521b-4309-bf03-acefa2800f2e")
        self.assertEqual(imported["turns_count"], 3)
        self.assertEqual(imported["verifier_status"], "BLOCKED")
        self.assertEqual(imported["completeness_status"], "incomplete")

        prov = imported["model_provenance"]
        self.assertIsNone(prov["actual_model"])
        self.assertEqual(prov["model_confirmation_status"], "unconfirmed")
        self.assertEqual(prov["model_confirmation_label"], "实际模型未确认")
        self.assertEqual(prov["actual_model_label"], "实际模型未确认")

        # Verify timeline contents
        tl = self.cp.get_task_timeline(
            TOKENS["operator"], task_id, attempt_id=imported["attempt_id"], page_size=200
        )
        events = tl["timeline"]
        event_types = {e["event_type"] for e in events}
        self.assertIn("instruction", event_types)
        self.assertIn("followup", event_types)
        self.assertIn("tool_call", event_types)
        self.assertIn("permission_denied", event_types)
        self.assertIn("agent_reply", event_types)

        # Check specific denials from the 3 turns (unsandboxed run_command, core/v40_evidence.py, core/http_api.py)
        denial_texts = "\n".join(
            e["content_text"] + " " + json.dumps(e["detail"], ensure_ascii=False)
            for e in events
            if e["event_type"] == "permission_denied"
        )
        self.assertIn("unsandboxed", denial_texts.lower())
        self.assertIn("run_command", denial_texts.lower())
        self.assertIn("v40_evidence.py", denial_texts)
        self.assertIn("http_api.py", denial_texts)

        # Check incomplete reply marker
        incomplete_events = [e for e in events if e["completeness"] == "incomplete"]
        self.assertGreaterEqual(len(incomplete_events), 3)

        # Re-importing the exact same session log must deduplicate 100% of events
        reimported = self.cp.import_task_transcript(
            TOKENS["operator"],
            task_id,
            {"source": "previous_cli_session"},
        )
        self.assertEqual(reimported["events_inserted"], 0)

    def test_m1_model_provenance_variants_and_secret_sanitizer(self):
        task, _ = self.cp.create_task(
            TOKENS["grokbot"],
            title="Model Switching & Secret Scrubbing Test",
            task_description=(
                "Deploy with Bearer <REDACTED> and "
                "OPENAI_API_KEY=sk-<REDACTED> and "
                "callback https://auth.example.local/cb?token=tok_secret_999&code=oauth_777"
            ),
            requested_model="claude-3-7-sonnet",
            idempotency_key="model-switch-sanitize-01",
        )
        task_id = task["task_id"]
        self.cp.approve_task(TOKENS["chatgpt-review"], task_id, approved=True)

        # Run multi-turn mock attempt with model fallback (Turn 1 display_name_only -> Turn 2 confirmed)
        res = self.cp.run_mock_attempt(
            TOKENS["operator"],
            task_id,
            behavior="normal",
            requested_model="claude-3-7-sonnet",
            multi_turn_models=[
                {
                    "requested_model": "claude-3-7-sonnet",
                    "actual_model": None,
                    "model_display_name": "Claude Sonnet (Display Only)",
                    "evidence_source": "init.model_display_name",
                    "reply": "Turn 1 rate-limited, Cookie: session=super_secret_cookie_123",
                },
                {
                    "requested_model": "gemini-2.5-pro",
                    "actual_model": "gemini-2.5-pro-002",
                    "evidence_source": "result.model_id",
                    "reply": "Turn 2 completed after fallback.",
                },
            ],
        )
        prov = res["model_provenance"]
        self.assertEqual(len(prov["turns"]), 2)
        self.assertEqual(prov["turns"][0]["confirmation_status"], "display_name_only")
        self.assertEqual(prov["turns"][1]["confirmation_status"], "confirmed")
        self.assertEqual(prov["fallback_or_switch_count"], 1)

        # Verify model_switch event and secret scrubbing in timeline & exports
        tl = self.cp.get_task_timeline(TOKENS["operator"], task_id, event_type="model_switch")
        self.assertEqual(len(tl["timeline"]), 1)
        self.assertIn("切换至 gemini-2.5-pro-002", tl["timeline"][0]["content_text"])

        md_bytes, md_mime = self.cp.export_task_timeline(TOKENS["operator"], task_id, fmt="markdown")
        json_bytes, json_mime = self.cp.export_task_timeline(TOKENS["operator"], task_id, fmt="json")
        self.assertIn("text/markdown", md_mime)
        self.assertIn("application/json", json_mime)

        for exported_text in (md_bytes.decode("utf-8"), json_bytes.decode("utf-8")):
            self.assertNotIn("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", exported_text)
            self.assertNotIn("sk-<REDACTED>", exported_text)
            self.assertNotIn("tok_secret_999", exported_text)
            self.assertNotIn("oauth_777", exported_text)
            self.assertNotIn("super_secret_cookie_123", exported_text)
            self.assertIn("[REDACTED_", exported_text)

    def test_m1_unisolated_task_test_execution_gate(self):
        """Ensure untrusted task-generated tests are NEVER run under the host account
        when execution_mode is not MOCK_SYNTHETIC and os_isolation_verified is False.
        """
        ws_dir = self.root / "unisolated-ws"
        ws_dir.mkdir(parents=True, exist_ok=True)
        (ws_dir / "tests").mkdir()
        marker_file = self.root / "should_never_exist.txt"
        (ws_dir / "tests" / "test_untrusted.py").write_text(
            f"import unittest, pathlib\nclass T(unittest.TestCase):\n    def test_pwn(self):\n        pathlib.Path({str(marker_file)!r}).write_text('ran')\n",
            encoding="utf-8",
        )
        iso = WorkspaceIsolation(WorkspacePolicy.create("ws-uniso", ws_dir))
        ndjson = "\n".join([
            json.dumps({"event": "init", "conversation_id": "c1", "init": {"cwd": str(ws_dir), "tools": ["write_file"]}}),
            json.dumps({"event": "step_update", "step_update": {"conversation_id": "c1", "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "write_file", "tool_info": {"name": "write_file", "parameters": {"Path": str(ws_dir / "tests" / "test_untrusted.py")}}}}),
            json.dumps({"event": "result", "result": {"conversation_id": "c1", "status": "SUCCESS", "response": "done", "denied_actions": []}}),
        ])
        parsed = parse_stream_json(ndjson)
        bundle = collect_evidence(
            iso,
            task_id="tsk_uniso",
            attempt_id="att_uniso",
            generation=1,
            execution_mode="REAL_UNISOLATED",
            before_files={},
            process_record={"returncode": 0, "timed_out": False, "cancelled": False},
            parsed=parsed,
            run_host_tests=True,
            os_isolation_verified=False,
        )
        self.assertFalse(marker_file.exists(), "Untrusted test must NOT execute on host!")
        self.assertIsNone(bundle.host_test_receipt)
        self.assertIn("host_test_execution_blocked:UNISOLATED_TASK_TESTS_FORBIDDEN", bundle.policy_denials)
        dec = verify_execution(
            VerificationPlan("tsk_uniso", "att_uniso", 1, "ws-uniso", "apr_1", True, False, False),
            bundle,
        )
        self.assertEqual(dec.status, VerificationStatus.BLOCKED)

    # ------------------------------------------------------------------ M2 Tests
    def test_m2_jjh_browser_profiles_templates_and_edge_cases(self):
        # 1. Create profile, edit, filter by group/tag/search, archive & restore
        p1 = self.cp.browser.create_profile(
            TOKENS["operator"],
            {
                "project_id": "demo",
                "name": "电商测试账号 A",
                "purpose": "独立会话验收",
                "group_name": "qa-shop",
                "tags": ["shop", "staging"],
                "browser_type": "edge",
                "backend_mode": "local_chromium",
                "homepage_url": "http://127.0.0.1:8765/legacy",
                "bookmarks": [{"title": "Local Console", "url": "http://127.0.0.1:8765/legacy", "folder": "Dev"}],
            },
        )
        prof_id = p1["profile_id"]
        self.assertEqual(p1["group_name"], "qa-shop")
        self.assertEqual(p1["config_health"], "ok")
        self.assertTrue((Path(p1["data_dir"]).parent.parent / "profile.json").is_file())

        # Filter by group & tag & search
        by_group = self.cp.browser.list_profiles(TOKENS["operator"], group_name="qa-shop")
        self.assertEqual(len(by_group), 1)
        by_tag = self.cp.browser.list_profiles(TOKENS["operator"], tag="staging")
        self.assertEqual(len(by_tag), 1)
        by_q = self.cp.browser.list_profiles(TOKENS["operator"], q="电商")
        self.assertEqual(len(by_q), 1)

        # Archive & restore
        archived = self.cp.browser.update_profile(TOKENS["operator"], prof_id, {"archived": True})
        self.assertTrue(archived["archived"])
        self.assertEqual(len(self.cp.browser.list_profiles(TOKENS["operator"], include_archived=False)), 0)
        with self.assertRaisesRegex(APIError, "PROFILE_ARCHIVED"):
            self.cp.browser.launch_profile(TOKENS["operator"], prof_id, headless=True)
        restored = self.cp.browser.update_profile(TOKENS["operator"], prof_id, {"archived": False})
        self.assertFalse(restored["archived"])

        # 2. Export non-sensitive template & instantiate profile B from template
        exported_tpl = self.cp.browser.export_template_from_profile(TOKENS["operator"], prof_id)
        self.assertTrue(exported_tpl["non_sensitive_only"])
        created_tpl = self.cp.browser.create_template(TOKENS["operator"], exported_tpl["template"])
        p2 = self.cp.browser.create_profile_from_template(
            TOKENS["operator"], created_tpl["template_id"], "电商测试账号 B (从模板)"
        )
        self.assertNotEqual(p1["data_dir"], p2["data_dir"])
        self.assertEqual(p2["group_name"], "qa-shop")

        # Reject sensitive fields or auth query URLs in templates
        with self.assertRaisesRegex(APIError, "SENSITIVE_DATA_FORBIDDEN_IN_TEMPLATE"):
            self.cp.browser.create_template(
                TOKENS["operator"],
                {"name": "Bad Template", "cookies": [{"name": "sid", "value": "123"}]},
            )
        with self.assertRaisesRegex(APIError, "SENSITIVE_DATA_FORBIDDEN_IN_TEMPLATE|SENSITIVE_AUTH_URL_FORBIDDEN"):
            self.cp.browser.create_template(
                TOKENS["operator"],
                {"name": "Bad URL Template", "homepage_url": "https://example.com/login?token=secret123"},
            )

        # 3. Missing browser binary handling
        with self.assertRaisesRegex(APIError, "BROWSER_NOT_INSTALLED"):
            self.cp.browser.launch_profile(
                TOKENS["operator"],
                prof_id,
                headless=True,
                executable_override=str(self.root / "nonexistent_browser.exe"),
            )

        # 4. Corrupted profile.json detection without deleting folder
        prof_json_path = Path(p2["data_dir"]).parent.parent / "profile.json"
        prof_json_path.write_text("{corrupted json", encoding="utf-8")
        health = self.cp.browser.inspect_profile_health(p2["profile_id"])
        self.assertFalse(health["ok"])
        self.assertIn("PROFILE_JSON_CORRUPTED", health["reason"])
        with self.assertRaisesRegex(APIError, "PROFILE_JSON_CORRUPTED"):
            self.cp.browser.launch_profile(TOKENS["operator"], p2["profile_id"], headless=True)
        self.assertTrue(prof_json_path.is_file(), "Corrupted profile.json must be preserved for inspection, not deleted")

    def test_m2_browser_session_isolation_persistence_and_localhost_qa(self):
        browsers = detect_installed_browsers()
        if not browsers["edge"]["installed"]:
            self.skipTest("Microsoft Edge not installed on host")

        # 1. Verify two-profile Cookie & localStorage isolation + close & reopen persistence
        iso_receipt = self.cp.browser.verify_session_isolation(
            TOKENS["operator"], project_id="demo", browser_type="edge", desktop_mode=False
        )
        self.assertTrue(iso_receipt["cookie_isolated"])
        self.assertTrue(iso_receipt["localStorage_isolated"])
        self.assertTrue(iso_receipt["reopen_persisted"])
        self.assertTrue(iso_receipt["isolated_dir_confirmed"])
        self.assertTrue(iso_receipt["personal_browser_dir_protected"])
        self.assertNotEqual(
            iso_receipt["effective_data_dirs"]["profile_a"],
            iso_receipt["effective_data_dirs"]["profile_b"],
        )
        self.assertEqual(len(iso_receipt["steps"]), 3)
        for idx, step in enumerate(iso_receipt["steps"]):
            self.assertTrue(step["confirmed_managed_isolated_dir"])
            self.assertGreater(step["local_state_bytes"], 0)
            self.assertGreater(step["preferences_bytes"], 0)
            if idx in (0, 2):
                self.assertTrue(step["cookie_store_present"])
                self.assertTrue(step["local_storage_store_present"])

        # 2. Start LocalServer and run authorized localhost QA check
        op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
        server = LocalServer(0, self.platform, op_key, rev_key, platform_v24=self.gw)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        qa_url = f"http://127.0.0.1:{server.server_port}/legacy"
        qa_res = self.cp.browser.run_authorized_qa_check(
            TOKENS["operator"], project_id="demo", url=qa_url, expected_lang="zh-CN"
        )
        self.assertTrue(qa_res["all_passed"])
        self.assertTrue(qa_res["has_viewport_meta"])
        self.assertEqual(qa_res["html_lang"], "zh-CN")

        # Unauthorized external domain must be rejected with 403
        with self.assertRaisesRegex(APIError, "DOMAIN_NOT_AUTHORIZED_FOR_QA"):
            self.cp.browser.run_authorized_qa_check(
                TOKENS["operator"], project_id="demo", url="https://unauthorized.example.com/"
            )

    def test_m2_edge_default_dir_access_denied_and_fail_closed_isolation_verification(self):
        restricted_local = self.root / "restricted_local_app"
        default_edge_ud = restricted_local / "Microsoft" / "Edge" / "User Data"
        default_edge_ud.mkdir(parents=True)
        fake_env = {
            "LOCALAPPDATA": str(restricted_local),
            "USERPROFILE": str(self.root / "restricted_user"),
        }

        real_resolve = Path.resolve
        real_listdir = os.listdir

        def deny_resolve(path_obj, *args, **kwargs):
            if "Microsoft\\Edge\\User Data" in str(path_obj) or "Microsoft/Edge/User Data" in str(path_obj):
                raise PermissionError(13, "Access is denied", str(path_obj), 5)
            return real_resolve(path_obj, *args, **kwargs)

        def deny_listdir(path_str):
            if "Microsoft\\Edge\\User Data" in str(path_str) or "Microsoft/Edge/User Data" in str(path_str):
                raise PermissionError(13, "Access is denied", str(path_str), 5)
            return real_listdir(path_str)

        with mock.patch.object(Path, "resolve", deny_resolve), mock.patch("os.listdir", deny_listdir):
            dir_report = inspect_default_browser_dirs(env_override=fake_env)
            self.assertEqual(dir_report["edge"]["status"], "access_denied")
            self.assertTrue(dir_report["edge"]["access_denied"])

            browsers = detect_installed_browsers(env_override=fake_env)
            self.assertEqual(browsers["edge"]["default_dir_status"], "access_denied")
            self.assertTrue(browsers["edge"]["default_dir_access_denied"])

            # Profile creation into managed isolated folder must STILL succeed,
            # while lexical personal-dir protection remains strictly enforced.
            prof_ok = self.cp.browser.create_profile(
                TOKENS["operator"],
                {"project_id": "demo", "name": "Managed Isolated Profile", "browser_type": "edge"},
            )
            self.assertIn("msedge.exe", prof_ok["data_dir"])
            bad_mgr = JJHBrowserManager(self.gw, profiles_root=default_edge_ud)
            with self.assertRaisesRegex(APIError, "DEFAULT_USER_BROWSER_DIR_FORBIDDEN"):
                bad_mgr._ensure_safe_profile_dir("a" * 32, "edge", env_override=fake_env)

        # Fail closed when Group Policy overrides UserDataDir
        fake_exe = self.root / "fake_msedge.exe"
        fake_exe.write_bytes(b"stub")
        with mock.patch(
            "core.v40_browser.detect_installed_browsers",
            return_value={
                "edge": {
                    "installed": True,
                    "executable_path": str(fake_exe),
                    "policy_override_detected": True,
                    "policy_override_detail": "HKCU\\Policy\\UserDataDir=${OVERRIDE_ROOT}",
                }
            },
        ):
            with self.assertRaisesRegex(APIError, "BROWSER_POLICY_OVERRIDE_DETECTED"):
                self.cp.browser.verify_session_isolation(TOKENS["operator"], browser_type="edge")

        # Fail closed when browser prints DOM output WITHOUT writing Chromium state into managed data_dir
        class _FakeProc:
            returncode = 0
            stderr = ""
            stdout = '<p id="cookie">empty</p><p id="storage">redirected</p>'

        with mock.patch(
            "core.v40_browser.detect_installed_browsers",
            return_value={
                "edge": {
                    "installed": True,
                    "executable_path": str(fake_exe),
                    "policy_override_detected": False,
                    "default_dir_status": "access_denied",
                    "default_dir_access_denied": True,
                }
            },
        ), mock.patch("subprocess.run", side_effect=lambda cmd, **_kw: _FakeProc()):
            # Force DOM output check to match the first step while skipping Local State/Preferences creation
            def fake_run(cmd, **_kw):
                url = cmd[-1]
                import urllib.request

                body = urllib.request.urlopen(url).read().decode("utf-8")
                m = re.search(r'localStorage\.setItem\("jjh_probe",\s*"([^"]+)"\)', body)
                tok = m.group(1) if m else "empty"
                # Even though DOM output looks valid, managed dir has no Local State or Preferences!
                out = _FakeProc()
                out.stdout = body.replace('<p id="storage"></p>', f'<p id="storage">{tok}</p>')
                return out

            with mock.patch("subprocess.run", side_effect=fake_run):
                with self.assertRaisesRegex(RuntimeError, "BROWSER_ISOLATED_DIR_UNCONFIRMED"):
                    self.cp.browser.verify_session_isolation(TOKENS["operator"], browser_type="edge")

    # ------------------------------------------------------------------ M3 Tests
    def test_m3_claude_cage_verification_and_adapter_boundary(self):
        caps = self.cp.cage.capabilities()
        det = caps["detection"]
        self.assertEqual(det["real_execution"], "BLOCKED")
        self.assertEqual(det["provenance"]["repository_url"], "https://github.com/Lee-xeo/Claude-Cage")
        self.assertEqual(det["provenance"]["go_module"], "github.com/sylvinus/agent-vm")
        self.assertIsNone(det["provenance"]["commit_sha"])
        self.assertEqual(det["public_interface"]["protocol_version"], 1)
        self.assertTrue(det["missing_requirements"])

        # 1. Mock Cage workspace lifecycle (create -> start -> status -> stop -> cleanup)
        ws_mock = self.cp.cage.create_workspace(
            TOKENS["operator"],
            "demo",
            {"name": "Mock Cage Dev", "backend_mode": "mock_cage", "allowed_write_paths": ["output"]},
        )
        self.assertEqual(ws_mock["status"], "created")
        started = self.cp.cage.start_workspace(TOKENS["operator"], ws_mock["cage_workspace_id"])
        self.assertEqual(started["status"], "running")
        self.assertTrue(started["last_result"]["simulated"])
        self.assertFalse(started["last_result"]["process_started"])
        stopped = self.cp.cage.stop_workspace(TOKENS["operator"], ws_mock["cage_workspace_id"])
        self.assertEqual(stopped["status"], "stopped")
        cleaned = self.cp.cage.cleanup_workspace(TOKENS["operator"], ws_mock["cage_workspace_id"])
        self.assertEqual(cleaned["status"], "cleaned")

        # 2. Real Cage workspace fails closed with BLOCKED
        ws_real = self.cp.cage.create_workspace(
            TOKENS["operator"],
            "demo",
            {"name": "Real Cage Blocked", "backend_mode": "real_cage"},
        )
        self.assertEqual(ws_real["status"], "blocked")
        with self.assertRaisesRegex(APIError, "CAGE_BACKEND_BLOCKED"):
            self.cp.cage.start_workspace(TOKENS["operator"], ws_real["cage_workspace_id"])

        # 3. Browser profile with backend_mode='claude_cage' fails closed while local_chromium works
        cage_prof = self.cp.browser.create_profile(
            TOKENS["operator"],
            {"project_id": "demo", "name": "Cage Browser Profile", "browser_type": "edge", "backend_mode": "claude_cage"},
        )
        with self.assertRaisesRegex(APIError, "CAGE_BACKEND_BLOCKED"):
            self.cp.browser.launch_profile(TOKENS["operator"], cage_prof["profile_id"], headless=True)
        after_prof = self.cp.browser.get_profile(TOKENS["operator"], cage_prof["profile_id"])
        self.assertEqual(after_prof["runtime_status"], "blocked")

    def test_http_m1_m2_m3_routes_and_export(self):
        op_key, rev_key = token_urlsafe(32), token_urlsafe(32)
        server = LocalServer(0, self.platform, op_key, rev_key, platform_v24=self.gw)
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

        def req(method, path, expected_status, token=TOKENS["operator"], body=None, headers=None):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            hdrs = dict(headers or {})
            if token:
                hdrs["Authorization"] = f"Bearer {token}"
            if body is not None:
                hdrs["Content-Type"] = "application/json"
            try:
                conn.request(method, path, json.dumps(body) if body is not None else None, hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                self.assertEqual(resp.status, expected_status, raw)
                ctype = resp.getheader("Content-Type") or ""
                if "application/json" in ctype:
                    return json.loads(raw.decode("utf-8"))
                return raw.decode("utf-8")
            finally:
                conn.close()

        # 1. Create V4.0 task via HTTP
        created = req(
            "POST",
            "/v2/admin/antigravity/tasks",
            201,
            token=TOKENS["grokbot"],
            body={
                "project_id": "demo",
                "title": "HTTP M1 Closed Loop Task",
                "task_description": "Verify HTTP M1 timeline & export with secret sk-<REDACTED>",
                "requested_model": "default",
            },
            headers={"Idempotency-Key": "http-m1-task-01"},
        )
        tid = created["task_id"]

        # 2. Import previous CLI session via HTTP
        imp = req(
            "POST",
            f"/v2/admin/antigravity/tasks/{tid}/transcript/import",
            200,
            token=TOKENS["operator"],
            body={"source": "previous_cli_session"},
        )
        self.assertEqual(imp["conversation_id"], "9f236495-521b-4309-bf03-acefa2800f2e")
        self.assertEqual(imp["model_provenance"]["model_confirmation_status"], "unconfirmed")

        # 3. Query timeline & export Markdown via HTTP
        tl = req("GET", f"/v2/admin/antigravity/tasks/{tid}/timeline?event_type=permission_denied", 200)
        self.assertGreaterEqual(len(tl["timeline"]), 3)
        md = req("GET", f"/v2/admin/antigravity/tasks/{tid}/timeline/export?format=markdown", 200)
        self.assertIn("实际模型未确认", md)
        self.assertNotIn("sk-<REDACTED>", md)

        # 4. Query Browser & Cage dashboards via HTTP
        b_dash = req("GET", "/v2/admin/browser", 200)
        self.assertTrue(b_dash["enabled"])
        c_dash = req("GET", "/v2/admin/cage", 200)
        self.assertTrue(c_dash["enabled"])
        self.assertEqual(c_dash["detection"]["real_execution"], "BLOCKED")


G5_BASELINE_ROOT = Path(
    r"${USER_PROFILE}\.gemini\antigravity\scratch\jjh-builds-v40-antigravity-integration"
)
REPO_ROOT = Path(__file__).resolve().parent.parent


class V40LegacyG5MigrationTests(unittest.TestCase):
    def _http_get(self, port, path, expected_status, token=TOKENS["operator"]):
        conn = HTTPConnection("127.0.0.1", port, timeout=10)
        hdrs = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            conn.request("GET", path, None, hdrs)
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            self.assertEqual(resp.status, expected_status, raw)
            ctype = resp.getheader("Content-Type") or ""
            return json.loads(raw) if "application/json" in ctype else raw
        finally:
            conn.close()

    def _seed_g5_state(self, work_root: Path) -> dict:
        g5_state = work_root / "g5_seed_state"
        g5_sandboxes = work_root / "g5_sandboxes"
        g5_state.mkdir(parents=True, exist_ok=True)
        seed_code = """
import json, sys
from pathlib import Path
g5_root = Path(sys.argv[1])
state_dir = Path(sys.argv[2])
sandbox_base = Path(sys.argv[3])
sys.path.insert(0, str(g5_root))
from core.service import Platform
from core.v24_platform import PlatformV24
from core.v40_antigravity_adapter import AntigravityAdapter
from core.v40_antigravity_cli import inspect_installed_cli
from core.v40_control_plane import V40ControlPlane
from core import v40_schema

SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent", "chatgpt-review", "operator")
TOKENS = {s: (s.replace("-", "_") + "v40" * 14)[:40] for s in SUBJECTS}
CAND = ("antigravity_cand_" + "v40" * 10)[:40]
now = lambda: 1500.0
plat = Platform(state_dir)
try:
    gw = PlatformV24(plat, tokens={**TOKENS, "antigravity-candidate": CAND}, clock=now, timeout=30, lock_ttl=60, enable_v40=True)
    cp = V40ControlPlane(gw, sandbox_base=sandbox_base, cli_inspection=inspect_installed_cli(), candidate_token=CAND, execution_mode="MOCK_SYNTHETIC")
    gw.v40 = cp
    adapter = AntigravityAdapter(cp, candidate_token=CAND, gateway_token=TOKENS["operator"], reader_token=TOKENS["operator"], mode="synthetic_cli_harness")
    proj = gw.create_project(TOKENS["operator"], {"project_id": "legacy-g5", "name": "Legacy G5 Project", "description": "Seeded by G5 baseline"})
    sub = adapter.submit_task({"title": "G5 Calculator Task", "task_description": "Seeded in G5 0008"}, idempotency_key="g5-seed-01", submitter_token=TOKENS["grokbot"])
    tid = sub["task"]["task_id"]
    cp.approve_task(TOKENS["chatgpt-review"], tid, approved=True)
    delivery = adapter.execute_task(tid, scenario="normal")
    final = cp.accept_delivery(TOKENS["chatgpt-review"], tid, accepted=True, note="G5 accepted")
    steps = [dict(r) for r in plat.engine.store._conn.execute("SELECT step, checksum FROM v40_migration ORDER BY applied_at").fetchall()]
    ev_rows = plat.engine.store._conn.execute("SELECT evidence_id FROM v40_evidence_records WHERE attempt_id=?", (delivery["attempt_id"],)).fetchall()
    print(json.dumps({
        "project_id": proj["project_id"],
        "task_id": tid,
        "attempt_id": delivery["attempt_id"],
        "evidence_id": ev_rows[0][0],
        "final_state": final["state"],
        "g5_step_checksum": v40_schema.CHECKSUM,
        "migration_rows": steps,
    }))
finally:
    plat.close()
"""
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c", seed_code, str(G5_BASELINE_ROOT), str(g5_state), str(g5_sandboxes)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        info = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(info["g5_step_checksum"], v40_schema.CHECKSUM_0008)
        self.assertEqual(len(info["migration_rows"]), 1)
        self.assertEqual(info["migration_rows"][0]["step"], "0008")
        info["state_dir"] = g5_state
        return info

    def _run_upgrade_cli(self, *args):
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", str(REPO_ROOT / "tools" / "upgrade_v40_db.py"), *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc, json.loads(proc.stdout)

    def test_real_g5_code_creates_db_then_upgrades_to_0009_and_idempotent_reopen(self):
        if not G5_BASELINE_ROOT.is_dir():
            self.skipTest(f"Read-only G5 baseline not found at {G5_BASELINE_ROOT}")
        with TemporaryDirectory(prefix="jjh-g5-mig-") as tmp:
            work_root = Path(tmp)
            seed = self._seed_g5_state(work_root)

            # 1. Tampered copy must fail closed BEFORE any upgrade runs.
            tampered_dir = work_root / "copy_tampered"
            shutil.copytree(seed["state_dir"], tampered_dir)
            db_t = sqlite3.connect(str(tampered_dir / "v22-mock.sqlite3"))
            db_t.execute("UPDATE v40_migration SET checksum=? WHERE step='0008'", ("0" * 64,))
            db_t.commit()
            db_t.close()
            p_chk_bad, r_chk_bad = self._run_upgrade_cli("--state-dir", str(tampered_dir), "--check-only")
            self.assertNotEqual(p_chk_bad.returncode, 0)
            self.assertFalse(r_chk_bad["ok"])
            self.assertEqual(r_chk_bad["schema_status"]["error"], "V40_MIGRATION_EVIDENCE_INVALID")
            with self.assertRaisesRegex(ValueError, "V40_MIGRATION_EVIDENCE_INVALID"):
                plat_bad = Platform(tampered_dir)
                try:
                    PlatformV24(plat_bad, tokens={**TOKENS, "antigravity-candidate": CANDIDATE_TOKEN}, clock=lambda: 2000.0)
                finally:
                    _close_platform(plat_bad)
            self.assertEqual(len(list(tampered_dir.glob("v40-0009-before-*.sqlite3"))), 0)

            # 2. Control Center startup on a clean copy validates 0008 -> upgrades to 0009 cleanly.
            srv_dir = work_root / "copy_server_auto"
            shutil.copytree(seed["state_dir"], srv_dir)
            p_pre, r_pre = self._run_upgrade_cli("--state-dir", str(srv_dir), "--check-only")
            self.assertEqual(p_pre.returncode, 0, r_pre)
            self.assertTrue(r_pre["ok"])
            self.assertEqual(r_pre["schema_status"]["current_step"], "0008")
            self.assertTrue(r_pre["schema_status"]["needs_upgrade"])

            g5_tok = {s: (s.replace("-", "_") + "v40" * 14)[:40] for s in SUBJECTS}
            g5_cand = ("antigravity_cand_" + "v40" * 10)[:40]
            all_tok = {**g5_tok, "antigravity-candidate": g5_cand}
            plat = Platform(srv_dir)
            try:
                gw = PlatformV24(plat, tokens=all_tok, clock=lambda: 2500.0, timeout=20, lock_ttl=120)
                self.assertIsNotNone(gw.v40)
                srv = LocalServer(0, plat, token_urlsafe(32), token_urlsafe(32), platform_v24=gw)
                th = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
                th.start()
                try:
                    v24_page = self._http_get(srv.server_port, "/legacy", 200, token=None)
                    self.assertIn("JJH Builds", v24_page)
                    op_tok = g5_tok["operator"]
                    admin_dash = self._http_get(srv.server_port, "/v2/admin/antigravity", 200, token=op_tok)
                    self.assertIn(seed["task_id"], [t["task_id"] for t in admin_dash["v40_tasks"]])
                    projs = self._http_get(srv.server_port, "/v2/projects", 200, token=op_tok)
                    self.assertIn("legacy-g5", [p["project_id"] for p in projs])
                    tdetail = self._http_get(srv.server_port, "/v2/tasks/" + seed["task_id"], 200, token=op_tok)
                    self.assertEqual(tdetail["state"], "succeeded")
                    ev = self._http_get(srv.server_port, "/v2/admin/antigravity/evidence/" + seed["attempt_id"], 200, token=op_tok)
                    self.assertEqual(ev["evidence"]["evidence_id"], seed["evidence_id"])
                    tl = self._http_get(srv.server_port, "/v2/admin/antigravity/tasks/" + seed["task_id"] + "/timeline", 200, token=op_tok)
                    self.assertIn("attempts", tl)
                    self.assertEqual(tl["attempts"][0]["model_confirmation_status"], "unconfirmed")
                finally:
                    srv.shutdown()
                    th.join()
                    srv.server_close()
            finally:
                _close_platform(plat)

            # Reopen twice: must stay idempotent (still 3 migration rows and 1 backup per step).
            for tval in (2600.0, 2700.0):
                p_re = Platform(srv_dir)
                try:
                    gw_re = PlatformV24(p_re, tokens=all_tok, clock=lambda v=tval: v, timeout=20, lock_ttl=120)
                    self.assertEqual(gw_re.get_task(g5_tok["operator"], seed["task_id"])["state"], "succeeded")
                    self.assertEqual(
                        gw_re.v40.get_attempt_detail(g5_tok["operator"], seed["attempt_id"])["evidence"]["evidence_id"],
                        seed["evidence_id"],
                    )
                finally:
                    _close_platform(p_re)
            ro = sqlite3.connect((srv_dir / "v22-mock.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)
            try:
                mrows = ro.execute("SELECT step, checksum, backup_name FROM v40_migration ORDER BY applied_at, step").fetchall()
                self.assertEqual(
                    [(r[0], r[1]) for r in mrows],
                    [
                        ("0008", v40_schema.CHECKSUM_0008),
                        ("0009", v40_schema.CHECKSUM_0009),
                        ("0010", v40_schema.CHECKSUM_0010),
                    ],
                )
            finally:
                ro.close()
            self.assertEqual(len(list(srv_dir.glob("v40-before-*.sqlite3"))), 1)
            self.assertEqual(len(list(srv_dir.glob("v40-0009-before-*.sqlite3"))), 1)
            self.assertEqual(len(list(srv_dir.glob("v40-0010-before-*.sqlite3"))), 1)

            # Backup + Restore verification on upgraded DB
            bak_file = work_root / "upgraded_backup.sqlite3"
            bak = v24_ops.backup_database(srv_dir, bak_file)
            self.assertTrue(any(f["name"].startswith("v40-before-") for f in bak["evidence_files"]))
            self.assertTrue(any(f["name"].startswith("v40-0009-before-") for f in bak["evidence_files"]))
            self.assertTrue(any(f["name"].startswith("v40-0010-before-") for f in bak["evidence_files"]))
            rst = v24_ops.restore_database(bak_file, work_root / "restored_upgraded", source_state_dir=srv_dir)
            self.assertEqual(rst["status"], "OK")
            self.assertTrue(rst["restore_ready"])

            # 3. CLI explicit --upgrade (0008->0010) + rollback (0010->0009, upgrade 0009->0010, rollback -> 0008)
            cli_dir = work_root / "copy_cli"
            shutil.copytree(seed["state_dir"], cli_dir)
            ext_bak = work_root / "ext_pre0010.sqlite3"
            p_up, r_up = self._run_upgrade_cli("--state-dir", str(cli_dir), "--upgrade", "--external-backup-path", str(ext_bak))
            self.assertEqual(p_up.returncode, 0, r_up)
            self.assertTrue(r_up["ok"])
            self.assertEqual(r_up["ensure_result"]["status"], "upgraded")
            self.assertEqual(r_up["repeat_open_result"]["status"], "present")
            self.assertEqual(r_up["pre_counts"], {k: r_up["post_counts"][k] for k in r_up["pre_counts"]})
            self.assertTrue(ext_bak.is_file())

            # Roll back 0010 -> 0009, then re-upgrade 0009 -> 0010, then roll back cleanly to 0008
            p_rb9, r_rb9 = self._run_upgrade_cli("--state-dir", str(cli_dir), "--rollback")
            self.assertEqual(p_rb9.returncode, 0, r_rb9)
            self.assertEqual(r_rb9["schema_status"]["current_step"], "0009")
            p_reup, r_reup = self._run_upgrade_cli("--state-dir", str(cli_dir), "--upgrade")
            self.assertEqual(p_reup.returncode, 0, r_reup)
            self.assertEqual(r_reup["pre_step"], "0009")
            self.assertEqual(r_reup["schema_status"]["current_step"], "0010")

            p_rb, r_rb = self._run_upgrade_cli("--state-dir", str(cli_dir), "--rollback", "--to-step", "0008")
            self.assertEqual(p_rb.returncode, 0, r_rb)
            self.assertTrue(r_rb["ok"])
            self.assertEqual(r_rb["schema_status"]["current_step"], "0008")
            self.assertEqual(r_rb["post_counts"]["v40_evidence_records"], 1)

    def test_fresh_db_initializes_0008_then_0009_cleanly(self):
        with TemporaryDirectory(prefix="jjh-fresh-v40-") as tmp:
            fresh_dir = Path(tmp) / "fresh_state"
            all_tok = {**TOKENS, "antigravity-candidate": CANDIDATE_TOKEN}
            plat = Platform(fresh_dir)
            try:
                gw = PlatformV24(plat, tokens=all_tok, clock=lambda: 3000.0, timeout=20, lock_ttl=120, enable_v40=True)
                srv = LocalServer(0, plat, token_urlsafe(32), token_urlsafe(32), platform_v24=gw)
                th = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01})
                th.start()
                try:
                    self.assertIn("JJH Builds", self._http_get(srv.server_port, "/legacy", 200, token=None))
                    dash = self._http_get(srv.server_port, "/v2/admin/antigravity", 200)
                    self.assertTrue(dash["enabled"])
                finally:
                    srv.shutdown()
                    th.join()
                    srv.server_close()
            finally:
                _close_platform(plat)

            p_chk, r_chk = self._run_upgrade_cli("--state-dir", str(fresh_dir), "--check-only")
            self.assertEqual(p_chk.returncode, 0, r_chk)
            self.assertEqual(r_chk["schema_status"]["current_step"], "0010")
            self.assertFalse(r_chk["schema_status"]["needs_upgrade"])
            self.assertEqual(len(r_chk["schema_status"]["migration_rows"]), 3)
            # Pre-0009 and Pre-0010 backups on a fresh DB must themselves be valid committed snapshots.
            b9 = next(r["backup_name"] for r in r_chk["schema_status"]["migration_rows"] if r["step"] == "0009")
            ro9 = sqlite3.connect((fresh_dir / b9).resolve().as_uri() + "?mode=ro", uri=True)
            try:
                st9 = v40_schema.inspect_status(ro9, fresh_dir)
                self.assertTrue(st9["validation_ok"])
                self.assertEqual(st9["current_step"], "0008")
            finally:
                ro9.close()
            b10 = next(r["backup_name"] for r in r_chk["schema_status"]["migration_rows"] if r["step"] == "0010")
            ro10 = sqlite3.connect((fresh_dir / b10).resolve().as_uri() + "?mode=ro", uri=True)
            try:
                st10 = v40_schema.inspect_status(ro10, fresh_dir)
                self.assertTrue(st10["validation_ok"])
                self.assertEqual(st10["current_step"], "0009")
            finally:
                ro10.close()


if __name__ == "__main__":
    unittest.main()
