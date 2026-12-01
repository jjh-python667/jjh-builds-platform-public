"""Real desktop Edge multi-profile A/B concurrent, isolation, restart & retry E2E test.

Runs strictly against a D-drive temporary directory and real desktop Microsoft Edge
windows launched by JJHBrowserManager (never touching personal Edge profiles or
live orders like tsk_f3ffa54f04124190).
"""
import json
import os
from pathlib import Path
from secrets import token_urlsafe
import shutil
import subprocess
from tempfile import mkdtemp
from threading import Thread
import time
import unittest

from core.http_api import LocalServer
from core.service import APIError, Platform
from core.v24_platform import PlatformV24
from core.v40_browser import _close_windows_and_pids_for_profile, detect_installed_browsers


TOKENS = {
    "grokbot": "jjh_v40_grokbot_desktop_token_1234567890",
    "operator": "jjh_v40_operator_desktop_token_123456789",
    "chatgpt-review": "jjh_v40_reviewer_desktop_token_123456789",
    "codex-reviewer": "jjh_v40_codex_desktop_token_12345678901",
    "antigravity-candidate": "jjh_v40_cand_desktop_token_1234567890123",
}

CDP_HELPER = Path(__file__).resolve().parent.parent / "tools" / "jjh-browser-ab-desktop.mjs"


class RealDesktopEdgeABTests(unittest.TestCase):
    def _start_instance(self, state_dir: Path, port: int = 0):
        plat = Platform(state_dir)
        gw = PlatformV24(plat, tokens=TOKENS, timeout=30, lock_ttl=120, enable_v40=True)
        op_k, rev_k = token_urlsafe(32), token_urlsafe(32)
        srv = LocalServer(port, plat, op_k, rev_k, platform_v24=gw)
        th = Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        th.start()
        return plat, gw, srv, th

    def _run_cdp(self, subcmd: str, port_file: Path, url: str, extra: str = "") -> dict:
        cmd = ["node", str(CDP_HELPER), subcmd, str(port_file), url]
        if extra:
            cmd.append(extra)
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=45)
        if res.returncode != 0:
            self.fail(f"CDP helper failed ({subcmd}, exit={res.returncode}): stdout={res.stdout[-400:]} stderr={res.stderr[-400:]}")
        lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
        return json.loads(lines[-1])

    def test_real_desktop_ab_concurrent_isolation_restart_reopen_and_retry(self):
        browsers = detect_installed_browsers()
        if os.name != "nt" or not browsers["edge"]["installed"]:
            self.skipTest("Windows Microsoft Edge desktop required")
        if browsers["edge"]["policy_override_detected"]:
            self.skipTest("Windows GPO overrides Edge UserDataDir")

        root = Path(mkdtemp(prefix="jjh-real-ab-"))

        def _cleanup_temp_tree():
            for attempt in range(8):
                shutil.rmtree(root, ignore_errors=True)
                if not root.exists():
                    return
                time.sleep(0.25)

        self.addCleanup(_cleanup_temp_tree)
        self.assertEqual(root.drive.upper(), "D:", "Desktop browser tests must execute inside D: TEMP")
        state_dir = root / "state"
        profiles_dir = root / "profiles"

        plat1, gw1, srv1, th1 = self._start_instance(state_dir, 0)
        port = srv1.server_port
        cleaned_dirs = []

        def _cleanup_all():
            for dd in cleaned_dirs:
                _close_windows_and_pids_for_profile("edge", dd, timeout=1.5)
            try:
                srv1.shutdown()
                srv1.server_close()
                plat1.close()
            except Exception:
                pass

        self.addCleanup(_cleanup_all)
        # Ensure gw1.v40.browser uses explicit isolated D: profiles_dir
        gw1.v40.browser.profiles_root = profiles_dir.resolve()
        profiles_dir.mkdir(parents=True, exist_ok=True)

        env_url = f"http://localhost:{port}/v24/env"
        probe_url = f"http://localhost:{port}/v24/probe"

        # 1. Create profiles A and B
        prof_a = gw1.v40.browser.create_profile(
            TOKENS["operator"],
            {"project_id": "demo", "name": "Desktop实测配置A", "purpose": "并发隔离与重开持久化A", "group_name": "desktop-ab", "homepage_url": env_url},
        )
        prof_b = gw1.v40.browser.create_profile(
            TOKENS["operator"],
            {"project_id": "demo", "name": "Desktop实测配置B", "purpose": "并发对照B", "group_name": "desktop-ab", "homepage_url": env_url},
        )
        cleaned_dirs.extend([prof_a["data_dir"], prof_b["data_dir"]])
        self.assertNotEqual(prof_a["data_dir"], prof_b["data_dir"])
        self.assertTrue(str(prof_a["data_dir"]).upper().startswith("D:"))
        self.assertTrue(str(prof_b["data_dir"]).upper().startswith("D:"))

        # 2. Launch BOTH real visible Desktop Edge windows A and B simultaneously!
        la = gw1.v40.browser.launch_profile(TOKENS["operator"], prof_a["profile_id"], url=env_url, headless=False, enable_devtools=True)
        lb = gw1.v40.browser.launch_profile(TOKENS["operator"], prof_b["profile_id"], url=env_url, headless=False, enable_devtools=True)
        self.assertEqual(la["runtime_status"], "running")
        self.assertEqual(lb["runtime_status"], "running")
        self.assertNotEqual(la["last_pid"], lb["last_pid"])

        # Duplicate launch rejected & Focus API detects active window cleanly
        with self.assertRaisesRegex(APIError, "PROFILE_ALREADY_RUNNING"):
            gw1.v40.browser.launch_profile(TOKENS["operator"], prof_a["profile_id"], headless=False)
        foc = gw1.v40.browser.focus_profile(TOKENS["operator"], prof_a["profile_id"])
        self.assertTrue(foc["already_running"])
        self.assertGreaterEqual(foc["window_count"], 1)

        port_a = Path(prof_a["data_dir"]) / "DevToolsActivePort"
        port_b = Path(prof_b["data_dir"]) / "DevToolsActivePort"

        # 3. Verify /v24/env read-only diagnostics + DevTools viewport emulation inside Desktop Edge A
        env_diag = self._run_cdp("env", port_a, env_url)
        self.assertTrue(env_diag["ok"])
        self.assertIn("Edge", env_diag["baseRead"]["version"])
        self.assertTrue(env_diag["baseRead"]["timezone"])
        self.assertIn(env_diag["baseRead"]["geolocation"], ("prompt", "granted", "denied"))
        self.assertIn("390 × 844", env_diag["mobileViewportDuringEmulation"])

        # 4. Concurrent isolation test on SAME localhost origin (/v24/probe): write A, confirm B empty, write B, confirm A untouched
        val_a = "DESKTOP_A_" + token_urlsafe(6).replace("-", "A").replace("_", "B")
        val_b = "DESKTOP_B_" + token_urlsafe(6).replace("-", "C").replace("_", "D")
        wr_a = self._run_cdp("probe-write", port_a, probe_url, val_a)
        self.assertEqual(wr_a["cookie"], val_a)
        self.assertEqual(wr_a["storage"], val_a)

        rd_b_before = self._run_cdp("probe-read", port_b, probe_url)
        self.assertEqual(rd_b_before["cookie"], "empty")
        self.assertEqual(rd_b_before["storage"], "empty")

        wr_b = self._run_cdp("probe-write", port_b, probe_url, val_b)
        self.assertEqual(wr_b["cookie"], val_b)
        self.assertEqual(wr_b["storage"], val_b)

        rd_a_after_b = self._run_cdp("probe-read", port_a, probe_url)
        self.assertEqual(rd_a_after_b["cookie"], val_a)
        self.assertEqual(rd_a_after_b["storage"], val_a)

        # 5. Completely close Desktop A while Desktop B keeps running cleanly!
        closed_a = gw1.v40.browser.close_profile(TOKENS["operator"], prof_a["profile_id"])
        self.assertEqual(closed_a["runtime_status"], "closed")
        self.assertIsNone(closed_a["last_pid"])
        still_b = gw1.v40.browser.get_profile(TOKENS["operator"], prof_b["profile_id"])
        self.assertEqual(still_b["runtime_status"], "running")
        rd_b_after_close_a = self._run_cdp("probe-read", port_b, probe_url)
        self.assertEqual(rd_b_after_close_a["cookie"], val_b)
        self.assertEqual(rd_b_after_close_a["storage"], val_b)

        # 6. Platform Restart Reconciliation WHILE Desktop B is still alive!
        srv1.shutdown()
        srv1.server_close()
        th1.join(timeout=5)
        plat1.close()

        plat2, gw2, srv2, th2 = self._start_instance(state_dir, port)
        gw2.v40.browser.profiles_root = profiles_dir.resolve()
        try:
            rec = gw2.v40.browser.reconcile_runtime_statuses()
            self.assertIn(prof_b["profile_id"], rec["active_profiles"])
            b_after_restart = gw2.v40.browser.get_profile(TOKENS["operator"], prof_b["profile_id"])
            a_after_restart = gw2.v40.browser.get_profile(TOKENS["operator"], prof_a["profile_id"])
            self.assertEqual(b_after_restart["runtime_status"], "running")
            self.assertEqual(a_after_restart["runtime_status"], "closed")

            # 7. Reopen Desktop A -> Cookie & localStorage PERSISTED, AND Desktop B stays normal!
            reopen_a = gw2.v40.browser.launch_profile(
                TOKENS["operator"], prof_a["profile_id"], url=probe_url, headless=False, enable_devtools=True
            )
            self.assertEqual(reopen_a["runtime_status"], "running")
            rd_a_reopened = self._run_cdp("probe-read", port_a, probe_url)
            self.assertEqual(rd_a_reopened["cookie"], val_a)
            self.assertEqual(rd_a_reopened["storage"], val_a)
            rd_b_still = self._run_cdp("probe-read", port_b, probe_url)
            self.assertEqual(rd_b_still["cookie"], val_b)
            self.assertEqual(rd_b_still["storage"], val_b)

            # 7b. Abnormal Browser Crash (force-kill Desktop A while B keeps running) -> detected as failed + Retry recovers persisted data!
            pid_a_crash = int(reopen_a["last_pid"])
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid_a_crash)], capture_output=True, timeout=5, check=False)
            time.sleep(0.4)
            crashed_a = gw2.v40.browser.get_profile(TOKENS["operator"], prof_a["profile_id"])
            self.assertEqual(crashed_a["runtime_status"], "failed")
            self.assertIsNone(crashed_a["last_pid"])
            self.assertIn("BROWSER_PROCESS_EXITED_ABNORMALLY", str(crashed_a["last_error"]))
            still_b_on_crash = gw2.v40.browser.get_profile(TOKENS["operator"], prof_b["profile_id"])
            self.assertEqual(still_b_on_crash["runtime_status"], "running")
            rd_b_crash = self._run_cdp("probe-read", port_b, probe_url)
            self.assertEqual(rd_b_crash["cookie"], val_b)
            self.assertEqual(rd_b_crash["storage"], val_b)

            retry_after_crash_a = gw2.v40.browser.launch_profile(
                TOKENS["operator"], prof_a["profile_id"], url=probe_url, headless=False, enable_devtools=True
            )
            self.assertEqual(retry_after_crash_a["runtime_status"], "running")
            self.assertIsNone(retry_after_crash_a["last_error"])
            rd_a_recovered = self._run_cdp("probe-read", port_a, probe_url)
            self.assertEqual(rd_a_recovered["cookie"], val_a)
            self.assertEqual(rd_a_recovered["storage"], val_a)

            # 7c. Crash while Platform restarts: kill A externally, immediately bounce server, reconcile must unstick A & keep B running
            pid_a_crash2 = int(retry_after_crash_a["last_pid"])
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid_a_crash2)], capture_output=True, timeout=5, check=False)
            time.sleep(0.3)
        finally:
            srv2.shutdown()
            srv2.server_close()
            th2.join(timeout=5)
            plat2.close()

        plat3, gw3, srv3, th3 = self._start_instance(state_dir, port)
        gw3.v40.browser.profiles_root = profiles_dir.resolve()
        try:
            # PlatformV24.__init__ runs recover() -> reconcile_runtime_statuses() automatically on restart
            a_reconciled = gw3.v40.browser.get_profile(TOKENS["operator"], prof_a["profile_id"])
            b_reconciled = gw3.v40.browser.get_profile(TOKENS["operator"], prof_b["profile_id"])
            self.assertEqual(a_reconciled["runtime_status"], "closed")
            self.assertIsNone(a_reconciled["last_pid"])
            self.assertEqual(b_reconciled["runtime_status"], "running")
            rec3 = gw3.v40.browser.reconcile_runtime_statuses()
            self.assertIn(prof_b["profile_id"], rec3["active_profiles"])
            reconcile_events = [e for e in gw3.admin_audit(TOKENS["operator"], limit=30) if e.get("type") == "v40.browser_runtime_reconciled"]
            self.assertTrue(any((ev.get("payload") or {}).get("profile_id") == prof_a["profile_id"] for ev in reconcile_events))

            # Re-open A cleanly after crash+platform restart, then close BOTH A and B
            reopen_a3 = gw3.v40.browser.launch_profile(
                TOKENS["operator"], prof_a["profile_id"], url=probe_url, headless=False, enable_devtools=True
            )
            self.assertEqual(reopen_a3["runtime_status"], "running")
            rd_a3 = self._run_cdp("probe-read", port_a, probe_url)
            self.assertEqual(rd_a3["cookie"], val_a)
            c_a2 = gw3.v40.browser.close_profile(TOKENS["operator"], prof_a["profile_id"])
            c_b2 = gw3.v40.browser.close_profile(TOKENS["operator"], prof_b["profile_id"])
            self.assertEqual(c_a2["runtime_status"], "closed")
            self.assertEqual(c_b2["runtime_status"], "closed")

            # 8. Launch failure + reason recorded + Retry succeeds cleanly
            prof_c = gw3.v40.browser.create_profile(
                TOKENS["operator"],
                {"project_id": "demo", "name": "Desktop故障重试C", "purpose": "验证失败诊断与重试", "group_name": "desktop-ab"},
            )
            cleaned_dirs.append(prof_c["data_dir"])
            pjson = profiles_dir / prof_c["profile_id"] / "profile.json"
            orig_json = pjson.read_text(encoding="utf-8")
            pjson.write_text("{bad json", encoding="utf-8")
            with self.assertRaisesRegex(APIError, "PROFILE_JSON_CORRUPTED"):
                gw3.v40.browser.launch_profile(TOKENS["operator"], prof_c["profile_id"], headless=True)
            failed_c = gw3.v40.browser.get_profile(TOKENS["operator"], prof_c["profile_id"])
            self.assertEqual(failed_c["runtime_status"], "failed")
            self.assertIn("PROFILE_JSON_CORRUPTED", failed_c["last_error"])

            # Repair profile.json and retry -> opens & closes cleanly
            pjson.write_text(orig_json, encoding="utf-8")
            retry_c = gw3.v40.browser.launch_profile(TOKENS["operator"], prof_c["profile_id"], headless=False)
            self.assertEqual(retry_c["runtime_status"], "running")
            self.assertIsNone(retry_c["last_error"])
            closed_c = gw3.v40.browser.close_profile(TOKENS["operator"], prof_c["profile_id"])
            self.assertEqual(closed_c["runtime_status"], "closed")
        finally:
            srv3.shutdown()
            srv3.server_close()
            th3.join(timeout=5)
            plat3.close()


if __name__ == "__main__":
    unittest.main()
