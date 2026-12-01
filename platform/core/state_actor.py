"""Bounded, single-writer SQLite WAL transactions for Studio state."""

import asyncio
from concurrent.futures import Future
from contextlib import closing
from pathlib import Path
from queue import Empty, Full, Queue
import sqlite3
from threading import Lock, Thread, current_thread
from time import monotonic

from .quota_router import checked_quota_path


class StateActor:
    _actors = {}
    _registry = Lock()

    @classmethod
    def at(cls, path):
        path = checked_quota_path(Path(path))
        with cls._registry:
            actor = cls._actors.get(path)
            if actor is None:
                actor = cls._actors[path] = cls(path)
            return actor

    def __init__(self, path, *, batch_size=64, batch_time=.001, capacity=4096):
        self.path = checked_quota_path(Path(path))
        self._queue = Queue(capacity)
        self._batch_size = batch_size
        self._batch_time = batch_time
        self._gate = Lock()
        self._worker = None
        self._closed = False
        self._boot = Future()
        self.batches = 0
        self.committed = 0

    def submit(self, operation):
        result = Future()
        with self._gate:
            if self._closed or current_thread() is self._worker:
                raise RuntimeError("State actor is closed or called recursively")
            if self._worker is None:
                self._worker = Thread(target=self._serve, name="studio-state-writer", daemon=True)
                self._worker.start()
        self._boot.result()
        with self._gate:
            if self._closed:
                raise RuntimeError("State actor is closed")
            try:
                self._queue.put_nowait((operation, result))
            except Full:
                raise RuntimeError("State actor capacity exhausted") from None
        return result

    def write(self, operation):
        return self.submit(operation).result()

    async def awrite(self, operation):
        return await asyncio.shield(asyncio.wrap_future(self.submit(operation)))

    def read(self, operation):
        with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return operation(db)

    def _serve(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, isolation_level=None, timeout=10)) as db:
                db.row_factory = sqlite3.Row
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise RuntimeError("SQLite WAL is unavailable")
                db.execute("PRAGMA synchronous=NORMAL")
                db.execute("PRAGMA foreign_keys=ON")
                self._boot.set_result(None)
                while True:
                    first = self._queue.get()
                    if first is None:
                        break
                    batch = [first]
                    deadline = monotonic() + self._batch_time
                    while len(batch) < self._batch_size:
                        remaining = deadline - monotonic()
                        if remaining <= 0:
                            break
                        try:
                            item = self._queue.get(timeout=remaining)
                        except Empty:
                            break
                        if item is None:
                            self._commit(db, batch)
                            return
                        batch.append(item)
                    self._commit(db, batch)
        except BaseException as exc:
            if not self._boot.done():
                self._boot.set_exception(exc)
            else:
                with self._gate:
                    self._closed = True
                    while not self._queue.empty():
                        item = self._queue.get_nowait()
                        if item is not None and not item[1].done():
                            item[1].set_exception(exc)

    def _commit(self, db, batch):
        results = []
        try:
            db.execute("BEGIN IMMEDIATE")
            for operation, future in batch:
                db.execute("SAVEPOINT actor_request")
                try:
                    value = operation(db)
                except BaseException as exc:
                    db.execute("ROLLBACK TO actor_request")
                    results.append((future, False, exc))
                else:
                    results.append((future, True, value))
                db.execute("RELEASE actor_request")
            db.execute("COMMIT")
        except BaseException as exc:
            if db.in_transaction:
                db.execute("ROLLBACK")
            results = [(future, False, exc) for _, future in batch]
        else:
            self.batches += 1
            self.committed += sum(success for _, success, _ in results)
        for future, success, result in results:
            if not future.cancelled():
                (future.set_result if success else future.set_exception)(result)

    def close(self):
        with self._gate:
            if self._closed:
                return
            self._closed = True
            worker = self._worker
        if worker is not None and self._boot.result() is None:
            self._queue.put(None)
            worker.join()
        with self._registry:
            if self._actors.get(self.path) is self:
                del self._actors[self.path]


def initialize(db, statements):
    """Issue DDL inside the actor transaction without executescript's implicit COMMIT."""
    for statement in statements:
        db.execute(statement)
