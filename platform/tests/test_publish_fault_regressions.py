"""Isolated regressions for the 18767 release pointer and supervisor recovery."""
from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
import pytest

from core.cold_start_precheck import (
    decide_rollback,
    fingerprint_match,
    health_streak,
    interpret_shutdown_probe,
    summarize_precheck,
)
from core.service import APIError
from core.studio_release import Releases
from tools import restart_18767 as ops
from tools import studio_release as studio_cli


CONFIRM_SWITCH = "切换前端版本"
BACKEND_API = 2
BACKEND_NEW = "a3a6b632876b"
BACKEND_OLD = "2e47b59f5fb4"


class Clock:
    """Monotonic stand-in that never sleeps and always moves forward."""

    def __init__(self, step=5):
        self.t = 0
        self.step = step

    def __call__(self):
        value = self.t
        self.t += self.step
        return value


@pytest.fixture(autouse=True)
def isolated_operations(tmp_path, monkeypatch):
    vault = tmp_path / "secrets" / "operator-passphrase.dpapi"
    vault.parent.mkdir()
    vault.write_text("fixture-encrypted-value", encoding="ascii")
    monkeypatch.setattr(ops, "ROOT", tmp_path)
    monkeypatch.setattr(ops, "RESTART_SIGNAL", tmp_path / "18767.restart")
    monkeypatch.setattr(ops, "FUSE_SIGNAL", tmp_path / "18767.supervisor.fuse")
    monkeypatch.setattr(ops, "stop_unhealthy_process", lambda pid: {"pid": pid, "stopped": True})

    def forbidden(*args, **kwargs):
        raise AssertionError("test must replace real listener, HTTP and scheduler calls")

    for name in ("listener", "process_exited", "supervisor_for", "_http_json"):
        monkeypatch.setattr(ops, name, forbidden)


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """A throwaway Studio root outside any Git repo and outside the platform runtime."""
    monkeypatch.setattr(Releases, "_switch_lock", lambda self: nullcontext())
    root = tmp_path / "studio-root"
    root.mkdir()
    return Releases(root, backend_api=BACKEND_API, backend_commit=BACKEND_NEW)


def bundle(path: Path, title: str) -> Path:
    path = Path(path)
    (path / "assets").mkdir(parents=True)
    (path / "index.html").write_text(
        f'<title>{title}</title><script type="module" src="./assets/fixture.js"></script>',
        encoding="utf-8",
    )
    (path / "assets" / "fixture.js").write_text(
        "console.log(" + json.dumps(title) + ")", encoding="utf-8"
    )
    return path


def pointer_doc(studio: Releases) -> dict:
    return json.loads(studio.pointer.read_text(encoding="utf-8"))


def mismatched_ids(studio: Releases) -> list[str]:
    return [item["id"] for item in studio.status()["items"] if not item["compatible"]]


def stage_pair(studio: Releases, tmp_path: Path):
    current = studio.stage(bundle(tmp_path / "front-current", "Studio current"))
    studio.activate(current)
    compatible = studio.stage(bundle(tmp_path / "front-compatible", "Studio compatible"))
    foreign = Releases(studio.root, backend_api=BACKEND_API, backend_commit=BACKEND_OLD)
    mismatched = foreign.stage(bundle(tmp_path / "front-mismatch", "Studio mismatched"))
    return current, compatible, mismatched


def install_restart_doubles(
    monkeypatch,
    studio,
    *,
    pids,
    health,
    supervisor=40,
    clock=None,
    live_status=None,
):
    """Stub every restart I/O so the real restart() never touches the live host."""
    calls = {"drain": [], "http": [], "schtasks": []}
    pid_iter = iter(pids)

    def listener():
        try:
            return next(pid_iter)
        except StopIteration:
            return pids[-1]

    def http(_client, url, method="GET", data=None, headers=None, timeout=8):
        calls["http"].append({"url": url, "method": method, "data": data, "headers": headers})
        if url.endswith("/healthz"):
            return health(url, method)
        if url.endswith("/api/operations/shutdown") and method == "GET":
            return 200, {"enabled": True, "draining": False}
        if url.endswith("/api/operations/shutdown") and method == "POST":
            return 202, {"status": "draining"}
        if url.endswith("/api/studio/releases") and method == "GET":
            assert headers == {"Authorization": "Bearer fixture-token"}
            return 200, live_status if live_status is not None else studio.status()
        raise AssertionError(f"unexpected HTTP {method} {url}")

    clock = clock or Clock()

    monkeypatch.setattr(ops, "Releases", lambda *args, **kwargs: studio)
    monkeypatch.setattr(ops, "listener", listener)
    monkeypatch.setattr(ops, "process_exited", lambda pid: pid == pids[0])
    monkeypatch.setattr(
        ops, "supervisor_for", lambda pid, **kwargs: supervisor if pid not in (None, pids[0]) else None
    )
    monkeypatch.setattr(ops, "_http_json", http)
    monkeypatch.setattr(
        ops, "probe_bind", lambda *args, **kwargs: {"assigned": False, "error": "EADDRNOTAVAIL"}
    )
    monkeypatch.setattr(ops, "monotonic", clock)
    monkeypatch.setattr(ops, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ops, "protect_operator_value", lambda *_args, **_kwargs: "fixture-token")

    real_drain = ops.request_drain

    def drain(*args, **kwargs):
        result = real_drain(*args, **kwargs)
        calls["drain"].append(result)
        return result

    monkeypatch.setattr(ops, "request_drain", drain)

    def forbidden_schtasks(*args, **kwargs):
        calls["schtasks"].append(args)
        raise AssertionError("isolation tests must not invoke schtasks")

    monkeypatch.setattr(ops.subprocess, "run", forbidden_schtasks)
    return calls


def http_switch(studio, release_id, current, confirmation=CONFIRM_SWITCH):
    """Mirror core/studio_http.py /releases/activate (confirmation + fenced expected)."""
    if confirmation != CONFIRM_SWITCH:
        raise APIError(400, "STUDIO_CONFIRM_REQUIRED")
    return studio.activate(release_id, expected=current, fenced=True)


# ---------------------------------------------------------------------------
# 1) Candidate fingerprint mismatch
# ---------------------------------------------------------------------------

def test_fingerprint_match_rejects_candidate_with_foreign_backend_commit():
    status = {
        "release": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "backend_api": BACKEND_API,
        "backend_commit": BACKEND_NEW,
        "items": [
            {
                "id": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                "compatible": True,
                "backend_api": BACKEND_API,
                "backend_commit": BACKEND_NEW,
            },
            {
                "id": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                "compatible": False,
                "backend_api": BACKEND_API,
                "backend_commit": BACKEND_OLD,
            },
        ],
    }
    ok = fingerprint_match(status, BACKEND_API, BACKEND_NEW)
    assert ok["ok"] is True and ok["current"] == "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    mismatch = fingerprint_match({**status, "release": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}, BACKEND_API, BACKEND_NEW)
    assert mismatch["ok"] is False
    assert mismatch["code"] == "STUDIO_BACKEND_INCOMPATIBLE"
    assert mismatch["compatible"] is False
    # A crafted compatible=True flag must not override a commit mismatch.
    lying = fingerprint_match(
        {
            **status,
            "release": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "items": [status["items"][0], {**status["items"][1], "compatible": True}],
        },
        BACKEND_API,
        BACKEND_NEW,
    )
    assert lying["ok"] is False and lying["code"] == "STUDIO_BACKEND_INCOMPATIBLE"
    assert decide_rollback(True, False) == {"action": "hold", "reasons": ["STUDIO_BACKEND_INCOMPATIBLE"]}


def test_check_studio_release_refuses_mismatched_candidate_and_skips_verify(studio, tmp_path):
    current, compatible, mismatched = stage_pair(studio, tmp_path)
    verified = []
    original_verify = studio.verify

    def tracking_verify(release, *, require_compatible=False):
        verified.append((release, require_compatible))
        return original_verify(release, require_compatible=require_compatible)

    studio.verify = tracking_verify  # type: ignore[method-assign]

    mismatch, selected, previous = ops.check_studio_release(studio, mismatched)
    assert previous == current
    assert selected == mismatched
    assert mismatch["ok"] is False
    assert mismatch["code"] == "STUDIO_BACKEND_INCOMPATIBLE"
    assert verified == []

    capability = interpret_shutdown_probe(200, {"enabled": True, "draining": False})
    report = summarize_precheck(health=True, shutdown=capability, optional=None, fingerprint=mismatch)
    assert report["ok"] is False
    assert "STUDIO_BACKEND_INCOMPATIBLE" in report["problems"]

    ok, selected, previous = ops.check_studio_release(studio, compatible)
    assert ok["ok"] is True and selected == compatible and previous == current
    assert verified == [(compatible, True)]


def test_activate_does_not_move_pointer_when_candidate_fingerprint_mismatches(studio, tmp_path):
    current, _compatible, mismatched = stage_pair(studio, tmp_path)
    before = pointer_doc(studio)
    assert before["release"] == current
    with pytest.raises(APIError) as caught:
        studio.activate(mismatched)
    assert caught.value.status == 409
    assert caught.value.code == "STUDIO_BACKEND_INCOMPATIBLE"
    assert pointer_doc(studio) == before
    with pytest.raises(APIError) as caught:
        studio.verify(mismatched, require_compatible=True)
    assert caught.value.code == "STUDIO_BACKEND_INCOMPATIBLE"
    assert pointer_doc(studio) == before


def test_restart_refuses_to_drain_or_activate_when_candidate_mismatches(studio, tmp_path, monkeypatch):
    current, _compatible, mismatched = stage_pair(studio, tmp_path)
    before = pointer_doc(studio)
    activated = []
    original_activate = studio.activate

    def tracking_activate(*args, **kwargs):
        activated.append((args, kwargs))
        return original_activate(*args, **kwargs)

    studio.activate = tracking_activate  # type: ignore[method-assign]
    calls = install_restart_doubles(
        monkeypatch, studio, pids=(101, 101, 101), health=lambda *_: (200, {"status": "ok"})
    )
    with pytest.raises(RuntimeError, match="Precheck refused to drain:.*STUDIO_BACKEND_INCOMPATIBLE"):
        ops.restart(mismatched)
    assert calls["drain"] == []
    assert activated == []
    assert pointer_doc(studio) == before
    assert all(
        not item["url"].endswith("/api/operations/shutdown") or item["method"] == "GET"
        for item in calls["http"]
    )


# ---------------------------------------------------------------------------
# 2) Supervisor takeover, new process stays unhealthy
# ---------------------------------------------------------------------------

def test_health_streak_rejects_flapping_or_departing_pid():
    healthy = [
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
    ]
    assert health_streak(healthy)["ready"] is True
    flapping = [
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
        {"ok": False, "status": None, "pid": 202, "old_pid": 101},
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
        {"ok": True, "status": 200, "pid": 202, "old_pid": 101},
    ]
    not_ready = health_streak(flapping)
    assert not_ready["ready"] is False
    assert not_ready["code"] == "NEW_PROCESS_NOT_READY"
    assert not_ready["streak"] == 2
    still_old = health_streak([{"ok": True, "status": 200, "pid": 101, "old_pid": 101}] * 5)
    assert still_old["ready"] is False
    assert decide_rollback(False, True) == {"action": "rollback", "reasons": ["NEW_PROCESS_NOT_READY"]}


def test_wait_for_new_process_times_out_when_supervised_child_stays_unhealthy(monkeypatch):
    """New PID appears after takeover, but /healthz never holds a streak of 3."""
    monkeypatch.setattr(ops, "monotonic", Clock(step=10))
    monkeypatch.setattr(ops, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ops, "listener", lambda: 202)
    monkeypatch.setattr(ops, "process_exited", lambda _pid: False)
    monkeypatch.setattr(ops, "supervisor_for", lambda pid, **kwargs: 40 if pid == 202 else None)
    monkeypatch.setattr(ops, "_http_json", lambda *_args, **_kwargs: (503, {"status": "starting"}))
    with pytest.raises(RuntimeError, match=r"decision=rollback \(NEW_PROCESS_NOT_READY\)"):
        ops.wait_for_new_process(None, 101, supervisor=40)
    assert json.loads(ops.FUSE_SIGNAL.read_text(encoding="utf-8"))["pid"] == 202


def test_wait_for_new_process_times_out_when_health_is_good_but_supervisor_does_not_match(monkeypatch):
    monkeypatch.setattr(ops, "monotonic", Clock(step=10))
    monkeypatch.setattr(ops, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ops, "listener", lambda: 202)
    monkeypatch.setattr(ops, "process_exited", lambda _pid: False)
    monkeypatch.setattr(ops, "supervisor_for", lambda pid, **kwargs: 99)
    monkeypatch.setattr(ops, "_http_json", lambda *_args, **_kwargs: (200, {"status": "ok"}))
    with pytest.raises(RuntimeError, match=r"decision=rollback \(NEW_PROCESS_NOT_READY\)"):
        ops.wait_for_new_process(None, 101, supervisor=40)


def test_wait_for_new_process_times_out_when_health_flaps_after_takeover(monkeypatch):
    monkeypatch.setattr(ops, "monotonic", Clock(step=10))
    monkeypatch.setattr(ops, "sleep", lambda _seconds: None)
    monkeypatch.setattr(ops, "listener", lambda: 202)
    monkeypatch.setattr(ops, "process_exited", lambda _pid: False)
    monkeypatch.setattr(ops, "supervisor_for", lambda pid, **kwargs: 40 if pid == 202 else None)
    samples = {"n": 0}

    def http(*_args, **_kwargs):
        samples["n"] += 1
        if samples["n"] % 2:
            return 200, {"status": "ok"}
        return None, {}

    monkeypatch.setattr(ops, "_http_json", http)
    with pytest.raises(RuntimeError, match=r"decision=rollback \(NEW_PROCESS_NOT_READY\)"):
        ops.wait_for_new_process(None, 101, supervisor=40)


def test_restart_does_not_move_pointer_when_new_process_never_becomes_healthy(studio, tmp_path, monkeypatch):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    before = pointer_doc(studio)
    activated = []
    original_activate = studio.activate

    def tracking_activate(*args, **kwargs):
        activated.append((args, kwargs))
        return original_activate(*args, **kwargs)

    studio.activate = tracking_activate  # type: ignore[method-assign]

    def health(_url, method):
        # Precheck must see the still-healthy old process; only the replacement stays down.
        if health.calls == 0:
            health.calls += 1
            return 200, {"status": "ok"}
        health.calls += 1
        return 503, {"status": "starting"}

    health.calls = 0
    calls = install_restart_doubles(
        monkeypatch,
        studio,
        pids=(101, 101, 101, 101, 202),
        health=health,
        supervisor=40,
        clock=Clock(step=5),
    )
    with pytest.raises(RuntimeError, match=r"decision=rollback \(NEW_PROCESS_NOT_READY\)"):
        ops.restart(compatible)
    assert calls["drain"], "supervisor drain should have been attempted"
    assert activated == []
    assert pointer_doc(studio) == before
    assert calls["schtasks"] == []


# ---------------------------------------------------------------------------
# 3) Switching the frontend must not let a stale or mid-restart publish rewrite the pointer
# ---------------------------------------------------------------------------

def test_frontend_switch_is_fenced_and_stale_retry_does_not_move_pointer(studio, tmp_path):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    first = pointer_doc(studio)
    result = http_switch(studio, compatible, current)
    assert result["release"] == compatible
    assert result["previous"] == current
    after = pointer_doc(studio)
    assert after["release"] == compatible
    assert after != first

    with pytest.raises(APIError) as caught:
        http_switch(studio, compatible, current)
    assert caught.value.status == 409
    assert caught.value.code == "STUDIO_RELEASE_CHANGED"
    assert pointer_doc(studio) == after

    with pytest.raises(APIError) as caught:
        http_switch(studio, compatible, current, confirmation="switch frontend")
    assert caught.value.code == "STUDIO_CONFIRM_REQUIRED"
    assert pointer_doc(studio) == after

    foreign_ids = mismatched_ids(studio)
    assert foreign_ids
    with pytest.raises(APIError) as caught:
        http_switch(studio, foreign_ids[0], after["release"])
    assert caught.value.code == "STUDIO_BACKEND_INCOMPATIBLE"
    assert pointer_doc(studio) == after


def test_restart_does_not_overwrite_a_frontend_switch_that_happened_during_recovery(studio, tmp_path, monkeypatch):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    before = pointer_doc(studio)
    assert before["release"] == current

    switched = {"done": False}
    original_wait = ops.wait_for_new_process

    def wait_and_switch(client, old, *, supervisor=None):
        result = original_wait(client, old, supervisor=supervisor)
        http_switch(studio, compatible, current)
        switched["done"] = True
        return result

    monkeypatch.setattr(ops, "wait_for_new_process", wait_and_switch)
    install_restart_doubles(
        monkeypatch,
        studio,
        pids=(101, 101, 101, 202, 202, 202, 202, 202, 202),
        health=lambda *_: (200, {"status": "ok"}),
        supervisor=40,
    )
    with pytest.raises(APIError) as caught:
        ops.restart(compatible)
    assert switched["done"] is True
    assert caught.value.code == "STUDIO_RELEASE_CHANGED"
    assert pointer_doc(studio)["release"] == compatible
    assert pointer_doc(studio)["previous"] == current


def test_successful_supervised_restart_activates_verified_candidate(studio, tmp_path, monkeypatch):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    install_restart_doubles(
        monkeypatch,
        studio,
        pids=(101, 101, 101, 202, 202, 202, 202, 202, 202),
        health=lambda *_: (200, {"status": "ok"}),
        supervisor=40,
    )
    result = ops.restart(compatible)
    assert result["old_pid"] == 101
    assert result["new_pid"] == 202
    assert result["health_checks"] == 3
    assert result["studio_release"] == compatible
    assert result["previous_studio_release"] == current
    assert pointer_doc(studio)["release"] == compatible
    assert pointer_doc(studio)["previous"] == current


def test_live_fingerprint_mismatch_holds_the_existing_pointer(studio, tmp_path, monkeypatch):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    before = pointer_doc(studio)
    live_status = {**studio.status(), "backend_commit": BACKEND_OLD}
    install_restart_doubles(
        monkeypatch,
        studio,
        pids=(101, 101, 101, 202, 202, 202, 202, 202),
        health=lambda *_: (200, {"status": "ok"}),
        supervisor=40,
        live_status=live_status,
    )
    with pytest.raises(RuntimeError, match="STUDIO_BACKEND_INCOMPATIBLE"):
        ops.restart(compatible)
    assert before["release"] == current
    assert pointer_doc(studio) == before


def test_cli_activate_requires_current_and_preserves_a_completed_switch(studio, tmp_path, monkeypatch):
    current, compatible, _mismatched = stage_pair(studio, tmp_path)
    http_switch(studio, compatible, current)
    after_switch = pointer_doc(studio)
    monkeypatch.setattr(studio_cli, "Releases", lambda *args, **kwargs: studio)
    monkeypatch.setattr(studio_cli, "STUDIO_ROOT", studio.root)

    with pytest.raises(SystemExit) as exited:
        studio_cli.main(["activate", current])
    assert exited.value.code == 2

    assert studio_cli.main(["activate", current, "--current", current]) == 1
    assert pointer_doc(studio) == after_switch
    assert studio_cli.main(["activate", compatible, "--current", compatible]) == 0
    assert pointer_doc(studio) == after_switch
