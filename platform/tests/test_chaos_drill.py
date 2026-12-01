import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from orchestrator.chaos import drill, faults
from orchestrator.cli import main
from orchestrator.racing import preview
from orchestrator.state.event_store import git


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q")
    (tmp_path / ".git" / "info" / "exclude").write_text("/sandbox/\n/reports/\n")
    (tmp_path / "untouched.txt").write_bytes(b"keep these existing changes\n")
    git(tmp_path, "add", "untouched.txt")
    (tmp_path / "unstaged.txt").write_text("untracked change")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CHAOS_DRILL_ID", raising=False)
    return tmp_path


def test_all_scenarios_and_reports(repo, monkeypatch, capsys):
    before = git(repo, "status", "--porcelain").stdout
    before_index = (repo / ".git" / "index").read_bytes()

    def unexpected_notification(*args):
        pytest.fail("Default drill must never send a webhook")

    monkeypatch.setattr(drill, "_send_webhook", unexpected_notification)
    assert main(["chaos-drill", "--scenario", "all", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "PASS" and report["repo_unchanged"] and report["sandbox_removed"]
    assert set(report["scenarios"]) == set(drill.SCENARIOS)
    for result in report["scenarios"].values():
        assert result["passed"] and result["mttd_ms"] >= 0 and result["mttr_ms"] >= 0
    evidence = {name: result["evidence"] for name, result in report["scenarios"].items()}
    assert evidence["node_timeout"]["active_worker"] == "standby"
    assert evidence["node_timeout"]["handoff_intact"]
    assert evidence["corrupt_handoff"]["restored"]
    assert evidence["upstream_429"]["attempts"] == [1, 2, 3, 4]
    assert evidence["upstream_429"]["backoff_ms"] == [10, 20, 40]
    assert evidence["poisoned_release"]["gate_exit_code"] != 0
    assert evidence["poisoned_release"]["quarantined"] and not evidence["poisoned_release"]["deployed"]
    for message in report["notifications"]:
        assert message.startswith(f"[CHAOS-DRILL:{report['drill_id']}]")
    assert not (repo / report["sandbox"]).exists()
    assert list((repo / "sandbox").iterdir()) == []
    assert len(list((repo / "reports").iterdir())) == 2
    assert "MTTD" in (repo / report["reports"]["markdown"]).read_text(encoding="utf-8")
    assert json.loads((repo / report["reports"]["json"]).read_text()) == report
    assert "CHAOS_DRILL_ID" not in os.environ
    assert git(repo, "status", "--porcelain").stdout == before
    assert (repo / ".git" / "index").read_bytes() == before_index


def test_disabled_retry_reports_failure_via_module(repo):
    source = Path(drill.__file__).resolve().parents[2]
    env = dict(os.environ, PYTHONPATH=str(source))
    run = subprocess.run(
        [sys.executable, "-m", "orchestrator.chaos.drill", "--scenario", "upstream_429",
         "--disable-429-retry", "--json"], env=env, capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 1 and not run.stderr
    report = json.loads(run.stdout)
    result = report["scenarios"]["upstream_429"]
    assert report["status"] == "FAIL" and report["sandbox_removed"]
    assert not result["passed"] and result["evidence"]["attempts"] == [1]
    assert result["evidence"]["outcome"] == "degraded" and result["mttr_ms"] is None


def test_deploy_and_rollback_blocked_before_config_or_transport(repo, monkeypatch):
    from shipgate.core import deployer

    monkeypatch.setenv("CHAOS_DRILL_ID", "drill_20261125_120000")
    for call in (lambda: deployer.deploy(None, None), lambda: deployer.rollback(None)):
        with pytest.raises(ValueError, match="CHAOS_DRILL_ID"):
            call()
    for args in (["deploy", "missing-dist"], ["rollback"]):
        run = subprocess.run(
            [sys.executable, "-m", "shipgate.cli", *args, "--config", "missing.yaml", "--json"],
            capture_output=True, text=True, timeout=30,
        )
        report = json.loads(run.stdout)
        assert run.returncode != 0 and report["status"] == "ERROR"
        assert "CHAOS_DRILL_ID" in report["summary"]


def test_real_notification_requires_opt_in_and_test_url(repo, monkeypatch):
    monkeypatch.delenv("CHAOS_DRILL_WEBHOOK_URL", raising=False)
    with pytest.raises(ValueError, match="dedicated"):
        drill.run_drill("node_timeout", real_webhook=True)
    assert not (repo / "sandbox").exists()
    assert "CHAOS_DRILL_ID" not in os.environ
    monkeypatch.setenv("CHAOS_DRILL_WEBHOOK_URL", "http://127.0.0.1:9999/mock")
    calls = []
    monkeypatch.setattr(drill, "_send_webhook", lambda *args: calls.append(args))
    report = drill.run_drill("node_timeout", real_webhook=True)
    assert report["status"] == "PASS" and report["notification_mode"] == "test_webhook"
    assert calls == [("http://127.0.0.1:9999/mock", report["notifications"][0])]


def test_hook_inactive_and_context_isolation(monkeypatch):
    monkeypatch.delenv("CHAOS_DRILL_ID", raising=False)
    context = []
    token = faults._faults.set({"point": lambda value: value.append("fired")})
    try:
        assert faults.maybe_inject_fault("point", context) is None
        assert context == []
        monkeypatch.setenv("CHAOS_DRILL_ID", "drill_20261125_120000")
        faults.maybe_inject_fault("unknown", context)
        assert context == []
        faults.maybe_inject_fault("point", context)
        assert context == ["fired"]
    finally:
        faults._faults.reset(token)


def test_exception_is_reported_and_sandbox_is_cleaned(repo, monkeypatch):
    def broken(work):
        assert work.joinpath(".git").is_dir()
        assert os.environ["CHAOS_DRILL_ID"]
        assert work.parent.joinpath("mock_webhook.log").is_file()
        raise RuntimeError("fixture failure")

    monkeypatch.setitem(drill.SCENARIOS, "node_timeout", broken)
    report = drill.run_drill("node_timeout")
    assert report["status"] == "FAIL" and report["sandbox_removed"] and report["repo_unchanged"]
    assert report["scenarios"]["node_timeout"]["evidence"] == {"error": "RuntimeError"}
    assert "CHAOS_DRILL_ID" not in os.environ


def test_unignored_paths_are_rejected_before_writing(repo):
    (repo / ".git" / "info" / "exclude").write_text("")
    with pytest.raises(ValueError, match="ignored by Git"):
        drill.run_drill("node_timeout")
    assert not (repo / "sandbox").exists()
    assert not (repo / "reports").exists()


def test_poisoned_release_without_shipgate(repo, monkeypatch):
    import_module = builtins.__import__

    def hide_shipgate(name, *args, **kwargs):
        if name == "shipgate.core.scanner":
            raise ImportError("ShipGate is unavailable")
        return import_module(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", hide_shipgate)
    monkeypatch.setattr(preview.shutil, "which", lambda name: None)
    report = drill.run_drill("poisoned_release")
    assert report["status"] == "PASS"
    evidence = report["scenarios"]["poisoned_release"]["evidence"]
    assert evidence["secret_scan"] == "builtin" and evidence["browser_gate"] == "playwright"
    assert evidence["secret_fixture_detected"] and evidence["js_fixture_detected"]
