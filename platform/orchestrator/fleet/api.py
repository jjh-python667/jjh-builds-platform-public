"""Operator-only fleet routes on the existing loopback control center."""

import re

from core.service import APIError

from .incidents import read_png

SLOT_ACTION = re.compile(r"/api/fleet/(vm_[123])/(config|verify|rollback-snapshot|unquarantine)")
SCREENSHOT_ROUTE = re.compile(r"/api/fleet/screenshots/([0-9a-f]{32}\.png)")


def route(handler):
    from core.v24_http import _bearer

    bind_ip, port = handler.server.server_address
    host = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
    allowed_hosts = {host, "127.0.0.1:80"} if port == 80 else {host}
    host_values = handler.headers.get_all("Host", [])
    if (bind_ip != "127.0.0.1" or handler.client_address[0] != "127.0.0.1"
            or len(host_values) != 1 or host_values[0] not in allowed_hosts):
        raise APIError(400, "INVALID_HOST")
    origins = handler.headers.get_all("Origin", [])
    if origins and origins != ["http://" + host]:
        raise APIError(403, "FORBIDDEN")
    fetch_sites = handler.headers.get_all("Sec-Fetch-Site", [])
    if fetch_sites and fetch_sites not in (["same-origin"], ["none"]):
        raise APIError(403, "FORBIDDEN")
    if handler.server.platform_v24.authenticate(_bearer(handler))["subject_id"] != "operator":
        raise APIError(403, "FORBIDDEN")
    fleet = handler.server.fleet
    method, path = handler.command, handler.path
    if getattr(fleet, "read_only", False) and method != "GET":
        raise APIError(409, "FLEET_READ_ONLY")
    try:
        if (method, path) == ("GET", "/api/fleet/status"):
            return 200, fleet.status()
        shot = SCREENSHOT_ROUTE.fullmatch(path)
        if method == "GET" and shot:
            data = read_png(fleet.root / "logs" / "fleet_screenshots" / shot[1])
            if data is None:
                raise APIError(404, "NOT_FOUND")
            return 200, (data, "image/png", (("Cross-Origin-Resource-Policy", "same-origin"),))
        if (method, path) == ("POST", "/api/fleet/failover"):
            if handler._body(allow_empty=True):
                raise APIError(400, "INVALID_BODY")
            return 200, fleet.failover()
        match = SLOT_ACTION.fullmatch(path)
        if match:
            vm_id, action = match.groups()
            if (method, action) == ("PUT", "config"):
                return 200, fleet.configure(vm_id, handler._body())
            if method == "POST" and action != "config":
                if handler._body(allow_empty=True):
                    raise APIError(400, "INVALID_BODY")
                execute = {"verify": fleet.verify, "rollback-snapshot": fleet.rollback,
                           "unquarantine": fleet.unquarantine}
                return 200, execute[action](vm_id)
    except ValueError:
        raise APIError(409, "FLEET_REQUEST_REJECTED") from None
    except OSError:
        raise APIError(503, "FLEET_UNAVAILABLE") from None
    raise APIError(404, "NOT_FOUND")
