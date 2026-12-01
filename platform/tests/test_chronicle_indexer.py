
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess

from core.chronicle_indexer import AXES, collect


def git(path, *args, date=None):
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    return subprocess.check_output(
        ["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@invalid", *args],
        env=env, text=True,
    ).strip()


def test_chronicle_preserves_cross_repo_time_stats_and_release(tmp_path):
    old = tmp_path / "jjh-builds-platform"
    branch = tmp_path / ".apex-phase35/worktree"
    prod = tmp_path / "v6-apex-prod"
    old.mkdir()
    git(old, "init", "-q")
    (old / "feature.txt").write_text("First feature\n", encoding="utf8")
    git(old, "add", "feature.txt")
    git(old, "commit", "-qm", "Bootstrap feature", date="2025-07-01T17:06:30-0400")
    origin = git(old, "rev-parse", "HEAD")
    branch.parent.mkdir()
    git(tmp_path, "clone", "-q", str(old), str(branch))
    git(tmp_path, "clone", "-q", str(old), str(prod))
    (branch / "feature.txt").write_text("Second feature\n", encoding="utf8")
    git(branch, "add", "feature.txt")
    git(branch, "commit", "-qm", "fix: branch feature", date="2025-07-03T14:19:34+0800")
    release = tmp_path / "studio/releases" / ("a" * 32) / "manifest.json"
    release.parent.mkdir(parents=True)
    release.write_text(json.dumps({"created_at": "2025-07-02T00:45:27+00:00", "files": {"index.html": "fixture"}}))
    db = tmp_path / "studio/background/phase2.sqlite3"
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE decision_spans(scope, trace_id, name, timestamp_ns, fields)")
        conn.execute("CREATE TABLE durable_events(kind, timestamp_ns, scope)")
        date = int(datetime.fromisoformat("2025-07-02T16:55:20+08:00").timestamp()) * 10**9
        conn.execute('INSERT INTO decision_spans VALUES (?,?,?,?,?)', ("demo", "trace", "wal.started", date, '{"wal_seq":12}'))
        conn.execute('INSERT INTO durable_events VALUES (?,?,?)', ("started", date, "demo"))
    conn.close()
    before = {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in (db, release)}
    data = collect(tmp_path / "studio", "demo", root=prod)
    assert data["axes"] == AXES
    assert data["counters"] == {"traces": 1, "spans": 1, "components": 1, "gpu": 0, "wal": 1, "durable_events": 1,
                                "commits": 2, "dev_days": 2}
    assert [source["count"] for source in data["sources"]] == [1, 2, 1]
    genesis, package, span, wal, feature = data["nodes"]
    assert genesis["time"] == "2025-07-02 05:06"
    assert len(genesis["evidence"][0]["sources"]) == 3
    assert genesis["id"] == origin
    assert package["time"] == "2025-07-02 08:45"
    assert span["time"] == wal["time"] == "2025-07-02 16:55"
    assert feature["time"] == "2025-07-03 14:19"
    assert (feature["evidence"][0]["files"], feature["evidence"][0]["added"], feature["evidence"][0]["removed"]) == (1, 1, 1)
    assert all(0 <= score <= 100 for node in data["nodes"] for score in node["scores"])
    assert before == {path: hashlib.sha256(path.read_bytes()).hexdigest() for path in before}
