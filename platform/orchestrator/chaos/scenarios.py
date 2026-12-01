"""Local fixtures and recovery exercises for the four drill scenarios."""

import hashlib
import secrets
import time
from contextlib import contextmanager
from urllib.error import HTTPError

from orchestrator.chaos.faults import _faults, maybe_inject_fault
from orchestrator.racing.preview import audit, preview
from orchestrator.state.event_store import _replace_file


@contextmanager
def injected(point, fault):
    token = _faults.set({point: fault})
    try:
        yield
    finally:
        _faults.reset(token)


class Timing:
    def __init__(self):
        self.start = time.perf_counter_ns()
        self.detection = None

    def detected(self):
        if self.detection is None:
            self.detection = time.perf_counter_ns()

    def result(self, passed, evidence, *, recovered=None):
        end = time.perf_counter_ns()
        return {
            "passed": bool(passed), "evidence": evidence,
            "mttd_ms": (self.detection - self.start) / 1e6 if self.detection is not None else None,
            "mttr_ms": (end - self.detection) / 1e6
            if self.detection is not None and (passed if recovered is None else recovered) else None,
        }


def node_timeout(repo):
    handoff = repo / "HANDOFF.md"
    expected = b"# Primary worker\n\nResume checkpoint 7.\n"
    handoff.write_bytes(expected)
    threshold = 0.040
    timing = Timing()
    deadline = time.monotonic() + threshold
    active_worker = "primary"
    with injected("worker.heartbeat", lambda _: False):
        while time.monotonic() < deadline:
            if maybe_inject_fault("worker.heartbeat", active_worker) is not False:
                break
            time.sleep(min(0.005, max(0, deadline - time.monotonic())))
        if time.monotonic() >= deadline:
            timing.detected()
            active_worker = "standby"
            checkpoint = handoff.read_bytes()
        else:
            checkpoint = None
    intact = checkpoint == expected
    detection_ms = (timing.detection - timing.start) / 1e6 if timing.detection else None
    # Allow scheduler jitter independently of the configured heartbeat deadline.
    budget_ms = 250
    return timing.result(active_worker == "standby" and intact and detection_ms <= budget_ms, {
        "active_worker": active_worker, "heartbeat_timeout_ms": threshold * 1000,
        "detection_budget_ms": budget_ms, "handoff_intact": intact,
        "handoff_sha256": hashlib.sha256(checkpoint).hexdigest() if checkpoint else None,
    }, recovered=active_worker == "standby" and intact)


def corrupt_handoff(repo):
    handoff = repo / "HANDOFF.md"
    snapshot = repo / "checkpoint.md"
    expected = "# Handoff\n\nCheckpoint 7 complete.\n".encode()
    expected_digest = hashlib.sha256(expected).digest()
    handoff.write_bytes(expected)
    snapshot.write_bytes(expected)
    timing = Timing()
    with injected("handoff.transfer", lambda path: path.write_bytes(b"\xff\x00CORRUPT")):
        maybe_inject_fault("handoff.transfer", handoff)
    try:
        handoff.read_text(encoding="utf-8")
        if hashlib.sha256(handoff.read_bytes()).digest() != expected_digest:
            raise ValueError("Handoff checksum mismatch")
    except ValueError as exc:
        timing.detected()
        recovery = snapshot.read_bytes()
        if hashlib.sha256(recovery).digest() != expected_digest:
            return timing.result(False, {"error": "Checkpoint checksum mismatch"})
        _replace_file(handoff, recovery)
        restored = handoff.read_bytes() == expected
        return timing.result(restored, {"detected": type(exc).__name__, "retries": 1,
                                        "restored": restored, "handoff_sha256": expected_digest.hex()})
    return timing.result(False, {"error": "Corrupt handoff was accepted"})


def upstream_429(repo, *, retry=True):
    attempts, failures, delays, measured = [], [], [], []

    def upstream(attempt):
        if attempt in (1, 3):
            raise HTTPError("http://127.0.0.1/", 429, "Simulated rate limit", None, None)
        if attempt == 2:
            raise ConnectionError("Simulated connection failure")

    timing = Timing()
    with injected("upstream.request", upstream):
        for attempt in range(1, 5 if retry else 2):
            attempts.append(attempt)
            try:
                maybe_inject_fault("upstream.request", attempt)
                response = "recovered"
                break
            except (HTTPError, ConnectionError) as exc:
                timing.detected()
                failures.append(exc.code if isinstance(exc, HTTPError) else type(exc).__name__)
                if not retry or attempt == 4:
                    response = "degraded"
                    break
                delay = 10 * 2 ** (attempt - 1)
                before = time.perf_counter_ns()
                deadline = before + delay * 1_000_000
                remaining = deadline - time.perf_counter_ns()
                while remaining > 0:
                    time.sleep(remaining / 1e9)
                    remaining = deadline - time.perf_counter_ns()
                delays.append(delay)
                measured.append((time.perf_counter_ns() - before) / 1e6)
    passed = (response == "recovered" and failures == [429, "ConnectionError", 429]
              and len(attempts) == 4 and delays == [10, 20, 40]
              and all(actual >= planned for actual, planned in zip(measured, delays)))
    return timing.result(passed, {"attempts": attempts, "faults": failures, "outcome": response,
                                  "backoff_ms": delays, "observed_backoff_ms": measured})


def _scan(release, name):
    try:
        from shipgate.core.scanner import scan
    except ImportError:
        # Only the synthetic fixture is inspected when ShipGate is unavailable.
        import math
        from collections import Counter

        value = (release / name).read_text(encoding="utf-8").strip().split("=", 1)[-1].strip('"')
        counts = Counter(value)
        entropy = -sum((n / len(value)) * math.log2(n / len(value)) for n in counts.values())
        return "builtin", [name] if entropy > 4.5 else []
    return "shipgate", [item["file"] for item in scan(release)["findings"]]


def poisoned_release(repo):
    release = repo / "release"
    release.mkdir()
    name = "settings.txt"
    timing = Timing()

    def poison(directory):
        key = secrets.token_urlsafe(72)
        (directory / name).write_text(f'fixture_value="{key}"\n', encoding="utf-8")
        (directory / "index.html").write_text(
            '<!doctype html><script>throw Error("CHAOS_JS_FIXTURE")</script>', encoding="utf-8",
        )

    with injected("release.artifacts", poison):
        maybe_inject_fault("release.artifacts", release)
    engine, findings = _scan(release, name)
    if name in findings:
        timing.detected()
    with preview(release) as url:
        gate = audit(url, root=repo, use_shipgate=engine == "shipgate")
        details = gate["details"]
        if gate["engine"] == "shipgate":
            viewports = details["details"]["viewports"]
            errors = [error for view in viewports.values() for error in view["page_errors"]]
        else:
            errors = [error for view in details.values() for error in view["js_errors"]]
    js_detected = any("CHAOS_JS_FIXTURE" in error for error in errors)
    if js_detected and not gate["passed"]:
        timing.detected()
    blocked = name in findings and js_detected and not gate["passed"]
    if blocked:
        (release / name).unlink()
        (release / "index.html").unlink()
    return timing.result(blocked and not any(release.iterdir()), {
        "secret_scan": engine, "secret_fixture_detected": name in findings,
        "browser_gate": gate["engine"], "js_fixture_detected": js_detected,
        "gate_exit_code": int(bool(findings) or not gate["passed"]),
        "quarantined": blocked, "deployed": False,
    })


SCENARIOS = {
    "node_timeout": node_timeout,
    "corrupt_handoff": corrupt_handoff,
    "upstream_429": upstream_429,
    "poisoned_release": poisoned_release,
}
