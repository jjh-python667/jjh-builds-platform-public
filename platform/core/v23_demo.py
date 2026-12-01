"""Run a full V2.3 collaboration on a fresh synthetic database."""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter

from .http_api import LocalServer
from .service import Platform
from .v23_orchestrator import Orchestrator


def run(root, count):
    operator, reviewer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
    platform = Platform(root)
    try:
        api = Orchestrator(platform)
        with LocalServer(0, platform, operator, reviewer, api) as server:
            thread = Thread(target=server.serve_forever)
            thread.start()

            def request(method, path, expected, data=None, key=None):
                client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                headers = {"Authorization": "Bearer " + operator}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                if key:
                    headers["Idempotency-Key"] = key
                try:
                    client.request(method, path, json.dumps(data) if data is not None else None, headers)
                    response = client.getresponse()
                    payload = response.read()
                    if response.status != expected:
                        raise RuntimeError(f"{path} returned {response.status}: {payload!r}")
                    return json.loads(payload)
                finally:
                    client.close()

            try:
                times = []
                for i in range(count):
                    started = perf_counter()
                    task = request("POST", "/v1/workflows", 201, {"title": "Python project"},
                                   f"demo-run-{i:04d}")
                    states = [request("POST", "/v1/workflows/step", 200)["state"] for _ in range(4)]
                    if states != ["awaiting_review", "rework", "awaiting_review", "succeeded"]:
                        raise RuntimeError(f"unexpected states: {states}")
                    detail = request("GET", "/v1/workflows/" + task["task_id"], 200)
                    if i == 0:
                        for execution in detail["executions"]:
                            print(f"{execution['phase']:6} {execution['agent_id']:18} "
                                  f"{execution['state']:17} {execution['output'].strip()}")
                        print("Final code:", detail["result"].strip())
                    times.append((perf_counter() - started) * 1000)
            finally:
                server.shutdown()
                thread.join()
    finally:
        platform.close()
    size = (root / "v22-mock.sqlite3").stat().st_size
    print(f"SQLite {sqlite3.sqlite_version} | workflows={count} | full HTTP cycle median={median(times):.1f} ms "
          f"| max={max(times):.1f} ms | database={size} bytes | paid calls=0")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=1)
    args = parser.parse_args()
    if not 1 <= args.count <= 100:
        parser.error("--count must be between 1 and 100")
    with TemporaryDirectory(prefix="jjh-v23-demo-") as directory:
        run(Path(directory), args.count)


if __name__ == "__main__":
    main()
