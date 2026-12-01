"""Run two isolated implementations and retain the evidence for a merge decision."""

import json
import math
import os
import re
import signal
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from orchestrator.governance_cli import pulse_for
from orchestrator.swarm.topology import Run
from orchestrator.racing.preview import audit, browser_check, preview, shipgate_cli_available
from orchestrator.core.event_bus import PlatformEvent, platform_bus
from orchestrator.config import load_config
from orchestrator.core.browser_pool import browser_pool
from orchestrator.state.event_store import TimeTravelError, _replace_file, _runtime_file, git


SCORE_FIELDS = (
    "hero_and_hierarchy", "mobile_layout", "alignment_and_spacing", "interactive_states",
)
APPROVALS = ("/ok-a", "/ok-b", "/abort")
RACE_ID = re.compile(r"race_\d{8}_\d{6}_[0-9a-f]{8}")


class WorkerAdapter(Protocol):
    def __call__(self, workspace: Path, task: str, strategy: str, timeout_sec: float) -> str | Path | None:
        """Edit the worktree in place and return an optional relative static output directory.

        Implementations must stop all their workspace activity before returning
        and enforce the supplied timeout on their own operations.
        """


def _command(setting, payload, timeout_sec, cwd):
    argv = json.loads(os.environ.get(setting, "null"))
    if not isinstance(argv, list) or not argv or any(not isinstance(arg, str) or not arg for arg in argv):
        raise ValueError(f"{setting} must contain a JSON array of command arguments")
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", cwd=cwd, start_new_session=os.name != "nt",
    ) as process:
        try:
            stdout, _ = process.communicate(json.dumps(payload), timeout=timeout_sec)
        except BaseException:
            _stop_command(process)
            raise
        if process.returncode:
            raise TimeTravelError(f"{setting} exited with status {process.returncode}")
    return json.loads(stdout) if stdout.strip() else {}


def _stop_command(process):
    if os.name == "nt":
        try:
            subprocess.run(["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
        process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def command_worker(workspace, task, strategy, timeout_sec):
    result = _command("JJH_RACE_WORKER_COMMAND", {
        "workspace": str(workspace), "task": task, "strategy": strategy,
        "timeout_sec": timeout_sec,
    }, timeout_sec, workspace)
    if not isinstance(result, dict):
        raise ValueError("Worker output must be an object")
    return result.get("output_dir")


def command_judge(task, strategy, screenshots, prompt):
    return _command("JJH_RACE_JUDGE_COMMAND", {
        "task": task, "strategy": strategy, "screenshots": screenshots, "prompt": prompt,
    }, 90, Path(screenshots["desktop"]).parent)


def _score(raw):
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict) or raw.get("verdict") not in ("PASS", "FAIL"):
        raise ValueError("Visual judge must return a PASS or FAIL verdict")
    scores, issues = raw.get("scores"), raw.get("issues")
    if (not isinstance(scores, dict) or set(scores) != set(SCORE_FIELDS)
            or any(type(score) is not int or not 1 <= score <= 5 for score in scores.values())):
        raise ValueError("Visual judge must return four integer scores from 1 to 5")
    if not isinstance(issues, list):
        raise ValueError("Visual judge issues must be an array")
    for issue in issues:
        if (not isinstance(issue, dict) or issue.get("severity") not in ("blocker", "minor")
                or issue.get("viewport") not in ("desktop", "mobile")
                or any(not isinstance(issue.get(key), str) or not issue[key].strip()
                       for key in ("target", "problem", "fix_hint"))):
            raise ValueError("Invalid visual judge issue")
    return {"verdict": raw["verdict"], "scores": scores, "issues": issues,
            "blockers": sum(issue["severity"] == "blocker" for issue in issues),
            "total": sum(scores.values())}


def _rank(lane):
    return (lane["visual"]["blockers"], -lane["visual"]["total"],
            lane["changed_lines"], lane["duration_sec"])


def _run_worker(workspace, task, strategy, timeout_sec, worker):
    started = time.monotonic()
    try:
        output = worker(workspace, task, strategy, timeout_sec)
        if time.monotonic() - started >= timeout_sec:
            raise TimeoutError()
        path = Path(output or ".")
        directory = (workspace / path).resolve()
        if path.is_absolute() or not directory.is_relative_to(workspace) or not directory.is_dir():
            raise ValueError("Worker output directory must be inside its worktree")
        return directory, {"status": "completed", "duration_sec": time.monotonic() - started}
    except (TimeoutError, subprocess.TimeoutExpired):
        detail = {"status": "timeout", "error": f"Worker exceeded {timeout_sec:g}s"}
    except Exception as exc:
        detail = {"status": "failed", "error": f"{type(exc).__name__}: {exc}"}
    return None, dict(detail, duration_sec=time.monotonic() - started)


def _candidate(workspace, base, race_id, name, branch):
    if _branch(workspace) != branch or git(workspace, "rev-parse", "HEAD").stdout.strip() != base:
        raise TimeTravelError("Worker changed HEAD; worker changes must remain in the working tree")
    git(workspace, "reset", base, "--", "HANDOFF.md")
    git(workspace, "add", "-A", "--", ".", ":(exclude)HANDOFF.md")
    git(workspace, "commit", "--allow-empty", "-m", f"{race_id}: candidate {name.upper()}")
    # Disable rename detection so each path occupies one numstat record.
    stats = git(workspace, "diff", "--numstat", "--no-renames", "-z", base, "HEAD").stdout
    lines = 0
    for entry in filter(None, stats.split("\0")):
        added, deleted, _ = entry.split("\t", 2)
        if added != "-":
            lines += int(added) + int(deleted)
    return git(workspace, "rev-parse", "HEAD").stdout.strip(), lines


def _cleanup(root, parent, worktrees):
    errors = []
    for path in worktrees:
        for attempt in range(5):
            result = git(root, "worktree", "remove", "--force", str(path), check=False)
            if not result.returncode or not path.exists():
                break
            if attempt < 4:
                time.sleep(0.1 * (attempt + 1))
        if result.returncode and path.exists():
            errors.append(result.stderr.strip() or f"Could not remove {path}")
    for attempt in range(5):
        result = git(root, "worktree", "prune", check=False)
        if not result.returncode:
            break
        if attempt < 4:
            time.sleep(0.1 * (attempt + 1))
    if result.returncode:
        errors.append(result.stderr.strip() or "Could not prune worktrees")
    try:
        parent.rmdir()
    except OSError as exc:
        errors.append(str(exc))
    return errors


def _repo(repo):
    return Path(git(repo, "rev-parse", "--show-toplevel").stdout.strip()).resolve()


def _branch(root):
    result = git(root, "symbolic-ref", "--quiet", "--short", "HEAD", check=False)
    if result.returncode:
        raise TimeTravelError("A race requires an attached target branch")
    return result.stdout.strip()


def _archive(root, race_id):
    if not RACE_ID.fullmatch(race_id):
        raise ValueError("Invalid race ID")
    archive = root / "history" / "races" / race_id
    if archive.resolve() != archive:
        raise TimeTravelError("Race archive cannot use symlinked directories")
    return archive


def _merge(root, report, name):
    if _branch(root) != report["target_branch"]:
        raise TimeTravelError(f"Check out {report['target_branch']} before merging")
    changes = git(root, "status", "--porcelain=v1", "--untracked-files=all", "--no-renames",
                  "--ignore-submodules=none", "-z").stdout.split("\0")
    for entry in filter(None, changes):
        path = entry[3:]
        if entry.startswith("?? ") and (_runtime_file(path) or path.startswith(
                ("history/races/", ".worktrees/"))):
            continue
        raise TimeTravelError("Target working tree has uncommitted changes")
    lane = report["lanes"][name]
    candidate = git(root, "rev-parse", "--verify", f"refs/heads/{lane['branch']}").stdout.strip()
    if candidate != lane["commit"]:
        raise TimeTravelError("Candidate branch changed after the race")
    check = git(root, "merge-tree", "--write-tree", "HEAD", candidate, check=False)
    if check.returncode:
        raise TimeTravelError("Candidate merge preflight failed; resolve conflicts before retrying"
                              if check.returncode == 1 else check.stderr.strip())
    merged = git(root, "merge", "--no-edit", "--no-overwrite-ignore", candidate, check=False)
    if merged.returncode:
        if git(root, "rev-parse", "--verify", "MERGE_HEAD", check=False).returncode == 0:
            git(root, "merge", "--abort")
        raise TimeTravelError(merged.stderr.strip() or merged.stdout.strip() or "Merge failed")
    report.update(status="merged", merged_lane=name,
                  merged_commit=git(root, "rev-parse", "HEAD").stdout.strip())
    report.pop("merge_error", None)


def _save(path, report):
    _replace_file(path, (json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8"))


def _record(root, path, report, action, bus):
    _save(path, report)
    status = {"merged": "PASS", "failed": "FAIL", "aborted": "ABORTED"}.get(
        report["status"], "RUNNING",
    )
    result = bus.emit(PlatformEvent(
        "shadow_race", report["race_id"], action=action, status=status,
        payload={"duration_sec": report["duration_sec"], "task": report["task"],
                 "git_commit": report.get("merged_commit", report["base_commit"]),
                 "screenshot_refs": [ref for lane in report["lanes"].values()
                                     for ref in lane.get("screenshots", {}).values()],
                 "metadata": {"race_id": report["race_id"], "winner": report["winner"],
                              "status": report["status"],
                              "report": path.relative_to(root).as_posix()}},
    ))
    event = result.get("EventStoreSubscriber")
    if event is not None:
        report.setdefault("event_ids", []).append(event["event_id"])
    _save(path, report)


def _evaluate(lanes, outputs, stack, archive, root, task, judge, gate):
    passed = []
    for name, directory in outputs.items():
        lane = lanes[name]
        try:
            url = stack.enter_context(preview(directory))
            lane["preview_url"] = url
            lane["gate"] = gate(url)
            if lane["gate"]["passed"]:
                passed.append(name)
        except Exception as exc:
            lane["gate"] = {"passed": False, "error": f"{type(exc).__name__}: {exc}"}
    if len(passed) < 2:
        return (passed[0] if passed else None), "hard_gate"
    prompt = files("orchestrator").joinpath("prompts", "visual_auditor.txt").read_text(encoding="utf-8")
    for name in passed:
        lane = lanes[name]
        screenshots = {view: str(archive / f"{name}-{view}.png") for view in ("desktop", "mobile")}
        try:
            browser_check(lane["preview_url"], screenshots)
            lane["screenshots"] = {view: Path(path).relative_to(root).as_posix()
                                   for view, path in screenshots.items()}
            lane["visual"] = _score(judge(task, lane["strategy"], screenshots, prompt))
        except Exception as exc:
            lane["visual_error"] = f"{type(exc).__name__}: {exc}"
    if any("visual_error" in lanes[name] for name in passed):
        return None, "visual_error"
    return min(passed, key=lambda name: _rank(lanes[name])), "visual"


def run_race(repo, task, strategy_a, strategy_b, *, timeout_sec=900, auto_merge=False,
             worker=command_worker, judge=command_judge, gate=audit, settings=None):
    """Create, evaluate and clean up two worktrees, then archive the decision."""
    if not all(value.strip() for value in (task, strategy_a, strategy_b)):
        raise ValueError("Task and both strategies must be nonblank")
    if not math.isfinite(timeout_sec) or timeout_sec <= 0:
        raise ValueError("Race timeout must be positive and finite")
    started = time.monotonic()
    root = _repo(repo)
    use_shipgate = settings is not None or shipgate_cli_available()
    settings = settings or load_config(root)
    pulse = settings.pulse()
    browser_pool(settings)
    if gate is audit:
        gate = lambda url: audit(url, root=root, settings=settings, use_shipgate=use_shipgate)
    branch = _branch(root)
    base = git(root, "rev-parse", "HEAD").stdout.strip()
    race_id = f"race_{datetime.now():%Y%m%d_%H%M%S}_{uuid4().hex[:8]}"
    parent = root / ".worktrees" / race_id
    if parent.resolve() != parent:
        raise TimeTravelError("Worktree storage cannot use symlinked directories")
    archive = _archive(root, race_id)
    archive.mkdir(parents=True, exist_ok=False)
    lanes = {name: {"strategy": strategy, "branch": f"race/{race_id}/{name}"}
             for name, strategy in (("a", strategy_a), ("b", strategy_b))}
    report = {"race_id": race_id, "task": task, "base_commit": base, "target_branch": branch,
              "status": "failed", "winner": None, "lanes": lanes, "timeout_sec": timeout_sec}
    registered, workspaces, outputs = [], {}, {}
    bus = platform_bus(root, pulse)
    run = Run(pulse, "影子分支赛马", {"a": "方案 A", "b": "方案 B"}, run_id=race_id,
              retryable=False, bus=bus)
    run.start()
    parent_created = False
    try:
        parent.mkdir(parents=True, exist_ok=False)
        parent_created = True
        for name, lane in lanes.items():
            run.leaf(name, "running")
            workspace = parent / name
            registered.append(workspace)
            try:
                git(root, "worktree", "add", "-b", lane["branch"], str(workspace), base)
                handoff = workspace / "HANDOFF.md"
                if handoff.is_symlink():
                    raise TimeTravelError("HANDOFF.md cannot be a symlink")
                handoff.write_text(f"# Shadow race {race_id} / {name.upper()}\n\n"
                                   f"Task: {task}\n\nStrategy: {lane['strategy']}\n", encoding="utf-8")
                workspaces[name] = workspace
            except (OSError, TimeTravelError) as exc:
                lane["worker"] = {"status": "failed", "error": str(exc)}
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = {name: pool.submit(_run_worker, workspace, task, lanes[name]["strategy"],
                                      timeout_sec, worker) for name, workspace in workspaces.items()}
            for name, job in jobs.items():
                directory, detail = job.result()
                lane = lanes[name]
                lane["worker"] = detail
                lane["duration_sec"] = detail["duration_sec"]
                if directory is not None:
                    try:
                        lane["commit"], lane["changed_lines"] = _candidate(
                            workspaces[name], base, race_id, name, lane["branch"],
                        )
                        outputs[name] = directory
                    except (OSError, TimeTravelError) as exc:
                        lane["worker"].update(status="failed", error=str(exc))
        with ExitStack() as previews:
            report["winner"], report["decision"] = _evaluate(
                lanes, outputs, previews, archive, root, task, judge, gate,
            )
    except (OSError, TimeTravelError, ValueError) as exc:
        report["error"] = str(exc)
    finally:
        if parent_created:
            report["cleanup_errors"] = _cleanup(root, parent, registered)
    if report["winner"] and not report.get("cleanup_errors"):
        report.update(status="pending_approval", approval_actions=list(APPROVALS))
        if auto_merge:
            try:
                _merge(root, report, report["winner"])
            except TimeTravelError as exc:
                report["merge_error"] = str(exc)
    for name, lane in lanes.items():
        ok = lane.get("gate", {}).get("passed", False)
        run.leaf(name, "done" if ok else "failed")
    run.progress(len(lanes), {"pending_approval": "waiting", "failed": "failed"}.get(report["status"], "done"))
    report["duration_sec"] = time.monotonic() - started
    try:
        _record(root, archive / "report.json", report, "race", bus)
    finally:
        pulse.close(timeout=2)
    return report


def approve_race(repo, race_id, action):
    """Resolve a pending race using one of the actions listed in its report."""
    if action not in APPROVALS:
        raise ValueError("Invalid race approval action")
    root = _repo(repo)
    pulse = pulse_for(root)
    archive = _archive(root, race_id)
    lock = archive / ".approval"
    lock.mkdir()
    try:
        path = archive / "report.json"
        report = json.loads(path.read_text(encoding="utf-8"))
        if report["status"] != "pending_approval":
            raise TimeTravelError("Race is not pending approval")
        if action == "/abort":
            report["status"] = "aborted"
        else:
            name = action[-1]
            if not report["lanes"][name].get("gate", {}).get("passed"):
                raise TimeTravelError(f"Candidate {name.upper()} did not pass the hard gate")
            _merge(root, report, name)
        report["approval"] = action
        bus = platform_bus(root, pulse)
        try:
            _record(root, path, report, "race_approval", bus)
            if pulse.read_topology(race_id)["roots"]:
                Run(pulse, "影子分支赛马", {"a": "方案 A", "b": "方案 B"}, run_id=race_id,
                    retryable=False, bus=bus).progress(2, "done" if report["status"] != "aborted" else "failed")
        finally:
            pulse.close(timeout=2)
        return report
    finally:
        lock.rmdir()
