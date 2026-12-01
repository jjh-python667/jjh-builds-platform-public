"""M7 command wiring and topology display."""

import json
from pathlib import Path

from orchestrator.config import load_config


def pulse_for(root, *, offline=False):
    return load_config(root).pulse(offline=offline)


def configure_memory(parser):
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--offline", action="store_true")
    commands = parser.add_subparsers(dest="memory_action", required=True)
    pending = commands.add_parser("pending")
    pending.add_argument("--status", default="pending", choices=("pending", "approved", "rejected", "archived"))
    approve = commands.add_parser("approve")
    approve.add_argument("id", type=int)
    approve.add_argument("--file")
    reject = commands.add_parser("reject")
    reject.add_argument("id", type=int)
    add = commands.add_parser("add")
    add.add_argument("--file", required=True)
    add.add_argument("--text", required=True)
    add.add_argument("--tags", default="")
    add.add_argument("--local-only", action="store_true")
    archive = commands.add_parser("archive")
    archive.add_argument("--file", required=True)
    archive.add_argument("--id", required=True)
    for command in (pending, approve, reject, add, archive):
        command.add_argument("--json", action="store_true")


def configure(commands):
    configure_memory(commands.add_parser("mem", help="Review or maintain structured memory"))
    swarm = commands.add_parser("swarm-review", help="Run the five-role review")
    swarm.add_argument("target_dir", type=Path)
    swarm.add_argument("--concurrency", type=int)
    swarm.add_argument("--preview-url")
    swarm.add_argument("--resume", metavar="RUN_ID")
    swarm.add_argument("--wake-window", type=float, default=0)
    swarm.add_argument("--json", action="store_true")
    topology = commands.add_parser("topology", help="Inspect or wake nodes")
    topology.add_argument("--repo", type=Path, default=Path.cwd())
    actions = topology.add_subparsers(dest="topology_action", required=True)
    show = actions.add_parser("show")
    show.add_argument("--run-id", default="latest")
    show.add_argument("--json", action="store_true")
    wake = actions.add_parser("wake")
    wake.add_argument("node_id")
    wake.add_argument("--json", action="store_true")


def render_tree(tree):
    from rich.console import Console
    from rich.text import Text
    from rich.tree import Tree

    display = Tree(Text(tree["run_id"] or "No topology runs"))

    def render(parent, node):
        branch = parent.add(Text(
            f"{node['name']} [{node['status']}] {node['progress_text']} ({node['node_id']})"
        ))
        for child in node["children"]:
            render(branch, child)

    for root in tree["roots"]:
        render(display, root)
    Console().print(display)


def execute(args):
    if args.command == "mem":
        from orchestrator.memory.lifecycle import MemoryGateway, execute as memory_execute

        if not args.repo.is_dir():
            raise ValueError("Repository directory does not exist")
        settings = load_config(args.repo)
        pulse = settings.pulse(offline=args.offline)
        result = memory_execute(MemoryGateway(args.repo, pulse, offline=args.offline, settings=settings), args)
    elif args.command == "swarm-review":
        from orchestrator.swarm.reviewer_swarm import reviewer_swarm

        settings = load_config(args.target_dir)
        pulse = settings.pulse()
        try:
            result = reviewer_swarm(
                args.target_dir, pulse,
                concurrency=settings.swarm_concurrency if args.concurrency is None else args.concurrency,
                preview_url=args.preview_url, run_id=args.resume, wake_window=args.wake_window,
            )
        finally:
            pulse.close(timeout=2)
    else:
        if not args.repo.is_dir():
            raise ValueError("Repository directory does not exist")
        pulse = pulse_for(args.repo)
        if args.topology_action == "show":
            result = pulse._topology_request("GET", "/api/topology/tree", params={"run_id": args.run_id})
            if not result or not result["roots"]:
                result = pulse.read_topology(args.run_id)
                drill_path = args.repo / ".git" / "m7-chaos-topology.db"
                if drill_path.is_file():
                    pulse.topology_path = drill_path
                    drill = pulse.read_topology(args.run_id)
                    if drill["events"] and (not result["events"] or
                            drill["events"][0]["started_at"] > result["events"][0]["started_at"]):
                        result = drill
            if not args.json:
                render_tree(result)
                return 0
        else:
            result = pulse._topology_request("POST", f"/api/topology/node/{args.node_id}/wake")
            if result is None:
                result = pulse._topology().wake(args.node_id)
    print(json.dumps(result, ensure_ascii=True, indent=None if args.json else 2))
    return int(args.command == "swarm-review" and result["status"] == "failed")
