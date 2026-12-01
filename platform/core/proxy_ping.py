"""Bounded TCP tests for proxy endpoints already selected by the console."""
from ipaddress import ip_address
from queue import Empty, Queue
import socket
from threading import BoundedSemaphore, Thread
from time import monotonic
from urllib.parse import urlsplit

from .dual_track import PROXY_SCHEMES, proxy_endpoint
from .service import APIError


PROBE_TIMEOUT = 2.0
INVALID_ADDRESS = "仅支持带端口的 IP:Port 格式测活（也可填域名:端口）。"


def ping_result(status, message, latency_ms=None):
    return {"reachable": status == "ok", "latency_ms": latency_ms,
            "status": status, "message": message}


def parse_probe_address(value):
    """Ignore URL userinfo without changing credential policy for saved addresses."""
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or len(raw) > 1024 or any(char.isspace() or not char.isprintable() for char in raw):
        return None
    try:
        parsed = urlsplit(raw if "://" in raw else "//" + raw)
        if (parsed.scheme and parsed.scheme not in PROXY_SCHEMES
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment
                or not parsed.hostname or parsed.port is None or parsed.port == 0):
            return None
        return proxy_endpoint(parsed.hostname), parsed.port
    except (APIError, ValueError):
        return None


def _addresses(host, port):
    try:
        return [ip_address(host)]
    except ValueError:
        # Use an absolute DNS name to avoid resolving through local search suffixes.
        rows = socket.getaddrinfo(host + ".", port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
        return list(dict.fromkeys(ip_address(row[4][0]) for row in rows))


def _is_public(address):
    actual = getattr(address, "ipv4_mapped", None) or address
    return (actual.is_global and not actual.is_multicast and not actual.is_reserved
            and not actual.is_unspecified and not actual.is_loopback and not actual.is_link_local
            and not getattr(actual, "is_site_local", False) and not getattr(actual, "scope_id", None))


def _connect(host, port, deadline):
    try:
        addresses = _addresses(host, port)
    except (OSError, ValueError):
        return ping_result("timeout", "域名解析失败。")
    if not addresses:
        return ping_result("timeout", "域名没有返回可用地址。")
    if not all(_is_public(address) for address in addresses):
        return ping_result("invalid", "测活仅支持已登记的公网代理。")
    message = "连接超时。"
    for address in addresses:
        started = monotonic()
        remaining = deadline - started
        if remaining <= 0:
            break
        try:
            # Use the validated numeric IP so the connection cannot re-resolve the name.
            with socket.create_connection((str(address), port), timeout=remaining):
                latency_ms = round((monotonic() - started) * 1000)
            return ping_result("ok", "代理 TCP 端口可达。", latency_ms)
        except socket.timeout:
            message = "连接超时。"
        except ConnectionRefusedError:
            message = "连接被拒绝。"
        except OSError:
            message = "无法建立 TCP 连接。"
    return ping_result("timeout", message)


class ProxyPing:
    def __init__(self):
        self._slots = BoundedSemaphore(3)

    def check(self, target):
        if not self._slots.acquire(blocking=False):
            return ping_result("timeout", "测活正在排队，请稍后重试。")
        replies = Queue(maxsize=1)
        deadline = monotonic() + PROBE_TIMEOUT

        def run():
            try:
                replies.put(_connect(*target, deadline))
            finally:
                self._slots.release()

        try:
            Thread(target=run, daemon=True).start()
        except RuntimeError:
            self._slots.release()
            return ping_result("timeout", "测活暂不可用。")
        try:
            # The caller's deadline also applies while the OS is resolving DNS.
            return replies.get(timeout=max(0, deadline - monotonic()))
        except Empty:
            return ping_result("timeout", "连接超时。")
