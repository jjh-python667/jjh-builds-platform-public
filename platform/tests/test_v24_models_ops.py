"""Synthetic V2.4 W7/W8 coverage: model management and ops readiness.

MOCK ONLY: every database is a temporary synthetic database; no network, no
real provider, no QQ/Bilibili/GrokBot credential and no production path is
touched. Channel connectivity is asserted to be a MOCK/BLOCKED contract while
``socket`` is patched to fail, proving the check never dials out.
"""
from contextlib import closing
import hashlib
import os
from pathlib import Path
import shutil
import socket
import sqlite3
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch

from core.service import APIError, Platform
from core.v24_models import ModelManager
from core.v24_platform import PlatformV24
from core import v24_ops
from core.v24_ops import OpsError


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")


def make_tokens():
    return {subject: (subject.replace("-", "_") + "x" * 40)[:40]
            for subject in SUBJECTS}


def sha256_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class ModelsOpsTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "state"
        self.tokens = make_tokens()
        self.operator = self.tokens["operator"]
        self.reader = self.tokens["chatgpt-review"]
        self.platform = Platform(self.root)
        self.addCleanup(self._close_platform)
        self.pv24 = PlatformV24(self.platform, tokens=self.tokens)
        self.manager = ModelManager(self.pv24)

    def _close_platform(self):
        try:
            self.platform.close()
        except Exception:
            pass

    # ------------------------------------------------------------ helpers
    def enable_model(self, model_id, priority=None, status="available"):
        fields = {"status": status}
        if priority is not None:
            fields["priority"] = priority
        return self.manager.update_model(self.operator, model_id, **fields)

    def enable_real_executors(self):
        self.enable_model("codex-cli", priority=100)
        self.enable_model("deepseek-harness", priority=90)
        self.enable_model("claude-cage", priority=80)

    def lock_rows(self):
        with self.pv24.transaction() as conn:
            return {row["lock_key"]: row["state"] for row in conn.execute(
                "SELECT lock_key,state FROM v24_workspace_locks")}

    def insert_outbox(self, event_id, state="pending", attempts=0):
        now = time.time()
        with self.pv24.transaction() as conn:
            conn.execute(
                """INSERT INTO v24_outbox(event_id,channel,target,payload,state,
                   attempts,last_error,next_attempt_at,created_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (event_id, "qq", "qq", "{}", state, attempts,
                 "SYNTHETIC" if state == "dead" else None, now, now))

    def insert_lock(self, key, expires_at, attempt_id=None, state="held"):
        now = time.time()
        with self.pv24.transaction() as conn:
            conn.execute(
                """INSERT INTO v24_workspace_locks(lock_key,project,subject_id,
                   attempt_id,acquired_at,heartbeat_at,expires_at,state)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (key, "demo", "mock-agent", attempt_id, now, now, expires_at, state))

    def submit_task(self, title="v24 models ops task", key="models-ops-key-0001"):
        return self.pv24.submit_task(
            self.tokens["grokbot"],
            {"title": title, "task_type": "python", "channel": "api"},
            key)

    # ================================================== W7 registry CRUD
    def test_registry_crud_labels_and_capabilities(self):
        models = self.manager.list_models(self.operator)
        self.assertGreaterEqual(len(models), 6)
        self.assertEqual({model["label"] for model in models}, {"MOCK", "REAL"})
        for model in models:
            self.assertIn(model["quota_label"],
                          ("MOCK", "NOT_CONFIGURED", "MEASURED"))
            self.assertIn(model["cost_label"].split()[0],
                          ("UNCONFIGURED", str(model["cost_per_1k_micros"])))
            self.assertIn("label", model)
        mock = self.manager.get_model(self.operator, "mock-deterministic")
        self.assertEqual((mock["kind"], mock["label"]), ("mock", "MOCK"))
        self.assertEqual(mock["status"], "available")
        real = self.manager.get_model(self.operator, "codex-cli")
        self.assertEqual((real["kind"], real["label"]), ("real", "REAL"))
        self.assertEqual(real["status"], "unavailable")

        created = self.manager.register_model(
            self.operator, "test-mock", "synthetic", "unit-model", kind="mock",
            capabilities=["python.write"], priority=42, cost_per_1k_micros=0)
        self.assertEqual(created["label"], "MOCK")
        self.assertEqual(created["priority"], 42)
        self.assertEqual(created["quota_source"], "mock")
        self.assertEqual(created["cost_label"], "0 micros/1k tokens")
        self.assertEqual(self.manager.get_model(self.operator, "test-mock")["model"],
                         "unit-model")

        updated = self.manager.update_model(
            self.operator, "test-mock", priority=7,
            capabilities=["python.write", "python.review"])
        self.assertEqual(updated["priority"], 7)
        self.assertIn("python.review", updated["capabilities"])
        filtered = self.manager.list_models(self.operator, capability="python.review")
        self.assertIn("test-mock", {model["model_id"] for model in filtered})

        with self.assertRaisesRegex(APIError, "MODEL_EXISTS"):
            self.manager.register_model(self.operator, "test-mock", "synthetic",
                                        "unit-model", kind="mock")
        with self.assertRaisesRegex(APIError, "INVALID_MODEL_FIELDS"):
            self.manager.update_model(self.operator, "test-mock", invented=1)
        with self.assertRaisesRegex(APIError, "INVALID_MODEL_KIND"):
            self.manager.register_model(self.operator, "bad-kind", "synthetic", "x",
                                        kind="quantum")
        with self.assertRaisesRegex(APIError, "INVALID_MODEL_CAPABILITIES"):
            self.manager.register_model(self.operator, "bad-caps", "synthetic", "x",
                                        capabilities=["python.write", "python.write"])
        with self.assertRaisesRegex(APIError, "INVALID_MODEL_PRIORITY"):
            self.manager.update_model(self.operator, "test-mock", priority=2000)

        self.assertTrue(self.manager.delete_model(self.operator, "test-mock")["deleted"])
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.manager.get_model(self.operator, "test-mock")
        with self.assertRaisesRegex(APIError, "MODEL_IN_USE"):
            self.manager.delete_model(self.operator, "mock-deterministic")

    # ============================================ W7 no fabricated quotas
    def test_quota_interface_never_fabricates_numbers(self):
        for model in self.manager.list_models(self.operator):
            if model["quota_source"] != "measured":
                self.assertIsNone(model["remaining_calls"])
        quota = self.manager.quota_view(self.operator)
        self.assertEqual(len(quota), len(self.manager.list_models(self.operator)))
        mock = self.manager.quota_view(self.operator, "mock-deterministic")
        self.assertIsNone(mock["remaining_calls"])
        self.assertEqual(mock["quota_label"], "MOCK")
        self.assertFalse(mock["measured"])
        self.assertIn("NULL", mock["note"])
        real = self.manager.quota_view(self.operator, "codex-cli")
        self.assertEqual(real["quota_label"], "NOT_CONFIGURED")
        self.assertIsNone(real["remaining_calls"])

        with self.assertRaisesRegex(APIError, "FABRICATED_QUOTA"):
            self.manager.register_model(
                self.operator, "invented-quota", "synthetic", "unit", kind="mock",
                quota_source="mock", remaining_calls=123456)
        with self.assertRaisesRegex(APIError, "FABRICATED_QUOTA"):
            self.manager.register_model(
                self.operator, "invented-real", "vendor", "unit", kind="real",
                quota_source="not_configured", remaining_calls=5)
        with self.assertRaisesRegex(APIError, "MEASURED_QUOTA_REQUIRED"):
            self.manager.register_model(
                self.operator, "measured-empty", "vendor", "unit", kind="real",
                quota_source="measured")
        with self.assertRaisesRegex(APIError, "FABRICATED_QUOTA"):
            self.manager.update_model(self.operator, "mock-deterministic",
                                      remaining_calls=10)

        measured = self.manager.register_model(
            self.operator, "measured-model", "vendor", "metered", kind="real",
            status="available", quota_source="measured", remaining_calls=1000,
            priority=120)
        self.assertEqual(measured["remaining_calls"], 1000)
        self.assertEqual(measured["quota_label"], "MEASURED")
        view = self.manager.quota_view(self.operator, "measured-model")
        self.assertTrue(view["measured"])
        self.assertIn("measured", view["note"])

    # ================================== W7 allocation / failure switch
    def test_allocation_orders_by_priority_subject_and_excludes(self):
        self.assertEqual(
            [item["subject_id"] for item in self.manager.candidates(
                self.operator, exclude=["mock-agent"])], [])
        first = self.manager.allocate(self.operator)
        self.assertEqual(first["subject_id"], "mock-agent")
        self.assertEqual(first["model_id"], "mock-deterministic")
        self.assertEqual(first["label"], "MOCK")
        self.assertEqual(first["capability"], "python.write")

        self.enable_real_executors()
        order = [item["subject_id"] for item in self.manager.candidates(self.operator)]
        self.assertEqual(order, ["mock-agent", "claude-cage", "deepseek", "codex"])
        self.assertEqual([item["priority"] for item in self.manager.candidates(
            self.operator)], [10, 80, 90, 100])

        self.manager.set_model_priority(self.operator, "codex-cli", 5)
        self.assertEqual(self.manager.allocate(self.operator)["subject_id"], "codex")
        self.assertEqual(
            self.manager.allocate(self.operator, exclude=["codex"])["subject_id"],
            "mock-agent")
        self.manager.set_model_priority(self.operator, "deepseek-harness", 3)
        self.assertEqual(self.manager.allocate(self.operator)["subject_id"], "deepseek")
        self.assertEqual(
            self.manager.allocate(self.operator,
                                  exclude=("codex", "deepseek"))["subject_id"],
            "mock-agent")

        # capability checks: model-level and executor-level
        self.assertFalse(self.manager.model_supports(
            self.operator, "mock-deterministic", "python.review")["supported"])
        self.assertTrue(self.manager.model_supports(
            self.operator, "grok-review", "python.review")["supported"])
        self.assertIsNone(self.manager.allocate(self.operator,
                                                capability="python.review"))
        with self.assertRaisesRegex(APIError, "INVALID_CAPABILITY"):
            self.manager.allocate(self.operator, capability="Not A Capability")
        self.assertIsNone(self.manager.allocate(self.operator, project="other-project"))

    def test_failure_switch_degrades_and_returns_next_candidate(self):
        self.enable_real_executors()
        self.manager.set_model_priority(self.operator, "deepseek-harness", 3)
        self.manager.set_model_priority(self.operator, "codex-cli", 5)
        self.assertEqual(self.manager.allocate(self.operator)["subject_id"], "deepseek")

        switched = self.manager.mark_model_failure(
            self.operator, "deepseek-harness", reason="synthetic provider timeout")
        self.assertEqual(switched["model"]["status"], "degraded")
        self.assertEqual(switched["next"]["subject_id"], "codex")
        self.assertEqual(
            [item["subject_id"] for item in self.manager.candidates(self.operator)],
            ["codex", "mock-agent", "claude-cage"])
        self.assertEqual(self.manager.allocate(self.operator)["subject_id"], "codex")

        self.manager.set_model_status(self.operator, "codex-cli", "unavailable")
        self.assertEqual(self.manager.allocate(self.operator)["subject_id"], "mock-agent")
        with self.assertRaisesRegex(APIError, "INVALID_MODEL_STATUS"):
            self.manager.set_model_status(self.operator, "codex-cli", "sleepy")

    # ================================ W7 usage dedupe / append-only / cost
    def test_usage_is_append_only_and_deduplicates(self):
        first = self.manager.record_usage(
            self.operator, "run-1", "mock-agent", "mock-deterministic",
            input_tokens=10, output_tokens=5, cost_micros=0, source="mock",
            provider_request_id="req-1")
        self.assertTrue(first["inserted"])
        self.assertFalse(first["duplicate"])
        duplicate = self.manager.record_usage(
            self.operator, "run-1", "mock-agent", "mock-deterministic",
            input_tokens=10, output_tokens=5, cost_micros=0, source="mock",
            provider_request_id="req-1")
        self.assertTrue(duplicate["duplicate"])
        self.assertFalse(duplicate["inserted"])
        self.assertEqual(first["usage_id"], duplicate["usage_id"])

        second = self.manager.record_usage(
            self.operator, "run-1", "mock-agent", "mock-deterministic",
            input_tokens=1, output_tokens=1, source="mock",
            provider_request_id="req-2")
        self.assertTrue(second["inserted"])
        with self.pv24.transaction() as conn:
            count = conn.execute("SELECT COUNT(*) FROM v24_usage").fetchone()[0]
        self.assertEqual(count, 2)

        with self.pv24.transaction() as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE v24_usage SET cost_micros=99")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM v24_usage")
        with self.pv24.transaction() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM v24_usage").fetchone()[0], 2)

        with self.assertRaisesRegex(APIError, "INVALID_USAGE_SOURCE"):
            self.manager.record_usage(self.operator, "run-2", "mock-agent",
                                      "mock-deterministic", source="guessed")
        with self.assertRaisesRegex(APIError, "INVALID_USAGE"):
            self.manager.record_usage(self.operator, "run-2", "mock-agent",
                                      "mock-deterministic", input_tokens=-1)
        with self.assertRaisesRegex(APIError, "NOT_FOUND"):
            self.manager.record_usage(self.operator, "run-2", "ghost-subject",
                                      "mock-deterministic")
        with self.assertRaisesRegex(APIError, "INVALID_RUN_ID"):
            self.manager.record_usage(self.operator, "", "mock-agent",
                                      "mock-deterministic")

    def test_cost_summary_labels_mock_estimated_measured(self):
        self.manager.register_model(
            self.operator, "measured-model", "vendor", "metered", kind="real",
            status="available", quota_source="measured", remaining_calls=50)
        rows = (
            ("run-mock", "mock-agent", "mock-deterministic", 10, 2, 0, "mock", "r1"),
            ("run-est", "codex", "codex-cli", 100, 20, 900, "estimated", "r2"),
            ("run-real", "deepseek", "measured-model", 7, 3, 40, "measured", "r3"),
        )
        for run_id, subject, model, input_tokens, output_tokens, cost, source, request in rows:
            self.manager.record_usage(
                self.operator, run_id, subject, model, input_tokens=input_tokens,
                output_tokens=output_tokens, cost_micros=cost, source=source,
                provider_request_id=request)
        summary = self.manager.usage_summary(self.operator)
        self.assertFalse(summary["billing_claim"])
        self.assertIn("never a billing statement", summary["cost_source"])
        labels = {item["source_label"] for item in summary["items"]}
        self.assertEqual(labels, {"MOCK (synthetic)", "ESTIMATED (not billed)",
                                  "MEASURED (provider-reported evidence)"})
        self.assertEqual(summary["totals"], {"calls": 3, "input_tokens": 117,
                                             "output_tokens": 25, "cost_micros": 940})
        self.assertEqual(summary["sources"], ["estimated", "measured", "mock"])
        estimated = self.manager.usage_summary(self.operator, source="estimated")
        self.assertEqual(estimated["totals"]["calls"], 1)
        self.assertEqual(estimated["items"][0]["label"], "ESTIMATED (not billed)")
        by_model = self.manager.usage_summary(self.operator, model_id="measured-model")
        self.assertEqual(by_model["totals"]["cost_micros"], 40)
        with self.assertRaisesRegex(APIError, "INVALID_USAGE_SOURCE"):
            self.manager.usage_summary(self.operator, source="vibes")

    # ================================================ W7 authorization
    def test_authorization_reads_and_writes_are_scoped(self):
        # chatgpt-review holds admin.read only.
        self.assertTrue(self.manager.list_models(self.reader))
        self.assertTrue(self.manager.quota_view(self.reader))
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.register_model(self.reader, "reviewer-model", "synthetic",
                                        "unit", kind="mock")
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.set_model_status(self.reader, "mock-deterministic", "degraded")
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.record_usage(self.reader, "run-x", "mock-agent",
                                      "mock-deterministic")
        # Executor identities have no admin scope at all.
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.list_models(self.tokens["codex"])
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.allocate(self.tokens["codex"])
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            self.manager.delete_model(self.tokens["codex"], "mock-deterministic")
        with self.assertRaisesRegex(APIError, "AUTH_REQUIRED"):
            self.manager.list_models("short-token")
        with self.assertRaisesRegex(APIError, "AUTH_REQUIRED"):
            self.manager.list_models("x" * 40)

    # ================================================= W8 health report
    def test_health_report_healthy_then_degraded_merge(self):
        report = v24_ops.health_report(self.pv24, self.operator)
        self.assertEqual(report["status"], "HEALTHY")
        self.assertFalse(report["issues"])
        self.assertEqual(report["gateway"]["status"], "HEALTHY")
        self.assertGreater(report["database"]["size_bytes"], 0)
        self.assertEqual(report["database"]["integrity"], "ok")
        self.assertIsNotNone(report["database"]["page_count"])
        self.assertTrue(report["backup"]["present"])
        self.assertTrue(report["backup"]["hash_matches"])
        self.assertEqual(report["outbox"]["dead"], 0)
        self.assertEqual(report["leases"]["stale"], 0)
        self.assertTrue(report["mock_execution"])
        self.assertEqual(report["real_channels"], "BLOCKED")
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            v24_ops.health_report(self.pv24, self.tokens["codex"])

        self.insert_outbox("ntf_dead", state="dead", attempts=3)
        self.insert_lock("workspace:demo:expired", time.time() - 30)
        degraded = v24_ops.health_report(self.pv24, self.operator)
        self.assertEqual(degraded["status"], "DEGRADED")
        codes = {issue["code"] for issue in degraded["issues"]}
        self.assertIn("OUTBOX_DEAD", codes)
        self.assertIn("LOCKS_EXPIRED", codes)
        self.assertEqual(degraded["outbox"]["dead"], 1)
        self.assertEqual(degraded["locks"]["stale"], 1)
        self.assertEqual(degraded["locks"]["expired"], 0)

        with self.pv24.transaction() as conn:
            conn.execute("DELETE FROM v24_outbox WHERE event_id='ntf_dead'")
            conn.execute("DELETE FROM v24_workspace_locks "
                         "WHERE lock_key='workspace:demo:expired'")
        self.assertEqual(
            v24_ops.health_report(self.pv24, self.operator)["status"], "HEALTHY")

    # ============================================= W8 restart recovery
    def test_recover_after_restart_reports_expired_and_orphan_locks(self):
        self.insert_outbox("ntf_pending")
        self.insert_lock("workspace:demo:stale", time.time() - 30)
        self.insert_lock("workspace:demo:orphan", time.time() + 300,
                         attempt_id="att_missing")
        report = v24_ops.recover_after_restart(self.pv24, self.operator)
        self.assertTrue(report["recovered"])
        self.assertEqual(report["before"]["locks_held"], 2)
        self.assertEqual(report["expired_locks"], 1)
        self.assertEqual(report["orphan_locks_released"], 1)
        self.assertGreaterEqual(report["after"]["locks_expired"], 1)
        self.assertEqual(report["after"]["locks_held"], 0)
        self.assertEqual(report["outbox_pending"], 1)
        self.assertEqual(report["stale_leases"], 0)
        self.assertIsNotNone(report["recovered_event"])
        states = self.lock_rows()
        self.assertEqual(states["workspace:demo:stale"], "expired")
        self.assertEqual(states["workspace:demo:orphan"], "released")
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            v24_ops.recover_after_restart(self.pv24, self.tokens["codex"])

    def test_restart_reopens_and_recovers_persisted_state(self):
        self.manager.register_model(self.operator, "persisted-model", "synthetic",
                                    "unit", kind="mock", priority=55)
        self.insert_lock("workspace:demo:restart", time.time() - 30)
        self.insert_outbox("ntf_survives_restart")
        self.platform.close()

        reopened = Platform(self.root)
        self.addCleanup(reopened.close)
        reopened_v24 = PlatformV24(reopened, tokens=self.tokens)
        with reopened_v24.transaction() as conn:
            states = {row["lock_key"]: row["state"] for row in conn.execute(
                "SELECT lock_key,state FROM v24_workspace_locks")}
            outbox = conn.execute(
                "SELECT COUNT(*) FROM v24_outbox WHERE event_id='ntf_survives_restart'"
            ).fetchone()[0]
            model = conn.execute("SELECT priority FROM v24_models WHERE model_id=?",
                                 ("persisted-model",)).fetchone()
        self.assertEqual(states["workspace:demo:restart"], "expired")
        self.assertEqual(outbox, 1)
        self.assertEqual(model["priority"], 55)
        report = v24_ops.recover_after_restart(reopened_v24, self.operator)
        self.assertTrue(report["recovered"])
        self.assertEqual(report["outbox_pending"], 1)
        self.assertEqual(
            v24_ops.health_report(reopened_v24, self.operator)["status"], "HEALTHY")

    # ======================================= W8 backup / restore roundtrip
    def test_backup_restore_roundtrip_and_refusals(self):
        _, replay = self.submit_task()
        self.assertFalse(replay)
        before_models = len(self.manager.list_models(self.operator))
        backups = self.root.parent / "backups"
        first = v24_ops.backup_database(self.root, backups / "state-1.sqlite3")
        self.assertFalse(first["reused"])
        self.assertEqual(first["integrity"], "ok")
        self.assertEqual(first["foreign_key_violations"], 0)
        self.assertEqual(first["v24_schema_step"], "0005")
        self.assertEqual(first["sha256"], sha256_file(first["backup"]))
        self.assertEqual(first["size_bytes"], os.path.getsize(first["backup"]))
        self.assertGreater(first["size_bytes"], 0)
        self.assertTrue(first["migration_backup"]["present_in_source"])
        self.assertRegex(first["migration_backup"]["name"],
                         r"^v24-before-[0-9a-f]{32}\.sqlite3$")
        self.assertEqual(first["migration_backup"]["sha256"],
                         sha256_file(self.root / first["migration_backup"]["name"]))
        evidence_names = {item["name"] for item in first["evidence_files"]}
        self.assertTrue(any(name.startswith("v24-before-") for name in evidence_names))
        self.assertTrue(any(name.startswith("v23-before-") for name in evidence_names))
        self.assertTrue(any(name.startswith("v25-before-") for name in evidence_names))
        self.assertTrue(all(item["present_in_source"]
                            for item in first["evidence_files"]))

        reused = v24_ops.backup_database(self.root, backups / "state-1.sqlite3")
        self.assertTrue(reused["reused"])
        self.assertEqual(reused["sha256"], first["sha256"])

        original_sha = sha256_file(first["backup"])
        self.manager.register_model(self.operator, "roundtrip-model", "synthetic",
                                    "unit", kind="mock", priority=60)
        with self.assertRaisesRegex(OpsError, "BACKUP_DEST_EXISTS"):
            v24_ops.backup_database(self.root, backups / "state-1.sqlite3")
        self.assertEqual(sha256_file(first["backup"]), original_sha)
        second = v24_ops.backup_database(self.root, backups / "state-2.sqlite3")
        self.assertFalse(second["reused"])
        self.assertNotEqual(second["sha256"], first["sha256"])

        restored = v24_ops.restore_database(first["backup"], self.root.parent / "restore-1",
                                            source_state_dir=self.root)
        self.assertEqual(restored["status"], "OK")
        self.assertTrue(restored["restore_ready"])
        self.assertEqual(restored["sha256"], first["sha256"])
        self.assertEqual(restored["integrity"], "ok")
        self.assertEqual(restored["foreign_key_violations"], 0)
        self.assertTrue(restored["migration_backup_required"])
        self.assertTrue(restored["migration_backup_restored"])
        self.assertTrue(restored["migration_backup"]["verified"])
        self.assertTrue(restored["migration_evidence"]["required"])
        self.assertTrue(restored["migration_evidence"]["restored"])
        self.assertEqual(restored["migration_evidence"]["missing"], [])
        # V2.6.1 adds schema 0007 (v27_*), so four evidence layers are required:
        # v23-before-*, v24-before-*, v25-before-* and v27-before-*.
        self.assertEqual(len(restored["migration_evidence"]["files"]), 4)
        for block in restored["migration_evidence"]["files"]:
            self.assertTrue(block["restored"], block["name"])
            self.assertTrue(block["verified"], block["name"])
            copied = Path(block["destination"])
            self.assertTrue(copied.is_file(), block["name"])
            self.assertEqual(sha256_file(copied), block["sha256"], block["name"])
            self.assertEqual(copied.stat().st_size, block["size_bytes"])
        self.assertEqual(restored["migration_backup"]["size_bytes"],
                         os.path.getsize(restored["migration_backup"]["destination"]))
        self.assertEqual(restored["recovery_steps"], [])
        self.assertTrue(restored["verification"]["platform_v24_openable"])
        self.assertIsNone(restored["verification"]["platform_v24_error"])
        self.assertEqual(restored["verification"]["platform_v24_errors"], [])
        self.assertTrue(restored["verification"]["migration_backup_present_in_dest"])
        self.assertEqual(restored["verification"]["project"], "demo")
        self.assertEqual(restored["verification"]["v24_schema_step"], "0005")
        self.assertEqual(restored["verification"]["models"], before_models)
        self.assertTrue(Path(restored["restored_to"]).is_file())
        self.assertEqual(restored["size_bytes"], os.path.getsize(restored["restored_to"]))
        evidence = Path(restored["migration_backup"]["destination"])
        self.assertTrue(evidence.is_file())
        self.assertEqual(sha256_file(evidence),
                         first["migration_backup"]["sha256"])
        with closing(sqlite3.connect(restored["restored_to"])) as conn:
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM v24_models").fetchone()[0], before_models)

        with self.assertRaisesRegex(OpsError, "RESTORE_DEST_NOT_EMPTY"):
            v24_ops.restore_database(second["backup"], self.root.parent / "restore-1")
        blocked = self.root.parent / "restore-blocked"
        blocked.mkdir()
        (blocked / "keep.txt").write_bytes(b"keep")
        with self.assertRaisesRegex(OpsError, "RESTORE_DEST_NOT_EMPTY"):
            v24_ops.restore_database(first["backup"], blocked)
        as_file = self.root.parent / "restore-file"
        as_file.write_bytes(b"not a dir")
        with self.assertRaisesRegex(OpsError, "RESTORE_DEST_NOT_DIRECTORY"):
            v24_ops.restore_database(first["backup"], as_file)
        with self.assertRaisesRegex(OpsError, "BACKUP_HASH_MISMATCH"):
            v24_ops.restore_database(first["backup"], self.root.parent / "restore-hash",
                                     expected_sha256="0" * 64)
        with self.assertRaisesRegex(OpsError, "BACKUP_NOT_FOUND"):
            v24_ops.restore_database(backups / "missing.sqlite3",
                                     self.root.parent / "restore-missing")
        broken = backups / "broken.sqlite3"
        broken.write_bytes(b"this is not a sqlite database" * 10)
        with self.assertRaisesRegex(OpsError, "BACKUP_INTEGRITY_FAILED"):
            v24_ops.restore_database(broken, self.root.parent / "restore-broken")

    def test_restored_directory_opens_platform_v24_and_reads_tasks(self):
        self.submit_task(title="restored task", key="models-ops-restore-open")
        backups = self.root.parent / "open-backups"
        manifest = v24_ops.backup_database(self.root, backups / "open.sqlite3")
        destination = self.root.parent / "restore-open"
        result = v24_ops.restore_database(manifest["backup"], destination,
                                          source_state_dir=self.root)
        self.assertEqual(result["status"], "OK")
        self.assertTrue(result["restore_ready"])
        self.assertTrue(result["verification"]["platform_v24_openable"])
        evidence_name = result["migration_backup"]["name"]
        evidence = destination / evidence_name
        self.assertTrue(evidence.is_file())
        self.assertEqual(sha256_file(evidence),
                         manifest["migration_backup"]["sha256"])
        restored_names = {block["name"] for block in
                          result["migration_evidence"]["files"]}
        self.assertTrue(any(name.startswith("v23-before-") for name in restored_names))
        self.assertTrue(any(name.startswith("v24-before-") for name in restored_names))
        self.assertTrue(any(name.startswith("v25-before-") for name in restored_names))
        self.assertTrue(any(name.startswith("v27-before-") for name in restored_names))
        for block in result["migration_evidence"]["files"]:
            self.assertTrue((destination / block["name"]).is_file(), block["name"])

        restored_platform = Platform(destination)
        self.addCleanup(restored_platform.close)
        restored_v24 = PlatformV24(restored_platform, tokens=self.tokens)
        self.assertEqual([row["title"] for row in restored_v24.list_tasks(
            self.tokens["grokbot"])], ["restored task"])
        subject = restored_v24.authenticate(self.tokens["operator"])
        self.assertEqual((subject["subject_id"], subject["kind"]),
                         ("operator", "admin"))
        self.assertEqual(restored_v24.health(self.operator)["status"], "HEALTHY")
        self.assertEqual(len(ModelManager(restored_v24).list_models(self.operator)),
                         len(self.manager.list_models(self.operator)))

    def test_restore_without_source_evidence_is_degraded_not_silent_success(self):
        self.submit_task(title="evidence-missing task",
                         key="models-ops-evidence-missing")
        backups = self.root.parent / "missing-evidence-backups"
        manifest = v24_ops.backup_database(self.root,
                                           backups / "missing-evidence.sqlite3")
        self.assertTrue(manifest["migration_backup"]["present_in_source"])
        destination = self.root.parent / "restore-degraded"
        # The backup bundle sits in a directory without the evidence file and no
        # source_state_dir is supplied, so the DB restore must be reported as
        # degraded, never as a silent success.
        result = v24_ops.restore_database(manifest["backup"], destination)
        self.assertEqual(result["status"], "DEGRADED")
        self.assertFalse(result["restore_ready"])
        self.assertTrue(result["migration_backup_required"])
        self.assertIs(result["migration_backup_restored"], False)
        self.assertEqual(result["migration_backup"]["error"],
                         "SOURCE_EVIDENCE_MISSING")
        self.assertIsNone(result["migration_backup"]["source"])
        self.assertFalse(result["migration_evidence"]["restored"])
        self.assertEqual(len(result["migration_evidence"]["missing"]), 4)
        self.assertIn("SOURCE_EVIDENCE_MISSING",
                      result["migration_evidence"]["errors"])
        self.assertTrue(result["recovery_steps"])
        self.assertFalse(result["verification"]["platform_v24_openable"])
        self.assertEqual(result["verification"]["platform_v24_error"],
                         "V24_BACKUP_MISSING")
        self.assertIn("V24_BACKUP_MISSING", result["verification"]["platform_v24_errors"])
        self.assertFalse(result["verification"]["migration_backup_present_in_dest"])
        self.assertTrue(Path(result["restored_to"]).is_file())

        refused = Platform(destination)
        self.addCleanup(refused.close)
        # PlatformV24 hits the V2.3.1 evidence gate first (its orchestrator is
        # DEGRADED), so the refusal is a read-only runtime error rather than the
        # 0005 ValueError; both are "refused, not silently opened".
        with self.assertRaisesRegex(RuntimeError, "V24_DATABASE_READ_ONLY"):
            PlatformV24(refused, tokens=self.tokens)

        # Following the reported recovery steps makes the directory openable:
        # every recorded evidence file (0003 + 0005) must be placed beside the DB.
        for block in result["migration_evidence"]["files"]:
            source = self.root / block["name"]
            shutil.copyfile(source, destination / block["name"])
            self.assertEqual(sha256_file(destination / block["name"]), block["sha256"])
        recovered = PlatformV24(refused, tokens=self.tokens)
        self.assertEqual([row["title"] for row in recovered.list_tasks(
            self.tokens["grokbot"])], ["evidence-missing task"])

    # ================================================= W8 log rotation
    def test_rotate_logs_only_rotates_oversize_log_files(self):
        logs = self.root.parent / "logs"
        logs.mkdir()
        app = logs / "app.log"
        app.write_bytes(b"x" * 2500)
        quiet = logs / "quiet.log"
        quiet.write_bytes(b"x" * 10)
        notes = logs / "notes.txt"
        notes.write_bytes(b"x" * 2500)

        result = v24_ops.rotate_logs(logs, 1000, 2)
        self.assertEqual([item["file"] for item in result["rotated"]], ["app.log"])
        self.assertEqual(app.read_bytes(), b"")
        self.assertEqual((logs / "app.log.1").read_bytes(), b"x" * 2500)
        self.assertEqual(quiet.read_bytes(), b"x" * 10)
        self.assertEqual(notes.read_bytes(), b"x" * 2500)
        self.assertFalse((logs / "app.log.2").exists())

        app.write_bytes(b"y" * 2500)
        v24_ops.rotate_logs(logs, 1000, 2)
        self.assertEqual((logs / "app.log.1").read_bytes(), b"y" * 2500)
        self.assertEqual((logs / "app.log.2").read_bytes(), b"x" * 2500)

        app.write_bytes(b"z" * 2500)
        v24_ops.rotate_logs(logs, 1000, 2)
        self.assertEqual((logs / "app.log.1").read_bytes(), b"z" * 2500)
        self.assertEqual((logs / "app.log.2").read_bytes(), b"y" * 2500)
        self.assertFalse((logs / "app.log.3").exists())
        self.assertEqual(app.stat().st_size, 0)
        self.assertEqual(notes.read_bytes(), b"x" * 2500)

        old = logs / "other.log"
        old.write_bytes(b"o" * 1500)
        v24_ops.rotate_logs(logs, 1000, 1)
        self.assertEqual((logs / "other.log.1").read_bytes(), b"o" * 1500)
        self.assertFalse((logs / "other.log.2").exists())

        with self.assertRaisesRegex(OpsError, "INVALID_ROTATION_LIMIT"):
            v24_ops.rotate_logs(logs, 0, 2)
        with self.assertRaisesRegex(OpsError, "INVALID_ROTATION_KEEP"):
            v24_ops.rotate_logs(logs, 1000, 0)
        with self.assertRaisesRegex(OpsError, "LOG_DIRECTORY_NOT_FOUND"):
            v24_ops.rotate_logs(logs / "missing", 1000, 2)

    # ================================ W8 channel status / snapshot / preflight
    def test_channel_status_is_mock_blocked_without_network(self):
        def forbidden(*args, **kwargs):
            raise AssertionError("ops readiness must not use the network")

        with patch.object(socket.socket, "connect", forbidden), \
                patch.object(socket.socket, "connect_ex", forbidden), \
                patch("socket.create_connection", forbidden):
            status = v24_ops.channel_status()
        self.assertEqual(status["qq"]["state"], "MOCK")
        self.assertEqual(status["qq"]["label"], "MOCK")
        self.assertEqual(status["qq"]["real_delivery"], "BLOCKED")
        self.assertEqual(status["bilibili"]["state"], "MOCK")
        self.assertEqual(status["bilibili"]["real_delivery"], "BLOCKED")
        self.assertEqual(status["real_channels"], "BLOCKED")
        self.assertFalse(status["network_used"])
        self.assertTrue(status["mock_execution"])
        self.assertIn("MOCK", status["qq"]["reason"])

    def test_monitor_snapshot_merges_health_counts_and_process(self):
        self.submit_task()
        snapshot = v24_ops.monitor_snapshot(self.pv24, self.operator)
        self.assertEqual(snapshot["health"], "HEALTHY")
        self.assertEqual(snapshot["process"]["pid"], os.getpid())
        self.assertTrue(snapshot["process"]["python"].startswith("3."))
        self.assertTrue(snapshot["process"]["sqlite"])
        self.assertEqual(snapshot["process"]["stage"], "V2.4")
        self.assertIn("tasks", snapshot["counts"])
        self.assertGreaterEqual(snapshot["counts"]["models"], 6)
        self.assertGreater(snapshot["counts"]["events"], 0)
        self.assertGreaterEqual(snapshot["counts"]["database_bytes"], 0)
        self.assertTrue(snapshot["mock_execution"])
        self.assertEqual(snapshot["real_channels"], "BLOCKED")
        self.assertTrue(v24_ops.monitor_snapshot(self.pv24, self.reader))
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            v24_ops.monitor_snapshot(self.pv24, self.tokens["codex"])

    def test_preflight_checks_writable_schema_and_versions(self):
        report = v24_ops.preflight(self.root, self.operator, self.pv24)
        self.assertEqual(report["status"], "OK")
        checks = {item["name"]: item for item in report["checks"]}
        for name in ("state_dir_exists", "state_dir_writable", "database_present",
                     "schema_version", "v24_schema_step", "project",
                     "python_version", "sqlite_version", "free_space",
                     "migration_backup"):
            self.assertIn(name, checks)
            self.assertTrue(checks[name]["ok"], name)
        self.assertEqual(checks["v24_schema_step"]["detail"]["step"], "0005")
        self.assertEqual(checks["schema_version"]["detail"]["actual"], "1")
        self.assertEqual(checks["project"]["detail"]["project"], "demo")
        self.assertTrue(report["mock_execution"])
        self.assertEqual(report["real_channels"], "BLOCKED")

        missing = v24_ops.preflight(self.root.parent / "absent", self.operator,
                                    self.pv24)
        self.assertEqual(missing["status"], "DEGRADED")
        missing_checks = {item["name"]: item for item in missing["checks"]}
        self.assertFalse(missing_checks["state_dir_exists"]["ok"])
        self.assertFalse(missing_checks["state_dir_writable"]["ok"])
        with self.assertRaisesRegex(APIError, "FORBIDDEN"):
            v24_ops.preflight(self.root, self.tokens["codex"], self.pv24)


if __name__ == "__main__":
    unittest.main()