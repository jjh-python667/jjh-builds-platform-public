"""Command-line entry point for 18767 time travel."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from orchestrator.state.event_store import EventStore, TimeTravelError, git


def _print_timeline(events, stream):
    if not events:
        print("No events", file=stream)
        return
    colors = {"PASS": 32, "FAIL": 31, "ABORTED": 33, "RUNNING": 36}
    for event in events:
        verdict = event["verdict"]
        badge = f"[{verdict}]"
        if stream.isatty():
            badge = f"\033[{colors[verdict]}m{badge}\033[0m"
        print(
            f"{event['created_at']} {event['event_id']} {event['git_commit'][:8]} "
            f"{event['state_name']} {event['worker']} {badge} "
            f"{event['duration_sec']:.2f}s CNY {event['cost_cny']:.4f}",
            file=stream,
        )


def main(argv=None):
    parser = argparse.ArgumentParser(prog="18767")
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="Start the managed runtime and local DevPulse")
    up.add_argument("--no-devpulse", action="store_true")
    up.add_argument("--port", type=int)
    up.add_argument("--host")
    doctor = commands.add_parser("doctor", help="Check runtime readiness and managed storage")
    doctor.add_argument("--fix", action="store_true")
    doctor.add_argument("--json", action="store_true")
    gc = commands.add_parser("gc", help="Roll over expired generated artifacts")
    gc.add_argument("--keep-runs", type=int)
    gc.add_argument("--dry-run", action="store_true")
    gc.add_argument("--json", action="store_true")
    timeline = commands.add_parser("timeline", help="Show a timeline's recent events")
    timeline.add_argument("--limit", type=int, default=20)
    timeline.add_argument("--timeline", default="main")
    rewind = commands.add_parser("rewind", help="Restore an event on the current branch")
    rewind.add_argument("event_id")
    rewind.add_argument("--force", action="store_true")
    fork = commands.add_parser("fork", help="Create a branch and timeline from an event")
    fork.add_argument("event_id")
    fork.add_argument("--note", required=True)
    blame = commands.add_parser("blame", help="Compare a failure to its last passing ancestor")
    blame.add_argument("event_id")
    race = commands.add_parser(
        "race", help="Run two strategies in isolated worktrees",
        epilog=("Set JJH_RACE_WORKER_COMMAND and JJH_RACE_JUDGE_COMMAND to JSON arrays "
                "of command arguments. Adapters receive JSON on stdin and return JSON on stdout. "
                "Use race-approve to resolve a pending race."),
    )
    race.add_argument("--task", required=True)
    race.add_argument("--strategy-a", required=True)
    race.add_argument("--strategy-b", required=True)
    race.add_argument("--repo", type=Path)
    race.add_argument("--timeout-sec", type=float, default=900)
    race.add_argument("--auto-merge", action="store_true")
    approval = commands.add_parser("race-approve", help="Resolve a pending shadow race")
    approval.add_argument("race_id")
    approval.add_argument("action", choices=("/ok-a", "/ok-b", "/abort"))
    approval.add_argument("--repo", type=Path)
    from orchestrator.chaos import drill

    chaos = commands.add_parser("chaos-drill", help="Run isolated local fault drills")
    drill.configure_parser(chaos)
    for command in (timeline, rewind, fork, blame, race, approval):
        command.add_argument("--json", action="store_true")
    delivery = commands.add_parser("delivery", help="Run the M6 delivery lifecycle")
    delivery.add_argument("--repo", type=Path, default=Path.cwd())
    actions = delivery.add_subparsers(dest="delivery_action", required=True)
    actions.add_parser("start").add_argument("task")
    audit = actions.add_parser("audit")
    audit.add_argument("preview_url")
    for name in ("desktop", "mobile", "before"):
        audit.add_argument(f"--{name}", type=Path, required=True)
    mobile = actions.add_parser("mobile")
    mobile.add_argument("message")
    mobile.add_argument("--dist", type=Path)
    from orchestrator import governance_cli
    from orchestrator.fleet import cli as fleet_cli

    governance_cli.configure(commands)
    fleet_cli.configure(commands)
    args = parser.parse_args(argv)

    if args.command == "chaos-drill":
        return drill.execute(args)

    try:
        if args.command in ("up", "doctor", "gc"):
            return _maintenance(args)
        if args.command in ("mem", "swarm-review", "topology"):
            return governance_cli.execute(args)
        if args.command == "fleet":
            return fleet_cli.execute(args)
        if args.command == "delivery":
            from orchestrator.integrations.delivery import execute

            return execute(args)
        if args.command in ("race", "race-approve"):
            from orchestrator.config import load_config
            from orchestrator.racing.racer import approve_race, run_race

            repo = args.repo or Path.cwd()
            if args.command == "race":
                root = git(repo, "rev-parse", "--show-toplevel").stdout.strip()
                result = run_race(repo, args.task, args.strategy_a, args.strategy_b,
                                  timeout_sec=args.timeout_sec, auto_merge=args.auto_merge,
                                  settings=load_config(root))
            else:
                result = approve_race(repo, args.race_id, args.action)
            print(json.dumps(result, ensure_ascii=True, indent=None if args.json else 2,
                             allow_nan=False))
            return int(result["status"] == "failed" or "merge_error" in result)
        root = git(Path.cwd(), "rev-parse", "--show-toplevel").stdout.strip()
        store = EventStore(root)
        if args.command == "timeline":
            result = store.timeline(args.limit, args.timeline)
        elif args.command == "rewind":
            result = store.rewind(args.event_id, force=args.force)
        elif args.command == "fork":
            result = store.fork(args.event_id, note=args.note)
        else:
            result = store.blame(args.event_id)
    except (TimeTravelError, OSError, sqlite3.Error, ValueError, LookupError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"error": str(exc)}, ensure_ascii=True))
        else:
            print(f"18767: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=True, allow_nan=False))
    elif args.command == "timeline":
        _print_timeline(result, sys.stdout)
    elif args.command == "blame":
        print(f"Failure {result['failed_event_id']} compared with {result['baseline_event_id']}")
        print(result["diff_stat"], end="")
        for name in result["changed_files"]:
            print(name)
        print(result["handoff_diff"], end="")
    else:
        _print_timeline([result], sys.stdout)
        if args.command == "rewind":
            print("Archived HEAD at " + result["metadata_json"]["archive_branch"])
        else:
            print(result["git_branch"])
    return 0


def _maintenance(args):
    from orchestrator.config import load_config

    root = Path.cwd()
    if args.command == "up":
        from orchestrator.core.runtime import run_platform

        overrides = {key: value for key, value in (
            ("devpulse_port", args.port), ("devpulse_host", args.host),
            ("devpulse_enabled", False if args.no_devpulse else None),
        ) if value is not None}
        return run_platform(load_config(root, **overrides))
    if args.command == "doctor":
        from orchestrator.core.doctor import diagnose

        result = diagnose(root, fix=args.fix)
        if not args.json:
            colors = {"green": 32, "yellow": 33, "red": 31}
            for check in result["checks"]:
                badge = check["status"].upper()
                if sys.stdout.isatty():
                    badge = f"\033[{colors[check['status']]}m{badge}\033[0m"
                location = f" {check['path']}" if "path" in check else ""
                print(f"[{badge}] {check['check']}{location} — {check['message']}")
            for item in result["fixed"]:
                print(f"[FIXED] {item}")
        code = int(result["status"] == "red")
    else:
        from orchestrator.core.gc import collect

        overrides = {} if args.keep_runs is None else {"keep_runs": args.keep_runs}
        result = collect(load_config(root, **overrides), dry_run=args.dry_run)
        if not args.json:
            verb = "Would release" if args.dry_run else "Released"
            print(f"{verb} {result['released_mb']:.3f} MiB across {len(result['files'])} files")
            for item in result["errors"]:
                print(f"{item['path']} — {item['error']}", file=sys.stderr)
        code = int(bool(result["errors"]))
    if args.json:
        print(json.dumps(result, ensure_ascii=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
