from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from worker.worker import pai_worker as worker

from core import migrate as migration
from core.service import Platform
from core.storage import DEMO_DATABASE, DemoDatabaseError, create_project_tables


def seed_old_database(directory, project, version):
    path = directory / DEMO_DATABASE
    engine = worker.Engine(directory, store=worker.pai_storage.SqliteStore(directory, path))
    store = engine.store
    try:
        with store.transaction():
            if version:
                create_project_tables(store._conn, project, version)
            for index, scenario in enumerate(("noop", "review", "fail", "review", "noop")):
                task, _ = engine.create({"request_key": worker.digest([project, index])[7:], "action": {
                    "kind": "demo.noop", "target_scope": ["repo:" + project],
                    "params": {"note": scenario}, "inputs_digest": "sha256:" + "0" * 64}})
                task_id = task["task_id"]
                if version:
                    store._conn.execute("INSERT INTO demo_tasks VALUES (?, ?)", (task_id, project))
                task = engine.enqueue(task_id)
                if scenario == "review":
                    task, _ = engine.request_approval(task_id)
                if index == 1:
                    engine.grant_approval(task_id, expires_in_s=3600)
                if index in (0, 1):
                    _, task = engine.run(task_id, worker.Broker())
                    if version:
                        approval = store.read_approval(task["approval_ref"]) if task["approval_ref"] else None
                        response = {
                            "task_id": task_id, "project_id": project, "scenario": scenario,
                            "state": task["state"], "revision": task["revision"],
                            "attempt": task["attempt"], "created_at": task["created_at"],
                            "updated_at": task["updated_at"], "error_code": None,
                            "approval": {"approval_id": approval["approval_id"], "state": approval["state"]}
                            if approval else None,
                        }
                        store._conn.execute("INSERT INTO demo_dispatches VALUES (?, ?, ?, ?, ?)", (
                            project, ("mock-local", "mock-alternate")[index],
                            worker.sha256_hex(f"shared-key-{index}".encode()),
                            worker.digest({"task_id": None}), json.dumps(response)))
                if index == 2:
                    task = engine.claim(task_id)
                    engine.fail(task_id, task["revision"], "SYNTHETIC_FAILURE")
            if version:
                store._conn.execute("INSERT INTO demo_dispatches VALUES (?, ?, ?, ?, ?)", (
                    project, "mock-local", worker.sha256_hex(b"empty-key"),
                    worker.digest({"task_id": None}), "null"))
    finally:
        engine.close()
    return path


class MigrationTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def assert_copied(self, plan, source_version):
        self.assertEqual(plan["source_format"], source_version)
        self.assertEqual(plan["target_format"], 2)
        self.assertEqual(plan["after"]["tasks"]["rows"], 5)
        self.assertEqual(plan["after"]["approvals"]["rows"], 2)
        self.assertEqual(plan["after"]["nonces"]["rows"], 1)
        self.assertEqual(plan["after"]["events"]["rows"], 19)
        self.assertEqual(plan["after"]["demo_tasks"]["rows"], 5)
        self.assertEqual(plan["after"]["demo_dispatches"]["rows"], 3 if source_version else 0)
        for table, summary in plan["before"].items():
            if table != "demo_project":
                self.assertEqual(plan["after"][table], summary)

    def test_two_project_fixtures_preserve_tasks_audit_approval_and_receipts(self):
        for project in ("demo", "other"):
            with self.subTest(project=project):
                source = seed_old_database(self.root / ("old-" + project), project, 1)
                before = migration._file_hash(source)
                dest = self.root / ("new-" + project)
                first = migration.migrate(source, dest, project)
                self.assert_copied(first, 1)
                self.assertEqual(migration._file_hash(source), before)
                self.assertEqual(first["backup_sha256"], migration._file_hash(dest / "source-backup.sqlite3"))
                db = dest / DEMO_DATABASE
                final = migration._file_hash(db)
                self.assertEqual(migration.migrate(source, dest, project)["status"], "already_applied")
                self.assertEqual(migration._file_hash(db), final)
                with closing(sqlite3.connect(db)) as conn:
                    self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                    self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
                    states = [json.loads(row[0])["state"] for row in conn.execute("SELECT body FROM tasks")]
                    self.assertCountEqual(states, ["SUCCEEDED", "SUCCEEDED", "QUEUED",
                                                   "AWAITING_APPROVAL", "FAILED"])
                    self.assertEqual(conn.execute("SELECT count(*) FROM demo_schema_migrations").fetchone()[0], 1)
                if project == "demo":
                    platform = Platform(dest)
                    try:
                        self.assertEqual(platform.dispatch_next("shared-key-0")["state"], "SUCCEEDED")
                        self.assertIsNone(platform.dispatch_next("empty-key"))
                    finally:
                        platform.close()

    def test_legacy_requires_explicit_attestation_and_creates_no_fake_receipts(self):
        source = seed_old_database(self.root / "legacy", "demo", 0)
        dest = self.root / "new"
        with self.assertRaisesRegex(migration.MigrationError, "LEGACY_SOURCE_NOT_APPROVED"):
            migration.migrate(source, dest)
        self.assertFalse(dest.exists())
        with self.assertRaises(DemoDatabaseError):
            Platform(source.parent)
        self.assert_copied(migration.migrate(source, dest, approve_legacy=True), 0)

    def test_rejects_unrelated_legacy_even_with_attestation(self):
        source = seed_old_database(self.root / "foreign", "other", 0)
        with self.assertRaisesRegex(migration.MigrationError, "TASK_SOURCE_OR_STATE"):
            migration.migrate(source, self.root / "new", approve_legacy=True)
        self.assertFalse((self.root / "new" / DEMO_DATABASE).exists())

    def test_interruption_rolls_back_staging_and_fresh_destination_recovers(self):
        source = seed_old_database(self.root / "old", "demo", 1)
        dest = self.root / "interrupted"
        before = migration._file_hash(source)
        original = migration._upgrade

        def interrupted(*args):
            original(*args)
            raise KeyboardInterrupt

        with patch.object(migration, "_upgrade", side_effect=interrupted):
            with self.assertRaises(KeyboardInterrupt):
                migration.migrate(source, dest)
        self.assertEqual(migration._file_hash(source), before)
        self.assertEqual(json.loads((dest / "migration.json").read_text())["status"], "failed")
        self.assertFalse((dest / DEMO_DATABASE).exists())
        with closing(sqlite3.connect(dest / "staging.sqlite3")) as staging:
            self.assertEqual(staging.execute("SELECT format FROM demo_project").fetchone()[0], 1)
        with self.assertRaisesRegex(migration.MigrationError, "DESTINATION_INCOMPLETE"):
            migration.migrate(source, dest)
        with self.assertRaisesRegex(DemoDatabaseError, "MIGRATION_DESTINATION_INCOMPLETE"):
            Platform(dest)
        fresh = self.root / "recovered"
        self.assert_copied(migration.migrate(dest / "source-backup.sqlite3",
                                           fresh), 1)

    def test_provenance_mismatch_prevents_reapplying_to_existing_destination(self):
        source = seed_old_database(self.root / "old", "demo", 1)
        replacement = seed_old_database(self.root / "other-source", "demo", 1)
        dest = self.root / "new"
        migration.migrate(source, dest)
        before = migration._file_hash(dest / DEMO_DATABASE)
        with self.assertRaisesRegex(migration.MigrationError, "DESTINATION_PROVENANCE_MISMATCH"):
            migration.migrate(replacement, dest)
        self.assertEqual(migration._file_hash(dest / DEMO_DATABASE), before)

    def test_migration_rejects_preexisting_cross_project_ownership(self):
        source = seed_old_database(self.root / "old", "demo", 1)
        with closing(sqlite3.connect(source)) as conn:
            with conn:
                conn.execute("UPDATE demo_tasks SET project='other'")
        with self.assertRaisesRegex(migration.MigrationError, "TASK_OWNERSHIP_MISMATCH"):
            migration.migrate(source, self.root / "new")
