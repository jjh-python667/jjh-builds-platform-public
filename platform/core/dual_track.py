"""Credential-free proxy inventory for local VM and browser administration."""
from collections import defaultdict
from contextlib import closing
from datetime import date
from http.client import HTTPConnection, HTTPException
from ipaddress import ip_address
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import urlsplit

from .service import APIError


LABEL = re.compile(r"[\w .(),（）·+\-]{0,160}")
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PROXY_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4"}
SAVED_PROXY_SCHEMES = {"http", "https", "socks5"}
PROFILE_KEY = re.compile(r"[A-Za-z0-9_-]{1,64}")
NOTE_CREDENTIAL = re.compile(
    r"\bBearer\s+\S+|\S+:\S+@|"
    r"\b(?:password|passwd|token|authorization|(?:api|access|refresh)[_ -]?(?:key|token))\s*[=:：]|"
    r"(?:密码|口令|令牌)\s*[=:：]",
    re.IGNORECASE,
)


def proxy_endpoint(value):
    """Parse an address without making any network request or keeping credentials."""
    if not isinstance(value, str):
        raise APIError(400, "INVALID_PROXY_ENDPOINT")
    raw = value.strip()
    if not raw:
        return ""
    if len(raw) > 320 or any(c.isspace() or not c.isprintable() for c in raw):
        raise APIError(400, "INVALID_PROXY_ENDPOINT")
    try:
        return str(ip_address(raw))
    except ValueError:
        pass
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        if (parsed.username is not None or parsed.password is not None or parsed.query
                or parsed.fragment or parsed.path not in ("", "/")
                or (parsed.scheme and parsed.scheme.lower() not in PROXY_SCHEMES)):
            raise ValueError
        if parsed.port is not None and not 1 <= parsed.port <= 65535:
            raise ValueError
        host = (parsed.hostname or "").rstrip(".")
        if "%" in host:
            raise ValueError
        try:
            return str(ip_address(host))
        except ValueError:
            host = host.encode("idna").decode("ascii").lower()
        if (not 1 <= len(host) <= 253
                or not all(HOST_LABEL.fullmatch(part) for part in host.split("."))
                or re.fullmatch(r"[0-9.]+", host)):
            raise ValueError
        return host
    except (ValueError, UnicodeError):
        raise APIError(400, "INVALID_PROXY_ENDPOINT") from None


def label(value, *, region=False):
    if not isinstance(value, str) or not LABEL.fullmatch(value.replace(" / ", " · ") if region else value):
        raise APIError(400, "INVALID_ASSET_LABEL")
    return value.strip()


def parse_proxy_address(value):
    """Read one credential-free address, accepting host:port as SOCKS5."""
    endpoint = proxy_endpoint(value)
    raw = value.strip()
    try:
        parsed = urlsplit(raw if "://" in raw else "socks5://" + raw)
        if not endpoint or parsed.scheme not in SAVED_PROXY_SCHEMES or parsed.port is None:
            raise ValueError
        return parsed.scheme, endpoint, parsed.port
    except ValueError:
        raise APIError(400, "INVALID_PROXY_ADDRESS") from None


def format_proxy_address(scheme, endpoint, port):
    if scheme not in SAVED_PROXY_SCHEMES or not endpoint or type(port) is not int or not 1 <= port <= 65535:
        return ""
    host = "[" + endpoint + "]" if ":" in endpoint else endpoint
    return f"{scheme}://{host}:{port}"


def asset_note(value):
    if not isinstance(value, str) or len(value) > 240:
        raise APIError(400, "INVALID_ASSET_NOTE")
    value = value.replace("\r\n", "\n").strip()
    if NOTE_CREDENTIAL.search(value) or any(c != "\n" and not c.isprintable() for c in value):
        raise APIError(400, "INVALID_ASSET_NOTE")
    return value


def display_label(value, *, region=False):
    """Suppress historical values that look like URLs, auth fields or free-form logs."""
    try:
        return label(value, region=region)
    except APIError:
        return ""


def proxy_expiry(value):
    try:
        if isinstance(value, str) and (not value or date.fromisoformat(value).isoformat() == value):
            return value
    except ValueError:
        pass
    raise APIError(400, "VM_INVALID_PROXY_EXPIRY")


def legacy_proxy_note(value):
    """Accept existing URL-style notes, but only keep their address or a plain label."""
    if not isinstance(value, str):
        return "", ""
    value = value.strip()
    if value and ("://" in value or "." in value or ":" in value):
        try:
            return "", proxy_endpoint(value)
        except APIError:
            if "://" in value or ":" in value:
                return "", ""
    return display_label(value), ""


def native_profiles(registries):
    items, unavailable = [], []
    for source, registry in registries:
        try:
            path = Path(registry)
            if not path.is_file():
                continue
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro",
                                         uri=True, timeout=1)) as db:
                profiles = db.execute("""
                    SELECT profile_id, name, group_name, archived,
                           CASE WHEN json_valid(proxy_json) THEN json_extract(proxy_json, '$.host') END,
                           CASE WHEN json_valid(proxy_json) THEN json_extract(proxy_json, '$.scheme') END,
                           CASE WHEN json_valid(proxy_json) THEN json_extract(proxy_json, '$.port') END,
                           CASE WHEN json_valid(proxy_json) THEN
                               COALESCE(json_type(proxy_json, '$.username'), 'null') <> 'null'
                               OR COALESCE(json_type(proxy_json, '$.password'), 'null') <> 'null'
                           END
                      FROM profiles
                """).fetchall()
            for key, name, purpose, archived, host, scheme, port, auth in profiles:
                if not isinstance(key, str) or not PROFILE_KEY.fullmatch(key):
                    continue
                try:
                    endpoint = proxy_endpoint(host or "") if scheme != "direct" else ""
                except APIError:
                    endpoint = ""
                items.append({"id": source + ":" + key, "name": display_label(name) or "未命名",
                              "profile_key": key, "port": port if type(port) is int else None,
                              "scheme": scheme if scheme in PROXY_SCHEMES else None, "has_proxy_auth": bool(auth),
                              "track": "fp", "source": source, "purpose": display_label(purpose),
                              "endpoint": endpoint, "region": "", "archived": bool(archived)})
        except (OSError, sqlite3.Error):
            unavailable.append(source)
    return items, unavailable


def proxy_binding(item):
    return item["endpoint"], item.get("port")


def find_conflicts(items):
    by_binding = defaultdict(list)
    for item in items:
        if item["endpoint"]:
            by_binding[proxy_binding(item)].append(item)
    return {binding: rows for binding, rows in by_binding.items() if len(rows) > 1}


def require_available(endpoint, own_id, items, unavailable, body, *, port=None):
    if not endpoint:
        return
    if unavailable:
        raise APIError(503, "PROXY_INVENTORY_UNAVAILABLE")
    conflicts = [row["name"] for row in items if row["endpoint"] == endpoint and row["id"] != own_id
                 and (port is None or row.get("port") == port)]
    if conflicts and body.get("force_proxy_conflict") is not True:
        raise APIError(409, "PROXY_ENDPOINT_CONFLICT",
                       {"endpoint": endpoint, "names": sorted(set(conflicts))})


def save_native_profile(console, profile_key, payload):
    """Use the existing managed loopback service. Never persist its Bearer token."""
    try:
        ready = urlsplit(console.open())
        if ready.scheme != "http" or ready.hostname != "127.0.0.1" or not ready.port:
            raise ValueError
        token = ready.fragment.removeprefix("token=")
        if not ready.fragment.startswith("token=") or not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
            raise ValueError
        with closing(HTTPConnection("127.0.0.1", ready.port, timeout=10)) as client:
            method = "PUT" if profile_key else "POST"
            path = "/api/profiles" + ("/" + profile_key if profile_key else "")
            client.request(method, path, json.dumps(payload).encode("utf-8"),
                           {"Authorization": "Bearer " + token, "Content-Type": "application/json"})
            result = client.getresponse()
            if result.status not in (200, 201):
                code = 409 if result.status == 409 else 502
                raise APIError(code, "FP_PROFILE_SAVE_FAILED")
    except (OSError, ValueError, RuntimeError, HTTPException):
        raise APIError(503, "BROWSER_CONSOLE_UNAVAILABLE") from None
