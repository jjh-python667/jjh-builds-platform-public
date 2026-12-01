"""Fleet CLI uses the running control plane as the sole host writer."""

import json
import os
from http.client import HTTPConnection, HTTPException

from .models import VM_IDS


def configure(commands):
    fleet = commands.add_parser("fleet", help="Manage the local three-VM fleet")
    fleet.add_argument("--port", type=int, default=18767)
    actions = fleet.add_subparsers(dest="fleet_action", required=True)
    actions.add_parser("status").add_argument("--json", action="store_true")
    for action in ("sync", "verify", "rollback", "unquarantine"):
        actions.add_parser(action).add_argument("vm_id", choices=VM_IDS)


def execute(args):
    token = os.getenv("JJH_FLEET_OPERATOR_TOKEN")
    if not token or not 1 <= args.port <= 65535:
        raise ValueError("Set JJH_FLEET_OPERATOR_TOKEN and use a valid local port")
    action = args.fleet_action
    if action == "status":
        path, method = "/api/fleet/status", "GET"
    else:
        route = {"sync": "config", "rollback": "rollback-snapshot"}.get(action, action)
        path, method = f"/api/fleet/{args.vm_id}/{route}", "PUT" if action == "sync" else "POST"
    connection = HTTPConnection("127.0.0.1", args.port, timeout=420)
    try:
        connection.request(method, path, body="{}" if method != "GET" else None,
                           headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        reply = connection.getresponse()
        if reply.status != 200:
            raise ValueError(f"Fleet request failed (HTTP {reply.status})")
        result = json.loads(reply.read().decode("utf-8"))
    except (OSError, HTTPException):
        raise ValueError("Local fleet API unavailable") from None
    finally:
        connection.close()
    if action == "status" and not args.json:
        for row in result["items"]:
            config, report = row["config"], row["reported"]
            print(f"{config['vm_id']}  {row['power_state']}  {report['sync_state']}  "
                  f"{report['lifecycle_stage']}  v{report['applied_version']}")
    else:
        print(json.dumps(result, ensure_ascii=True))
    return 0
