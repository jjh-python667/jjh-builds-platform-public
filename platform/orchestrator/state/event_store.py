"""Immutable Git and handoff history for the M3 time machine."""

import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


SCHEMA = """
CREATE TABLE IF NOT EXISTS timeline_events (
    event_id TEXT PRIMARY KEY,
    timeline_id TEXT NOT NULL DEFAULT 'main',
    parent_event_id TEXT DEFAULT NULL,
    git_branch TEXT NOT NULL,
    git_commit TEXT NOT NULL,
    state_name TEXT NOT NULL,
    worker TEXT NOT NULL,
    action TEXT NOT NULL,
    handoff_snapshot_path TEXT DEFAULT '',
    handoff_sha256 TEXT DEFAULT '',
    screenshot_refs TEXT DEFAULT '[]',
    verdict TEXT NOT NULL DEFAULT 'RUNNING',
    duration_sec REAL NOT NULL DEFAULT 0,
    cost_cny REAL NOT NULL DEFAULT 0,
    metadata_json TEXT DEFAULT '{}',
    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_timeline_lookup
    ON timeline_events(timeline_id, created_at);
CREATE TABLE IF NOT EXISTS journal_position (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    byte_offset INTEGER NOT NULL
);
"""

FIELDS = (
    "event_id", "timeline_id", "parent_event_id", "git_branch", "git_commit",
    "state_name", "worker", "action", "handoff_snapshot_path", "handoff_sha256",
    "screenshot_refs", "verdict", "duration_sec", "cost_cny", "metadata_json",
    "created_at",
)
INSERT = (
    f"INSERT INTO timeline_events ({', '.join(FIELDS)}) "
    f"VALUES ({', '.join('?' for _ in FIELDS)})"
)
EVENT_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}")
RUNTIME_FILES = {"state/events.db", "state/events.db-wal", "state/events.db-shm",
                 "logs/events.jsonl"}
SNAPSHOT_FILE = re.compile(r"history/snapshots/[A-Za-z0-9_-]+_HANDOFF\.md")


def _runtime_file(name):
    return name in RUNTIME_FILES or SNAPSHOT_FILE.fullmatch(name)


class TimeTravelError(RuntimeError):
    """An event or repository state prevents the requested operation."""


def git(root, *args, check=True, timeout=60):
    try:
        result = subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise TimeTravelError(f"git {args[0]} timed out") from None
    if check and result.returncode:
        raise TimeTravelError(result.stderr.strip() or f"git {args[0]} failed")
    return result


def _retry_locked(operation, *args):
    for attempt in range(5):
        try:
            return operation(*args)
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.02 * 2 ** attempt)


def _replace_file(path, content, *, temp_suffix=""):
    if content is None:
        _retry_locked(path.unlink, True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=temp_suffix, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            _retry_locked(temporary.unlink, True)
            raise
    try:
        _retry_locked(temporary.replace, path)
    finally:
        _retry_locked(temporary.unlink, True)


def _decode(row):
    event = dict(row)
    event["screenshot_refs"] = json.loads(event["screenshot_refs"])
    event["metadata_json"] = json.loads(event["metadata_json"])
    return event


def _insert(db, event):
    row = dict(event)
    for field in ("screenshot_refs", "metadata_json"):
        row[field] = json.dumps(row[field], ensure_ascii=False, allow_nan=False)
    db.execute(INSERT, tuple(row[field] for field in FIELDS))


class EventStore:
    def __init__(self, repo_root):
        self.root = Path(repo_root).resolve()
        self.db_path = self.root / "state" / "events.db"
        self.log_path = self.root / "logs" / "events.jsonl"
        self.handoff = self.root / "HANDOFF.md"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _transaction(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            self._replay(db)
            yield db
            db.commit()
        finally:
            _retry_locked(db.close)

    @staticmethod
    def _set_position(db, offset):
        db.execute(
            "INSERT OR REPLACE INTO journal_position VALUES (1, ?)", (offset,),
        )

    def _replay(self, db):
        position = db.execute("SELECT byte_offset FROM journal_position").fetchone()
        offset = position[0] if position else 0
        if not self.log_path.exists():
            if offset:
                raise TimeTravelError("Event journal is missing")
            return
        with self.log_path.open("r+b") as stream:
            if stream.seek(0, os.SEEK_END) < offset:
                raise TimeTravelError("Event journal is shorter than its committed position")
            stream.seek(offset)
            while line := stream.readline():
                if not line.endswith(b"\n"):
                    # A process interrupted during append can leave a partial last line.
                    stream.truncate(offset)
                    stream.flush()
                    os.fsync(stream.fileno())
                    break
                try:
                    event = json.loads(line.decode("utf-8"))
                    _insert(db, event)
                except (ValueError, TypeError, KeyError, sqlite3.IntegrityError) as exc:
                    raise TimeTravelError(f"Invalid event journal entry at byte {offset}") from exc
                offset = stream.tell()
            self._set_position(db, offset)

    def _append(self, db, event):
        line = (json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        _insert(db, event)
        with self.log_path.open("ab") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
            self._set_position(db, stream.tell())
        return event

    def _branch(self):
        return git(self.root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()

    def _working_handoff(self):
        if self.handoff.is_symlink() or (self.handoff.exists() and not self.handoff.is_file()):
            raise TimeTravelError("HANDOFF.md must be a regular file")
        return self.handoff.read_bytes() if self.handoff.exists() else None

    def _timeline_for_branch(self, db, branch):
        row = db.execute(
            "SELECT timeline_id FROM timeline_events WHERE git_branch = ? "
            "ORDER BY rowid DESC LIMIT 1", (branch,),
        ).fetchone()
        return row[0] if row else "main"

    @staticmethod
    def _tip(db, timeline_id):
        row = db.execute(
            "SELECT event_id FROM timeline_events WHERE timeline_id = ? "
            "ORDER BY rowid DESC LIMIT 1", (timeline_id,),
        ).fetchone()
        return row[0] if row else None

    @staticmethod
    def _get(db, event_id):
        row = db.execute(
            "SELECT * FROM timeline_events WHERE event_id = ?", (event_id,),
        ).fetchone()
        if row is None:
            raise TimeTravelError(f"Unknown event: {event_id}")
        return _decode(row)

    def _record(
        self, db, state_name, worker, action, *, timeline_id=None,
        parent_event_id=None, verdict="RUNNING", duration_sec=0, cost_cny=0,
        screenshot_refs=None, metadata=None, occurred_at=None, require_git=True, capture_checkout=True,
    ):
        if verdict not in {"PASS", "FAIL", "ABORTED", "RUNNING"}:
            raise TimeTravelError(f"Invalid verdict: {verdict}")
        for value in (duration_sec, cost_cny):
            if not math.isfinite(value) or value < 0:
                raise TimeTravelError("Duration and cost must be finite and nonnegative")
        if screenshot_refs is not None and not isinstance(screenshot_refs, list):
            raise TimeTravelError("Screenshot references must be a list")
        if metadata is not None and not isinstance(metadata, dict):
            raise TimeTravelError("Metadata must be an object")
        json.dumps([screenshot_refs, metadata], ensure_ascii=False, allow_nan=False)
        branch, commit = "", ""
        if capture_checkout and (require_git or (self.root / ".git").exists()):
            revision = git(self.root, "rev-parse", "HEAD", check=require_git)
            if revision.returncode == 0:
                commit = revision.stdout.strip()
                branch = self._branch()
        timeline_id = timeline_id or (self._timeline_for_branch(db, branch) if branch else "main")
        parent_event_id = parent_event_id or self._tip(db, timeline_id)
        if parent_event_id is not None:
            self._get(db, parent_event_id)

        now = occurred_at or datetime.now(timezone.utc)
        event_id = f"evt_{now:%Y%m%d_%H%M%S}_{uuid4().hex}"
        snapshot_path = ""
        digest = ""
        content = self._working_handoff() if capture_checkout else None
        if content is not None:
            relative = Path("history") / "snapshots" / f"{event_id}_HANDOFF.md"
            snapshot = self.root / relative
            snapshot.parent.mkdir(parents=True, exist_ok=True)
            with snapshot.open("xb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            snapshot_path = relative.as_posix()
            digest = hashlib.sha256(content).hexdigest()
        return self._append(db, {
            "event_id": event_id,
            "timeline_id": timeline_id,
            "parent_event_id": parent_event_id,
            "git_branch": branch,
            "git_commit": commit,
            "state_name": state_name,
            "worker": worker,
            "action": action,
            "handoff_snapshot_path": snapshot_path,
            "handoff_sha256": digest,
            "screenshot_refs": screenshot_refs or [],
            "verdict": verdict,
            "duration_sec": duration_sec,
            "cost_cny": cost_cny,
            "metadata_json": metadata or {},
            "created_at": now.isoformat(timespec="microseconds"),
        })

    def record_event(self, state_name, worker, action, **details):
        """Record the current HEAD and handoff, linking to the timeline tip by default."""
        with self._transaction() as db:
            return self._record(db, state_name, worker, action, **details)

    def timeline(self, limit=20, timeline_id="main"):
        """Return the latest events in oldest-to-newest causal insertion order."""
        if limit < 1:
            raise TimeTravelError("Timeline limit must be positive")
        with self._transaction() as db:
            rows = db.execute(
                "SELECT * FROM timeline_events WHERE timeline_id = ? "
                "ORDER BY rowid DESC LIMIT ?", (timeline_id, limit),
            ).fetchall()
            return [_decode(row) for row in reversed(rows)]

    def _snapshot(self, event):
        if not event["handoff_snapshot_path"]:
            return None
        event_id = event["event_id"]
        if not EVENT_ID.fullmatch(event_id):
            raise TimeTravelError("Invalid snapshot event ID")
        relative = Path("history") / "snapshots" / f"{event_id}_HANDOFF.md"
        path = self.root / relative
        if Path(event["handoff_snapshot_path"]) != relative or path.resolve() != path:
            raise TimeTravelError(f"Invalid snapshot path for {event_id}")
        try:
            content = path.read_bytes()
        except FileNotFoundError as exc:
            raise TimeTravelError(f"Missing handoff snapshot for {event_id}") from exc
        if hashlib.sha256(content).hexdigest() != event["handoff_sha256"]:
            raise TimeTravelError(f"Handoff snapshot checksum mismatch for {event_id}")
        return content

    def _require_clean(self, *, managed_handoff=False):
        entries = git(
            self.root, "status", "--porcelain=v1", "-z",
            "--untracked-files=all", "--ignore-submodules=none",
        ).stdout.split("\0")
        if any(entry and not (
            (entry.startswith("?? ") and _runtime_file(entry[3:]))
            or (managed_handoff and entry in {" M HANDOFF.md", "?? HANDOFF.md", " D HANDOFF.md"})
        ) for entry in entries):
            raise TimeTravelError("Working tree has uncommitted changes")

    def _commit(self, event):
        commit = event["git_commit"]
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise TimeTravelError("Invalid recorded Git commit")
        return git(self.root, "rev-parse", "--verify", f"{commit}^{{commit}}").stdout.strip()

    def _restore_commit(self, event):
        commit = self._commit(event)
        entries = git(self.root, "ls-tree", "-r", "-z", "--name-only", commit).stdout.split("\0")
        if any(_runtime_file(name) or name in {"state", "logs", "history", "history/snapshots"}
               for name in entries):
            raise TimeTravelError("Target commit overlaps time machine storage")
        if any(name.startswith("HANDOFF.md/") for name in entries):
            raise TimeTravelError("Target commit uses HANDOFF.md as a directory")
        return commit

    def rewind(self, event_id, *, force=False):
        with self._transaction() as db:
            target = self._get(db, event_id)
            if not force:
                try:
                    self._require_clean()
                except TimeTravelError as exc:
                    raise TimeTravelError(f"{exc}. Use --force to rewind anyway.") from exc
            content = self._snapshot(target)
            commit = self._restore_commit(target)
            self._working_handoff()
            timeline_id = self._timeline_for_branch(db, self._branch())
            archive = f"archive/before-rewind-{datetime.now():%Y%m%d_%H%M%S}"
            candidate = archive
            while git(self.root, "show-ref", "--verify", "--quiet",
                      f"refs/heads/{candidate}", check=False).returncode == 0:
                candidate = f"{archive}-{uuid4().hex[:8]}"
            git(self.root, "branch", candidate, "HEAD")
            git(self.root, "reset", "--hard", commit)
            _replace_file(self.handoff, content)
            return self._record(
                db, "SYSTEM_REWIND", "system", "rewind", timeline_id=timeline_id,
                metadata={"rewound_to": event_id, "archive_branch": candidate},
            )

    def fork(self, event_id, *, note):
        if not note.strip():
            raise TimeTravelError("Fork note must not be blank")
        with self._transaction() as db:
            target = self._get(db, event_id)
            current_handoff = self._working_handoff()
            branch = self._branch()
            tip_id = self._tip(db, self._timeline_for_branch(db, branch))
            tip = self._get(db, tip_id) if tip_id else None
            managed_handoff = (
                tip is not None and tip["git_branch"] == branch
                and tip["state_name"] in {"FORKED", "SYSTEM_REWIND"}
                and current_handoff == self._snapshot(tip)
            )
            self._require_clean(managed_handoff=managed_handoff)
            content = self._snapshot(target) or b""
            commit = self._restore_commit(target)
            timeline_id = uuid4().hex
            heading = ("## 分叉策略说明: " + " ".join(note.splitlines()) + "\n\n").encode("utf-8")
            if managed_handoff:
                # The current handoff is already preserved by the operation that restored it.
                tracked = git(
                    self.root, "ls-files", "--error-unmatch", "--", "HANDOFF.md", check=False,
                ).returncode == 0
                if tracked:
                    git(self.root, "restore", "--worktree", "--", "HANDOFF.md")
                else:
                    _replace_file(self.handoff, None)
            try:
                git(self.root, "switch", "--no-overwrite-ignore", "-c", f"fork/{timeline_id}", commit)
            except TimeTravelError:
                if managed_handoff:
                    _replace_file(self.handoff, current_handoff)
                raise
            _replace_file(self.handoff, heading + content)
            return self._record(
                db, "FORKED", "system", "fork", timeline_id=timeline_id,
                parent_event_id=event_id, metadata={"note": note},
            )

    def blame(self, failed_event_id):
        with self._transaction() as db:
            failed = self._get(db, failed_event_id)
            if failed["verdict"] != "FAIL":
                raise TimeTravelError("Blame requires a FAIL event")
            current = failed
            seen = {failed_event_id}
            while parent_id := current["parent_event_id"]:
                if parent_id in seen:
                    raise TimeTravelError("Cycle in event ancestry")
                seen.add(parent_id)
                current = self._get(db, parent_id)
                if current["timeline_id"] == failed["timeline_id"] and current["verdict"] == "PASS":
                    break
            else:
                raise TimeTravelError("No PASS ancestor on the same timeline")

            commits = (self._commit(current), self._commit(failed))
            before = (self._snapshot(current) or b"").decode("utf-8", errors="replace")
            after = (self._snapshot(failed) or b"").decode("utf-8", errors="replace")
            return {
                "failed_event_id": failed_event_id,
                "baseline_event_id": current["event_id"],
                "timeline_id": failed["timeline_id"],
                "diff_stat": git(self.root, "diff", "--stat", *commits, "--").stdout,
                "changed_files": git(
                    self.root, "diff", "--name-only", "--no-renames", "-z", *commits, "--",
                ).stdout.split("\0")[:-1],
                "handoff_diff": "".join(difflib.unified_diff(
                    before.splitlines(keepends=True), after.splitlines(keepends=True),
                    fromfile=f"{current['event_id']}/HANDOFF.md",
                    tofile=f"{failed_event_id}/HANDOFF.md",
                )),
            }
