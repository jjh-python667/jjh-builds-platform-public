"""Run a local chaos drill and publish its health report."""

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from orchestrator.chaos.scenarios import SCENARIOS
from orchestrator.core.event_bus import PlatformEvent, platform_bus
from orchestrator.integrations.devpulse_client import DevPulseClient
from orchestrator.swarm.topology import Run
from orchestrator.state.event_store import _replace_file, _retry_locked

_lock = Lock()


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _webhook_url():
    url = os.environ.get("CHAOS_DRILL_WEBHOOK_URL", "")
    parts = urlsplit(url)
    if parts.username is not None or not parts.hostname or not (
            parts.scheme == "https" or
            (parts.scheme == "http" and parts.hostname in {"127.0.0.1", "::1", "localhost"})):
        raise ValueError("--real-webhook requires a dedicated CHAOS_DRILL_WEBHOOK_URL")
    return url


def _send_webhook(url, message):
    request = Request(url, json.dumps({"text": message}).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
    try:
        with build_opener(ProxyHandler({}), NoRedirect()).open(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise OSError("Test webhook rejected the notification")
    except OSError:
        raise OSError("Test webhook delivery failed") from None


def _git(root, *args, check=True):
    # Discard inherited Git paths so a sandbox command cannot target another index or repository.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false", *args], capture_output=True,
                          check=check, timeout=30, env=env)


def _status(root):
    return _git(root, "status", "--porcelain", "-z", "--untracked-files=all").stdout


def _check_paths(root, *paths):
    for path in paths:
        if path.resolve() != path or not path.is_relative_to(root):
            raise ValueError("Drill paths must stay inside the repository and cannot use symlinks")
        if _git(root, "check-ignore", "--quiet", "--", str(path), check=False).returncode:
            raise ValueError(f"Drill path must be ignored by Git: {path.relative_to(root)}")


def _reports(report, markdown, structured):
    rows = [
        f"# Chaos drill {report['drill_id']}", "", f"Overall result **{report['status']}**",
        "", f"Sandbox removed **{report['sandbox_removed']}**",
        f"Repository status unchanged **{report['repo_unchanged']}**", "",
        "| Scenario | Result | MTTD (ms) | MTTR (ms) |", "| --- | --- | ---: | ---: |",
    ]
    for name, result in report["scenarios"].items():
        mttd, mttr = (f"{result[key]:.2f}" if result[key] is not None else "—"
                      for key in ("mttd_ms", "mttr_ms"))
        rows.append(f"| {name} | {'PASS' if result['passed'] else 'FAIL'} | {mttd} | {mttr} |")
    for name, result in report["scenarios"].items():
        rows.extend(("", f"## {name}", "", "```json",
                     json.dumps(result["evidence"], indent=2), "```"))
    if "error" in report:
        rows.extend(("", f"Drill error — {report['error']}"))
    _replace_file(markdown, ("\n".join(rows) + "\n").encode("utf-8"))
    _replace_file(structured, (json.dumps(report, indent=2, allow_nan=False) + "\n").encode("utf-8"))


def run_drill(scenario, *, repo=None, real_webhook=False, disable_429_retry=False):
    if scenario != "all" and scenario not in SCENARIOS:
        raise ValueError("Unknown drill scenario")
    if not _lock.acquire(blocking=False):
        raise ValueError("A chaos drill is already active")
    try:
        if "CHAOS_DRILL_ID" in os.environ:
            raise ValueError("A chaos drill is already active")
        drill_id = datetime.now().strftime("drill_%Y%m%d_%H%M%S")
        os.environ["CHAOS_DRILL_ID"] = drill_id
        try:
            return _run(drill_id, scenario, repo or Path.cwd(), real_webhook, disable_429_retry)
        finally:
            os.environ.pop("CHAOS_DRILL_ID", None)
    finally:
        _lock.release()


def _run(drill_id, scenario, repo, real_webhook, disable_429_retry):
    url = _webhook_url() if real_webhook else None
    root = Path(os.fsdecode(_git(repo, "rev-parse", "--show-toplevel").stdout.strip())).resolve()
    before = _status(root)
    sandbox = root / "sandbox" / drill_id
    markdown = root / "reports" / f"chaos_{drill_id}.md"
    structured = markdown.with_suffix(".json")
    _check_paths(root, sandbox / "mock_webhook.log", markdown, structured)
    if any(path.exists() for path in (sandbox, markdown, structured)):
        raise ValueError("Drill ID already exists. Retry in the next second.")
    report = {"drill_id": drill_id, "status": "FAIL", "scenarios": {}, "notifications": [],
              "notification_mode": "test_webhook" if real_webhook else "mock_webhook",
              "sandbox": sandbox.relative_to(root).as_posix(),
              "reports": {"markdown": markdown.relative_to(root).as_posix(),
                          "json": structured.relative_to(root).as_posix()}}
    roles = {key: key for key in (SCENARIOS if scenario == "all" else (scenario,))}
    pulse = DevPulseClient(os.getenv("CHAOS_DRILL_DEVPULSE_URL", ""),
                           os.getenv("CHAOS_DRILL_DEVPULSE_API_KEY", ""), root)
    # Keep the M5 report directory limited to the two original reports.
    if _git(root, "check-ignore", "-q", "state/topology.db", check=False).returncode == 0:
        _check_paths(root, pulse.topology_path)
    else:
        pulse.topology_path = root / ".git" / "m7-chaos-topology.db"
        if not pulse.topology_path.parent.is_dir() or pulse.topology_path.resolve() != pulse.topology_path:
            raise ValueError("No isolated storage for drill topology")
    # A minimal checkout may only ignore sandbox and reports. Keep its telemetry
    # in Git metadata, as for the original offline topology compatibility path.
    names = ("state/events.db", "logs/events.jsonl", "logs/run_ledger.log")
    event_root = root if all(_git(root, "check-ignore", "-q", name, check=False).returncode == 0
                             for name in names) else pulse.topology_path.parent
    bus = platform_bus(event_root, pulse)
    run = Run(pulse, "混沌演练", roles, run_id=drill_id, leaf_type="tool", retryable=False, bus=bus)
    sandbox.mkdir(parents=True, exist_ok=False)
    reserved = False
    try:
        # Reserve the report ID before releasing the sandbox name during cleanup.
        markdown.parent.mkdir(exist_ok=True)
        structured.touch(exist_ok=False)
        reserved = True
        run.start()
        log = sandbox / "mock_webhook.log"
        if not url:
            log.touch(exist_ok=False)
        for name in roles:
            run.leaf(name, "running")
            work = sandbox / name
            work.mkdir()
            _git(work, "init", "--quiet", "--template=")
            try:
                options = {"retry": not disable_429_retry} if name == "upstream_429" else {}
                result = SCENARIOS[name](work, **options)
            except Exception as exc:
                result = {"passed": False, "mttd_ms": None, "mttr_ms": None,
                          "evidence": {"error": type(exc).__name__}}
            report["scenarios"][name] = result
            run.leaf(name, "done" if result["passed"] else "failed")
            run.progress(len(report["scenarios"]))
            message = f"[CHAOS-DRILL:{drill_id}] {name} {'PASS' if result['passed'] else 'FAIL'}"
            if not url:
                with log.open("a", encoding="utf-8") as output:
                    output.write(message + "\n")
            report["notifications"].append(message)
        if url:
            _send_webhook(url, "\n".join(report["notifications"]))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        report["error"] = str(exc)
    finally:
        try:
            if sandbox.resolve() != sandbox:
                raise OSError("Sandbox path changed before cleanup")
            _retry_locked(shutil.rmtree, sandbox)
        except OSError as exc:
            report["error"] = str(exc)
        report["sandbox_removed"] = not sandbox.exists()
        report["repo_unchanged"] = _status(root) == before
    if not reserved:
        raise OSError(report["error"])
    if not report["repo_unchanged"]:
        report["error"] = "Repository Git status changed during the drill"
    if (report["sandbox_removed"] and report["repo_unchanged"] and "error" not in report
            and report["scenarios"] and all(result["passed"] for result in report["scenarios"].values())):
        report["status"] = "PASS"
    run.progress(len(report["scenarios"]), "done" if report["status"] == "PASS" else "failed")
    _reports(report, markdown, structured)
    if _status(root) != before:
        report.update(status="FAIL", repo_unchanged=False,
                      error="Repository Git status changed during report publication")
        _reports(report, markdown, structured)
    bus.emit(PlatformEvent("chaos_drill", drill_id, action="chaos-drill", status=report["status"],
                           payload={"metadata": {"reports": report["reports"]}}))
    pulse.close(timeout=2)
    return report


def configure_parser(parser):
    parser.add_argument("--scenario", required=True, choices=(*SCENARIOS, "all"))
    parser.add_argument("--real-webhook", action="store_true")
    parser.add_argument("--disable-429-retry", action="store_true", help="Exercise the retry failure path")
    parser.add_argument("--json", action="store_true")


def execute(args):
    try:
        report = run_drill(args.scenario, real_webhook=args.real_webhook,
                           disable_429_retry=args.disable_429_retry)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if args.json:
            print(json.dumps({"status": "FAIL", "error": str(exc)}))
        else:
            print(f"Chaos drill failed — {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(report, allow_nan=False))
    else:
        print(f"Chaos drill {report['drill_id']} {report['status']}")
        for name, result in report["scenarios"].items():
            print(f"  {name} {'PASS' if result['passed'] else 'FAIL'}")
        print(report["reports"]["markdown"])
    return int(report["status"] != "PASS")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    configure_parser(parser)
    return execute(parser.parse_args(argv))


if __name__ == "__main__":
    raise SystemExit(main())
