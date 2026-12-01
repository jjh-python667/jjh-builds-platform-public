"""End-to-end V2.4 demo over the loopback HTTP API (synthetic data only).

Run:  py -3 -X utf8 -B -m core.v24_demo
      py -3 -X utf8 -B -m core.v24_demo --count 20
"""
import argparse
from http.client import HTTPConnection
import json
from pathlib import Path
import secrets
import statistics
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter

from .http_api import LocalServer
from .service import Platform
from .v24_platform import PlatformV24


SUBJECTS = ("grokbot", "codex", "deepseek", "claude-cage", "mock-agent",
            "chatgpt-review", "operator")


def _tokens():
    return {subject: secrets.token_urlsafe(32) for subject in SUBJECTS}


def _request(port, method, path, token, expected, data=None, key=None):
    client = HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Authorization": "Bearer " + token}
    if data is not None:
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    try:
        client.request(method, path, json.dumps(data) if data is not None else None, headers)
        response = client.getresponse()
        payload = response.read()
        if response.status != expected:
            raise RuntimeError("%s %s -> %s %r" % (method, path, response.status, payload))
        return json.loads(payload) if payload else None
    finally:
        client.close()


def run(root, count):
    tokens = _tokens()
    platform = Platform(root)
    try:
        gateway = PlatformV24(platform, tokens=tokens)
        operator, reviewer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with LocalServer(0, platform, operator, reviewer, platform_v24=gateway) as server:
            thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
            thread.start()
            port = server.server_port
            try:
                latencies = []
                for index in range(count):
                    started = perf_counter()
                    task = _request(port, "POST", "/v2/tasks", tokens["grokbot"], 201,
                                    {"title": "demo task %03d" % index, "channel": "qq"},
                                    "demo-%04d" % index)
                    work = _request(port, "POST", "/v2/execution/claim",
                                    tokens["mock-agent"], 200, {})
                    _request(port, "POST", "/v2/execution/%s/finish" % work["attempt_id"],
                             tokens["mock-agent"], 200,
                             {"generation": work["generation"],
                              "output": "def add(a, b):\n    return a + b\n"})
                    review = _request(port, "POST", "/v2/execution/claim",
                                      tokens["chatgpt-review"], 200, {})
                    _request(port, "POST", "/v2/execution/%s/finish" % review["attempt_id"],
                             tokens["chatgpt-review"], 200,
                             {"generation": review["generation"], "accepted": True,
                              "output": "approved"})
                    result = _request(port, "GET", "/v2/tasks/%s/result" % task["task_id"],
                                      tokens["grokbot"], 200)
                    if result["state"] != "succeeded":
                        raise RuntimeError("task did not succeed: %r" % result)
                    latencies.append((perf_counter() - started) * 1000)
                gateway.dispatch_outbox()
                notifications = _request(port, "GET", "/v2/notifications",
                                         tokens["grokbot"], 200)
                overview = _request(port, "GET", "/v2/admin/overview",
                                    tokens["operator"], 200)
                latency = sorted(latencies)
                print("tasks=%d succeeded=%d notifications=%d" % (
                    count, overview["tasks"]["succeeded"], len(notifications)))
                print("cycle median=%.1f ms p95=%.1f ms max=%.1f ms" % (
                    statistics.median(latency),
                    latency[max(0, int(len(latency) * 0.95) - 1)], latency[-1]))
            finally:
                server.shutdown()
                thread.join()
    finally:
        platform.close()
    database = (root / "v22-mock.sqlite3").stat().st_size
    print("SQLite database=%d bytes | real paid calls=0 | transport=MOCK" % database)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=5)
    parser.add_argument("--state-dir", type=Path, default=None)
    args = parser.parse_args()
    if not 1 <= args.count <= 100:
        parser.error("--count must be between 1 and 100")
    if args.state_dir:
        run(args.state_dir.resolve(), args.count)
    else:
        with TemporaryDirectory(prefix="jjh-v24-demo-") as directory:
            run(Path(directory), args.count)


if __name__ == "__main__":
    main()