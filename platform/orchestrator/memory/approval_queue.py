"""Human approval and privacy-aware ShipGate indexing."""

import json
import re
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from uuid import uuid4

from shipgate.core import memory as index

from orchestrator.core.event_bus import EventBus, EventStoreSubscriber, LedgerFileSubscriber, PlatformEvent
from orchestrator.state.event_store import _replace_file
from .hierarchical_store import (
    ACTIVE, ARCHIVES, INDEXED, append_text, archive_text, make_entry,
    parse_memory_text, read_memory, tags_list,
)

UI_TASK = re.compile(r"\b(?:ui|ux|frontend|front-end|css|styles?|mobile|responsive|layout)\b|前端|移动端|样式|界面|布局", re.I)


def audited(operation):
    def decorate(method):
        @wraps(method)
        def execute(self, *args, **kwargs):
            run_id = uuid4().hex
            try:
                result = method(self, *args, **kwargs)
            except Exception:
                self.bus.emit(PlatformEvent("memory", run_id, worker="memory",
                                            action=operation, status="FAIL"))
                raise
            action = operation
            if operation == "memory-decide":
                action = "memory-approve" if result["status"] == "approved" else "memory-reject"
            self.bus.emit(PlatformEvent("memory", run_id, worker="memory", action=action, status="PASS"))
            return result
        return execute
    return decorate


class MemoryStore:
    def __init__(self, root, database, *, bus=None):
        self.root = Path(root).resolve()
        self.directory = self.root / "memories"
        self.db = database
        self.bus = bus if bus is not None else EventBus(EventStoreSubscriber(self.root),
                                                        LedgerFileSubscriber(self.root))

    def path(self, name, allowed=ACTIVE):
        if name not in allowed:
            raise ValueError("Unknown memory file")
        path = self.directory / name
        if self.directory.is_symlink() or path.is_symlink():
            raise ValueError("Memory files cannot be symbolic links")
        return path

    @contextmanager
    def _change(self):
        # The SQLite write lock serializes file and index changes across processes.
        with self.db.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            originals = {}

            def save(path, text):
                parse_memory_text(text)
                old = path.read_bytes() if path.exists() else None
                originals.setdefault(path, old)
                path.parent.mkdir(parents=True, exist_ok=True)
                _replace_file(path, text.encode("utf-8"))
                if path.name in INDEXED:
                    self._index(connection, path, text)

            try:
                yield connection, save
                connection.commit()
            except BaseException:
                connection.rollback()
                for path, original in reversed(list(originals.items())):
                    _replace_file(path, original)
                raise

    def _index(self, connection, path, text):
        index.initialize(connection)
        # Index a separate source label from legacy imports so old entries cannot
        # contaminate the external context query.
        source = index.governed_source(path)
        chunks = index.governed_chunks(parse_memory_text(text))
        # Remove earlier direct imports of this layer or its archive.
        index.replace_chunks(connection, str(path), [])
        index.replace_chunks(connection, str(path.with_name(f"{path.stem}-archive.md")), [])
        index.replace_chunks(connection, source, chunks)


    @audited("memory-files")
    def files(self):
        with self._change():
            rows = []
            for name in (*ACTIVE, *ARCHIVES):
                text = read_memory(self.path(name, (*ACTIVE, *ARCHIVES)))
                rows.append({"name": name, "raw": text, "entries": parse_memory_text(text),
                             "archived": name in ARCHIVES})
            return rows

    @audited("memory-save")
    def save(self, name, text):
        with self._change() as (_, save):
            save(self.path(name), text)
        return {"name": name, "entries": parse_memory_text(text)}

    @audited("memory-add")
    def add(self, name, content, tags="", local_only=False):
        entry = make_entry(content, tags, local_only)
        path = self.path(name)
        with self._change() as (_, save):
            save(path, append_text(read_memory(path), entry))
        return entry

    @audited("memory-archive")
    def archive(self, name, identifier):
        path = self.path(name)
        archive = self.path(name.replace(".md", "-archive.md"), ARCHIVES)
        with self._change() as (connection, save):
            active, archived, entry = archive_text(read_memory(path), read_memory(archive), identifier)
            parse_memory_text(archived)
            save(path, active)
            save(archive, archived)
            if identifier.startswith("mem_proposal_") and identifier[13:].isdigit():
                connection.execute(
                    "UPDATE memory_proposals SET status='archived' WHERE id=? AND status='approved' AND target_file=?",
                    (int(identifier[13:]), name),
                )
        return entry

    @audited("memory-propose")
    def propose(self, target_file, content, tags="", local_only=False, source_event_id="", reason=""):
        self.path(target_file)
        entry = make_entry(content, tags, local_only)
        with self._change() as (connection, _):
            if source_event_id:
                prior = connection.execute(
                    "SELECT * FROM memory_proposals WHERE source_event_id=?", (source_event_id,),
                ).fetchone()
                if prior is not None:
                    return dict(prior)
            return dict(connection.execute("""
                INSERT INTO memory_proposals(target_file,content,tags,local_only,source_event_id,reason)
                VALUES (?,?,?,?,?,?) RETURNING *
                """, (target_file, entry["content"], ",".join(entry["tags"]),
                      int(local_only), source_event_id, reason)).fetchone())

    @audited("memory-proposals")
    def proposals(self, status="pending"):
        if status not in ("pending", "approved", "rejected", "archived"):
            raise ValueError("Invalid proposal status")
        with self.db.connect() as connection:
            count = connection.execute("SELECT count(*) FROM memory_proposals WHERE status='pending'").fetchone()[0]
            rows = connection.execute("SELECT * FROM memory_proposals WHERE status=? ORDER BY id", (status,))
            return {"proposals": [dict(row) for row in rows], "unread_count": count}

    @audited("memory-decide")
    def decide(self, identifier, action, target_file=None):
        if type(identifier) is not int or not 1 <= identifier <= 2**63 - 1:
            raise ValueError("Invalid proposal ID")
        if action not in ("approve", "reject"):
            raise ValueError("Invalid proposal decision")
        with self._change() as (connection, save):
            row = connection.execute("SELECT * FROM memory_proposals WHERE id=?", (identifier,)).fetchone()
            if row is None:
                raise LookupError("Memory proposal not found")
            if row["status"] != "pending":
                raise ValueError("Memory proposal has already been reviewed")
            name = target_file or row["target_file"]
            path = self.path(name)
            if action == "approve":
                # The stable identifier links a reviewed proposal to its formal entry.
                entry = make_entry(row["content"], row["tags"], bool(row["local_only"]),
                                   f"mem_proposal_{identifier}")
                save(path, append_text(read_memory(path), entry))
            return dict(connection.execute("""
                UPDATE memory_proposals SET status=?,target_file=?,reviewed_at=CURRENT_TIMESTAMP
                WHERE id=? RETURNING *
                """, ("approved" if action == "approve" else "rejected", name, identifier)).fetchone())

    @audited("memory-context")
    def context(self, task):
        with self._change() as (connection, _):
            names = ("AGENTS.md", "KEY.md", "USER.md") if UI_TASK.search(task) else ("AGENTS.md", "KEY.md")
            sections = {}
            for name in names:
                entries = parse_memory_text(read_memory(self.path(name)))
                sections[name] = [entry["content"] for entry in entries if entry["scope"] == "global"]
            path = self.path("MEMORY.md")
            self._index(connection, path, read_memory(path))
            hits = index.recall_from(connection, task, 3, sources={index.governed_source(path)})["results"]
            sections["MEMORY.md"] = [json.loads(hit["content"])["content"] for hit in hits]
            return sections
