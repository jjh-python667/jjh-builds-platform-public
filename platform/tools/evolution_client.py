"""Shared loopback client for the 18767 evolution service."""
import os
import urllib.request
from typing import Any
from urllib.parse import urlsplit

DEFAULT_BASE = "http://127.0.0.1:18767"


class FailLoud(Exception):
    def __init__(self, code: str, detail: str = "", payload: Any = None):
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.payload = payload


def load_token() -> str:
    token = (os.environ.get("JJH_OPERATOR_TOKEN") or "").strip()
    if not token:
        path = (os.environ.get("JJH_OPERATOR_TOKEN_FILE") or "").strip()
        if path:
            try:
                token = PathRead(path)
            except OSError as exc:
                raise FailLoud("TOKEN_FILE_UNREADABLE", str(exc)) from exc
            token = token.strip()
    if not token:
        raise FailLoud(
            "AUTH_REQUIRED",
            "Set JJH_OPERATOR_TOKEN or JJH_OPERATOR_TOKEN_FILE. "
            "Do not pass a token on the command line.",
        )
    return token


def PathRead(path: str) -> str:
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def loopback_base(value):
    try:
        parsed = urlsplit(value)
        valid = (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost"}
                 and parsed.port is not None and parsed.username is None and parsed.password is None
                 and parsed.path in {"", "/"} and not parsed.query and not parsed.fragment)
    except ValueError:
        valid = False
    if not valid:
        raise FailLoud("BASE_NOT_LOOPBACK", "Use http://127.0.0.1:<port> or http://localhost:<port>.")
    return value.rstrip("/")
