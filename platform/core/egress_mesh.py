"""Loopback proxy health, bounded CONNECT failover, and a separate local route."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
import os
import socket
import ssl
from threading import Event, Lock, Thread
from time import monotonic, perf_counter
from urllib.error import HTTPError
from urllib.parse import urlsplit

from .egress_causal_gate import EgressObservation, TransportFault, classify_error
from .flight_recorder import traceparent


@dataclass(frozen=True)
class Outlet:
    name: str
    port: int


@dataclass(frozen=True)
class Probe:
    l4: bool
    l7: bool
    checked_at: float


class _TunnelResponse:
    def __init__(self, response, connection):
        self.response, self.connection = response, connection

    def __getattr__(self, name):
        return getattr(self.response, name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.response.close()
        self.connection.close()


class EgressMesh:
    def __init__(self, outlets, *, local_open, direct_open, local_port=11434, probe_timeout=.075,
                 probe_origin="https://api.openai.com", refresh=2., probe=None, connect=None):
        self.outlets = tuple(outlets)
        if (any(outlet.name not in ("primary", "backup") or not 1 <= outlet.port <= 65535 for outlet in self.outlets)
                or len({outlet.name for outlet in self.outlets}) != len(self.outlets)
                or len({outlet.port for outlet in self.outlets}) != len(self.outlets)
                or not 1 <= local_port <= 65535):
            raise ValueError("Invalid loopback egress configuration")
        self.local = Outlet("ollama", local_port)
        self.local_open, self.direct_open = local_open, direct_open
        self._timeout, self._refresh = probe_timeout, refresh
        self._probe_origin = urlsplit(probe_origin)
        self._probe = probe or self._check
        self._connect = connect or self._tunnel
        self._tls = ssl.create_default_context()
        self._health = {}
        self._lock = Lock()
        self._stop = Event()
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="studio-egress-probe")
        self._monitor = None

    @classmethod
    def configured(cls, local_open, direct_open, *, local_port=None):
        outlets = []
        for name in ("primary", "backup"):
            setting = os.environ.get("JJH_PHASE35_PROXY_" + name.upper() + "_PORT")
            if setting:
                outlets.append(Outlet(name, int(setting)))
        if local_port is None:
            local_origin = getattr(getattr(local_open, "__self__", None), "origin", "")
            local_port = urlsplit(local_origin).port or 11434
        return cls(outlets, local_open=local_open, direct_open=direct_open, local_port=local_port)

    def _tunnel(self, outlet, target, timeout):
        conn = HTTPSConnection("127.0.0.1", outlet.port, timeout=timeout, context=self._tls)
        conn.set_tunnel(target.hostname, target.port or 443)
        try:
            conn.connect()
            return conn
        except BaseException:
            conn.close()
            raise

    def _check(self, outlet):
        l4, l7 = False, False
        try:
            if outlet.name == "ollama":
                with socket.create_connection(("127.0.0.1", outlet.port), self._timeout) as stream:
                    l4 = True
                    stream.settimeout(self._timeout)
                    stream.sendall(b"GET /api/version HTTP/1.0\r\nHost: localhost\r\n\r\n")
                    l7 = stream.recv(64).startswith((b"HTTP/1.0 200", b"HTTP/1.1 200"))
            else:
                with socket.create_connection(("127.0.0.1", outlet.port), self._timeout):
                    l4 = True
                connection = self._tunnel(outlet, self._probe_origin, self._timeout)
                try:
                    connection.request("HEAD", "/")
                    with connection.getresponse() as reply:
                        l7 = 100 <= reply.status < 600
                finally:
                    connection.close()
        except (OSError, HTTPException):
            pass
        return Probe(l4, l7, monotonic())

    def refresh(self):
        outlets = (*self.outlets, self.local)
        jobs = [self._pool.submit(self._probe, outlet) for outlet in outlets]
        checked = {outlet.name: job.result() for outlet, job in zip(outlets, jobs)}
        with self._lock:
            self._health.update(checked)
        return checked

    def start(self):
        if self._monitor is not None or not self.outlets:
            return

        def monitor():
            while not self._stop.is_set():
                self.refresh()
                self._stop.wait(self._refresh)

        self._monitor = Thread(target=monitor, name="studio-egress-monitor", daemon=True)
        self._monitor.start()

    def close(self):
        self._stop.set()
        if self._monitor is not None:
            self._monitor.join()
        self._pool.shutdown(wait=True)

    def _ordered(self):
        with self._lock:
            health = dict(self._health)
        ordered = sorted(self.outlets, key=lambda outlet: (
            not (health.get(outlet.name) and health[outlet.name].l7
                 and monotonic() - health[outlet.name].checked_at < 3 * self._refresh),
            outlet.name != "primary",
        ))
        return ordered

    def open(self, request, *, timeout, observation=None):
        observation = observation if observation is not None else EgressObservation()
        target = urlsplit(request.full_url)
        trace = traceparent()
        if trace:
            request.add_unredirected_header("traceparent", trace)
        if target.scheme == "http" and target.hostname == "127.0.0.1":
            observation.route = "ollama"
            return self._legacy_open(self.local_open, request, timeout, observation)
        if target.scheme != "https" or not target.hostname or target.username or target.password:
            raise ValueError("Invalid egress origin")
        if not self.outlets:
            observation.route = "direct"
            return self._legacy_open(self.direct_open, request, timeout, observation)

        started = perf_counter()
        for outlet in self._ordered():
            remaining = timeout - (perf_counter() - started)
            if remaining <= 0:
                break
            observation.route = outlet.name
            if outlet.name != self.outlets[0].name:
                observation.transport_fault((perf_counter() - started) * 1000)
            try:
                connection = self._connect(outlet, target, min(self._timeout, remaining))
            except (OSError, HTTPException):
                observation.transport_fault((perf_counter() - started) * 1000)
                with self._lock:
                    self._health[outlet.name] = Probe(False, False, monotonic())
                continue
            try:
                if connection.sock is not None:
                    connection.sock.settimeout(max(.001, timeout - (perf_counter() - started)))
                path = target.path or "/"
                if target.query:
                    path += "?" + target.query
                headers = {**dict(request.header_items()), "Host": target.netloc}
                connection.request(request.get_method(), path, body=request.data, headers=headers)
                response = connection.getresponse()
            except (OSError, HTTPException):
                connection.close()
                observation.transport_fault((perf_counter() - started) * 1000)
                # The upstream may have accepted the payload. Retrying the same POST can double bill it.
                raise TransportFault(ambiguous=request.data is not None) from None
            observation.reached_model(fault=not 200 <= response.status < 300)
            if observation.state == "transport_fault":
                observation.failover_ms = (perf_counter() - started) * 1000
            response = _TunnelResponse(response, connection)
            if not 200 <= response.status < 300:
                raise HTTPError(request.full_url, response.status, response.reason, response.headers, response)
            return response
        raise TransportFault()

    @staticmethod
    def _legacy_open(opener, request, timeout, observation):
        try:
            response = opener(request, timeout=timeout)
        except (HTTPError, OSError) as error:
            classify_error(error, observation)
            raise
        observation.reached_model()
        return response
