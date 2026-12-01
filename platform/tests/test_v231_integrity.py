"""Synthetic-DB coverage for V2.3.1 P1-3: migration 0003 reopen integrity.

Every test uses a temporary directory and a synthetic Demo database. Nothing
touches production data, the network, or another teammate's files.
"""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from core.service import Platform
from core.storage import DEMO_DATABASE
from core import v23_schema, v231_integrity


# Frozen at baseline e96f058: 0003 is immutable and must stay byte-identical.
BASELINE_0003_OBJECTS = ("v23_migration", "v23_agents", "v23_workflows", "v23_executions",
                         "v23_audit", "v23_one_task", "v23_one_agent", "v23_queue")
BASELINE_0003_CHECKSUM = "484508325564ad42988e2e567a6e226ac3e16864980d8aa004fe1c777a65a505"
NOW = 1000.0
REPO_ROOT = Path(__file__).resolve().parents[1]


class MigrationIntegrityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    # ------------------------------------------------------------- fixtures
    def open_database(self, name="data"):
        platform = Platform(self.root / name)
        self.addCleanup(platform.close)
        return platform, platform.engine.store

    @staticmethod
    def migrate(store, now=NOW):
        return v23_schema.migrate_extension(store, now)

    @staticmethod
    def append_audit(store, count=1, event="audit.test", detail=None):
        identifiers = []
        with store.transaction():
            for index in range(count):
                cursor = store._conn.execute(
                    """INSERT INTO v23_audit(project,task_id,actor,event,detail,at)
                       VALUES (?,?,?,?,?,?)""",
                    ("demo", None, "tester", event,
                     json.dumps(detail if detail is not None else {"n": index}), NOW + index))
                identifiers.append(cursor.lastrowid)
        return identifiers

    @staticmethod
    def backup_name(store):
        return store._conn.execute("SELECT backup_name FROM v23_migration").fetchone()[0]

    @staticmethod
    def database_file(store):
        return store.root / DEMO_DATABASE

    @staticmethod
    def strip_evidence(store):
        """Turn a hardened database back into a V2.3.0 database (0003 only)."""
        with store.transaction():
            connection = store._conn
            objects = v231_integrity.integrity_objects(connection)
            for kind, name in objects:
                if kind == "trigger":
                    connection.execute('DROP TRIGGER "%s"' % name)
            for kind, name in objects:
                if kind == "table":
                    connection.execute('DROP TABLE "%s"' % name)

    @staticmethod
    def counts(store):
        connection = store._conn
        return {
            "audit": connection.execute("SELECT COUNT(*) FROM v23_audit").fetchone()[0],
            "manifest": connection.execute(
                "SELECT COUNT(*) FROM v231e_audit_manifest").fetchone()[0],
            "backups": connection.execute("SELECT COUNT(*) FROM v231e_backup").fetchone()[0],
            "ledger": connection.execute("SELECT COUNT(*) FROM v231e_migration").fetchone()[0],
            "migration": tuple(connection.execute(
                """SELECT step,checksum,backup_name,backup_sha256 FROM v23_migration"""
            ).fetchone()),
        }

    @staticmethod
    def file_sha256(path):
        digest = hashlib.sha256()
        with path.open("rb") as reader:
            for block in iter(lambda: reader.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def backup_files(self):
        return sorted(path.name for path in self.root.rglob("v23-before-*.sqlite3"))

    def inspect(self):
        return subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "core.v231_integrity",
             "inspect", str(self.root / "data")],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=120)

    def assert_healthy(self, store, now=NOW):
        report = self.migrate(store, now)
        self.assertEqual(report["status"], v231_integrity.STATUS_HEALTHY, report)
        return report

    # ------------------------------------------------------- fresh / reopen
    def test_fresh_migration_returns_healthy_report_and_keeps_0003_immutable(self):
        _, store = self.open_database()
        report = self.assert_healthy(store)
        self.assertEqual(report["step"], v231_integrity.STEP)
        self.assertIsInstance(report["checks"], dict)
        # 0003 stays byte-identical to the baseline.
        self.assertEqual(tuple(v23_schema.DDL), BASELINE_0003_OBJECTS)
        self.assertEqual(v23_schema.CHECKSUM, BASELINE_0003_CHECKSUM)
        objects = v23_schema.extension_objects(store._conn)
        self.assertEqual({name for _, name in objects}, set(BASELINE_0003_OBJECTS))
        # Evidence objects are namespaced away from the immutable 0003 catalog.
        evidence = v231_integrity.integrity_objects(store._conn)
        self.assertTrue(evidence)
        self.assertFalse({name for _, name in evidence} & {name for _, name in objects})
        # Backup identity is recorded and corresponds to 0003 and to the file.
        migration = store._conn.execute(
            "SELECT backup_name,backup_sha256 FROM v23_migration").fetchone()
        backup = store._conn.execute(
            "SELECT backup_id,step,backup_name,sha256,size FROM v231e_backup").fetchone()
        self.assertRegex(backup[0], r"^bkp_[0-9a-f]{32}$")
        self.assertEqual(backup[1], v231_integrity.STEP)
        self.assertEqual(backup[2], migration[0])
        self.assertEqual(backup[3], migration[1])
        path = self.root / "data" / migration[0]
        self.assertTrue(path.is_file())
        self.assertEqual(backup[4], path.stat().st_size)
        with closing(sqlite3.connect(str(path))) as backup_db:
            self.assertEqual(v23_schema.extension_objects(backup_db), {})
        ledger = store._conn.execute("SELECT step,checksum FROM v231e_migration").fetchone()
        self.assertEqual(tuple(ledger), (v231_integrity.STEP, v231_integrity.CHECKSUM))

    def test_reopen_is_healthy_and_accepts_legitimate_new_audit_rows(self):
        _, store = self.open_database()
        self.assert_healthy(store)
        first = self.append_audit(store, 2)
        report = self.assert_healthy(store, NOW + 10)
        audit = report["checks"]["audit_manifest"]
        self.assertEqual((audit["audit_rows"], audit["manifest_rows"]), (2, 2))
        second = self.append_audit(store, 3, event="audit.later")
        report = self.assert_healthy(store, NOW + 20)
        audit = report["checks"]["audit_manifest"]
        self.assertEqual((audit["audit_rows"], audit["manifest_rows"]), (5, 5))
        origins = {row[0] for row in store._conn.execute(
            "SELECT origin FROM v231e_audit_manifest")}
        self.assertEqual(origins, {"appended"})
        anchored = {row[0] for row in store._conn.execute(
            "SELECT audit_id FROM v231e_audit_manifest")}
        self.assertEqual(anchored, set(first + second))

    def test_failed_fresh_migration_rolls_back_evidence_tables(self):
        _, store = self.open_database()
        with patch.dict(v23_schema.DDL, {"v23_failure": "CREATE FAIL"}):
            with self.assertRaises(sqlite3.OperationalError):
                self.migrate(store)
        with store.transaction():
            self.assertEqual(v23_schema.extension_objects(store._conn), {})
            self.assertEqual(v231_integrity.integrity_objects(store._conn), {})
        self.assert_healthy(store)

    # --------------------------------------------------------------- backup
    def test_backup_missing_is_degraded_and_never_rewrites_the_database(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        backup = self.root / "data" / self.backup_name(store)
        database = self.database_file(store)
        before = self.counts(store)
        platform.close()
        database_hash = self.file_sha256(database)
        moved = backup.with_name(backup.name + ".moved")
        backup.rename(moved)
        _, reopened = self.open_database()
        report = self.migrate(reopened, NOW + 10)
        self.assertEqual(report["status"], v231_integrity.STATUS_DEGRADED)
        self.assertIn("BACKUP_MISSING", report["checks"]["backup"]["codes"])
        # Nothing was repaired or recreated, and the database bytes are intact.
        self.assertEqual(self.counts(reopened), before)
        self.assertEqual(self.file_sha256(database), database_hash)
        self.assertFalse(backup.exists())
        self.assertTrue(moved.exists())
        self.assertEqual(self.backup_files(), [])

    def test_backup_hash_mismatch_is_degraded(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        backup = self.root / "data" / self.backup_name(store)
        platform.close()
        payload = bytearray(backup.read_bytes())
        payload[len(payload) // 2] ^= 0xFF
        backup.write_bytes(bytes(payload))
        _, reopened = self.open_database()
        report = self.migrate(reopened, NOW + 10)
        self.assertEqual(report["status"], v231_integrity.STATUS_DEGRADED)
        self.assertIn("BACKUP_SHA256_MISMATCH", report["checks"]["backup"]["codes"])

    def test_backup_size_mismatch_is_degraded(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        backup = self.root / "data" / self.backup_name(store)
        platform.close()
        payload = backup.read_bytes()
        backup.write_bytes(payload[:-1])
        _, reopened = self.open_database()
        report = self.migrate(reopened, NOW + 10)
        self.assertEqual(report["status"], v231_integrity.STATUS_DEGRADED)
        self.assertIn("BACKUP_SIZE_MISMATCH", report["checks"]["backup"]["codes"])

    def test_temporary_backup_unavailability_preserves_database_and_recovers(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        backup = self.root / "data" / self.backup_name(store)
        database = self.database_file(store)
        before = self.counts(store)
        platform.close()
        before_hash = self.file_sha256(database)
        moved = backup.with_name(backup.name + ".moved")
        backup.rename(moved)
        _, reopened = self.open_database()
        self.assertEqual(self.migrate(reopened, NOW + 10)["status"],
                         v231_integrity.STATUS_DEGRADED)
        self.assertEqual(self.file_sha256(database), before_hash)
        self.assertEqual(self.counts(reopened), before)
        moved.rename(backup)
        self.assert_healthy(reopened, NOW + 20)
        self.assertEqual(self.file_sha256(database), before_hash)

    # --------------------------------------------------------------- audit
    def test_deleted_historical_audit_row_requires_recovery(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        identifiers = self.append_audit(store, 3)
        self.strip_evidence(store)
        platform.close()
        # Reopen a V2.3.0 database: evidence is bootstrapped from history.
        bootstrap, reopened = self.open_database()
        self.assert_healthy(reopened, NOW + 10)
        origins = {row[0] for row in reopened._conn.execute(
            "SELECT origin FROM v231e_audit_manifest")}
        self.assertEqual(origins, {"historical"})
        with reopened.transaction():
            reopened._conn.execute("DELETE FROM v23_audit WHERE id=?", (identifiers[1],))
        database = self.database_file(reopened)
        bootstrap.close()
        damaged_hash = self.file_sha256(database)
        evidence, damaged = self.open_database()
        with self.assertRaises(v231_integrity.RecoveryRequired) as raised:
            self.migrate(damaged, NOW + 20)
        report = raised.exception.report
        self.assertEqual(report["status"], v231_integrity.STATUS_RECOVERY_REQUIRED)
        audit = report["checks"]["audit_manifest"]
        self.assertEqual(audit["missing_total"], 1)
        self.assertEqual([row["audit_id"] for row in audit["missing"]], [identifiers[1]])
        # Evidence preservation: the missing row is neither recreated nor is
        # anything else written while the database is in recovery.
        self.assertEqual(self.counts(damaged)["audit"], 2)
        self.assertEqual(self.counts(damaged)["manifest"], 3)
        self.assertFalse(damaged._conn.execute(
            "SELECT 1 FROM v23_audit WHERE id=?", (identifiers[1],)).fetchone())
        evidence.close()
        self.assertEqual(self.file_sha256(database), damaged_hash)

    def test_modified_historical_audit_row_requires_recovery(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        identifiers = self.append_audit(store, 2, detail={"marker": "original"})
        self.strip_evidence(store)
        platform.close()
        bootstrap, reopened = self.open_database()
        self.assert_healthy(reopened, NOW + 10)
        with reopened.transaction():
            reopened._conn.execute(
                "UPDATE v23_audit SET detail=? WHERE id=?",
                (json.dumps({"marker": "tampered"}), identifiers[0]))
        bootstrap.close()
        _, damaged = self.open_database()
        with self.assertRaises(v231_integrity.RecoveryRequired) as raised:
            self.migrate(damaged, NOW + 20)
        audit = raised.exception.report["checks"]["audit_manifest"]
        self.assertEqual(audit["modified_total"], 1)
        self.assertEqual(audit["modified"][0]["audit_id"], identifiers[0])
        self.assertEqual(json.loads(audit["modified"][0]["detail"]), {"marker": "original"})

    def test_manifest_evidence_enables_manual_recovery_without_auto_repair(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        identifiers = self.append_audit(store, 2, detail={"marker": "evidence"})
        self.strip_evidence(store)
        platform.close()
        bootstrap, reopened = self.open_database()
        self.assert_healthy(reopened, NOW + 10)
        with reopened.transaction():
            reopened._conn.execute("DELETE FROM v23_audit WHERE id=?", (identifiers[0],))
        bootstrap.close()
        _, damaged = self.open_database()
        with self.assertRaises(v231_integrity.RecoveryRequired) as raised:
            self.migrate(damaged, NOW + 20)
        preserved = raised.exception.report["checks"]["audit_manifest"]["missing"][0]
        # Operator recovery drill: restore exactly the anchored row. The test
        # plays the operator; the module itself never writes it back.
        with damaged.transaction():
            damaged._conn.execute(
                """INSERT INTO v23_audit(id,project,task_id,actor,event,detail,at)
                   VALUES (?,?,?,?,?,?,?)""",
                (preserved["audit_id"], preserved["project"], preserved["task_id"],
                 preserved["actor"], preserved["event"], preserved["detail"],
                 preserved["at"]))
        self.assert_healthy(damaged, NOW + 30)

    def test_unanchored_audit_row_is_integrity_failed(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        # Simulate an insert that bypassed the append trigger, then restore the
        # trigger with byte-identical SQL so the catalog itself still matches.
        with store.transaction():
            connection = store._conn
            connection.execute('DROP TRIGGER "v231e_manifest_append"')
            connection.execute(
                """INSERT INTO v23_audit(project,task_id,actor,event,detail,at)
                   VALUES (?,?,?,?,?,?)""", ("demo", None, "tester", "bypass", "{}", NOW))
            connection.execute(v231_integrity.TRIGGERS["v231e_manifest_append"])
        platform.close()
        _, reopened = self.open_database()
        with self.assertRaises(v231_integrity.IntegrityFailed) as raised:
            self.migrate(reopened, NOW + 10)
        report = raised.exception.report
        self.assertEqual(report["status"], v231_integrity.STATUS_INTEGRITY_FAILED)
        self.assertEqual(report["checks"]["audit_manifest"]["unanchored_total"], 1)

    def test_manifest_is_append_only_and_catalog_tamper_is_integrity_failed(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        self.append_audit(store, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            with store.transaction():
                store._conn.execute("UPDATE v231e_audit_manifest SET detail='rewritten'")
        with self.assertRaises(sqlite3.IntegrityError):
            with store.transaction():
                store._conn.execute("DELETE FROM v231e_audit_manifest")
        self.assertEqual(store._conn.execute(
            "SELECT COUNT(*) FROM v231e_audit_manifest").fetchone()[0], 1)
        with store.transaction():
            store._conn.execute('DROP TRIGGER "v231e_manifest_no_delete"')
        platform.close()
        _, reopened = self.open_database()
        with self.assertRaises(v231_integrity.IntegrityFailed) as raised:
            self.migrate(reopened, NOW + 10)
        report = raised.exception.report
        self.assertEqual(report["status"], v231_integrity.STATUS_INTEGRITY_FAILED)
        self.assertIn("EVIDENCE_CATALOG_MISMATCH", report["fatal"])

    # ------------------------------------------------------- legacy upgrade
    def test_legacy_v230_database_bootstraps_evidence_once(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        identifiers = self.append_audit(store, 2)
        self.strip_evidence(store)
        platform.close()
        # Before the one-time upgrade the inspector reports DEGRADED, not a
        # crash and not a silent HEALTHY.
        prebootstrap = v231_integrity.inspect_root(self.root / "data")
        self.assertEqual(prebootstrap["status"], v231_integrity.STATUS_DEGRADED)
        self.assertIn("EVIDENCE_NOT_INSTALLED", prebootstrap["degradations"])
        bootstrap, reopened = self.open_database()
        self.assert_healthy(reopened, NOW + 10)
        detail = json.loads(reopened._conn.execute(
            "SELECT detail FROM v231e_migration").fetchone()[0])
        self.assertTrue(detail["bootstrap"])
        self.assertEqual(detail["audit_backfilled"], 2)
        self.assertTrue(detail["backup_recorded"])
        origins = {row[0] for row in reopened._conn.execute(
            "SELECT origin FROM v231e_audit_manifest")}
        self.assertEqual(origins, {"historical"})
        self.assertEqual(reopened._conn.execute(
            "SELECT COUNT(*) FROM v231e_backup").fetchone()[0], 1)
        # Later appends are anchored by the trigger and stay HEALTHY.
        self.append_audit(reopened, 1, event="after.bootstrap")
        report = self.assert_healthy(reopened, NOW + 20)
        self.assertEqual(report["checks"]["audit_manifest"]["audit_rows"],
                         len(identifiers) + 1)

    def test_legacy_bootstrap_with_missing_backup_reports_degraded(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        self.append_audit(store, 1)
        backup = self.root / "data" / self.backup_name(store)
        self.strip_evidence(store)
        platform.close()
        moved = backup.with_name(backup.name + ".moved")
        backup.rename(moved)
        bootstrap, reopened = self.open_database()
        report = self.migrate(reopened, NOW + 10)
        self.assertEqual(report["status"], v231_integrity.STATUS_DEGRADED)
        self.assertIn("BACKUP_MISSING", report["checks"]["backup"]["codes"])
        # The evidence layer is still installed (future appends are anchored)
        # but the unavailable backup is never fabricated.
        self.assertTrue(v231_integrity.integrity_objects(reopened._conn))
        self.assertEqual(reopened._conn.execute(
            "SELECT COUNT(*) FROM v231e_backup").fetchone()[0], 0)
        self.assertEqual(reopened._conn.execute(
            "SELECT COUNT(*) FROM v231e_audit_manifest").fetchone()[0], 1)
        database = self.database_file(reopened)
        bootstrap.close()
        evidence_hash = self.file_sha256(database)
        again, reopened_again = self.open_database()
        self.assertEqual(self.migrate(reopened_again, NOW + 20)["status"],
                         v231_integrity.STATUS_DEGRADED)
        again.close()
        self.assertEqual(self.file_sha256(database), evidence_hash)

    # ------------------------------------------------------- read-only CLI
    def test_inspect_cli_reports_healthy_and_recovery_without_writing(self):
        platform, store = self.open_database()
        self.assert_healthy(store)
        identifiers = self.append_audit(store, 2)
        healthy = self.inspect()
        self.assertEqual(healthy.returncode, 0, healthy.stderr)
        report = json.loads(healthy.stdout)
        self.assertEqual(report["status"], v231_integrity.STATUS_HEALTHY)
        self.assertEqual(report["checks"]["audit_manifest"]["audit_rows"], 2)
        with store.transaction():
            store._conn.execute("DELETE FROM v23_audit WHERE id=?", (identifiers[1],))
        platform.close()
        database = self.root / "data" / DEMO_DATABASE
        damaged_hash = self.file_sha256(database)
        damaged = self.inspect()
        self.assertEqual(damaged.returncode, 2, damaged.stderr)
        report = json.loads(damaged.stdout)
        self.assertEqual(report["status"], v231_integrity.STATUS_RECOVERY_REQUIRED)
        audit = report["checks"]["audit_manifest"]
        self.assertEqual(audit["missing_total"], 1)
        self.assertEqual(audit["missing"][0]["audit_id"], identifiers[1])
        self.assertEqual(self.file_sha256(database), damaged_hash)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as readonly:
            self.assertEqual(readonly.execute(
                "SELECT COUNT(*) FROM v23_audit").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()