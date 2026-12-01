import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from threading import Barrier

import pytest

from orchestrator.cli import main
from orchestrator.racing import preview, racer
from orchestrator.state.event_store import EventStore, TimeTravelError, git


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.name", "Race Test")
    git(tmp_path, "config", "user.email", "race@example.invalid")
    (tmp_path / ".gitignore").write_text("/.worktrees/\n/history/\n/state/\n/logs/\n")
    (tmp_path / "HANDOFF.md").write_text("original handoff\n")
    (tmp_path / "index.html").write_text("base\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-m", "Base")
    return tmp_path


def page(workspace, text, markup=""):
    (workspace / "index.html").write_text(
        '<!doctype html><meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<main>{text}</main>{markup}', encoding="utf-8",
    )


def assert_cleanup(repo, report):
    worktrees = git(repo, "worktree", "list", "--porcelain").stdout
    assert sum(line.startswith("worktree ") for line in worktrees.splitlines()) == 1
    assert not (repo / ".worktrees" / report["race_id"]).exists()
    assert report["cleanup_errors"] == []
    urls = [lane["preview_url"] for lane in report["lanes"].values() if "preview_url" in lane]
    assert len(urls) == len(set(urls))
    for url in urls:
        with pytest.raises(urllib.error.URLError):
            urllib.request.urlopen(url, timeout=1)


def test_mobile_overflow_eliminates_lane_without_visual_final(repo, monkeypatch):
    barrier = Barrier(2, timeout=5)
    monkeypatch.setattr(preview.shutil, "which", lambda _: None)
    initial_head = git(repo, "rev-parse", "HEAD").stdout

    def worker(workspace, task, strategy, timeout):
        assert strategy in (workspace / "HANDOFF.md").read_text()
        assert task in (workspace / "HANDOFF.md").read_text()
        barrier.wait()
        page(workspace, strategy, '<div style="width:600px">Wide content</div>' if strategy == "wide" else "")

    def judge(*args):
        pytest.fail("A single hard-gate survivor requires no visual score")

    report = racer.run_race(repo, "responsive page", "wide", "fluid", worker=worker, judge=judge)
    assert report["winner"] == "b" and report["status"] == "pending_approval"
    assert report["decision"] == "hard_gate"
    assert report["lanes"]["a"]["gate"]["details"]["mobile"]["overflow_px"] > 0
    assert report["lanes"]["b"]["gate"]["passed"]
    assert git(repo, "rev-parse", "HEAD").stdout == initial_head
    assert_cleanup(repo, report)
    with pytest.raises(TimeTravelError, match="did not pass"):
        racer.approve_race(repo, report["race_id"], "/ok-a")
    approved = racer.approve_race(repo, report["race_id"], "/ok-b")
    assert approved["status"] == "merged" and approved["merged_lane"] == "b"
    assert "fluid" in (repo / "index.html").read_text()
    assert [event["action"] for event in EventStore(repo).timeline()] == ["race", "race_approval"]


@pytest.mark.parametrize("blocker, winner", [(False, "b"), (True, "a")])
def test_visual_final_merges_and_archives(repo, blocker, winner):
    def worker(workspace, task, strategy, timeout):
        page(workspace, strategy)
        (workspace / "LANE.txt").write_text(strategy)

    def judge(task, strategy, screenshots, prompt):
        assert "hero_and_hierarchy" in prompt
        assert set(screenshots) == {"desktop", "mobile"}
        assert all(Path(path).read_bytes().startswith(b"\x89PNG") for path in screenshots.values())
        scores = [3, 3, 4, 4] if strategy == "alpha" else [4, 4, 5, 5]
        issues = ([dict(severity="blocker", viewport="mobile", target="hero", problem="Clipped",
                        fix_hint="Use wrapping")] if blocker and strategy == "beta" else [])
        return {"verdict": "PASS", "scores": dict(zip(racer.SCORE_FIELDS, scores)), "issues": issues}

    report = racer.run_race(repo, "page", "alpha", "beta", worker=worker, judge=judge, auto_merge=True)
    assert report["status"] == "merged" and report["winner"] == winner
    assert [lane["visual"]["total"] for lane in report["lanes"].values()] == [14, 18]
    assert (repo / "LANE.txt").read_text() == {"a": "alpha", "b": "beta"}[winner]
    assert (repo / "HANDOFF.md").read_text() == "original handoff\n"
    archive = repo / "history/races" / report["race_id"]
    assert json.loads((archive / "report.json").read_text(encoding="utf-8")) == report
    assert len(list(archive.glob("*.png"))) == 4
    event = EventStore(repo).timeline()[0]
    assert event["event_id"] == report["event_ids"][0]
    assert event["verdict"] == "PASS" and len(event["screenshot_refs"]) == 4
    assert_cleanup(repo, report)


def test_failed_workers_have_independent_deadlines(repo, monkeypatch, capsys):
    code = (
        "import json,sys,time; data=json.load(sys.stdin); "
        "time.sleep(10) if data['strategy']=='slow' else sys.exit(7)"
    )
    monkeypatch.setenv("JJH_RACE_WORKER_COMMAND", json.dumps([sys.executable, "-c", code]))
    assert main(["race", "--repo", str(repo), "--task", "page", "--strategy-a", "slow",
                 "--strategy-b", "error", "--timeout-sec", "1", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["winner"] is None and report["status"] == "failed"
    assert report["lanes"]["a"]["worker"]["status"] == "timeout"
    assert "status 7" in report["lanes"]["b"]["worker"]["error"]
    assert_cleanup(repo, report)


def test_fallback_reports_script_http_and_overflow_failures(repo, monkeypatch):
    monkeypatch.setattr(preview.shutil, "which", lambda _: None)

    def worker(workspace, task, strategy, timeout):
        page(workspace, strategy, '<div style="width:1700px">Wide content</div><img src="missing.png">'
             '<script>throw Error("broken")</script>')

    report = racer.run_race(repo, "page", "first", "second", worker=worker)
    assert report["winner"] is None and report["status"] == "failed"
    for lane in report["lanes"].values():
        for viewport in lane["gate"]["details"].values():
            assert viewport["js_errors"]
            assert viewport["overflow_px"] > 0
            assert any(error["status"] == 404 for error in viewport["http_errors"])
    assert_cleanup(repo, report)


def test_conflicting_approval_preserves_target_then_can_abort(repo, capsys):
    def worker(workspace, task, strategy, timeout):
        if strategy == "broken":
            raise ValueError("strategy failed")
        page(workspace, strategy)

    report = racer.run_race(repo, "page", "valid", "broken", worker=worker,
                            gate=lambda url: {"passed": True})
    page(repo, "concurrent update")
    git(repo, "add", "index.html")
    git(repo, "commit", "-m", "Concurrent update")
    head = git(repo, "rev-parse", "HEAD").stdout
    with pytest.raises(TimeTravelError, match="resolve conflicts"):
        racer.approve_race(repo, report["race_id"], "/ok-a")
    assert git(repo, "rev-parse", "HEAD").stdout == head
    assert git(repo, "status", "--short").stdout == ""
    assert main(["race-approve", report["race_id"], "/abort", "--repo", str(repo), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "aborted"
    assert_cleanup(repo, report)


def test_dirty_target_blocks_auto_merge_and_cleanup_retries(repo, monkeypatch):
    def worker(workspace, task, strategy, timeout):
        if strategy == "broken":
            raise ValueError("strategy failed")
        page(workspace, strategy)

    (repo / "HANDOFF.md").write_text("local edits\n")
    original_git = racer.git
    removals = []

    def flaky_git(root, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            removals.append(args[-1])
            if removals.count(args[-1]) == 1:
                return subprocess.CompletedProcess(args, 1, "", "temporary lock")
        return original_git(root, *args, **kwargs)

    monkeypatch.setattr(racer, "git", flaky_git)
    report = racer.run_race(repo, "page", "valid", "broken", worker=worker,
                            gate=lambda url: {"passed": True}, auto_merge=True)
    assert report["status"] == "pending_approval"
    assert "uncommitted changes" in report["merge_error"]
    assert len(removals) == 4 and len(set(removals)) == 2
    assert (repo / "HANDOFF.md").read_text() == "local edits\n"
    assert (repo / "index.html").read_text() == "base\n"
    assert_cleanup(repo, report)


@pytest.mark.parametrize(
    "score, changes, time, expected",
    [(5, 20, 5, "a"), (4, 9, 5, "a"), (4, 10, 1, "a"), (4, 10, 3, "b")],
)
def test_visual_rank_uses_scores_then_size_then_time(score, changes, time, expected):
    lanes = {
        "a": {"visual": {"blockers": 0, "total": score}, "changed_lines": changes, "duration_sec": time},
        "b": {"visual": {"blockers": 0, "total": 4}, "changed_lines": 10, "duration_sec": 2},
    }
    assert min(lanes, key=lambda lane: racer._rank(lanes[lane])) == expected


@pytest.mark.parametrize("timeout", [0, -1, float("inf"), float("nan")])
def test_invalid_timeout_has_no_side_effects(repo, timeout):
    with pytest.raises(ValueError, match="positive and finite"):
        racer.run_race(repo, "page", "a", "b", timeout_sec=timeout)
    assert not (repo / "history").exists()
