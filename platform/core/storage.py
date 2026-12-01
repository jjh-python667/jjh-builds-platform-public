"""SQLite boundary for the loopback prototype. The imported Worker is unchanged."""

from contextlib import contextmanager
import json
import sqlite3
import stat
from threading import RLock

from worker.worker import pai_worker as worker


class StoreUnavailable(RuntimeError):
    pass


class DemoDatabaseError(ValueError):
    pass


DEMO_FORMAT = 2
DEMO_DATABASE = "v22-mock.sqlite3"
MIGRATION_LOG_SQL = """CREATE TABLE demo_schema_migrations (
    migration_id TEXT PRIMARY KEY, source_format INTEGER NOT NULL,
    target_format INTEGER NOT NULL, source_digest TEXT NOT NULL,
    backup_sha256 TEXT NOT NULL, applied_at TEXT NOT NULL,
    checksum TEXT NOT NULL, result TEXT NOT NULL CHECK(result = 'applied'))"""


def create_project_tables(conn, project, version):
    conn.execute(
        """CREATE TABLE demo_project (
           singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
           project TEXT NOT NULL, format INTEGER NOT NULL)""")
    conn.execute("INSERT INTO demo_project VALUES (1, ?, ?)", (project, version))
    conn.execute(
        """CREATE TABLE demo_tasks (
           task_id TEXT PRIMARY KEY REFERENCES tasks(task_id),
           project TEXT NOT NULL)""")
    conn.execute(
        """CREATE TABLE demo_dispatches (
           project TEXT NOT NULL, agent TEXT NOT NULL, request_key TEXT NOT NULL,
           fingerprint TEXT NOT NULL, response TEXT NOT NULL,
           PRIMARY KEY(project, agent, request_key))""")


class DemoStore(worker.pai_storage.SqliteStore):
    def __init__(self, root, project):
        self.root = root
        self.runs = root / "runs"
        self.db_path = root / DEMO_DATABASE
        self.project = project
        self.lock = RLock()
        self._txn_depth = 0
        root.mkdir(parents=True, exist_ok=True)
        try:
            info = self.db_path.lstat()
        except FileNotFoundError:
            if (root / "migration.json").exists():
                raise DemoDatabaseError("MIGRATION_DESTINATION_INCOMPLETE") from None
        else:
            if (not stat.S_ISREG(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise DemoDatabaseError("DEMO_DATABASE_PATH_REJECTED")
        report = root / "migration.json"
        if report.exists():
            try:
                status = json.loads(report.read_text(encoding="utf-8")).get("status")
            except (OSError, ValueError, AttributeError) as error:
                raise DemoDatabaseError("MIGRATION_REPORT_INVALID") from error
            if status != "applied":
                raise DemoDatabaseError("MIGRATION_DESTINATION_INCOMPLETE")
        self._conn = sqlite3.connect(str(self.db_path), timeout=10,
                                     isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._initialize_demo()
            self._set_wal_with_retry()
            self._conn.execute("PRAGMA synchronous = FULL")
        except BaseException:
            self._discard_connection()
            raise

    def _initialize_demo(self):
        with self.transaction():
            exists = self._conn.execute(
                "SELECT name FROM sqlite_master WHERE name NOT GLOB 'sqlite_*' LIMIT 1"
            ).fetchone()
            if exists is None:
                super()._init_schema()
                create_project_tables(self._conn, self.project, DEMO_FORMAT)
                self._conn.execute(MIGRATION_LOG_SQL)
            elif not self._is_demo():
                raise DemoDatabaseError("DEMO_DATABASE_IDENTITY_MISMATCH")

    def _is_demo(self):
        names = {row[0] for row in self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"demo_project", "demo_tasks", "demo_dispatches", "demo_schema_migrations", "meta"} <= names:
            return False
        marker = self._conn.execute(
            "SELECT project, format FROM demo_project WHERE singleton = 1").fetchone()
        version = self._conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        return (marker is not None and tuple(marker) == (self.project, DEMO_FORMAT)
                and version is not None and version[0] == worker.pai_storage.SQLITE_SCHEMA_VERSION)

    def _discard_connection(self):
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _check_open(self):
        if self._conn is None:
            raise StoreUnavailable("DEMO_STORAGE_UNAVAILABLE")

    @contextmanager
    def transaction(self):
        with self.lock:
            self._check_open()
            if self._txn_depth:
                # Worker helpers join the caller's transaction.
                yield self
                return

            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._txn_depth = 1
                yield self
                conn.execute("COMMIT")
            except BaseException:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except sqlite3.Error:
                    self._discard_connection()
                raise
            finally:
                self._txn_depth = 0

    def register_task(self, task_id):
        self._conn.execute("INSERT INTO demo_tasks VALUES (?, ?)", (task_id, self.project))

    def owns_task(self, task_id):
        return self._conn.execute(
            "SELECT 1 FROM demo_tasks WHERE task_id=? AND project=?",
            (task_id, self.project)).fetchone() is not None

    def project_task_ids(self):
        return [row[0] for row in self._conn.execute(
            "SELECT task_id FROM demo_tasks WHERE project=?", (self.project,))]

    def workflow_task(self, task_id):
        if self._conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v23_workflows'").fetchone():
            return self._conn.execute(
                "SELECT 1 FROM v23_workflows WHERE task_id=?", (task_id,)).fetchone() is not None
        return False

    def dispatch_receipt(self, agent, key):
        return self._conn.execute(
            """SELECT fingerprint, response FROM demo_dispatches
               WHERE project=? AND agent=? AND request_key=?""",
            (self.project, agent, key)).fetchone()

    def save_dispatch_receipt(self, agent, key, fingerprint, response):
        self._conn.execute(
            "INSERT INTO demo_dispatches VALUES (?, ?, ?, ?, ?)",
            (self.project, agent, key, fingerprint, json.dumps(response)))
