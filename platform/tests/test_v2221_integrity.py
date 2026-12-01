from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core import migrate as migration
from core.service import APIError, Platform
from core.storage import DEMO_DATABASE, DemoDatabaseError
from test_v222_migration import seed_old_database
from test_p1_fixes import AlternateMock


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def old_db(self, project="demo", directory="old"):
        return seed_old_database(self.root / directory, project, 1)

    def legacy_platform_db(self):
        # Construct a marked format-1 fixture using the same API-managed keys.
        directory = self.root / "legacy-platform"
        platform = Platform(directory)
        try:
            cancelled, _ = platform.submit("v2221-cancel-key", "noop")
            platform.cancel(cancelled["task_id"])
            pending, _ = platform.submit("v2221-pending-key", "review")
            unclaimed, _ = platform.submit("v2221-unclaimed", "noop")
        finally:
            platform.close()
        source = directory / DEMO_DATABASE
        with closing(sqlite3.connect(source)) as conn:
            with conn:
                conn.execute("DROP TABLE demo_schema_migrations")
                conn.execute("UPDATE demo_project SET format=1")
        return source, cancelled, pending, unclaimed

    def test_wrong_task_binding_is_rejected_before_publication(self):
        source, cancelled, _, unclaimed = self.legacy_platform_db()
        with closing(sqlite3.connect(source)) as conn:
            with conn:
                conn.execute("UPDATE idem SET task_id=? WHERE task_id=?",
                             (unclaimed["task_id"], cancelled["task_id"]))
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assert_rejected_source(source, "SUBMISSION_BINDING_INVALID")

    def test_original_audit_disagrees_with_rebound_task_and_index(self):
        source, cancelled, _, unclaimed = self.legacy_platform_db()
        with closing(sqlite3.connect(source)) as conn:
            # Keep all key hashes valid, but exchange the task ownership of two
            # existing aliases and rewrite their current task payloads to agree.
            with conn:
                a, b = (task["task_id"] for task in (cancelled, unclaimed))
                conn.execute("UPDATE idem SET task_id=CASE task_id WHEN ? THEN ? ELSE ? END "
                             "WHERE task_id IN (?,?)", (a, b, a, a, b))
                for tid in (a, b):
                    task = json.loads(conn.execute("SELECT body FROM tasks WHERE task_id=?",
                                                   (tid,)).fetchone()[0])
                    task["request_key"] = conn.execute("SELECT request_key FROM idem WHERE task_id=?",
                                                       (tid,)).fetchone()[0]
                    conn.execute("UPDATE tasks SET body=? WHERE task_id=?", (json.dumps(task), tid))
        self.assert_rejected_source(source, "SUBMISSION_BINDING_INVALID")

    def assert_rejected_source(self, source, error):
        target = self.root / "rejected"
        before = migration._file_hash(source)
        with self.assertRaisesRegex(migration.MigrationError, error):
            migration.migrate(source, target)
        self.assertEqual(migration._file_hash(source), before)
        self.assertFalse((target / DEMO_DATABASE).exists())

    def test_original_keys_survive_migration_restart_and_concurrent_replay(self):
        source, cancelled, pending, unclaimed = self.legacy_platform_db()
        target = self.root / "published"
        report = migration.migrate(source, target)
        self.assertEqual(report["before"]["idem"], report["after"]["idem"])
        first, second = Platform(target), Platform(target)
        try:
            with ThreadPoolExecutor(4) as pool:
                results = list(pool.map(
                    lambda p: p.submit("v2221-cancel-key", "noop"), (first, second, first, second)))
            self.assertTrue(all(replay and task["task_id"] == cancelled["task_id"]
                                and task["state"] == "CANCELLED" for task, replay in results))
            with self.assertRaises(APIError) as conflict:
                first.submit("v2221-cancel-key", "review")
            self.assertEqual(conflict.exception.code, "IDEMPOTENCY_CONFLICT")
            self.assertEqual(second.submit("v2221-unclaimed", "noop")[0]["task_id"],
                             unclaimed["task_id"])
            second.approval(pending["task_id"], True, pending["revision"])
            second.dispatch_next("new-dispatch-key", task_id=pending["task_id"])
            second.submit("post-migrate-task", "noop")
        finally:
            first.close()
            second.close()
        reopened = Platform(target)
        try:
            self.assertEqual(reopened.submit("v2221-cancel-key", "noop")[0]["task_id"],
                             cancelled["task_id"])
        finally:
            reopened.close()
        self.assertEqual(migration.migrate(source, target)["status"], "already_applied")

    def test_migrated_receipts_keep_agent_and_project_namespaces(self):
        for project in ("demo", "other"):
            source = self.old_db(project, "old-" + project)
            target = self.root / ("published-" + project)
            report = migration.migrate(source, target, project)
            self.assertEqual(report["before"]["demo_dispatches"], report["after"]["demo_dispatches"])
        platform = Platform(self.root / "published-demo", extra_adapters=(AlternateMock(),))
        try:
            first = platform.dispatch_next("shared-key-0", "mock-local")
            alternate = platform.dispatch_next("shared-key-1", "mock-alternate")
            self.assertNotEqual(first["task_id"], alternate["task_id"])
            extra, _ = platform.submit("new-agent-task", "noop")
            self.assertEqual(platform.dispatch_next("shared-key-0", "mock-alternate", extra["task_id"])["task_id"],
                             extra["task_id"])
            self.assertEqual(platform.dispatch_next("shared-key-0", "mock-local"), first)
        finally:
            platform.close()
        with self.assertRaises(DemoDatabaseError):
            Platform(self.root / "published-other")

    def test_missing_historical_rows_or_changed_schema_block_already_applied(self):
        source = self.old_db()
        for label, clause in {
            "events": "DELETE FROM events WHERE rowid=(SELECT min(rowid) FROM events)",
            "tasks": "DELETE FROM tasks WHERE rowid=(SELECT min(rowid) FROM tasks)",
            "idem": "DELETE FROM idem WHERE rowid=(SELECT min(rowid) FROM idem)",
            "schema": "CREATE INDEX unexpected_index ON tasks(body)",
        }.items():
            with self.subTest(label=label):
                target = self.root / label
                migration.migrate(source, target)
                db = target / DEMO_DATABASE
                # A deliberately corrupted temporary file can violate FKs.
                with closing(sqlite3.connect(db)) as conn:
                    with conn:
                        conn.execute(clause)
                current = migration._file_hash(db)
                with self.assertRaisesRegex(migration.MigrationError, "INTEGRITY|SCHEMA"):
                    migration.migrate(source, target)
                self.assertEqual(migration._file_hash(db), current)

    def test_historical_approval_may_not_advance_without_its_audit_event(self):
        source, _, pending, _ = self.legacy_platform_db()
        target = self.root / "published"
        migration.migrate(source, target)
        with closing(sqlite3.connect(target / DEMO_DATABASE)) as conn:
            raw = conn.execute("SELECT body FROM approvals WHERE task_id=?",
                               (pending["task_id"],)).fetchone()[0]
            approval = json.loads(raw)
            approval["state"] = "APPROVED"
            with conn:
                conn.execute("UPDATE approvals SET body=? WHERE approval_id=?",
                             (json.dumps(approval), approval["approval_id"]))
        with self.assertRaisesRegex(migration.MigrationError, "HISTORY_INTEGRITY_FAILED:approvals"):
            migration.migrate(source, target)

    def test_corrupted_evidence_is_refused_with_no_target_write(self):
        source = self.old_db()
        target = self.root / "published"
        migration.migrate(source, target)
        manifest = target / migration.MANIFEST
        intact = manifest.read_bytes()
        db = target / DEMO_DATABASE
        before = migration._file_hash(db)
        manifest.write_text('{"manifest_version":1}', encoding="utf-8")
        with self.assertRaisesRegex(migration.MigrationError, "MIGRATION_EVIDENCE_INVALID"):
            migration.migrate(source, target)
        self.assertEqual(migration._file_hash(db), before)
        manifest.write_bytes(intact)
        self.assertEqual(migration.migrate(source, target)["status"], "already_applied")

    def test_failure_before_publish_never_reports_applied_and_backup_recovers(self):
        source = self.old_db()
        target = self.root / "interrupted"

        def refuse_publish(staging, destination):
            self.assertEqual(json.loads((target / migration.REPORT).read_text())["status"],
                             "prepared")
            self.assertFalse(destination.exists())
            raise OSError("simulated publication failure")

        with patch.object(Path, "rename", refuse_publish):
            with self.assertRaisesRegex(OSError, "publication failure"):
                migration.migrate(source, target)
        self.assertEqual(json.loads((target / migration.REPORT).read_text())["status"], "failed")
        self.assertFalse((target / DEMO_DATABASE).exists())
        recovered = self.root / "recovered"
        backup = target / "source-backup.sqlite3"
        self.assertEqual(migration.migrate(backup, recovered)["status"], "applied")
        self.assertEqual(migration.migrate(backup, recovered)["status"], "already_applied")

    def test_interrupted_report_after_publish_requires_verified_retry(self):
        source = self.old_db()
        target = self.root / "published"
        real = migration._write_json

        def interrupt_report(path, value):
            if value.get("status") == "applied":
                self.assertTrue((target / DEMO_DATABASE).is_file())
                raise KeyboardInterrupt
            real(path, value)

        with patch.object(migration, "_write_json", interrupt_report):
            with self.assertRaises(KeyboardInterrupt):
                migration.migrate(source, target)
        self.assertEqual(json.loads((target / migration.REPORT).read_text())["status"], "prepared")
        with self.assertRaises(DemoDatabaseError):
            Platform(target)
        db = target / DEMO_DATABASE
        before = migration._file_hash(db)
        self.assertEqual(migration.migrate(source, target)["status"], "already_applied")
        self.assertEqual(migration._file_hash(db), before)
        self.assertEqual(json.loads((target / migration.REPORT).read_text())["status"], "applied")
