"""Run one synthetic task over loopback, then discard its temporary database."""

import http.client
import json
import secrets
from tempfile import TemporaryDirectory
from threading import Thread

from .http_api import LocalServer
from .service import Platform


def demo(server, key):
    client = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)

    def call(method, path, status, body=None, **headers):
        client.request(method, path, body, {"Authorization": "Bearer " + key, **headers})
        response = client.getresponse()
        raw = response.read()
        if response.status != status:
            raise RuntimeError(f"{method} {path} returned {response.status}")
        return json.loads(raw)

    try:
        tasks = "/v1/projects/demo/tasks"
        queued = call("POST", tasks, 201, '{"scenario":"noop"}',
                      **{"Content-Type": "application/json", "Idempotency-Key": "example-001"})
        completed = call("POST", "/v1/dispatch", 200, **{"Idempotency-Key": "dispatch-example-001"})
        path = f"{tasks}/{queued['task_id']}"
        result = call("GET", path + "/result", 200)
        audit = call("GET", path + "/audit", 200)
        print(json.dumps({
            "task_id": queued["task_id"],
            "initial": queued["state"],
            "final": completed["state"],
            "agent": result["agent_id"],
            "audit": [event["to"] for event in audit],
            "usage": result["usage"],
        }, indent=2))
    finally:
        client.close()


def main():
    with TemporaryDirectory(prefix="jjh-v22-demo-") as directory:
        platform = Platform(directory)
        try:
            operator, reviewer = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            with LocalServer(0, platform, operator, reviewer) as server:
                thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
                thread.start()
                try:
                    demo(server, operator)
                finally:
                    server.shutdown()
                    thread.join()
        finally:
            platform.close()


if __name__ == "__main__":
    main()
