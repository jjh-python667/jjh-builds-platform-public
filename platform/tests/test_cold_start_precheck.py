"""Loopback doubles for 18767 shutdown 401, optional bind, fingerprint, and readiness."""
import errno
from types import SimpleNamespace

import pytest

from core.cold_start_precheck import (
    OPTIONAL_PROBE_ADDRESS, decide_rollback, fingerprint_match, health_streak,
    interpret_shutdown_probe, optional_listen_status, probe_bind, summarize_precheck,
)
from tools import restart_18767 as ops


class _FakeSocket:
    def __init__(self, family, kind, action):
        self.family = family
        self.kind = kind
        self._action = action

    def bind(self, endpoint):
        self._action(endpoint)

    def close(self):
        return None


def test_shutdown_probe_401_falls_back_to_supervisor_and_forbids_unauthenticated_drain():
    unauthorized = interpret_shutdown_probe(401, {"error": "AUTH_REQUIRED"})
    assert unauthorized["drain_method"] == "supervisor_signal"
    assert unauthorized["shutdown_enabled"] is False
    assert unauthorized["code"] == "AUTH_REQUIRED"
    enabled = interpret_shutdown_probe(200, {"enabled": True, "draining": False})
    assert enabled["drain_method"] == "authenticated_post"
    forbidden = interpret_shutdown_probe(403, {"error": "FORBIDDEN"})
    assert forbidden["drain_method"] == "abort"
    missing = interpret_shutdown_probe(404)
    assert missing["drain_method"] == "supervisor_signal"
    report = summarize_precheck(health=True, shutdown=unauthorized, optional=None, fingerprint={"ok": True})
    assert report["ok"] is True
    assert report["shutdown"]["drain_method"] == "supervisor_signal"


def test_optional_address_10049_is_degraded_and_does_not_block_cold_start():
    def opener(family, kind):
        def action(endpoint):
            address, _port = endpoint
            if address == OPTIONAL_PROBE_ADDRESS:
                error = OSError("bind")
                error.errno = errno.EADDRNOTAVAIL
                error.winerror = 10049
                raise error
            if address == "127.0.0.1":
                return None
            raise AssertionError(address)
        return _FakeSocket(family, kind, action)

    loopback = probe_bind("127.0.0.1", 0, opener=opener)
    assert loopback["assigned"] is True
    optional = probe_bind(OPTIONAL_PROBE_ADDRESS, 0, opener=opener)
    assert optional == {"assigned": False, "error": "EADDRNOTAVAIL"}
    status = optional_listen_status(assigned=False, error="EADDRNOTAVAIL")
    assert status["degrade_ok"] is True
    assert status["blocks_cold_start"] is False


def test_fingerprint_mismatch_and_new_process_not_ready_drive_rollback():
    compatible = fingerprint_match(
        {"release": "aaaa", "backend_api": 2, "backend_commit": "2e47b59f5fb4",
         "items": [{"id": "aaaa", "compatible": True, "backend_api": 2, "backend_commit": "2e47b59f5fb4"}]},
        2, "2e47b59f5fb4",
    )
    assert compatible["ok"] is True and compatible["code"] is None
    mismatch = fingerprint_match(
        {"release": "bbbb", "backend_api": 2, "backend_commit": "old000000001",
         "items": [{"id": "bbbb", "compatible": False, "backend_api": 2, "backend_commit": "old000000001"}]},
        2, "2e47b59f5fb4",
    )
    assert mismatch["ok"] is False and mismatch["code"] == "STUDIO_BACKEND_INCOMPATIBLE"
    hold = decide_rollback(True, False)
    assert hold == {"action": "hold", "reasons": ["STUDIO_BACKEND_INCOMPATIBLE"]}

    ready = health_streak([
        {"ok": True, "status": 200, "pid": 65900, "old_pid": 46184},
        {"ok": True, "status": 200, "pid": 65900, "old_pid": 46184},
        {"ok": True, "status": 200, "pid": 65900, "old_pid": 46184},
    ])
    assert ready["ready"] is True and ready["pid"] == 65900
    not_ready = health_streak([
        {"ok": True, "status": 200, "pid": 65900, "old_pid": 46184},
        {"ok": False, "status": None, "pid": 65900, "old_pid": 46184},
        {"ok": True, "status": 200, "pid": 65900, "old_pid": 46184},
    ])
    assert not_ready["ready"] is False and not_ready["code"] == "NEW_PROCESS_NOT_READY"
    still_old = health_streak([
        {"ok": True, "status": 200, "pid": 46184, "old_pid": 46184},
        {"ok": True, "status": 200, "pid": 46184, "old_pid": 46184},
        {"ok": True, "status": 200, "pid": 46184, "old_pid": 46184},
    ])
    assert still_old["ready"] is False
    decision = decide_rollback(False, True)
    assert decision == {"action": "rollback", "reasons": ["NEW_PROCESS_NOT_READY"]}


def test_post_401_falls_back_only_to_a_verified_local_supervisor(tmp_path, monkeypatch):
    marker = tmp_path / "18767.restart"

    def reject(_client, _url, *, method="GET", data=None, headers=None):
        assert method == "POST" and data == b"{}"
        assert headers["Authorization"] == "Bearer fixture-token"
        return 401, {"error": "AUTH_REQUIRED"}

    monkeypatch.setattr(ops, "_http_json", reject)
    with pytest.raises(RuntimeError, match="Cannot verify"):
        ops.request_drain(None, "fixture-token", "authenticated_post", signal_path=marker)
    assert not marker.exists()
    result = ops.request_drain(None, "fixture-token", "authenticated_post",
                               signal_path=marker, signal_owner=lambda: 40)
    assert result == {"status": "signaled", "method": "supervisor_signal", "supervisor_pid": 40}
    assert marker.read_text(encoding="utf-8") == "restart"
    with pytest.raises(FileExistsError):
        ops.request_drain(None, None, "supervisor_signal", signal_path=marker, signal_owner=lambda: 40)


def test_post_forbidden_does_not_create_supervisor_signal(tmp_path, monkeypatch):
    monkeypatch.setattr(ops, "_http_json", lambda *_args, **_kwargs: (403, {"error": "FORBIDDEN"}))
    marker = tmp_path / "18767.restart"
    with pytest.raises(RuntimeError, match="rejected.*403"):
        ops.request_drain(None, "fixture-token", "authenticated_post", signal_path=marker, signal_owner=lambda: 40)
    assert not marker.exists()


def test_new_listener_is_not_confused_with_the_departing_process(monkeypatch):
    monkeypatch.setattr(ops, "listener", lambda: 202)
    monkeypatch.setattr(ops, "process_exited", lambda pid: pid == 101)
    assert ops.wait_for_old_process(101) == 202


def test_new_process_needs_stable_health_and_matching_supervisor(monkeypatch):
    monkeypatch.setattr(ops, "monotonic", iter(range(20)).__next__)
    monkeypatch.setattr(ops, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ops, "listener", iter((101, 201, 201, 202, 202, 202)).__next__)
    monkeypatch.setattr(ops, "process_exited", lambda _pid: False)
    monkeypatch.setattr(ops, "supervisor_for", lambda pid: 40 if pid == 202 else None)
    monkeypatch.setattr(ops, "_http_json", lambda *_args, **_kwargs: (200, {"status": "ok"}))
    result = ops.wait_for_new_process(None, 101, supervisor=40)
    assert result["pid"] == 202 and result["streak"] == 3


def test_restart_precheck_can_fence_the_active_or_verify_a_staged_release():
    verified = []
    studio = SimpleNamespace(
        backend_api=2, backend_commit="new-backend",
        status=lambda: {
            "release": "old", "backend_api": 2, "backend_commit": "new-backend",
            "items": [
                {"id": "old", "compatible": False, "backend_api": 2, "backend_commit": "old-backend"},
                {"id": "staged", "compatible": True, "backend_api": 2, "backend_commit": "new-backend"},
            ],
        },
        verify=lambda release, *, require_compatible: verified.append((release, require_compatible)),
    )
    mismatch, selected, previous = ops.check_studio_release(studio)
    assert selected == previous == "old" and not verified and not mismatch["ok"]
    capability = interpret_shutdown_probe(200, {"enabled": True, "draining": False})
    assert not summarize_precheck(health=True, shutdown=capability, optional=None, fingerprint=mismatch)["ok"]
    compatible, selected, previous = ops.check_studio_release(studio, "staged")
    assert compatible["ok"] and selected == "staged" and previous == "old"
    assert verified == [("staged", True)]
    draining = interpret_shutdown_probe(200, {"enabled": True, "draining": True})
    report = summarize_precheck(health=True, shutdown=draining, optional=None, fingerprint=compatible)
    assert report["problems"] == ["SHUTDOWN_ALREADY_IN_PROGRESS"]
