"""Loopback JSON HTTP transport for the synthetic single-project platform."""

import argparse
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
from socketserver import ThreadingMixIn
from threading import Event, Lock, Thread
from time import perf_counter
from urllib.parse import parse_qs
from secrets import token_hex

from worker.worker import pai_worker as worker

from .service import ACTOR, APIError, Platform, SCENARIOS
from .storage import StoreUnavailable

TOKEN = re.compile(r"[A-Za-z0-9_-]{32,128}")
KEY = re.compile(r"[A-Za-z0-9_.-]{8,128}")
TASK_PATH = re.compile(r"/v1/projects/demo/tasks/(tsk_[0-9a-f]{16})(?:/(result|audit|approval|cancel))?")
OPENAPI = Path(__file__).with_name("openapi.json")
MAX_BODY = 4096
MAX_BODY_V40 = 262144
TASK_ID = re.compile(r"tsk_[0-9a-f]{16}")
AGENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
PRIVATE_FIELDS = frozenset({"authorization", "password", "passwd", "token", "access_token",
                            "refresh_token", "api_key", "secret", "entropy", "credential"})


def _unique_object(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate JSON key")
        data[key] = value
    return data


def _public_error_detail(value, tokens):
    from .telemetry_archive import scrub_credentials

    if isinstance(value, dict):
        return {key: "[已脱敏]" if isinstance(key, str) and key.casefold().replace("-", "_") in PRIVATE_FIELDS
                else _public_error_detail(item, tokens) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_public_error_detail(item, tokens) for item in value]
    if isinstance(value, str):
        for token in tokens:
            value = value.replace(token, "[已脱敏]")
        return scrub_credentials(value)
    return value


def _validate_keys(operator_key, reviewer_key):
    if (not all(isinstance(key, str) and TOKEN.fullmatch(key)
                for key in (operator_key, reviewer_key))
            or operator_key == reviewer_key):
        raise ValueError("Set distinct operator and reviewer keys (32-128 URL-safe characters)")


class LocalServer(ThreadingMixIn, HTTPServer):
    # Cold loads fan out requests for assets, telemetry and the account pool.
    request_queue_size = 64
    # Join active handlers before closing SQLite.
    daemon_threads = False

    def __init__(self, port, platform, operator_key, reviewer_key, orchestrator=None,
                 platform_v24=None, quota_router=None, studio=None):
        _validate_keys(operator_key, reviewer_key)
        self.platform = platform
        self.orchestrator = orchestrator
        self.platform_v24 = platform_v24
        self.quota_router = quota_router
        self.studio = studio
        self.keys = {"operator": operator_key, "reviewer": reviewer_key}
        self.draining = Event()
        self.drain_lock = Lock()
        self.operator_shutdown_enabled = False
        super().__init__(("127.0.0.1", port), Handler)
        evolution = getattr(studio, "evolution", None)
        if evolution is not None and platform_v24 is not None:
            from .studio_evolution import run_scheduled

            evolution.start(lambda scope, night, spec: run_scheduled(studio, self, scope, night, spec))

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(5)
        return connection, address

    def server_close(self):
        super().server_close()
        for name in ("background", "decision_deck", "evolution"):
            worker = getattr(self.studio, name, None)
            if worker is not None:
                worker.close()
        closer = getattr(self.studio, "close_phase35", None)
        if closer is not None:
            closer()

    def begin_operator_shutdown(self):
        with self.drain_lock:
            if self.draining.is_set():
                return False
            self.platform_v24.set_accepting(False)
            self.draining.set()
            return True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        # Request target and headers can include untrusted data.
        pass

    def _reply(self, status, payload):
        from .studio_stream import StudioReply

        if isinstance(payload, StudioReply):
            self.close_connection = True
            self.send_response(status)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            if getattr(self, "studio_traceparent", None):
                self.send_header("traceparent", self.studio_traceparent)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.send_header("X-Content-Type-Options", "nosniff")
            try:
                self.end_headers()
            except (ConnectionError, TimeoutError):
                payload.events.close()
                return
            payload.write(self)
            return
        self.close_connection = True
        mime = "application/json"
        extra_headers = ()
        if isinstance(payload, tuple):
            if len(payload) == 3:
                body, mime, extra_headers = payload
            else:
                body, mime = payload
        else:
            body = b"" if status == 204 else json.dumps(payload, allow_nan=False).encode("utf-8")
        self.send_response(status)
        if getattr(self, "studio_traceparent", None):
            self.send_header("traceparent", self.studio_traceparent)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        if not any(name.lower() == "content-security-policy" for name, _ in extra_headers):
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'")
        for h_name, h_val in extra_headers:
            self.send_header(h_name, h_val)
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        if status != 204:
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _identity(self, allowed):
        values = self.headers.get_all("Authorization", [])
        if len(values) != 1:
            raise APIError(401, "AUTH_REQUIRED")
        scheme, _, candidate = values[0].partition(" ")
        if scheme.lower() != "bearer" or not TOKEN.fullmatch(candidate):
            raise APIError(401, "AUTH_REQUIRED")
        for role, key in self.server.keys.items():
            if hmac.compare_digest(candidate, key):
                if role not in allowed:
                    raise APIError(403, "FORBIDDEN")
                return "local:" + role
        raise APIError(401, "AUTH_REQUIRED")

    def _body(self, allow_empty=False):
        values = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") is not None:
            raise APIError(400, "INVALID_BODY")
        if allow_empty and (not values or values == ["0"]):
            return {}
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,10}", values[0]):
            raise APIError(400, "INVALID_BODY")
        size = int(values[0])
        limit = MAX_BODY_V40 if self.path.startswith((
            "/v2/admin/antigravity/",
            "/v2/admin/browser/",
            "/v2/admin/backends/",
            "/v2/admin/bridge/",
            "/v2/admin/ai-eco/memory/save",
            "/api/quota/",
            "/api/studio/chat",
            "/api/studio/canvas/",
            "/api/studio/autonomy/",
            "/api/memory/mcp",
            "/v1/chat/completions",
        )) else MAX_BODY
        if self.path.startswith("/v2/admin/evolution/"):
            limit = 16384
        if size > limit:
            raise APIError(413, "BODY_TOO_LARGE")
        if self.headers.get_content_type() != "application/json":
            raise APIError(415, "JSON_REQUIRED")
        raw = self.rfile.read(size)
        if len(raw) != size:
            raise APIError(400, "INCOMPLETE_BODY")
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
        except (ValueError, RecursionError) as exc:
            raise APIError(400, "INVALID_JSON") from exc
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_BODY")
        return data

    def _route(self):
        method, path = self.command, self.path
        platform = self.server.platform
        clean_api_path = path.split("?", 1)[0]
        if clean_api_path == "/api/operations/shutdown" and self.server.operator_shutdown_enabled:
            from .v24_http import _bearer, _host_ok

            if method == "GET" and path == clean_api_path:
                if self.client_address[0] != "127.0.0.1" or not _host_ok(self):
                    raise APIError(403, "FORBIDDEN")
                return 200, {"enabled": True, "draining": self.server.draining.is_set()}
            if method != "POST" or path != clean_api_path:
                raise APIError(404, "NOT_FOUND")
            origin = self.headers.get_all("Origin", [])
            if (self.client_address[0] != "127.0.0.1" or not _host_ok(self)
                    or origin and origin != ["http://" + self.headers["Host"]]):
                raise APIError(403, "FORBIDDEN")
            subject = self.server.platform_v24.authenticate(_bearer(self), read_snapshot=True)
            if subject["subject_id"] != "operator" or "admin.write" not in subject["scopes"]:
                raise APIError(403, "FORBIDDEN")
            if self._body(allow_empty=True):
                raise APIError(400, "INVALID_BODY")
            self.stop_after_reply = self.server.begin_operator_shutdown()
            return 202, {"status": "draining"}
        if self.server.draining.is_set() and method not in {"GET", "HEAD"}:
            raise APIError(503, "SERVICE_DRAINING")
        if getattr(self.server, "platform_v2", None) is not None:
            from .platform_v2_http import matches as v2_matches, route as platform_v2_route
            if v2_matches(clean_api_path, self.server):
                return platform_v2_route(self, clean_api_path)
        intelligence = getattr(self.server, "intelligence", None)
        if getattr(self.server, "aggregation", None) is not None and (
                clean_api_path.startswith("/api/") or clean_api_path == "/models"):
            from .aggregation_http import matches, route as aggregation_route

            if matches(clean_api_path):
                return aggregation_route(self, clean_api_path)
        if method == "GET" and intelligence is not None and (
                clean_api_path in {"/api/providers", "/api/telemetry/evolution"}
                or clean_api_path.startswith("/api/telemetry/evolution/evidence/")):
            from .v24_http import _host_ok

            if not _host_ok(self):
                raise APIError(400, "INVALID_HOST")
            origins = self.headers.get_all("Origin", [])
            if origins and origins != ["http://" + self.headers["Host"]]:
                raise APIError(403, "FORBIDDEN")
            if clean_api_path == "/api/providers":
                return 200, intelligence.registry.view()
            if clean_api_path == "/api/telemetry/evolution":
                return 200, intelligence.snapshot()
            parts = clean_api_path.removeprefix("/api/telemetry/evolution/evidence/").split("/")
            if len(parts) != 2:
                raise APIError(404, "NOT_FOUND")
            return 200, intelligence.evidence(*parts)
        if self.server.studio is not None and clean_api_path.startswith("/api/studio/autonomy/"):
            from .autonomy_http import route as autonomy_route

            return autonomy_route(self, clean_api_path)
        if self.server.studio is not None and (
                clean_api_path in {"/", "/goal"} or clean_api_path.startswith(("/studio-assets/", "/api/studio/"))):
            from .studio_http import route as studio_route

            return studio_route(self, "/" if clean_api_path == "/goal" else clean_api_path)
        if clean_api_path.startswith("/api/quota/"):
            from .quota_http import route as quota_route

            return quota_route(self)
        if getattr(self.server, "fleet", None) is not None and clean_api_path.startswith("/api/fleet/"):
            from orchestrator.fleet.api import route as fleet_route

            return fleet_route(self)
        if method == "GET" and path == "/healthz":
            return 200, {"status": "ok"}
        if method == "GET" and path == "/openapi.json":
            contract = json.loads(OPENAPI.read_text(encoding="utf-8"))
            if self.server.orchestrator:
                from .openapi_v23 import extend

                contract = extend(contract)
            return 200, contract
        if self.server.orchestrator and (path in {"/", "/console.js", "/console.css"}
                                         or path.startswith(("/v1/agents", "/v1/workflow"))):
            from .v23_http import route

            return route(self, KEY)
        if self.server.platform_v24 is not None:
            clean_path = path.split("?", 1)[0]
            v24_static = {
                "/legacy", "/legacy/", "/legacy-entry.js", "/v24", "/v24/", "/v24.js", "/v24.css",
                "/v24/env", "/v24/env.js", "/v24/env-echo",
                "/v24/probe", "/v24/probe.js", "/v24/probe-cookie",
            }
            if clean_path.startswith("/v2/") or clean_path in v24_static:
                from .v24_http import route as v24_route

                return v24_route(self)
            if method == "GET" and clean_path == "/":
                _, _, search = path.partition("?")
                if parse_qs(search, keep_blank_values=True).keys() & {"workbench", "studio"}:
                    raise APIError(503, "STUDIO_RELEASE_MISSING")
                return 307, (b"", "text/plain; charset=utf-8", (("Location", "/legacy"),))

        task_match = TASK_PATH.fullmatch(path)
        is_approval = method == "POST" and task_match and task_match[2] == "approval"
        read_only = method == "GET"
        allowed = ("operator", "reviewer") if read_only else ("reviewer",) if is_approval else ("operator",)
        actor = ACTOR.set(self._identity(allowed))
        try:
            if path.startswith("/v1/projects/") and not path.startswith("/v1/projects/demo/"):
                logging.warning("Mock access denied: project outside demo")
                raise APIError(404, "NOT_FOUND")
            if read_only and path == "/v1/agents":
                return 200, platform.agents()
            if method == "POST" and path == "/v1/projects/demo/tasks":
                keys = self.headers.get_all("Idempotency-Key", [])
                if len(keys) != 1 or not KEY.fullmatch(keys[0]):
                    raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
                data = self._body()
                if set(data) != {"scenario"} or data["scenario"] not in SCENARIOS:
                    raise APIError(400, "INVALID_SCENARIO")
                task, replay = platform.submit(keys[0], data["scenario"])
                return (200 if replay else 201), task
            if method == "POST" and path == "/v1/dispatch":
                keys = self.headers.get_all("Idempotency-Key", [])
                if len(keys) != 1 or not KEY.fullmatch(keys[0]):
                    raise APIError(400, "INVALID_IDEMPOTENCY_KEY")
                data = self._body(allow_empty=True)
                agent_id = data.get("agent_id", "mock-local")
                task_id = data.get("task_id")
                if (set(data) - {"agent_id", "task_id"}
                        or not isinstance(agent_id, str) or not AGENT_ID.fullmatch(agent_id)
                        or ("task_id" in data and (not isinstance(task_id, str)
                                                   or not TASK_ID.fullmatch(task_id)))):
                    raise APIError(400, "INVALID_DISPATCH")
                task = platform.dispatch_next(keys[0], agent_id, task_id)
                return (204, None) if task is None else (200, task)
            if task_match:
                task_id, action = task_match.groups()
                if read_only:
                    if not action:
                        return 200, platform.task(task_id)
                    if action == "result":
                        return 200, platform.result(task_id)
                    if action == "audit":
                        return 200, platform.audit(task_id)
                if is_approval:
                    data = self._body()
                    if (set(data) != {"approved", "revision"}
                            or type(data["approved"]) is not bool
                            or type(data["revision"]) is not int
                            or not 1 <= data["revision"] <= 2**31 - 1):
                        raise APIError(400, "INVALID_APPROVAL")
                    return 200, platform.approval(task_id, data["approved"], data["revision"])
                if method == "POST" and action == "cancel":
                    return 200, platform.cancel(task_id)
            raise APIError(404, "NOT_FOUND")
        finally:
            ACTOR.reset(actor)

    def _handle(self):
        started = perf_counter()
        logs = getattr(getattr(self.server, "studio", None), "logs", None)
        if getattr(self.server, "platform_v2", None) is not None:
            from .platform_v2_http import matches as v2_matches
            if v2_matches(self.path.split("?", 1)[0], self.server):
                logs = None
        if logs and not self.path.startswith(("/studio-assets/","/api/studio/logs/")):
            logs.memory({"component":"transport.receive", "level":"DEBUG", "message":self.command})
        try:
            status, body = self._route()
        except APIError as exc:
            status = exc.status
            body = {"error": exc.code}
            if exc.detail:
                tokens = []
                for authorization in self.headers.get_all("Authorization", []):
                    scheme, _, token = authorization.partition(" ")
                    if scheme.casefold() == "bearer" and len(token) >= 8:
                        tokens.append(token)
                body["detail"] = _public_error_detail(exc.detail, tokens)
        except worker.ContractViolation as exc:
            status, body = (404 if exc.code == "TASK_NOT_FOUND" else 400), {"error": exc.code}
        except worker.TransitionError as exc:
            status, body = 409, {"error": exc.code}
        except TimeoutError:
            status, body = 408, {"error": "REQUEST_TIMEOUT"}
        except StoreUnavailable:
            status, body = 503, {"error": "STORAGE_UNAVAILABLE"}
        except sqlite3.OperationalError as exc:
            busy = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            status, body = (503, {"error": "STORAGE_BUSY"}) if busy else (500, {"error": "INTERNAL_ERROR"})
        except Exception:
            logging.error("Unexpected Mock API failure")
            status, body = 500, {"error": "INTERNAL_ERROR"}
        trace = getattr(self, "studio_traceparent", "").split("-")
        trace_id = trace[1] if len(trace) == 4 else token_hex(16)
        span_id = trace[2] if len(trace) == 4 else token_hex(8)
        intelligence = getattr(self.server, "intelligence", None)
        if intelligence is not None:
            if len(trace) != 4:
                self.studio_traceparent = f"00-{trace_id}-{span_id}-01"
            intelligence.observe_http(self.path.split("?", 1)[0], perf_counter() - started, status)
        if logs and not self.path.startswith(("/api/studio/logs/", "/studio-assets/")):
            if len(trace) != 4:
                self.studio_traceparent = f"00-{trace_id}-{span_id}-01"
                logs.emit({"component":"studio.request", "trace_id":trace_id, "span_id":span_id,
                           "level":"ERROR" if status in (408,409) or status>=500 else "INFO",
                           "message":body.get("error", self.command) if isinstance(body, dict) else self.command,
                           "duration_ms":(perf_counter()-started)*1000, "status":status})
        try:
            from .openai_v1_proxy import Events
            if isinstance(body, Events):
                body.write(self)
            else:
                self._reply(status, body)
        except (ConnectionError, TimeoutError):
            if logs:
                logs.emit({"component":"transport.send","trace_id":trace_id,"span_id":token_hex(8),
                           "message":"response transport interrupted","level":"ERROR"})
        finally:
            if getattr(self, "stop_after_reply", False):
                self.stop_after_reply = False
                Thread(target=self.server.shutdown, name="18767-operator-shutdown", daemon=True).start()

    do_GET = _handle
    do_POST = _handle
    do_PATCH = _handle
    do_DELETE = _handle

    def do_PUT(self):
        if getattr(self.server, "fleet", None) is not None and self.path.startswith("/api/fleet/"):
            return self._handle()
        self.send_error(501, "Unsupported method")


def _schedule(orchestrator, stop):
    while not stop.wait(0.25):
        try:
            orchestrator.step()
        except Exception:
            logging.error("V2.3 scheduler step failed")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--v23", action="store_true", help="Enable V2.3 registry, workflows and Web console")
    parser.add_argument("--v24", action="store_true",
                        help="Enable the V2.4 persistent unified gateway, dashboard and execution API")
    parser.add_argument("--v40", action="store_true",
                        help="Enable V4.0 G5 Antigravity candidate integration on top of V2.4")
    parser.add_argument("--auto", action="store_true", help="Automatically schedule pending V2.3 steps")
    parser.add_argument("--v24-credentials", type=Path, default=None,
                        help="Optional JSON file with V2.4 subject tokens (created and printed on first run otherwise)")
    args = parser.parse_args()
    if args.auto and not args.v23:
        parser.error("--auto requires --v23")
    if (args.v24 or args.v40) and args.v23:
        parser.error("--v24/--v40 supersedes --v23; run one mode per state directory")
    operator_key = os.environ.get("JJH_MOCK_OPERATOR_KEY")
    reviewer_key = os.environ.get("JJH_MOCK_REVIEWER_KEY")
    try:
        _validate_keys(operator_key, reviewer_key)
        platform = Platform(args.state_dir)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        orchestrator = None
        platform_v24 = None
        if args.v24 or args.v40:
            from .v24_platform import PlatformV24

            tokens = {}
            if args.v24_credentials and args.v24_credentials.exists():
                tokens = json.loads(args.v24_credentials.read_text(encoding="utf-8"))
            platform_v24 = PlatformV24(platform, tokens=tokens, enable_v40=args.v40)
            if platform_v24.credentials:
                print("V2.4 new subject tokens (store them; not written to disk):", flush=True)
                for subject, token in sorted(platform_v24.credentials.items()):
                    print(f"  {subject}: {token}", flush=True)
        elif args.v23:
            from .v23_orchestrator import Orchestrator

            orchestrator = Orchestrator(platform)
        server_kwargs = {"platform_v24": platform_v24}
        with LocalServer(args.port, platform, operator_key, reviewer_key, orchestrator,
                         **server_kwargs) as server:
            print(f"JJH Mock API at http://127.0.0.1:{server.server_port}", flush=True)
            stop = Event()
            scheduler = None
            if args.auto:
                scheduler = Thread(target=_schedule, args=(orchestrator, stop))
                scheduler.start()
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                stop.set()
                if scheduler is not None:
                    scheduler.join()
    except ValueError as exc:
        parser.error(str(exc))
    finally:
        platform.close()


if __name__ == "__main__":
    main()
