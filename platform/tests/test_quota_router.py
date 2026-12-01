"""Comprehensive unit, HTTP API, CLI wrapper, and UI tests for Quota Router.

All tests run strictly in temporary isolated directories and loopback ephemeral
ports (port 0), never touching ${PRIVATE_ROOT} or any live port 18767 process.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from secrets import token_urlsafe
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

from core.http_api import LocalServer
from core.quota_router import (
    ALL_SLOT_IDS,
    CODEX_HOMES,
    DEFAULT_QUOTA_RUNTIME_DIR,
    REPO_ROOT,
    QuotaRouter,
    QuotaStage,
    parse_quota_output,
    select_best_slot,
)
from core.service import Platform
from core.v24_platform import PlatformV24


SUBJECTS = (
    "grokbot",
    "codex",
    "deepseek",
    "claude-cage",
    "mock-agent",
    "chatgpt-review",
    "operator",
    "antigravity-candidate",
)


class ManualClock:
    def __init__(self, initial: datetime | None = None):
        self.current = initial or datetime(2026, 11, 26, 10, 0, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.current

    def advance(self, seconds: float) -> datetime:
        self.current = self.current + timedelta(seconds=seconds)
        return self.current


def make_router(*, runtime_dir, **kwargs):
    kwargs.setdefault("codex_session_dirs", {})
    kwargs.setdefault("antigravity_home", Path(runtime_dir) / "fixture-home")
    if "clock" in kwargs:
        kwargs.setdefault("probe_clock", lambda: kwargs["clock"]().timestamp())
    return QuotaRouter(runtime_dir=runtime_dir, **kwargs)


class QuotaStateAndSafetyTests(unittest.TestCase):
    def test_default_constant_points_to_private_runtime_without_touching_disk(self):
        self.assertEqual(DEFAULT_QUOTA_RUNTIME_DIR, Path(r"${RUNTIME_ROOT}"))

    def test_rejects_git_repo_traversal_and_reparse_points(self):
        with self.assertRaisesRegex(ValueError, "Git repository"):
            make_router(runtime_dir=REPO_ROOT / "runtime")

        with TemporaryDirectory() as tmp:
            fake_repo = Path(tmp) / "nested_repo"
            (fake_repo / ".git").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "Git repository"):
                make_router(runtime_dir=fake_repo / "state")

            with self.assertRaisesRegex(ValueError, "traversal"):
                make_router(runtime_dir=Path(tmp) / "a" / ".." / "b")

            reparse_dir = Path(tmp) / "reparse_runtime"
            orig_lstat = Path.lstat

            def fake_lstat(path_obj: Path):
                if path_obj == reparse_dir:
                    return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
                return orig_lstat(path_obj)

            with patch.object(Path, "lstat", fake_lstat):
                with self.assertRaisesRegex(ValueError, "links and reparse points"):
                    make_router(runtime_dir=reparse_dir)

    def test_initializes_six_slots_persists_atomically_and_redacts_secrets(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            rt_dir = Path(tmp) / "runtime"
            router = make_router(runtime_dir=rt_dir, clock=clock)
            snap = router.status()

            self.assertTrue((rt_dir / "quota_state.json").is_file())
            self.assertEqual(tuple(snap["slots"].keys()), ALL_SLOT_IDS)
            self.assertEqual(len(snap["groups"]["host_codex"]), 2)
            self.assertEqual(len(snap["groups"]["host_antigravity"]), 1)
            self.assertEqual(len(snap["groups"]["vm_antigravity"]), 3)
            self.assertEqual(snap["slots"]["codex_1"]["codex_home"], CODEX_HOMES["codex_1"])
            self.assertEqual(snap["slots"]["codex_2"]["codex_home"], CODEX_HOMES["codex_2"])
            self.assertEqual(snap["pools"]["codex"]["usable_remaining_pct_sum"], 0.0)
            self.assertEqual(snap["pools"]["antigravity"]["usable_remaining_pct_sum"], 0.0)

            # Attempt to inject credentials in reason text — must be redacted on disk & API
            secret_reason = (
                "hit limit Bearer <REDACTED> "
                "socks5://user1:PASS_999@10.0.0.2:1080 password=MY_PW sk-<REDACTED>"
            )
            router.report("codex_1", remaining_pct=55.0, reason=secret_reason)
            raw_disk = (rt_dir / "quota_state.json").read_text(encoding="utf-8")
            for forbidden in ("SUPER_SECRET_123456", "PASS_999", "MY_PW", "sk-<REDACTED>"):
                self.assertNotIn(forbidden, raw_disk)

            # Reload in a second instance and verify durability
            reloaded = make_router(runtime_dir=rt_dir, clock=clock).status()
            self.assertEqual(reloaded["slots"]["codex_1"]["remaining_pct"], 55.0)

            # Corrupt quota_state.json and verify graceful self-healing
            (rt_dir / "quota_state.json").write_text("{corrupt-json", encoding="utf-8")
            healed = make_router(runtime_dir=rt_dir, clock=clock).status()
            self.assertIsNone(healed["slots"]["codex_1"]["remaining_pct"])


class VMQuotaReadOnlyAggregationTests(unittest.TestCase):
    def test_reads_vm_fleet_out_quota_json_readonly_and_respects_manual_override(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            rt_dir = base / "runtime"
            vm_bus = base / "vm_bus"
            vm1_out = vm_bus / "vm_1" / "out"
            vm2_out = vm_bus / "vm_2" / "fleet_out"
            vm3_explicit = base / "custom_vm3_out"
            vm1_out.mkdir(parents=True)
            vm2_out.mkdir(parents=True)
            vm3_explicit.mkdir(parents=True)

            reset_vm2 = (clock() + timedelta(hours=2)).isoformat()
            (vm1_out / "quota.json").write_text(
                json.dumps({
                    "stage": "PRODUCTION",
                    "remaining_pct": 72.5,
                    "updated_at": clock().isoformat(),
                    "reason": "guest_heartbeat",
                }),
                encoding="utf-8",
            )
            (vm2_out / "quota.json").write_text(
                json.dumps({
                    "stage": "COOLDOWN",
                    "remaining_percent": 0,
                    "reset_at": reset_vm2,
                    "updated_at": clock().isoformat(),
                }),
                encoding="utf-8",
            )
            (vm3_explicit / "quota.json").write_text(
                json.dumps({
                    "lifecycle_stage": "WARMING",
                    "quota_pct": 88,
                    "updated_at": clock().isoformat(),
                }),
                encoding="utf-8",
            )

            router = make_router(
                runtime_dir=rt_dir,
                vm_bus_root=vm_bus,
                vm_out_dirs={"vm_3": vm3_explicit},
                clock=clock,
            )
            snap = router.status()
            self.assertEqual(snap["slots"]["vm_1"]["stage"], "READY")
            self.assertEqual(snap["slots"]["vm_1"]["remaining_pct"], 72.5)
            self.assertEqual(snap["slots"]["vm_1"]["source"], "fleet_out/quota.json")
            self.assertEqual(snap["slots"]["vm_2"]["stage"], "COOLDOWN")
            self.assertEqual(snap["slots"]["vm_2"]["reset_in_seconds"], 7200)
            self.assertEqual(snap["slots"]["vm_3"]["stage"], "WARMING")
            self.assertEqual(snap["slots"]["vm_3"]["remaining_pct"], 88.0)

            # Verify strict read-only boundary: no extra files written in VM out shares
            self.assertEqual([p.name for p in vm1_out.iterdir()], ["quota.json"])
            self.assertEqual([p.name for p in vm2_out.iterdir()], ["quota.json"])
            self.assertEqual([p.name for p in vm3_explicit.iterdir()], ["quota.json"])

            # Operator manually marks vm_1 COOLDOWN; unchanged quota.json must NOT clobber it
            clock.advance(10)
            router.report("vm_1", stage="COOLDOWN", cooldown_seconds=600, manual=True, reason="manual_pause")
            snap_after_manual = router.status()
            self.assertEqual(snap_after_manual["slots"]["vm_1"]["stage"], "COOLDOWN")

            # VM writes a brand-new quota.json with newer updated_at -> updates telemetry
            clock.advance(30)
            (vm1_out / "quota.json").write_text(
                json.dumps({
                    "stage": "READY",
                    "remaining_pct": 64.0,
                    "updated_at": clock().isoformat(),
                }),
                encoding="utf-8",
            )
            snap_after_vm_update = router.status()
            self.assertEqual(snap_after_vm_update["slots"]["vm_1"]["stage"], "READY")
            self.assertEqual(snap_after_vm_update["slots"]["vm_1"]["remaining_pct"], 64.0)


class LocalQuotaProbeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.clock = ManualClock()
        self.homes = {sid: self.root / sid / "sessions" for sid in CODEX_HOMES}
        self.router = make_router(runtime_dir=self.root / "runtime", clock=self.clock,
                                  codex_session_dirs=self.homes, vm_bus_root=self.root / "bus",
                                  antigravity_home=self.root)

    def append_event(self, sid, seconds, limits, *, file="session.jsonl", complete=True):
        path = self.homes[sid] / "2026" / "11" / "26" / file
        path.parent.mkdir(parents=True, exist_ok=True)
        observed = self.clock() + timedelta(seconds=seconds)
        event = {"timestamp": observed.isoformat(), "type": "event_msg",
                 "payload": {"type": "token_count", "rate_limits": limits, "opaque": "SYNTHETIC_SESSION_MARKER"}}
        with path.open("ab") as handle:
            handle.write((json.dumps(event) + ("\n" if complete else "")).encode())
        return path

    def test_codex_tail_windows_slot_isolation_and_five_second_throttle(self):
        short_reset = int((self.clock() + timedelta(seconds=90)).timestamp())
        week_reset = int((self.clock() + timedelta(days=3)).timestamp())
        self.append_event("codex_1", -2, {
            "primary": {"used_percent": 25, "window_minutes": 300, "resets_at": short_reset},
            "secondary": {"used_percent": 40, "window_minutes": 10080, "resets_at": week_reset},
        })
        self.append_event("codex_1", -1, {"limit_id": "another_bucket", "primary": {"used_percent": 100}})
        partial = self.append_event("codex_1", 0, {"primary": {"used_percent": 92, "window_minutes": 300}},
                                    file="latest.jsonl", complete=False)
        initial = self.router.status()
        one, two = (initial["slots"][sid] for sid in CODEX_HOMES)
        self.assertEqual(one["remaining_pct"], 60)
        self.assertEqual(one["quota_windows"]["5h"]["remaining_pct"], 75)
        self.assertEqual(one["reset_epoch"], short_reset)
        self.assertIsNone(two["remaining_pct"])
        with partial.open("ab") as handle:
            handle.write(b"\n")
        self.clock.advance(1)
        self.append_event("codex_2", 0, {"primary": {"window_minutes": 10080, "remaining_pct": 52}})
        self.clock.advance(3)
        self.assertEqual(self.router.status()["slots"]["codex_1"]["remaining_pct"], 60)
        self.clock.advance(1)
        snap = self.router.status()
        self.assertEqual(snap["slots"]["codex_1"]["remaining_pct"], 8)
        self.assertEqual(snap["slots"]["codex_2"]["quota_windows"]["weekly"]["remaining_pct"], 52)
        self.assertNotIn("SYNTHETIC_SESSION_MARKER", self.router.state_path.read_text(encoding="utf-8"))

    def test_codex_old_events_cannot_replace_reports_or_relock_expired_windows(self):
        reset = int((self.clock() + timedelta(seconds=30)).timestamp())
        self.append_event("codex_1", -1, {
            "primary": {"window_minutes": 300, "used_percent": 100, "resets_at": reset},
            "secondary": {"window_minutes": 10080, "used_percent": 70,
                          "resets_at": (self.clock() + timedelta(days=1)).isoformat()},
        })
        self.append_event("codex_2", -86400, {"primary": {"used_percent": 99, "window_minutes": 300}})
        self.assertEqual(self.router.status()["slots"]["codex_1"]["stage"], "COOLDOWN")
        self.clock.advance(31)
        snap = self.router.status()
        self.assertEqual(snap["slots"]["codex_1"]["stage"], "READY")
        self.assertEqual(snap["slots"]["codex_1"]["remaining_pct"], 30)
        self.assertIsNone(snap["slots"]["codex_2"]["remaining_pct"])
        self.router.report("codex_1", remaining_pct=55)
        self.append_event("codex_1", -5, {"primary": {"used_percent": 100, "window_minutes": 300,
                                                       "resets_at": reset + 3600}}, file="replayed.jsonl")
        self.clock.advance(5)
        self.assertEqual(self.router.status()["slots"]["codex_1"]["remaining_pct"], 55)
        self.assertEqual(self.router.status()["slots"]["codex_1"]["stage"], "READY")

    def test_antigravity_allowlisted_cache_and_timed_log_with_read_only_vm_fallback(self):
        root = self.root / ".gemini" / "antigravity"
        log = root / "logs" / "quota.log"
        out = self.root / "bus" / "vm_3" / "out"
        log.parent.mkdir(parents=True)
        out.mkdir(parents=True)
        observed = self.clock().isoformat()
        reset = (self.clock() + timedelta(minutes=7)).isoformat()
        (root / "quota_cache.json").write_text(json.dumps({"updated_at": observed, "quotaInfo": {
            "remainingFraction": .425, "resetTime": reset,
        }, "token": "SYNTHETIC_PRIVATE_MARKER"}), encoding="utf-8")
        guest = out / "reported_status.json"
        guest.write_text(json.dumps({"lifecycle_stage": "WARMING", "heartbeat_at": observed,
                                     "quota": {"remaining_pct": 66, "reset_at": reset},
                                     "last_error": "SYNTHETIC_PRIVATE_MARKER"}), encoding="utf-8")
        original_guest = guest.read_bytes()
        snapshot = self.router.status()
        self.assertEqual(snapshot["slots"]["antigravity_host"]["remaining_pct"], 42.5)
        self.assertEqual(snapshot["slots"]["vm_3"]["stage"], "WARMING")
        self.assertEqual(snapshot["slots"]["vm_3"]["remaining_pct"], 66)
        self.assertIsNone(snapshot["slots"]["vm_1"]["remaining_pct"])
        self.clock.advance(5)
        observed = self.clock().isoformat()
        log.write_text(f"{observed} RESOURCE_EXHAUSTED retry after 1m SYNTHETIC_PRIVATE_MARKER\n", encoding="utf-8")
        self.router.report("vm_3", recover_now=True, manual=True)
        guest.write_text(json.dumps({"lifecycle_stage": "WARMING", "heartbeat_at": observed}), encoding="utf-8")
        snapshot = self.router.status()
        self.assertEqual(snapshot["slots"]["antigravity_host"]["stage"], "COOLDOWN")
        self.assertEqual(snapshot["slots"]["antigravity_host"]["reset_in_seconds"], 60)
        self.assertIsNone(snapshot["slots"]["antigravity_host"]["remaining_pct"])
        self.assertEqual(snapshot["slots"]["vm_3"]["stage"], "READY")
        self.assertNotEqual(guest.read_bytes(), original_guest)
        self.assertEqual(list(out.iterdir()), [guest])
        self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", json.dumps(snapshot))
        self.clock.advance(62)
        self.router.report("antigravity_host", remaining_pct=81, reason="fixture")
        self.clock.advance(5)
        self.assertEqual(self.router.status()["slots"]["antigravity_host"]["remaining_pct"], 81)

    def test_missing_antigravity_sources_and_expired_environment_fall_back(self):
        with patch.dict(os.environ, {"ANTIGRAVITY_QUOTA_REMAINING_PCT": "39.5",
                                     "ANTIGRAVITY_QUOTA_RESET_AT": (self.clock() + timedelta(seconds=10)).isoformat()}):
            self.assertEqual(self.router.status()["slots"]["antigravity_host"]["remaining_pct"], 39.5)
            self.clock.advance(11)
            host = self.router.status()["slots"]["antigravity_host"]
            self.assertIsNone(host["remaining_pct"])
            self.assertIsNone(host["reset_at"])
            self.assertEqual(host["stage"], "READY")
        self.assertFalse((self.root / "bus").exists())


class QuotaRoutingAndFailoverTests(unittest.TestCase):
    def test_select_best_slot_skips_unavailable_and_prefers_higher_quota(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            router = make_router(runtime_dir=Path(tmp) / "rt", clock=clock)
            router.report("codex_1", remaining_pct=42.0)
            router.report("codex_2", remaining_pct=91.5)

            best_codex = router.select_best_slot("codex")
            self.assertIsNotNone(best_codex)
            self.assertEqual(best_codex["slot_id"], "codex_2")
            self.assertEqual(best_codex["codex_home"], CODEX_HOMES["codex_2"])

            # Module-level convenience function
            with (patch.object(QuotaRouter, "sync_codex_local_sessions", return_value=False),
                  patch.object(QuotaRouter, "sync_antigravity_quotas", return_value=False)):
                best_fn = select_best_slot("codex", runtime_dir=Path(tmp) / "rt")
            self.assertEqual(best_fn["slot_id"], "codex_2")

            # Antigravity pool: skip WARMING, COOLDOWN, OFFLINE
            router.report("antigravity_host", stage="OFFLINE", remaining_pct=99.0)
            router.report("vm_1", stage="WARMING", remaining_pct=95.0)
            router.report("vm_2", stage="COOLDOWN", cooldown_seconds=1200, remaining_pct=80.0)
            router.report("vm_3", stage="READY", remaining_pct=61.0)

            best_agy = router.select_best_slot("antigravity")
            self.assertIsNotNone(best_agy)
            self.assertEqual(best_agy["slot_id"], "vm_3")

            best_vm = router.select_best_slot("vm_antigravity")
            self.assertEqual(best_vm["slot_id"], "vm_3")
            self.assertIsNone(router.select_best_slot("host_antigravity"))

    def test_expiring_5h_window_harvest_priority_strategy(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            router = make_router(runtime_dir=Path(tmp) / "rt", clock=clock)
            # codex_1 has 38% left and its 5h window resets in 20 minutes (within 45m horizon)
            # codex_2 is sitting idle at 90% with no active window timer
            router.report(
                "codex_1",
                stage="READY",
                remaining_pct=38.0,
                reset_at=(clock() + timedelta(minutes=20)).isoformat(),
            )
            router.report("codex_2", stage="READY", remaining_pct=90.0, reset_at=None)

            hybrid_pick = router.select_best_slot("codex", strategy="hybrid")
            self.assertEqual(hybrid_pick["slot_id"], "codex_1")
            self.assertEqual(hybrid_pick["selection_reason"], "EXPIRING_WINDOW_PRIORITY")

            pure_pct_pick = router.select_best_slot("codex", strategy="highest_remaining")
            self.assertEqual(pure_pct_pick["slot_id"], "codex_2")
            self.assertEqual(pure_pct_pick["selection_reason"], "HIGHEST_REMAINING")

            # Once the 20-minute window passes, codex_1 refreshes to 100% READY automatically
            clock.advance(20 * 60 + 1)
            snap = router.status()
            self.assertIsNone(snap["slots"]["codex_1"]["remaining_pct"])
            self.assertIsNone(snap["slots"]["codex_1"]["reset_at"])

    def test_rate_limit_failover_and_countdown_zero_auto_return_to_pool(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            router = make_router(runtime_dir=Path(tmp) / "rt", clock=clock)
            router.report("codex_1", remaining_pct=85.0)
            router.report("codex_2", remaining_pct=60.0)

            first = router.select_best_slot("codex", record_activation=True)
            self.assertEqual(first["slot_id"], "codex_1")

            # codex_1 hits rate limit -> instant failover to codex_2 with 300s cooldown
            switched = router.failover("codex_1", cooldown_seconds=300, remaining_pct=0.0, reason="HTTP_429")
            self.assertEqual(switched["status"], "SWITCHED")
            self.assertEqual(switched["from_slot"], "codex_1")
            self.assertEqual(switched["selected_slot"]["slot_id"], "codex_2")

            # At t+299s, codex_1 still has 1s remaining in COOLDOWN
            clock.advance(299)
            mid_status = router.status()
            self.assertEqual(mid_status["slots"]["codex_1"]["stage"], "COOLDOWN")
            self.assertEqual(mid_status["slots"]["codex_1"]["reset_in_seconds"], 1)
            self.assertEqual(router.select_best_slot("codex")["slot_id"], "codex_2")

            # At t+300s (countdown == 0), codex_1 automatically recovers to READY (100%)
            clock.advance(1)
            recovered_pick = router.select_best_slot("codex")
            self.assertEqual(recovered_pick["slot_id"], "codex_1")
            self.assertIsNone(recovered_pick["remaining_pct"])
            after_status = router.status()
            self.assertEqual(after_status["slots"]["codex_1"]["stage"], "READY")
            self.assertIsNone(after_status["slots"]["codex_1"]["reset_at"])
            event_types = [item["event_type"] for item in after_status["history"]]
            self.assertIn("FAILOVER", event_types)
            self.assertIn("AUTO_RECOVERED", event_types)

    def test_consecutive_error_backoff_and_exhausted_pool(self):
        clock = ManualClock()
        with TemporaryDirectory() as tmp:
            router = make_router(
                runtime_dir=Path(tmp) / "rt",
                clock=clock,
                base_backoff_seconds=30,
                max_backoff_seconds=300,
            )
            router.report("codex_1", remaining_pct=80.0)
            router.report("codex_2", remaining_pct=75.0)

            # 1st transient error on codex_1 penalizes score (-15 -> 65 < 75), preferring codex_2
            r1 = router.report("codex_1", error=True, reason="timeout")
            self.assertEqual(r1["slot"]["stage"], "READY")
            self.assertEqual(r1["slot"]["consecutive_errors"], 1)
            self.assertEqual(router.select_best_slot("codex")["slot_id"], "codex_2")

            # 2nd consecutive error enters exponential backoff COOLDOWN (30s) while keeping 80% quota
            r2 = router.report("codex_1", error=True, reason="timeout_again")
            self.assertEqual(r2["slot"]["stage"], "COOLDOWN")
            self.assertEqual(r2["slot"]["backoff_seconds"], 30)
            self.assertEqual(r2["failover"]["to_slot"], "codex_2")

            # Exhaust codex_2 as well -> pool gracefully reports None / EXHAUSTED
            exhaust = router.failover("codex_2", cooldown_seconds=120, remaining_pct=0.0)
            self.assertEqual(exhaust["status"], "EXHAUSTED")
            self.assertIsNone(exhaust["selected_slot"])
            self.assertIsNone(router.select_best_slot("codex"))

            # After 30s, codex_1's short backoff expires and returns to READY with its 80% intact!
            clock.advance(31)
            back = router.select_best_slot("codex")
            self.assertIsNotNone(back)
            self.assertEqual(back["slot_id"], "codex_1")
            self.assertEqual(back["remaining_pct"], 80.0)


class CodexAutoCliWrapperTests(unittest.TestCase):
    def test_parse_quota_output_extracts_limits_and_reset_hints(self):
        now = datetime(2026, 11, 26, 12, 0, 0, tzinfo=timezone.utc)
        rel = parse_quota_output("Error: You've hit your usage limit. Try again in 2h 15m 10s.", now=now)
        self.assertTrue(rel["rate_limited"])
        self.assertEqual(rel["remaining_pct"], 0.0)
        self.assertEqual(rel["reset_at"], (now + timedelta(hours=2, minutes=15, seconds=10)).isoformat())

        iso_str = "2026-11-26T16:30:00+00:00"
        iso_parsed = parse_quota_output(f"429 Too Many Requests; resets_at={iso_str}", now=now)
        self.assertTrue(iso_parsed["rate_limited"])
        self.assertEqual(iso_parsed["reset_at"], iso_str)

        ok_pct = parse_quota_output("Session complete. Remaining quota: 47.5%", now=now)
        self.assertFalse(ok_pct["rate_limited"])
        self.assertEqual(ok_pct["remaining_pct"], 47.5)

    def test_powershell_codex_auto_syntax_selection_failover_and_repo_guard(self):
        ps_exe = Path(os.environ.get("SystemRoot", r"${WINDIR}")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script_path = REPO_ROOT / "tools" / "codex_auto.ps1"
        self.assertTrue(script_path.is_file())

        # 1. AST parse validation
        ast_cmd = (
            "$t=$null; $e=$null; "
            f"[void][System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$t, [ref]$e); "
            "if ($e.Count -gt 0) { exit 1 }"
        )
        ast_res = subprocess.run(
            [str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", ast_cmd],
            capture_output=True, text=True, timeout=15, check=False,
        )
        self.assertEqual(ast_res.returncode, 0, ast_res.stderr)

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            rt_dir = base / "runtime"
            home_1 = base / "dot_codex_1"
            home_2 = base / "dot_codex_2"
            home_1.mkdir()
            home_2.mkdir()

            # Seed state: codex_1 is READY (90%), codex_2 is READY (75%)
            router = make_router(runtime_dir=rt_dir)
            router.report("codex_1", remaining_pct=90.0)
            router.report("codex_2", remaining_pct=75.0)

            # 2. -SelectOnly -Json picks codex_1 initially
            sel_proc = subprocess.run(
                [
                    str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-File", str(script_path),
                    "-RuntimeDir", str(rt_dir),
                    "-Codex1Home", str(home_1),
                    "-Codex2Home", str(home_2),
                    "-SelectOnly", "-Json",
                ],
                capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(sel_proc.returncode, 0, sel_proc.stderr)
            sel_json = json.loads(sel_proc.stdout.strip())
            self.assertEqual(sel_json["slot_id"], "codex_1")
            self.assertEqual(sel_json["codex_home"], str(home_1))

            # 3. Mock Codex CLI: rate-limits on home_1 ("Try again in 1h 30m"), succeeds on home_2
            mock_codex = base / "mock_codex.ps1"
            mock_codex.write_text(
                f"if ($env:CODEX_HOME -eq '{home_1}') {{\n"
                "  Write-Output \"You've hit your usage limit. Try again in 1h 30m.\"\n"
                "  exit 1\n"
                "}\n"
                "Write-Output \"USED_HOME=$env:CODEX_HOME ARGS=$($args -join ',')\"\n"
                "Write-Output \"Remaining quota: 68%\"\n"
                "exit 0\n",
                encoding="utf-8",
            )

            run_proc = subprocess.run(
                [
                    str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-File", str(script_path),
                    "-RuntimeDir", str(rt_dir),
                    "-Codex1Home", str(home_1),
                    "-Codex2Home", str(home_2),
                    "-CodexExecutable", str(mock_codex),
                    "exec", "hello",
                ],
                capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(run_proc.returncode, 0, run_proc.stderr)
            self.assertIn(f"USED_HOME={home_2} ARGS=exec,hello", run_proc.stdout)

            # Verify quota_state.json was updated: codex_1 in COOLDOWN (~5400s), codex_2 updated to 68%
            after = make_router(runtime_dir=rt_dir).status()
            self.assertEqual(after["slots"]["codex_1"]["stage"], "COOLDOWN")
            self.assertTrue(5000 <= after["slots"]["codex_1"]["reset_in_seconds"] <= 5500)
            self.assertEqual(after["slots"]["codex_2"]["stage"], "READY")
            self.assertEqual(after["slots"]["codex_2"]["remaining_pct"], 68.0)
            self.assertEqual(after["active_slots"]["codex"], "codex_2")

            # 4. Rejects RuntimeDir inside the Git repository
            bad_proc = subprocess.run(
                [
                    str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-File", str(script_path),
                    "-RuntimeDir", str(REPO_ROOT / "forbidden_rt"),
                    "-SelectOnly",
                ],
                capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertNotEqual(bad_proc.returncode, 0)


class QuotaHTTPAndConsoleUITests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        platform = Platform(self.root / "state")
        self.addCleanup(platform.close)
        self.operator_key, self.reviewer_key = token_urlsafe(32), token_urlsafe(32)
        self.tokens = {
            subject: (subject.replace("-", "_") + "z" * 40)[:40]
            for subject in SUBJECTS
        }
        self.gateway = PlatformV24(platform, tokens=self.tokens, enable_v40=True)
        self.clock = ManualClock()
        self.quota_router = make_router(
            runtime_dir=self.root / "quota_runtime",
            vm_bus_root=self.root / "vm_bus",
            clock=self.clock,
        )
        self.server = LocalServer(
            0,
            platform,
            self.operator_key,
            self.reviewer_key,
            platform_v24=self.gateway,
            quota_router=self.quota_router,
        )
        from core.local_vm import LocalVMs

        self.server.local_vms = LocalVMs(self.root / "state")
        from core.dispatch_phase2 import Dispatch

        self.server.phase2_dispatch = Dispatch(self.root, projects=self.root / "projects", secrets=self.root / "secrets")
        self.addCleanup(self.server.server_close)
        thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def request(self, method: str, path: str, expected_status: int, *, token: str | None = None, data=None, extra_headers=None):
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        headers = {}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        if data is not None:
            headers["Content-Type"] = "application/json"
        if extra_headers:
            headers.update(extra_headers)
        try:
            body = json.dumps(data) if data is not None else None
            conn.request(method, path, body, headers)
            resp = conn.getresponse()
            raw = resp.read()
            self.assertEqual(resp.status, expected_status, raw)
            return json.loads(raw) if raw else {}
        finally:
            conn.close()

    def test_http_quota_endpoints_auth_csrf_report_select_and_failover(self):
        # Unauthenticated -> 401
        self.request("GET", "/api/quota/status", 401, token=None)
        # Spoofed Host -> 400
        self.request(
            "GET", "/api/quota/status", 400,
            token=self.tokens["operator"],
            extra_headers={"Host": "evil.example:18767"},
        )
        # Cross-origin POST -> 403
        self.request(
            "POST", "/api/quota/report", 403,
            token=self.tokens["operator"],
            data={"slot_id": "codex_1", "remaining_pct": 50},
            extra_headers={"Origin": "http://evil.example"},
        )
        # Non-operator cannot forge manual override / recover_now -> 403
        self.request(
            "POST", "/api/quota/report", 403,
            token=self.tokens["codex"],
            data={"slot_id": "codex_1", "recover_now": True},
        )
        self.request(
            "GET", "/api/quota/status", 403,
            token=self.tokens["mock-agent"],
        )

        # Reviewer can read status
        initial = self.request("GET", "/api/quota/status", 200, token=self.tokens["chatgpt-review"])
        self.assertEqual(len(initial["items"]), 6)

        # Codex worker can report CLI output rate-limit -> triggers auto-failover to codex_2
        rep = self.request(
            "POST", "/api/quota/report", 200,
            token=self.tokens["codex"],
            data={
                "slot_id": "codex_1",
                "output_text": "You've hit your usage limit. Try again in 45m.",
                "exit_code": 1,
            },
        )
        self.assertEqual(rep["slot"]["stage"], "COOLDOWN")
        self.assertEqual(rep["failover"]["to_slot"], "codex_2")

        # Select endpoint confirms codex_2
        sel = self.request(
            "POST", "/api/quota/select", 200,
            token=self.tokens["operator"],
            data={"slot_type": "codex", "record_activation": True},
        )
        self.assertTrue(sel["available"])
        self.assertEqual(sel["selected_slot"]["slot_id"], "codex_2")

        # Operator immediate recovery restores codex_1 to READY (100%)
        rec = self.request(
            "POST", "/api/quota/report", 200,
            token=self.tokens["operator"],
            data={"slot_id": "codex_1", "recover_now": True, "manual": True},
        )
        self.assertEqual(rec["slot"]["stage"], "READY")
        self.assertIsNone(rec["slot"]["remaining_pct"])

        # Explicit failover endpoint on antigravity pool
        self.quota_router.report("vm_1", stage="READY")
        fo = self.request(
            "POST", "/api/quota/failover", 200,
            token=self.tokens["operator"],
            data={"from_slot": "antigravity_host", "cooldown_seconds": 600, "reason": "host_rate_limit"},
        )
        self.assertEqual(fo["status"], "SWITCHED")
        self.assertEqual(fo["selected_slot"]["slot_id"], "vm_1")

    def test_console_ui_renders_grouped_cards_countdown_and_one_click_controls(self):
        # Seed a low-quota slot so low-quota warning highlight is also exercised
        self.quota_router.report("vm_2", stage="READY", remaining_pct=18.0, reason="low_quota_fixture")
        self.quota_router.report("vm_3", stage="READY")

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page_errors = []
            console_errors = []
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)

            page.goto(f"http://127.0.0.1:{self.server.server_port}/legacy")
            page.locator("#token").fill(self.tokens["operator"])
            page.locator("#connect button[type=submit]").click()

            # Switch to dedicated OPS -> Quota Router view so test does not depend on host VBoxManage
            strip = page.locator(".quota-overview-strip")
            expect(strip).to_be_visible(timeout=15_000)
            expect(page.locator(".quota-slot-card")).to_have_count(0)
            expect(strip.locator(".quota-overview-item")).to_have_count(4)
            strip.get_by_role("button", name="打开额度与派单中心").click()

            board = page.locator('.quota-board-panel[data-quota-board="1"]')
            expect(board).to_be_visible()
            expect(board.locator(".quota-slot-card")).to_have_count(6)
            self.assertIn(
                "is-low-warn",
                board.locator('.quota-slot-card[data-quota-slot="vm_2"]').get_attribute("class") or "",
            )

            # One-click "标记冷却" on codex_1 -> flips to COOLDOWN and displays exact HH:MM:SS countdown
            codex1_card = board.locator('.quota-slot-card[data-quota-slot="codex_1"]')
            codex1_card.get_by_role("button", name="标记冷却").click()
            expect(codex1_card).to_have_attribute("data-quota-stage", "COOLDOWN")
            countdown_el = codex1_card.locator(".quota-card-reset [data-quota-reset-epoch]")
            expect(countdown_el).to_contain_text("01:00:00")
            # Wait >1s and verify exact-to-second countdown ticks down in real time
            page.wait_for_timeout(1250)
            expect(countdown_el).to_contain_text("00:59:")

            # One-click "立即恢复" on codex_1 -> returns immediately to READY
            codex1_card.get_by_role("button", name="立即恢复").click()
            expect(codex1_card).to_have_attribute("data-quota-stage", "READY")

            # Toggle warming stage on vm_3 -> WARMING
            vm3_card = board.locator('.quota-slot-card[data-quota-slot="vm_3"]')
            vm3_card.locator("details summary").click()
            vm3_card.get_by_role("button", name="设为温养").click()
            expect(vm3_card).to_have_attribute("data-quota-stage", "WARMING")
            vm3_card.get_by_role("button", name="设为可用").click()
            expect(vm3_card).to_have_attribute("data-quota-stage", "READY")

            self.assertEqual(page_errors, [])
            self.assertEqual(console_errors, [])

    def test_quick_dispatch_copy_templates_status_retry_and_result_on_narrow_screen(self):
        submissions, polls = [], []
        job_id = "a" * 32
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            context = browser.new_context(viewport={"width": 520, "height": 850},
                                          permissions=["clipboard-read", "clipboard-write"])
            page = context.new_page()
            page.route("**/v2/admin/dispatch/projects", lambda route: route.fulfill(
                json={"projects": ["fixture-app"], "codex_slots": ["codex_1", "codex_2"]}))

            def start(route):
                submissions.append(route.request.post_data_json)
                if len(submissions) == 1:
                    route.fulfill(status=409, json={"error": "DISPATCH_BUSY"})
                else:
                    route.fulfill(status=202, json={"id": job_id, "state": "queued", "project": "fixture-app"})

            def poll(route):
                polls.append(route.request.url)
                if len(polls) == 2:
                    route.abort()
                else:
                    state = "running" if len(polls) == 1 else "candidate_ready"
                    route.fulfill(json={"id": job_id, "state": state, "project": "fixture-app",
                                        "slot": "codex_2", "checks": 2, "elapsed": 3})

            page.route("**/v2/admin/dispatch/start", start)
            page.route("**/v2/admin/dispatch/jobs/*", poll)
            page.goto(f"http://127.0.0.1:{self.server.server_port}/legacy")
            page.locator("#token").fill(self.tokens["operator"])
            page.locator("#connect button[type=submit]").click()
            page.get_by_role("button", name="打开额度与派单中心").click()

            guide = page.locator(".quota-guide")
            guide.locator("summary").click()
            guide.get_by_role("button", name="一键复制启动命令").click()
            expect(guide.get_by_role("button", name="已复制")).to_be_visible()
            self.assertEqual(page.evaluate("navigator.clipboard.readText()"),
                             r"powershell -ExecutionPolicy Bypass -File ${WORKSPACE_ROOT}\2026-11-18\new-chat-7\work\jjh-builds-platform\tools\codex_auto.ps1")
            dispatch = page.locator(".quick-dispatch")
            slot = dispatch.get_by_label("执行槽位")
            expect(slot).to_have_value("auto")
            expect(slot.locator('option[value="vm_1"]')).to_be_disabled()
            dispatch.get_by_label("目标工作区").select_option("fixture-app")
            dispatch.get_by_role("button", name="修复问题模板").click()
            expect(dispatch.get_by_label("中文任务要求")).to_have_value(re.compile("请修复"))
            dispatch.get_by_role("button", name="补齐测试模板").click()
            expect(dispatch.get_by_label("中文任务要求")).to_have_value(re.compile("回归测试"))
            button = dispatch.get_by_role("button", name="立即派单执行")
            button.click()
            feedback = dispatch.get_by_role("status")
            expect(feedback).to_contain_text("已有任务正在执行")
            button.evaluate("button => { button.click(); button.click(); }")
            expect(feedback).to_have_text("排队中")
            expect(button).to_be_disabled()
            expect(feedback).to_contain_text("执行中")
            expect(feedback).to_contain_text("正在重试")
            expect(feedback).to_contain_text("已完成", timeout=7000)
            dispatch.get_by_text("查看结果摘要").click()
            expect(dispatch.locator("details p")).to_contain_text("测试回执 2 项")
            self.assertEqual(len(submissions), 2)
            self.assertEqual(submissions[1]["slot"], "auto")
            self.assertRegex(submissions[1]["request_id"], r"^[0-9a-f]{32}$")
            self.assertEqual(page.locator(".quota-slot-grid").evaluate(
                "node => getComputedStyle(node).gridTemplateColumns.split(' ').length"), 1)

    def test_fleet_getter_reads_fleet_bus_out_quota_without_mutating_shares(self):
        from orchestrator.fleet.files import FleetBus

        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            shares = FleetBus(base / "fleet" / "vm_bus")
            shares.prepare("vm_1")
            out_dir = shares.area("vm_1", "out")
            (out_dir / "quota.json").write_text(
                json.dumps({"stage": "READY", "remaining_pct": 81.25, "updated_at": self.clock().isoformat()}),
                encoding="utf-8",
            )
            fake_fleet = SimpleNamespace(shares=shares)
            router = make_router(
                runtime_dir=base / "quota_rt",
                fleet_getter=lambda: fake_fleet,
                clock=self.clock,
            )
            snap = router.status()
            self.assertEqual(snap["slots"]["vm_1"]["remaining_pct"], 81.25)
            self.assertEqual(snap["slots"]["vm_1"]["source"], "fleet_out/quota.json")
            self.assertEqual([p.name for p in out_dir.iterdir()], ["quota.json"])
            self.assertEqual(list(shares.area("vm_1", "in").iterdir()), [])

    def test_powershell_codex_auto_recovers_expired_cooldown_and_harvests_expiring_window(self):
        ps_exe = Path(os.environ.get("SystemRoot", r"${WINDIR}")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script_path = REPO_ROOT / "tools" / "codex_auto.ps1"
        with TemporaryDirectory() as tmp:
            base = Path(tmp)
            rt_dir = base / "rt"
            h1, h2 = base / "c1", base / "c2"
            h1.mkdir()
            h2.mkdir()
            router = make_router(runtime_dir=rt_dir)
            # codex_1 expired COOLDOWN (10s in the past) -> should auto-recover to READY 100%
            past_iso = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
            router.report("codex_1", stage="COOLDOWN", remaining_pct=0.0, reset_at=past_iso)
            # codex_2 READY at 45% with 5h window expiring in 15 minutes -> hybrid picks codex_2 first!
            soon_iso = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
            router.report("codex_2", stage="READY", remaining_pct=45.0, reset_at=soon_iso)

            res = subprocess.run(
                [
                    str(ps_exe), "-NoLogo", "-NoProfile", "-NonInteractive",
                    "-File", str(script_path),
                    "-RuntimeDir", str(rt_dir),
                    "-Codex1Home", str(h1),
                    "-Codex2Home", str(h2),
                    "-SelectOnly", "-Json",
                ],
                capture_output=True, text=True, timeout=15, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            payload = json.loads(res.stdout.strip())
            self.assertEqual(payload["slot_id"], "codex_2")
            self.assertEqual(payload["selection_reason"], "EXPIRING_WINDOW_PRIORITY")

            # Verify codex_1 was also auto-recovered back to READY (100%) in quota_state.json
            state_after = make_router(runtime_dir=rt_dir).status()
            self.assertEqual(state_after["slots"]["codex_1"]["stage"], "READY")
            self.assertIsNone(state_after["slots"]["codex_1"]["remaining_pct"])

    def test_ui_countdown_hits_zero_and_triggers_live_auto_pool_recovery(self):
        from core.quota_router import utcnow

        self.quota_router.clock = utcnow
        self.quota_router.report("codex_2", stage="COOLDOWN", remaining_pct=0.0, cooldown_seconds=2)

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{self.server.server_port}/legacy")
            page.locator("#token").fill(self.tokens["operator"])
            page.locator("#connect button[type=submit]").click()
            page.locator("#ops-nav-group summary").click()
            page.locator('nav button[data-module="quota"]').click()

            card2 = page.locator('.quota-slot-card[data-quota-slot="codex_2"]')
            expect(card2).to_have_attribute("data-quota-stage", "COOLDOWN")
            # Once 2s countdown crosses 00:00:00, UI auto-refreshes and card flips back to READY!
            expect(card2).to_have_attribute("data-quota-stage", "READY", timeout=6000)


if __name__ == "__main__":
    unittest.main()
