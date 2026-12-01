"""SQLite storage shared by the M7 service and offline commands."""

import sqlite3
from contextlib import closing, contextmanager
from importlib.resources import files
from pathlib import Path


class GovernanceDatabase:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as connection:
            connection.executescript(files("orchestrator").joinpath("m7_schema.sql").read_text(encoding="utf-8"))

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=5)) as connection:
            connection.row_factory = sqlite3.Row
            with connection:
                yield connection
