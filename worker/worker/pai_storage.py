"""PAI 任务存储层：文件后端（默认）与显式 SQLite 后端。

设计约束
--------
* 默认后端必须与既有实现逐字节兼容：`runs/<task_id>/task.json`、`ledger.jsonl`、
  `run.log`、`result.json`、`asset-*.json` 等文件名与格式不变，`runs/_idem/`、
  `runs/_approvals/` 布局不变。
* SQLite 后端把小体积记录（task/事件/结果/审批/幂等索引/nonce）放进单个数据库，
  使「任务状态 + 结果 + 审计事件 + 运行日志」可以在**同一个事务**里提交或回滚。
* 两个后端暴露同一组方法；`Engine` 只依赖这组方法，不直接碰文件路径。
* 文件后端的 `transaction()` 只做进程内互斥（`RLock`），不提供跨进程原子性；
  这是既有行为，未在本轮改变（见 INTEGRATION.md「已知缺项」）。

边界：只读写调用方给出的工作区根目录；SQLite 文件路径由调用方校验后传入。
"""
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from pai_errors import ContractViolation

TASK_ID_RE = re.compile(r"tsk_[0-9a-f]{16}")
APPROVAL_ID_RE = re.compile(r"apr_[0-9a-f]{16}")

# SQLite 记录的表；schema 版本写在 meta 表里，便于未来迁移。
SQLITE_SCHEMA_VERSION = "1"
SQLITE_INIT_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    body    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    task_id  TEXT NOT NULL,
    seq      INTEGER NOT NULL,
    event_id TEXT NOT NULL UNIQUE,
    body     TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
CREATE TABLE IF NOT EXISTS artifacts (
    task_id TEXT NOT NULL,
    name    TEXT NOT NULL,
    body    TEXT NOT NULL,
    PRIMARY KEY (task_id, name)
);
CREATE TABLE IF NOT EXISTS artifact_lines (
    task_id TEXT NOT NULL,
    name    TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    body    TEXT NOT NULL,
    PRIMARY KEY (task_id, name, seq)
);
CREATE TABLE IF NOT EXISTS logs (
    task_id TEXT NOT NULL,
    seq     INTEGER NOT NULL,
    line    TEXT NOT NULL,
    PRIMARY KEY (task_id, seq)
);
CREATE TABLE IF NOT EXISTS idem (
    key_hash    TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    request_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    approval_id TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL,
    body        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nonces (
    nonce   TEXT PRIMARY KEY,
    used_at TEXT NOT NULL
);
"""


def validate_task_id(task_id):
    """任务 ID 只接受固定格式，避免用 ID 拼路径或拼 SQL 时越界。"""
    if not isinstance(task_id, str) or not TASK_ID_RE.fullmatch(task_id):
        raise ContractViolation("BAD_TASK_ID")


def validate_approval_id(approval_id):
    if not isinstance(approval_id, str) or not APPROVAL_ID_RE.fullmatch(approval_id):
        raise ContractViolation("BAD_APPROVAL_ID")


def _dump(obj, indent=None):
    if indent is None:
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return json.dumps(obj, ensure_ascii=False, indent=indent)


# ---------------------------------------------------------------- 文件后端
class FileStore:
    """默认后端：沿用既有 `runs/` 文件布局，行为与改造前一致。"""

    kind = "file"

    def __init__(self, root):
        self.root = Path(root)
        self.runs = self.root / "runs"
        for sub in ("", "_idem", "_approvals"):
            (self.runs / sub).mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()

    # ---- 事务：仅进程内互斥，不改变既有落盘顺序
    @contextmanager
    def transaction(self):
        with self.lock:
            yield self

    def close(self):
        return None

    # ---- 路径（既有测试直接使用 store.runs / store.task_dir）
    def task_dir(self, task_id):
        validate_task_id(task_id)
        return self.runs / task_id

    def task_path(self, task_id):
        return self.task_dir(task_id) / "task.json"

    def write_json(self, path, obj):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(_dump(obj, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    # ---- 任务
    def read_task(self, task_id):
        path = self.task_path(task_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def write_task(self, task):
        self.write_json(self.task_path(task["task_id"]), task)

    def task_exists(self, task_id):
        return self.task_path(task_id).exists()

    # ---- 审计事件
    def read_events(self, task_id):
        path = self.task_dir(task_id) / "ledger.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def count_events(self, task_id):
        path = self.task_dir(task_id) / "ledger.jsonl"
        if not path.exists():
            return 0
        return sum(1 for line in path.read_text(encoding="utf-8").splitlines()
                   if line.strip())

    def append_event(self, task_id, event):
        path = self.task_dir(task_id) / "ledger.jsonl"
        seen = set()
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    seen.add(json.loads(line)["event_id"])
        if event["event_id"] in seen:
            return False
        with path.open("a", encoding="utf-8") as handle:
            handle.write(_dump(event) + "\n")
        return True

    # ---- 结果等 JSON 产物
    def write_artifact(self, task_id, name, obj):
        self.write_json(self.task_dir(task_id) / name, obj)

    def read_artifact(self, task_id, name):
        path = self.task_dir(task_id) / name
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def artifact_exists(self, task_id, name):
        return (self.task_dir(task_id) / name).exists()

    # ---- JSONL 产物（effect journal）
    def append_artifact_line(self, task_id, name, obj):
        path = self.task_dir(task_id) / name
        with path.open("a", encoding="utf-8") as handle:
            handle.write(_dump(obj) + "\n")

    def read_artifact_lines(self, task_id, name):
        path = self.task_dir(task_id) / name
        if not path.exists():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ---- 运行日志
    def append_log(self, task_id, line):
        with (self.task_dir(task_id) / "run.log").open("a",
                                                       encoding="utf-8") as handle:
            handle.write(line + "\n")

    def read_log(self, task_id):
        path = self.task_dir(task_id) / "run.log"
        if not path.exists():
            return []
        return path.read_text(encoding="utf-8").splitlines()

    # ---- 幂等索引
    def _idem_path(self, key_hash):
        return self.runs / "_idem" / (key_hash + ".json")

    def get_request_index(self, key_hash):
        path = self._idem_path(key_hash)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))["task_id"]

    def put_request_index(self, key_hash, task_id, request_key):
        self.write_json(self._idem_path(key_hash), {
            "task_id": task_id,
            "request_key": request_key,
        })

    # ---- 审批
    def _approval_path(self, approval_id):
        validate_approval_id(approval_id)
        return self.runs / "_approvals" / (approval_id + ".json")

    def write_approval(self, approval):
        self.write_json(self._approval_path(approval["approval_id"]), approval)

    def read_approval(self, approval_id):
        try:
            path = self._approval_path(approval_id)
        except ContractViolation:
            return None
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def consume_nonce(self, nonce, used_at):
        """nonce 单次使用：文件独占创建，天然跨进程互斥。"""
        used = self.runs / "_approvals" / ("nonce-" + nonce + ".used")
        try:
            handle = os.open(str(used), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(handle)
        except FileExistsError:
            return False
        return True

    # ---- 枚举
    def list_task_ids(self):
        if not self.runs.is_dir():
            return []
        return sorted(directory.name for directory in self.runs.iterdir()
                      if directory.is_dir() and TASK_ID_RE.fullmatch(directory.name))


# ---------------------------------------------------------------- SQLite 后端
class SqliteStore:
    """显式 SQLite 后端：任务/结果/审计/日志同事务提交。

    所有写操作都经由 `transaction()`，最外层用 `BEGIN IMMEDIATE` 取得写锁，
    因此同一数据库上的多个 CLI 进程会串行化写入；读操作在 WAL 下读取已提交快照。
    每个进程持有自己的连接（`pai_cli.py` 每个子命令就是一个进程）。
    """

    kind = "sqlite"

    def __init__(self, root, db_path):
        self.root = Path(root)
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # 兼容属性：SQLite 后端不在这里放任务文件
        self.runs = self.root / "runs"
        self.lock = threading.RLock()
        self._txn_depth = 0
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=10, isolation_level=None,
            check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute("PRAGMA busy_timeout = 10000")
            self._set_wal_with_retry()
            self._conn.execute("PRAGMA synchronous = FULL")
            self._init_schema()
        except BaseException:
            # 初始化失败时显式关连接，避免留下打开的句柄/锁。
            self._conn.close()
            self._conn = None
            raise

    def _set_wal_with_retry(self, timeout_s=2.0, delay=0.05):
        """并发启库时切 WAL 可能与另一个进程的初始化撞上并瞬时返回 BUSY。

        `PRAGMA journal_mode=WAL` 在某些 SQLite 版本/竞态下不会走 busy handler，
        直接报 "database is locked"。这里做**按耗时上界**的有界重试（默认约 2s 内），
        超过就如实抛出；不引入无限等待或后台重试。单次 PRAGMA 仍受
        `busy_timeout=10000` 约束，所以最坏耗时是“一次 busy_timeout + 2s”。
        """
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                message = str(exc).lower()
                if ("locked" not in message and "busy" not in message) \
                        or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)

    # ---- 初始化/关闭
    def _init_schema(self):
        with self.transaction():
            for statement in SQLITE_INIT_SQL.split(";"):
                if statement.strip():
                    self._conn.execute(statement)
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', ?)",
                    (SQLITE_SCHEMA_VERSION,))
            elif row["value"] != SQLITE_SCHEMA_VERSION:
                raise RuntimeError(
                    "SQLITE_SCHEMA_MISMATCH: db=" + str(row["value"]) +
                    " expected=" + SQLITE_SCHEMA_VERSION)

    def close(self):
        with self.lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def _check_open(self):
        if self._conn is None:
            raise RuntimeError("SQLITE_STORE_CLOSED")

    # ---- 事务
    @contextmanager
    def transaction(self):
        with self.lock:
            self._check_open()
            if self._txn_depth == 0:
                self._conn.execute("BEGIN IMMEDIATE")
                self._txn_depth = 1
                try:
                    yield self
                except BaseException:
                    self._txn_depth = 0
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
                else:
                    self._txn_depth = 0
                    self._conn.execute("COMMIT")
            else:
                self._txn_depth += 1
                try:
                    yield self
                finally:
                    self._txn_depth -= 1

    # ---- 任务
    def read_task(self, task_id):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT body FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        return json.loads(row["body"]) if row is not None else None

    def write_task(self, task):
        validate_task_id(task["task_id"])
        body = _dump(task, indent=2)
        with self.transaction():
            self._conn.execute(
                "INSERT INTO tasks(task_id, body) VALUES(?, ?) "
                "ON CONFLICT(task_id) DO UPDATE SET body = excluded.body",
                (task["task_id"], body))

    def task_exists(self, task_id):
        return self.read_task(task_id) is not None

    # ---- 审计事件
    def read_events(self, task_id):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            rows = self._conn.execute(
                "SELECT body FROM events WHERE task_id = ? ORDER BY seq",
                (task_id,)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def count_events(self, task_id):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM events WHERE task_id = ?",
                (task_id,)).fetchone()
        return int(row["n"])

    def append_event(self, task_id, event):
        validate_task_id(task_id)
        with self.transaction():
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO events(task_id, seq, event_id, body) "
                "VALUES(?, ?, ?, ?)",
                (task_id, event["seq"], event["event_id"], _dump(event)))
        return cursor.rowcount > 0

    # ---- JSON 产物
    def write_artifact(self, task_id, name, obj):
        validate_task_id(task_id)
        body = _dump(obj, indent=2)
        with self.transaction():
            self._conn.execute(
                "INSERT INTO artifacts(task_id, name, body) VALUES(?, ?, ?) "
                "ON CONFLICT(task_id, name) DO UPDATE SET body = excluded.body",
                (task_id, name, body))

    def read_artifact(self, task_id, name):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT body FROM artifacts WHERE task_id = ? AND name = ?",
                (task_id, name)).fetchone()
        return json.loads(row["body"]) if row is not None else None

    def artifact_exists(self, task_id, name):
        return self.read_artifact(task_id, name) is not None

    # ---- JSONL 产物
    def append_artifact_line(self, task_id, name, obj):
        validate_task_id(task_id)
        with self.transaction():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS n FROM artifact_lines "
                "WHERE task_id = ? AND name = ?", (task_id, name)).fetchone()
            self._conn.execute(
                "INSERT INTO artifact_lines(task_id, name, seq, body) "
                "VALUES(?, ?, ?, ?)",
                (task_id, name, int(row["n"]) + 1, _dump(obj)))

    def read_artifact_lines(self, task_id, name):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            rows = self._conn.execute(
                "SELECT body FROM artifact_lines WHERE task_id = ? AND name = ? "
                "ORDER BY seq", (task_id, name)).fetchall()
        return [json.loads(row["body"]) for row in rows]

    # ---- 运行日志
    def append_log(self, task_id, line):
        validate_task_id(task_id)
        with self.transaction():
            row = self._conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS n FROM logs WHERE task_id = ?",
                (task_id,)).fetchone()
            self._conn.execute(
                "INSERT INTO logs(task_id, seq, line) VALUES(?, ?, ?)",
                (task_id, int(row["n"]) + 1, line))

    def read_log(self, task_id):
        validate_task_id(task_id)
        with self.lock:
            self._check_open()
            rows = self._conn.execute(
                "SELECT line FROM logs WHERE task_id = ? ORDER BY seq",
                (task_id,)).fetchall()
        return [row["line"] for row in rows]

    # ---- 幂等索引
    def get_request_index(self, key_hash):
        with self.lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT task_id FROM idem WHERE key_hash = ?",
                (key_hash,)).fetchone()
        return row["task_id"] if row is not None else None

    def put_request_index(self, key_hash, task_id, request_key):
        validate_task_id(task_id)
        with self.transaction():
            self._conn.execute(
                "INSERT INTO idem(key_hash, task_id, request_key) VALUES(?, ?, ?)",
                (key_hash, task_id, request_key))

    # ---- 审批与 nonce
    def write_approval(self, approval):
        validate_approval_id(approval["approval_id"])
        body = _dump(approval, indent=2)
        with self.transaction():
            self._conn.execute(
                "INSERT INTO approvals(approval_id, task_id, body) "
                "VALUES(?, ?, ?) ON CONFLICT(approval_id) "
                "DO UPDATE SET body = excluded.body",
                (approval["approval_id"], approval["task_id"], body))

    def read_approval(self, approval_id):
        try:
            validate_approval_id(approval_id)
        except ContractViolation:
            return None
        with self.lock:
            self._check_open()
            row = self._conn.execute(
                "SELECT body FROM approvals WHERE approval_id = ?",
                (approval_id,)).fetchone()
        return json.loads(row["body"]) if row is not None else None

    def consume_nonce(self, nonce, used_at):
        """nonce 单次使用由主键唯一约束保证；跨进程安全。"""
        with self.transaction():
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO nonces(nonce, used_at) VALUES(?, ?)",
                (nonce, used_at))
        return cursor.rowcount > 0

    # ---- 枚举
    def list_task_ids(self):
        with self.lock:
            self._check_open()
            rows = self._conn.execute(
                "SELECT task_id FROM tasks ORDER BY task_id").fetchall()
        return [row["task_id"] for row in rows]


def open_store(root, backend="file", db_path=None):
    """按显式后端名构造存储；默认仍是文件后端。"""
    if backend == "file":
        if db_path is not None:
            raise ContractViolation("DB_REQUIRES_SQLITE")
        return FileStore(root)
    if backend == "sqlite":
        if db_path is None:
            raise ContractViolation("DB_PATH_REQUIRED")
        return SqliteStore(root, db_path)
    raise ContractViolation("UNKNOWN_BACKEND", backend)