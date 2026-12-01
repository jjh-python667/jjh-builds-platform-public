"""Isolated loopback wire faults, GPU admission and prequential drift acceptance."""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
from random import Random
import socket
from socketserver import BaseRequestHandler, ThreadingTCPServer
import ssl
import struct
from threading import Event, Thread
from time import monotonic, perf_counter, sleep
from urllib.request import Request

import pytest

from core.egress_causal_gate import EgressObservation
from core.egress_mesh import EgressMesh, Outlet
from core.metacog_router import AdaptiveConformal, ConformalCascade
from core.service import APIError
from core.studio_local import LocalModelScheduler, MIB, OLLAMA_ORIGIN
from core.studio_models import ModelChannels
from core.studio_router import classify_intent
from core.vram_governor import NVML, VramSnapshot, inference_priority


def evidence(name, fields):
    target = os.environ.get("STUDIO_PHASE35_SYSTEM_METRICS")
    if target:
        path = Path(target)
        previous = json.loads(path.read_text(encoding="utf8")) if path.exists() else {}
        previous[name] = fields
        path.write_text(json.dumps(previous, indent=2) + "\n", encoding="utf8")


@contextmanager
def serving(server):
    try:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        thread.start()
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def tls_contexts(root):
    # Generate an ephemeral fixture certificate. No production trust store or key files are changed.
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "phase35.invalid")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName("api.openai.com")]), critical=False)
            .sign(key, hashes.SHA256()))
    certfile, keyfile = root / "cert.pem", root / "key.pem"
    certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(certfile, keyfile)
    return server, ssl.create_default_context(cafile=str(certfile))


def read_headers(stream):
    request = stream.readline(8192).decode("ascii").split()
    headers = {}
    if not request:
        return "", headers
    for line in iter(stream.readline, b""):
        if line == b"\r\n":
            break
        key, value = line.decode("ascii").split(":", 1)
        headers[key.lower()] = value.strip()
    return request[0], headers


class ProxyServer(ThreadingTCPServer):
    daemon_threads = True
    def __init__(self, context):
        super().__init__(("127.0.0.1", 0), ConnectHandler)
        self.context = context
        self.mode = "healthy"
        self.received = 0

    @property
    def port(self):
        return self.server_address[1]


def reset(stream):
    stream.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                      struct.pack("hh" if os.name == "nt" else "ii", 1, 0))


class ConnectHandler(BaseRequestHandler):
    def handle(self):
        raw = self.request
        raw.settimeout(2)
        try:
            with raw.makefile("rb") as headers:
                method, _ = read_headers(headers)
            if method != "CONNECT":
                return
            if self.server.mode == "rst":
                reset(raw)
                return
            if self.server.mode == "timeout":
                sleep(.35)
                return
            raw.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            with self.server.context.wrap_socket(raw, server_side=True) as tls, tls.makefile("rb") as stream:
                method, fields = read_headers(stream)
                body = json.loads(stream.read(int(fields.get("content-length", 0))) or b"{}")
                if method == "HEAD":
                    reply, status = b"", "200 OK"
                else:
                    self.server.received += 1
                    if self.server.mode == "post_rst":
                        reset(tls)
                        return
                    if self.server.mode == "upstream":
                        reply, status = b'{"error":"upstream unavailable"}', "503 Service Unavailable"
                    elif body.get("stream"):
                        reply = b'data: {"choices":[{"delta":{"content":"ready"}}]}\n\ndata: [DONE]\n\n'
                        status = "200 OK"
                    else:
                        reply, status = b'{"choices":[{"message":{"content":"ready"}}]}', "200 OK"
                tls.sendall(f"HTTP/1.1 {status}\r\nContent-Length: {len(reply)}\r\nConnection: close\r\n\r\n".encode() + reply)
        except (OSError, HTTPException):
            pass


class Keys:
    def read(self):
        return {"openai": "fixture-local-auth"}


def test_wire_failover_and_causal_freeze(tmp_path, monkeypatch):
    server_context, client_context = tls_contexts(tmp_path)
    messages = [{"role": "user", "content": "Describe the coastline."}]
    agents = [{"id": "one", "name": "One", "provider": "openai", "model": "gpt-4o-mini"},
              {"id": "two", "name": "Two", "provider": "openai", "model": "gpt-4o"}]
    observations = []
    original = EgressObservation.record

    def record(observation):
        original(observation)
        observations.append(deepcopy(observation))

    def no_network(*args, **kwargs):
        raise AssertionError("test requests must stay inside the loopback fixtures")

    monkeypatch.setattr(EgressObservation, "record", record)
    with serving(ProxyServer(server_context)) as primary, serving(ProxyServer(server_context)) as backup:
        # This listener is an isolated, non-Ollama port. The local L7 health probe must fail.
        mesh = EgressMesh([Outlet("primary", primary.port), Outlet("backup", backup.port)],
                          local_open=no_network, direct_open=no_network, local_port=backup.port,
                          refresh=300., probe_timeout=.085)
        mesh._tls = client_context
        channels = ModelChannels(Keys(), open_request=no_network, egress_mesh=mesh)
        try:
            health = mesh.refresh()
            assert health["primary"].l7 and health["backup"].l7 and not health["ollama"].l7
            router = channels.router
            chosen = router.rank_candidates(agents, classify_intent(messages), rng=Random(42))[0]
            chosen_key = router.arm_key(chosen["provider"], chosen["model"])

            def complete():
                return channels.complete_routed(chosen, [], messages)

            def stream():
                return list(channels.stream(chosen, [], messages, instruction="", forbidden=(),
                                            allow_cloud=True, cancel=Event(), enable_hedge=False))

            def policy():
                return deepcopy(({key: (arm.regime.runs, arm.regime.observations, arm.total_calls)
                                  for key, arm in router._arms.items()}, router._adaptive.regret.regrets))

            assert complete()["content"] == "ready"
            assert router._arms[chosen_key].regime.observations == 1
            assert router._adaptive.regret.regrets
            before = policy()
            counts = Counter()
            stats = {}
            for style, call in (("sync", complete), ("stream", stream)):
                for fault in ("rst", "timeout"):
                    samples = []
                    for _ in range(5):
                        primary.mode = "healthy"
                        assert mesh.refresh()["primary"].l7
                        primary.mode = fault
                        result = call()
                        assert (result["content"] == "ready" if style == "sync"
                                else [e["text"] for e in result if e["type"] == "delta"] == ["ready"])
                        observed = observations[-1]
                        assert observed.route == "backup" and observed.state == "transport_fault"
                        assert policy() == before
                        counts["frozen"] += 1
                        samples.append(round(observed.failover_ms, 3))
                    assert max(samples) < 300
                    stats[f"{style}_{fault}_ms"] = samples
            primary.mode = "upstream"
            assert mesh.refresh()["primary"].l7
            with pytest.raises(APIError):
                complete()
            assert observations[-1].state == "upstream_fault"
            assert policy()[0] != before[0] and policy()[1] != before[1]
            primary.mode = "post_rst"
            baseline_calls = primary.received + backup.received
            before = policy()
            with pytest.raises(APIError, match="TRANSPORT_FAULT"):
                channels.complete_routed(chosen, [a for a in agents if a["model"] != chosen["model"]], messages)
            assert primary.received + backup.received == baseline_calls + 1
            assert policy() == before
            evidence("proxy", {**stats, "tls_verified": True, "frozen": counts["frozen"], "trials": 20,
                               "upstream_503_updated_bocpd_and_cfr": True, "post_rst_submissions": 1})
        finally:
            mesh.close()


def test_drifting_prequential_coverage_and_personal_shrinkage():
    aci = AdaptiveConformal(target=.1, gamma=.04, window=96)
    rng = Random(35)
    for i in range(1500):
        p = .85 + .1 * rng.random()
        accepted = rng.random() < (.98, .08, .65)[i // 500]
        aci.observe(aci.predict(p), accepted)
    deviation = abs(aci.misses / aci.observations - aci.target)
    assert deviation <= aci.finite_horizon_error_bound()
    pool = ConformalCascade()
    initial = pool.assessment("learner", "edit").probability
    for n in range(10):
        pool.observe(f"peer{n}", "edit", False)
    pooled = pool.assessment("learner", "edit").probability
    pool.observe("learner", "edit", True)
    solo = pool.assessment("learner", "edit").probability
    assert pooled < solo < initial
    evidence("calibration", {"n": aci.observations, "misses": aci.misses, "target_coverage": 1 - aci.target,
                             "coverage": 1 - aci.misses / aci.observations, "finite_horizon_bound": aci.finite_horizon_error_bound(),
                             "cold_prior": initial, "peer_prior": pooled, "after_one_personal_success": solo})
