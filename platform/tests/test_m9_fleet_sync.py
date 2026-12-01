"""M9 acceptance using isolated files, a loopback API and deterministic guests."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from core.http_api import LocalServer
from guest_agent.agent import GuestAgent, GuestPaths
from guest_agent.auth_backup import SessionBackups
from guest_agent.provisioner import Provisioner
from orchestrator.cli import main as cli
from orchestrator.core.event_bus import EventBus
from orchestrator.fleet.controller import FleetController
from orchestrator.fleet.files import atomic_bytes, atomic_json, read_json
from orchestrator.fleet.host import VBoxFleet
from orchestrator.fleet.incidents import incident, write_incident
from orchestrator.fleet.models import LifecycleStage as Stage
from orchestrator.fleet.models import SyncState, VMDesiredConfig, VMReportedStatus, VM_IDS
from orchestrator.integrations.devpulse_client import DevPulseClient

PNG = b"\x89PNG\r\n\x1a\n" + b"mock screen"
TOKEN = "demo_operator_for_test_" + "A" * 32


class Clock:
    def __init__(self):
        self.now = datetime(2026, 11, 24, 12, tzinfo=timezone.utc)
        self.seconds = 0

    def wall(self):
        return self.now

    def wait(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.seconds += seconds


class Host:
    def __init__(self):
        self.states = dict.fromkeys(VM_IDS, "saved")
        self.calls = []
        self.snapshots = {}
        self.on_start = lambda vm: None
        self.parallel = False
        self.permission_denied = False
        from threading import Event

        self.started = Event()

    def state(self, vm):
        return self.states[vm]

    def save(self, vm):
        self.calls.append(("saving", vm))
        self.states[vm] = "saving"
        if self.parallel and vm == "vm_1":
            assert self.started.wait(1.5)
        self.states[vm] = "saved"
        self.calls.append(("saved", vm))

    def start(self, vm):
        self.calls.append(("start", vm, self.states["vm_1"]))
        self.states[vm] = "running"
        self.started.set()
        self.on_start(vm)

    def has_snapshot(self, vm, name):
        return self.snapshots.get(vm) == name

    def snapshot(self, vm, name):
        assert self.states[vm] == "saved"
        if self.permission_denied:
            raise PermissionError
        self.calls.append(("snapshot", vm, name))
        self.snapshots[vm] = name

    def snapshot_script(self, vm, name, directory):
        self.calls.append(("script", vm, name))
        atomic_bytes(directory / f"{vm}-{name}.cmd", b"mock snapshot command")

    def restore(self, vm, name):
        self.calls.append(("restore", vm, name))


class Guest:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.epoch = 0
        self.skew = 0
        self.down = set()
        self.attempts = []
        self.probes = []
        self.state = "READY"
        self.free = 8 * 2**30
        self.protected = True
        self.response = True

    def fence(self):
        self.calls.append("fence")
        self.protected = True

    def clock_skew(self):
        self.calls.append("clock")
        return self.skew

    def calibrate_clock(self):
        self.calls.append("calibrate")
        self.skew = 0

    def mounted(self, path):
        self.calls.append(("mount_check", path.name))
        return path not in self.down

    def reconnect(self, path):
        self.attempts.append(path)

    def power_epoch(self):
        return self.epoch

    def reload_profile(self, path):
        self.calls.append("reload")
        assert path.is_file()

    def set_timezone(self, zone):
        self.calls.append(("timezone", zone))

    def restart_tun(self):
        self.calls.append("restart_tun")

    def probe(self, config):
        self.calls.append("probe")
        if self.probes and not self.probes.pop(0):
            return None
        return {"ip": "203.0.113.24", "latency_ms": 8,
                "node_matches": True, "timezone_matches": True}

    def client_state(self):
        return self.state

    def target_window(self):
        return 13

    def focus_english(self, handle):
        self.calls.append(("ime", handle))
        return True

    def focused_english(self, handle):
        self.calls.append(("focus", handle))
        return True

    def logged_in(self, handle):
        self.calls.append(("auth", handle))
        return True

    def launch_client(self):
        self.protected = False
        self.calls.append("launch")

    def acceptance_ping(self, handle):
        self.calls.append(("ping", handle))
        return True

    def close_clients(self):
        self.calls.append("close")

    def archive_handoff(self, workspace):
        self.calls.append("archive")
        return True

    def read_handoff(self, workspace):
        return "Archived handoff"

    def submit(self, handle, text, *, allowed):
        assert not self.protected
        assert allowed()
        self.calls.append(("submit", handle, text))
        return self.response

    def screenshot(self):
        self.calls.append("screenshot")
        return PNG

    def free_space(self, local):
        return self.free

    def wait(self, seconds):
        self.clock.wait(seconds)


class Rig:
    def __init__(self, tmp):
        self.root = tmp
        self.clock = Clock()
        self.events, self.notifications = [], []
        self.memory = 8
        self.host = Host()
        self.workspace = tmp / "workspace"
        self.controller = FleetController(
            tmp, tmp / "private" / "vm_fleet.json", self.workspace, self.host, EventBus(self.events.append),
            clock=self.clock.wall, memory=lambda: self.memory, proxy_probe=Mock(return_value=True),
            notify=lambda row, path: self.notifications.append((row, path)), operation_timeout=0.6)
        self.guests = {}

    def configure(self, vm, **changes):
        return self.controller.configure(vm, {
            "proxy_uri": f"http://{vm}:demo_credential@{vm.replace('_', '-')}.invalid:1234",
            "timezone": "UTC", **changes})

    def reported(self, vm, **fields):
        config = self.controller.configs()[vm]
        defaults = dict(applied_version=config.config_version, command_id=config.command_id,
                        lifecycle_stage=Stage.PRODUCTION, sync_state=SyncState.SYNCED,
                        heartbeat_at=self.clock.now, readiness_ok=True)
        defaults.update(fields)
        row = VMReportedStatus(**defaults)
        atomic_json(self.controller.shares.reported(vm), row.model_dump(mode="json"))

    def guest(self, vm, *, provisioner=None, busy=lambda path: False):
        paths = GuestPaths(self.controller.shares.area(vm, "in"), self.controller.shares.area(vm, "out"),
                           self.root / vm / "guest_state", self.root / "tools", self.workspace)
        profiles = {name: paths.local / name for name in ("Antigravity", "Browser")}
        for profile in profiles.values():
            atomic_bytes(profile / "profile.txt", b"synthetic session")
        adapter = Guest(self.clock)
        backup = SessionBackups(paths.local / "backups", profiles, busy, clock=self.clock.wall,
                                wait=self.clock.wait)
        agent = GuestAgent(vm, paths, adapter, provisioner or Mock(), backup, clock=self.clock.wall,
                           timer=lambda: self.clock.seconds)
        self.guests[vm] = agent
        return agent


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


@pytest.fixture
def api(rig):
    def authenticate(token):
        return {"subject_id": "operator" if token == TOKEN else "reviewer"}

    with LocalServer(0, None, "o" * 32, "r" * 32,
                     platform_v24=SimpleNamespace(authenticate=authenticate)) as server:
        server.fleet = rig.controller
        server.local_vms = Mock()
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False,
                              headers={"Authorization": "Bearer " + TOKEN}) as client:
                yield client, server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_three_isolated_partitions_sync_and_public_api_never_echo_credentials(rig, api):
    http, _ = api
    for vm_id in VM_IDS:
        rig.configure(vm_id)
        rig.guest(vm_id).tick()
        path = rig.controller.shares.desired(vm_id)
        document = read_json(path)
        model = VMDesiredConfig.model_validate(document)
        assert model.sha256 == model.digest()
        assert document["vm_id"] == vm_id
        assert {item.name for item in path.parent.iterdir()} == {"desired_config.json"}
        response = http.put(f"/api/fleet/{vm_id}/config", json={"proxy_uri": ""})
        assert response.status_code == 200 and response.json()["config_version"] == 2
        assert read_json(path)["proxy_uri"] == document["proxy_uri"]
        rig.guests[vm_id].tick()
    status = http.get("/api/fleet/status")
    assert status.status_code == 200
    assert [row["reported"]["sync_state"] for row in status.json()["items"]] == ["SYNCED"] * 3
    assert [row["reported"]["applied_version"] for row in status.json()["items"]] == [2] * 3
    for output in (status.text, repr(rig.events)):
        assert "demo_credential" not in output and "vm-1.invalid" not in output
    assert http.get("/api/fleet/status", headers={"Authorization": "Bearer reviewer"}).status_code == 403
    assert http.get("/api/fleet/status", headers={"Host": "attacker.invalid"}).status_code == 400
    assert http.put("/api/fleet/vm_1/config", headers={"Origin": "http://other.invalid"},
                    json={}).status_code == 403
    with pytest.raises(ValueError):
        rig.controller.shares.area("../vm_2", "in")


def test_cli_uses_the_same_operator_api(rig, api, monkeypatch, capsys):
    rig.configure("vm_1")
    _, port = api
    monkeypatch.setenv("JJH_FLEET_OPERATOR_TOKEN", TOKEN)
    assert cli(["fleet", "--port", str(port), "sync", "vm_1"]) == 0
    assert '"config_version": 2' in capsys.readouterr().out
    assert cli(["fleet", "--port", str(port), "status", "--json"]) == 0
    assert "demo_credential" not in capsys.readouterr().out


@pytest.mark.parametrize("path", ["/local-vms/start", "/local-vms/handoff-run", "/vm-pair/rest-all"])
def test_legacy_power_routes_do_not_bypass_fleet(rig, api, path):
    http, _ = api
    result = http.post("/v2/admin" + path, json={}, headers={"Origin": str(http.base_url).rstrip("/")})
    assert result.status_code == 409 and "FLEET_MANAGED_POWER" in result.text
    assert not rig.host.calls


def test_tun_recovers_once_and_bad_config_rolls_back_without_launching(rig):
    rig.configure("vm_1")
    agent = rig.guest("vm_1")
    adapter = agent.adapter
    adapter.probes = [False, True]
    agent.tick()
    assert adapter.calls.count("restart_tun") == 1
    assert agent.status.sync_state == SyncState.SYNCED
    known_good = agent.reconciler.last_good.read_bytes()
    rig.configure("vm_1", proxy_uri="http://other.invalid:1234")
    adapter.probes = [False, False]
    adapter.epoch += 1
    agent.tick()
    assert adapter.calls.count("restart_tun") == 2
    assert agent.status.sync_state == SyncState.ROLLED_BACK
    assert agent.reconciler.profile.read_bytes() == known_good
    assert not agent.status.readiness_ok and "launch" not in adapter.calls
    reported = rig.controller.status()["items"][0]["reported"]
    assert reported["sync_state"] == "ROLLED_BACK" and reported["applied_version"] == 1


@pytest.mark.parametrize("permission_denied", [False, True])
def test_provision_verify_backup_and_cold_golden_snapshot(rig, api, permission_denied):
    vm = "vm_1"
    rig.configure(vm)
    busy = iter([True, False])
    agent = rig.guest(vm, busy=lambda _: next(busy, False))
    adapter = agent.adapter
    app = rig.root / "applications" / "Antigravity.exe"
    installer = agent.paths.tools / "antigravity-setup.exe"
    atomic_bytes(installer, b"mock installer")
    manifest = rig.root / "required_apps.json"
    atomic_json(manifest, [{"name": "Antigravity", "executable": str(app), "min_version": "1.0",
                            "installer": installer.name, "silent_args": ["/S"],
                            "sha256": hashlib.sha256(b"mock installer").hexdigest()}])
    adapter.version = Mock(return_value=(1, 0))
    adapter.install = Mock(side_effect=lambda *_: atomic_bytes(app, b"mock application"))
    agent.provisioner = Provisioner(manifest, agent.paths.tools, adapter)
    rig.host.permission_denied = permission_denied
    http, _ = api
    assert http.post("/api/fleet/vm_1/verify", json={}).status_code == 200
    agent.tick()
    assert agent.status.verify_pass and agent.status.auth_saved_at
    assert rig.clock.seconds == 0.25
    adapter.install.assert_called_once_with(installer, ["/S"])
    assert adapter.calls.index(("ime", 13)) < adapter.calls.index(("focus", 13)) < adapter.calls.index(("ping", 13))
    assert len(agent.backups.archives()) == 1
    rig.controller.poll()
    assert rig.host.calls[1:3] == [("saving", vm), ("saved", vm)]
    if permission_denied:
        assert rig.host.calls[3][0] == "script"
        row = rig.controller.status()["items"][0]
        assert row["snapshot_pending"].startswith("Golden-Verified-")
        assert row["incident"]["code"] == "SNAPSHOT_PERMISSION"
        # A later host poll observes the snapshot made using the operator script.
        rig.host.snapshots[vm] = row["snapshot_pending"]
        rig.controller.poll()
    else:
        assert rig.host.calls[3][0] == "snapshot"
    assert rig.controller.status()["items"][0]["reported"]["lifecycle_stage"] == "WARMING"
    restore = http.post("/api/fleet/vm_1/rollback-snapshot", json={})
    assert restore.status_code == 200 and restore.json()["status"] == "QUARANTINED"


def ready_warming(rig):
    vm = "vm_1"
    rig.configure(vm, warming_policy={"enabled": True, "allow_failover": True})
    agent = rig.guest(vm)
    rig.controller._command(vm, "warming", golden_verified=True)
    rig.controller.lease.acquire(vm)
    rig.host.states[vm] = "running"
    agent.tick()
    return agent


def test_repeat_verification_saves_guest_without_replacing_golden_snapshot(rig):
    vm_id = "vm_1"
    rig.configure(vm_id)
    agent = rig.guest(vm_id)
    for _ in range(2):
        rig.controller.verify(vm_id)
        agent.tick()
        rig.controller.poll()
        row = rig.controller.status()["items"][0]
        assert row["power_state"] == "saved" and row["reported"]["lifecycle_stage"] == "WARMING"
    assert rig.host.calls.count(("saved", vm_id)) == 2
    assert sum(item[0] == "snapshot" for item in rig.host.calls) == 1


def test_warming_daily_caps_and_three_consecutive_days_promote(rig):
    agent = ready_warming(rig)
    for day, score in enumerate((35, 70, 100)):
        rig.clock.now = datetime(2026, 11, 24 + day, 12, tzinfo=timezone.utc)
        rig.controller.lease.acquire("vm_1", previous_fenced=True)
        agent.tick()
        planned = read_json(agent.warmer.path)
        assert 300 <= planned["next_at"] - rig.clock.now.timestamp() <= 1500
        rig.clock.wait(1501)
        rig.controller.lease.acquire("vm_1", previous_fenced=True)
        agent.tick()
        assert agent.status.maturity_score == score
        agent.tick()
        assert len([call for call in agent.adapter.calls if isinstance(call, tuple) and call[0] == "submit"]) == day + 1
    assert agent.status.lifecycle_stage == Stage.PRODUCTION


@pytest.mark.parametrize("challenge", ["2FA", "CAPTCHA", "429"])
def test_challenge_zero_input_quarantine_and_explicit_unquarantine(rig, api, challenge):
    agent = ready_warming(rig)
    agent.adapter.state = challenge
    agent.tick()
    assert agent.status.lifecycle_stage == Stage.QUARANTINED
    assert "screenshot" in agent.adapter.calls and "launch" not in agent.adapter.calls
    assert not rig.controller.lease.read()["fencing_token"] == 0
    rig.controller.poll()
    rig.controller.poll()
    archived = [pair for pair in rig.notifications if pair[0].code == "AUTH_CHALLENGE"]
    assert len(archived) == 1 and archived[0][1].read_bytes() == PNG
    assert [evt.action for evt in rig.events].count("AUTH_CHALLENGE") == 1
    http, _ = api
    response = http.post("/api/fleet/vm_1/unquarantine", json={})
    assert response.status_code == 200 and response.json()["status"] == "VERIFYING"
    agent.adapter.state = "READY"
    agent.tick()
    assert agent.status.lifecycle_stage == Stage.VERIFYING and agent.status.maturity_score == 0
    assert rig.controller.state["vm_1"]["failures"] == 0


@pytest.mark.parametrize("gib,source_at_start", [(8, "saving"), (5, "saved"), (3, None)])
def test_memory_cutovers_single_active_and_fencing_token(rig, gib, source_at_start):
    for vm in VM_IDS:
        rig.configure(vm)
        rig.reported(vm)
    rig.memory = gib
    rig.host.states["vm_1"] = "running"
    rig.host.parallel = gib >= 6
    lease = rig.controller.lease.acquire("vm_1")

    def drain(vm):
        assert rig.controller.lease.read()["owner_vm_id"] == vm
        rig.host.calls.append(("archive", vm))
        return True

    def wake(vm):
        assert rig.controller.lease.read()["owner_vm_id"] is None
        rig.reported(vm)

    rig.controller._drain = drain
    rig.host.on_start = wake
    outcome = rig.controller.failover()
    if gib < 4:
        assert outcome["reason"] == "MEMORY_CIRCUIT_OPEN" and not rig.host.calls
        assert rig.controller.lease.read() == lease
        assert rig.notifications[-1][0].severity == "CRITICAL"
    else:
        assert rig.host.calls[0] == ("archive", "vm_1")
        assert ("start", "vm_2", source_at_start) in rig.host.calls
        assert outcome["owner_vm_id"] == "vm_2" and outcome["fencing_token"] == lease["fencing_token"] + 1
        assert sum(row["active"] for row in rig.controller.status()["items"]) == 1


def test_stale_heartbeat_safely_fences_and_skips_unusable_standbys(rig):
    for vm in VM_IDS:
        rig.configure(vm)
        rig.reported(vm)
    rig.host.states["vm_1"] = "running"
    old = rig.controller.lease.acquire("vm_1")
    rig.reported("vm_2", lifecycle_stage=Stage.QUARANTINED)
    rig.clock.wait(31)
    rig.host.on_start = rig.reported
    assert rig.controller.status()["items"][0]["reported"]["sync_state"] == "STALE"
    rig.controller.poll()
    new = rig.controller.lease.read()
    assert new["owner_vm_id"] == "vm_3" and new["fencing_token"] > old["fencing_token"]
    assert rig.host.calls[:3] == [("saving", "vm_1"), ("saved", "vm_1"), ("start", "vm_3", "saved")]
    assert any(item[0].code == "HEARTBEAT_STALE" for item in rig.notifications)
    rig.controller._fail("vm_1")
    blocked = rig.controller.failover()
    assert blocked["reason"] == "FLEET_UNAVAILABLE"
    assert rig.notifications[-1][0].severity == "CRITICAL"


def test_configuration_edits_do_not_mask_an_expired_heartbeat(rig):
    vm_id = "vm_1"
    rig.configure(vm_id)
    rig.reported(vm_id)
    rig.host.states[vm_id] = "running"
    rig.clock.wait(31)
    rig.controller.configure(vm_id, {"vm_name": "Updated"})
    assert rig.controller.status()["items"][0]["reported"]["sync_state"] == "STALE"


def test_quarantined_guest_can_archive_handoff_without_saving_session(rig):
    vm_id = "vm_1"
    rig.configure(vm_id)
    agent = rig.guest(vm_id)
    agent.tick()
    agent.quarantine("AUTH_CHALLENGE")
    rig.configure(vm_id, vm_name="New settings")
    command = rig.controller._command(vm_id, "drain")
    agent.tick()
    report = rig.controller._ack(command, lambda row: row.drained, require_applied=False)
    assert report.applied_version == 1 and report.lifecycle_stage == Stage.QUARANTINED
    assert "archive" in agent.adapter.calls and "launch" not in agent.adapter.calls
    assert not agent.backups.archives()


def test_failover_parks_failed_standby_before_trying_next_priority(rig):
    for vm_id in VM_IDS:
        rig.configure(vm_id)
        rig.reported(vm_id)
    rig.host.states["vm_1"] = "running"
    old = rig.controller.lease.acquire("vm_1")

    def wake(vm_id):
        assert rig.controller.lease.read()["owner_vm_id"] != vm_id
        if vm_id == "vm_3":
            assert rig.host.states["vm_2"] == "saved"
            rig.reported(vm_id)

    rig.host.on_start = wake
    rig.controller._drain = Mock(return_value=True)
    new = rig.controller.failover()
    assert new["owner_vm_id"] == "vm_3" and new["fencing_token"] == old["fencing_token"] + 1
    assert ("saved", "vm_2") in rig.host.calls
    assert any(row.vm_id == "vm_2" and row.code == "FAILOVER_FAILED" for row, _ in rig.notifications)


def test_memory_is_rechecked_after_saving_source(rig):
    for vm_id in VM_IDS:
        rig.configure(vm_id)
        rig.reported(vm_id)
    rig.memory = 5
    rig.host.states["vm_1"] = "running"
    rig.controller.lease.acquire("vm_1")
    rig.controller._drain = Mock(return_value=True)
    save = rig.host.save

    def save_then_drop_memory(vm_id):
        save(vm_id)
        rig.memory = 3

    rig.host.save = save_then_drop_memory
    assert rig.controller.failover()["reason"] == "MEMORY_CIRCUIT_OPEN"
    assert rig.host.calls == [("saving", "vm_1"), ("saved", "vm_1")]
    assert rig.controller.lease.read()["owner_vm_id"] is None


def test_wake_calibrates_clock_then_retries_mount_and_fails_over(rig):
    for vm in VM_IDS:
        rig.configure(vm)
        rig.reported(vm)
    agent = rig.guest("vm_1")
    rig.host.states["vm_1"] = "running"
    rig.controller.lease.acquire("vm_1")
    agent.adapter.skew = 300
    agent.adapter.down.add(agent.paths.tools)
    agent.tick()
    assert agent.adapter.calls.index("calibrate") < agent.adapter.calls.index(("mount_check", "tools"))
    assert agent.adapter.attempts == [agent.paths.tools] * 3
    assert agent.status.last_error == "RECONCILE_FAILED"
    rig.controller._drain = lambda _: False
    rig.host.on_start = rig.reported
    rig.controller.poll()
    rig.controller.poll()
    codes = [row.code for row, _ in rig.notifications]
    assert codes.count("MOUNT_UNAVAILABLE") == 1
    assert rig.controller.lease.read()["owner_vm_id"] == "vm_2"
    log = rig.controller.archive.path.read_text(encoding="utf-8")
    assert log.count('"code":"CLOCK_ADJUSTED"') == 1
    assert len(list((agent.paths.outgoing / "incidents").glob("*.json"))) == 3
    assert all(path.suffix == ".json" for path in (agent.paths.outgoing / "incidents").iterdir())


def test_update_queues_then_rechecks_focus_dispatch_ack_and_prunes_disk(rig):
    agent = ready_warming(rig)
    agent._update(lifecycle_stage=Stage.PRODUCTION)
    lease = rig.controller.lease.read()
    atomic_json(rig.workspace / "_DISPATCH_TOKEN.json", {
        "owner_vm_id": "vm_1", "fencing_token": lease["fencing_token"],
        "dispatch_id": "sample01", "instruction": "Inspect the local README."})
    agent.adapter.state = "UPDATING"
    agent.tick()
    assert not (agent.paths.outgoing / "dispatch_ack.json").exists()
    agent.adapter.state = "READY"
    agent.tick()
    ack = read_json(agent.paths.outgoing / "dispatch_ack.json")
    assert ack["status"] == "CONFIRMED"
    assert ("ime", 13) in agent.adapter.calls
    assert ("submit", 13, "Archived handoff\n\nInspect the local README.") in agent.adapter.calls
    (agent.paths.outgoing / "dispatch_ack.json").unlink()
    agent.tick()
    assert read_json(agent.paths.outgoing / "dispatch_ack.json") == ack
    assert len([item for item in agent.adapter.calls if isinstance(item, tuple) and item[0] == "submit"]) == 1
    for directory, suffix in ((agent.paths.local / "logs", "log"),
                              (agent.paths.outgoing / "screenshots", "png"),
                              (agent.backups.directory, "zip")):
        for i in range(7):
            atomic_bytes(directory / f"Session-{i}.{suffix}", b"mock old artifact")
    agent.adapter.free = 4 * 2**30
    agent.watchdog.disk(agent.paths.local, agent.paths.outgoing, agent.backups)
    assert len(list((agent.paths.local / "logs").glob("*.log"))) == 3
    assert len(list((agent.paths.outgoing / "screenshots").glob("*.png"))) == 5
    assert len(agent.backups.archives()) == 3
    agent.adapter.state = "UPDATING"
    assert agent.watchdog.allow() is False
    rig.clock.wait(180)
    agent.adapter.state = "READY"
    assert agent.watchdog.allow() is False and agent.watchdog.manual


def test_update_during_pre_submit_delay_leaves_dispatch_queued(rig):
    agent = ready_warming(rig)
    agent._update(lifecycle_stage=Stage.PRODUCTION)
    lease = rig.controller.lease.read()
    atomic_json(rig.workspace / "_DISPATCH_TOKEN.json", {
        "owner_vm_id": "vm_1", "fencing_token": lease["fencing_token"],
        "dispatch_id": "paused01", "instruction": "Inspect the local README."})

    def enter_update(seconds):
        rig.clock.wait(seconds)
        agent.adapter.state = "UPDATING"

    agent.adapter.wait = enter_update
    agent.tick()
    assert not agent.dispatch_state.exists()
    assert not (agent.paths.outgoing / "dispatch_ack.json").exists()
    agent.adapter.wait = rig.clock.wait
    agent.adapter.state = "READY"
    agent.tick()
    assert read_json(agent.paths.outgoing / "dispatch_ack.json")["status"] == "CONFIRMED"
    assert sum(isinstance(call, tuple) and call[0] == "submit" for call in agent.adapter.calls) == 1


def test_incident_consumption_drops_guest_prose_and_bad_cross_slot_envelopes(rig):
    for vm in VM_IDS:
        rig.configure(vm)
    report = incident("vm_1", "AUTH_CHALLENGE").model_copy(update={
        "message": "http://guest:demo_credential@private.invalid:1234"})
    for slot in ("vm_1", "vm_2"):
        write_incident(rig.controller.shares.area(slot, "out"), report)
    rig.controller.poll()
    rig.controller.poll()
    assert len(rig.notifications) == 1 and rig.notifications[0][0].vm_id == "vm_1"
    assert "demo_credential" not in rig.controller.archive.path.read_text(encoding="utf-8")


def test_mobile_evidence_reuses_devpulse_transport(rig, monkeypatch):
    image = rig.root / "local.png"
    atomic_bytes(image, PNG)
    pulse = DevPulseClient("")

    def request(*args, **kwargs):
        assert kwargs["webhook"] and kwargs["upload"]
        assert kwargs["files"]["image"][1].read() == PNG
        return args[0], kwargs["data"]

    monkeypatch.setattr(pulse, "_request", request)
    assert pulse.notify_with_evidence("https://unused.invalid", {"severity": "CRITICAL"}, image) == (
        "POST", {"severity": "CRITICAL"})


def test_partition_rejects_junctions_on_windows_or_symlinks_elsewhere(rig):
    vm = "vm_1"
    rig.configure(vm)
    sibling = rig.controller.shares.area("vm_2", "in")
    sibling.mkdir(parents=True)
    link = rig.controller.shares.area(vm, "out") / "incidents"
    try:
        link.symlink_to(sibling, target_is_directory=True)
    except OSError:
        import subprocess

        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(link), str(sibling)],
                       capture_output=True, check=True)
    try:
        with pytest.raises(ValueError):
            atomic_json(link / "incident.json", {})
        assert list(sibling.iterdir()) == []
    finally:
        if link.is_symlink():
            link.unlink()
        else:
            link.rmdir()


def test_vbox_start_requires_machine_scoped_access_modes_and_rejects_global_overlap(rig):
    rig.configure("vm_1")
    shares = rig.controller.shares
    lease = rig.root / "lease"
    backend = VBoxFleet({vm_id: f"10000000-0000-0000-0000-00000000000{i}"
                         for i, vm_id in enumerate(VM_IDS, 1)}, rig.root / "mock-vbox.exe",
                        shares=shares, lease_directory=lease)
    mounts = {"fleet_in": (shares.area("vm_1", "in"), "readonly"),
              "fleet_out": (shares.area("vm_1", "out"), "writable"),
              "fleet_lease": (lease, "readonly")}
    machine = {}
    for i, (name, (path, _)) in enumerate(mounts.items(), 1):
        machine[f"SharedFolderNameMachineMapping{i}"] = name
        machine[f"SharedFolderPathMachineMapping{i}"] = str(path)
    details = "\n".join(f"Name: '{name}', Host path: '{path}' (machine mapping), "
                        f"{mode}, symlink-policy: forbidden" for name, (path, mode) in mounts.items())
    backend._info = Mock(return_value=machine)
    backend._run = Mock(return_value=details)
    backend.start("vm_1")
    backend._run.assert_called_with("vm_1", "startvm", "{vm}", "--type", "headless")
    backend._run.return_value = details.replace("readonly", "writable")
    with pytest.raises(ValueError):
        backend.start("vm_1")
    backend._run.return_value = details
    machine.update(SharedFolderNameGlobalMapping1="all", SharedFolderPathGlobalMapping1=str(rig.root))
    with pytest.raises(ValueError):
        backend.start("vm_1")


def test_corrupted_desired_is_fenced_before_loading_or_launching(rig):
    rig.configure("vm_1")
    agent = rig.guest("vm_1")
    path = rig.controller.shares.desired("vm_1")
    document = read_json(path)
    document["proxy_uri"] = "http://tampered.invalid:1234"
    atomic_json(path, document)
    agent.tick()
    assert agent.status.sync_state == SyncState.ERROR
    assert agent.adapter.protected and "reload" not in agent.adapter.calls and "launch" not in agent.adapter.calls


def test_poweroff_owner_transfers_through_saved_standby(rig):
    for vm in VM_IDS:
        rig.configure(vm)
        rig.reported(vm)
    initial = rig.controller.lease.acquire("vm_1")
    rig.host.states["vm_1"] = "poweroff"
    rig.host.on_start = rig.reported
    rig.controller.poll()
    lease = rig.controller.lease.read()
    assert lease["owner_vm_id"] == "vm_2" and lease["fencing_token"] > initial["fencing_token"]
    assert rig.notifications[0][0].code == "VM_STOPPED"


def test_restored_session_is_rechecked_and_invalid_login_quarantines(rig):
    rig.configure("vm_1")
    agent = rig.guest("vm_1")
    agent.tick()
    archive = agent.backups.save()
    profile = agent.backups.profiles["Antigravity"]
    atomic_bytes(profile / "profile.txt", b"later session")
    atomic_bytes(profile / "stray.txt", b"must not carry forward")
    agent.adapter.logged_in = Mock(return_value=False)
    assert agent.restore_session(agent.backups.archives()[0]) is None
    assert archive is not None and (profile / "profile.txt").read_bytes() == b"synthetic session"
    assert not (profile / "stray.txt").exists()
    assert agent.status.lifecycle_stage == Stage.QUARANTINED
    agent.adapter.logged_in.assert_called_once_with(13)


def test_poll_self_heals_truncated_desired_config(rig):
    rig.configure("vm_1")
    path = rig.controller.shares.desired("vm_1")
    path.write_text('{"vm_id": "vm_1", "broken', encoding="utf-8")
    rig.controller.poll()
    healed = read_json(path)
    assert healed["vm_id"] == "vm_1" and healed["config_version"] == 1
    assert healed["sha256"] == rig.controller.configs()["vm_1"].sha256


def test_screenshot_route_enforces_operator_auth_magic_header_size_and_link_guards(rig, api):
    http, port = api
    shot_dir = rig.root / "logs" / "fleet_screenshots"
    valid_id = "a" * 32
    bad_magic_id = "b" * 32
    huge_id = "c" * 32
    atomic_bytes(shot_dir / f"{valid_id}.png", PNG)
    atomic_bytes(shot_dir / f"{bad_magic_id}.png", b"GIF89a-not-a-png-payload")
    shot_dir.mkdir(parents=True, exist_ok=True)
    with (shot_dir / f"{huge_id}.png").open("wb") as handle:
        handle.write(b"\x89PNG\r\n\x1a\n")
        handle.seek(16 * 1024 * 1024)
        handle.write(b"\x00")

    ok = http.get(f"/api/fleet/screenshots/{valid_id}.png")
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/png"
    assert ok.headers["x-content-type-options"] == "nosniff"
    assert ok.headers["cross-origin-resource-policy"] == "same-origin"
    assert ok.content == PNG

    with httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False) as unauth:
        assert unauth.get(f"/api/fleet/screenshots/{valid_id}.png").status_code == 401
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Authorization": "Bearer reviewer"}).status_code == 403
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Host": "evil.invalid"}).status_code == 400
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Host": f"127.0.0.1:{port + 1}"}).status_code == 400
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Origin": "http://evil.invalid"}).status_code == 403
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers={"Origin": f"http://127.0.0.1:{port}",
                             "Sec-Fetch-Site": "same-origin"}).status_code == 200
    assert http.get(f"/api/fleet/screenshots/{valid_id}.png",
                    headers=[("Origin", f"http://127.0.0.1:{port}"),
                             ("Origin", f"http://127.0.0.1:{port}")]).status_code == 403

    for bad_path in (
        f"/api/fleet/screenshots/{'A' * 32}.png",
        f"/api/fleet/screenshots/{'a' * 31}.png",
        f"/api/fleet/screenshots/{'g' * 32}.png",
        "/api/fleet/screenshots/..%2fvm_fleet.json",
        f"/api/fleet/screenshots/{valid_id}.png?download=1",
        f"/api/fleet/screenshots/{'d' * 32}.png",
        f"/api/fleet/screenshots/{bad_magic_id}.png",
        f"/api/fleet/screenshots/{huge_id}.png",
    ):
        denied = http.get(bad_path)
        assert denied.status_code == 404, bad_path
        assert str(rig.root) not in denied.text

    assert http.post(f"/api/fleet/screenshots/{valid_id}.png", json={}).status_code == 404

    outside = rig.root / "outside_captures"
    outside.mkdir(parents=True, exist_ok=True)
    atomic_bytes(outside / f"{valid_id}.png", PNG)
    linked_id = "e" * 32
    (shot_dir / f"{linked_id}.png").hardlink_to(outside / f"{valid_id}.png")
    assert http.get(f"/api/fleet/screenshots/{linked_id}.png").status_code == 404
    for item in shot_dir.iterdir():
        item.unlink()
    shot_dir.rmdir()
    try:
        shot_dir.symlink_to(outside, target_is_directory=True)
    except OSError:
        import subprocess

        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/j", str(shot_dir), str(outside)],
                       capture_output=True, check=True)
    try:
        blocked = http.get(f"/api/fleet/screenshots/{valid_id}.png")
        assert blocked.status_code == 409
        assert blocked.json() == {"error": "FLEET_REQUEST_REJECTED"}
        assert str(rig.root) not in blocked.text
    finally:
        if shot_dir.is_symlink():
            shot_dir.unlink()
        else:
            shot_dir.rmdir()


def test_status_telemetry_memory_modes_and_incident_ring_buffer_bounds(rig):
    from orchestrator.fleet.failover import PIPELINE_MEMORY_GIB, SERIAL_MEMORY_GIB
    from orchestrator.fleet.incidents import IncidentArchive

    for vm_id in VM_IDS:
        rig.configure(vm_id)
        rig.reported(vm_id)
    lease = rig.controller.lease.acquire("vm_1")
    rig.host.states["vm_1"] = "running"

    for mem_val, expected_mode in (
        (PIPELINE_MEMORY_GIB + 1.5, "PIPELINE_READY"),
        ((PIPELINE_MEMORY_GIB + SERIAL_MEMORY_GIB) / 2, "SERIAL_ONLY"),
        (SERIAL_MEMORY_GIB - 0.5, "HARD_LOCK"),
        (SERIAL_MEMORY_GIB - 0.001, "HARD_LOCK"),
        (PIPELINE_MEMORY_GIB - 0.001, "SERIAL_ONLY"),
    ):
        rig.memory = mem_val
        snap = rig.controller.status()
        tel = snap["telemetry"]
        assert tel["memory_available_gib"] == round(mem_val, 2)
        assert tel["thresholds_gib"] == {"pipeline": PIPELINE_MEMORY_GIB, "serial": SERIAL_MEMORY_GIB}
        assert tel["memory_mode"] == expected_mode
        assert tel["lease"]["owner_vm_id"] == "vm_1"
        assert tel["lease"]["fencing_token"] == lease["fencing_token"]
        assert tel["lease"]["live"] is True

    rig.controller.memory = Mock(side_effect=OSError("sensor unavailable"))
    degraded = rig.controller.status()["telemetry"]
    assert degraded["memory_available_gib"] is None
    assert degraded["memory_mode"] == "UNKNOWN"

    for idx in range(210):
        rig.clock.wait(1)
        row = incident("vm_1", "TUN_RECOVERED", incident_id=f"{idx:032x}")
        assert rig.controller.archive.record(row) is True
    assert len(rig.controller.archive.history) == 200
    recent = rig.controller.status()["incidents"]
    assert len(recent) == 40
    assert recent[0]["incident_id"] == f"{170:032x}"
    assert recent[-1]["incident_id"] == f"{209:032x}"

    reloaded = IncidentArchive(rig.root, rig.controller.shares, EventBus(lambda _e: None), lambda *_: None)
    assert len(reloaded.history) == 200
    assert len(reloaded.recent(40)) == 40
    assert reloaded.recent(40)[-1].incident_id == f"{209:032x}"


@pytest.mark.parametrize("unavailable", [float("nan"), float("inf"), float("-inf"), -1, None])
def test_unavailable_memory_serializes_as_null_and_blocks_wake(rig, api, unavailable):
    http, _ = api
    rig.configure("vm_1")
    rig.reported("vm_1")
    rig.memory = unavailable
    response = http.get("/api/fleet/status")
    assert response.status_code == 200
    telemetry = response.json()["telemetry"]
    assert telemetry["memory_available_gib"] is None
    assert telemetry["memory_mode"] == "UNKNOWN"
    assert rig.controller.failover() == {"status": "BLOCKED", "reason": "MEMORY_CIRCUIT_OPEN"}
    with pytest.raises(ValueError, match="Wake blocked"):
        rig.controller.verify("vm_1")
    assert rig.host.calls == []


def test_status_fails_closed_without_all_power_states_or_valid_lease(rig, api):
    http, _ = api
    rig.configure("vm_1")
    rig.reported("vm_1")
    rig.controller.lease.acquire("vm_1")
    rig.host.states["vm_1"] = "running"
    assert http.get("/api/fleet/status").json()["items"][0]["active"] is True

    state = rig.host.state
    rig.host.states["vm_3"] = "paused"
    assert http.get("/api/fleet/status").json()["items"][0]["active"] is False
    rig.host.states.pop("vm_3")

    def query_power(vm_id):
        if vm_id == "vm_3":
            raise OSError("private host path")
        return state(vm_id)

    rig.host.state = query_power
    response = http.get("/api/fleet/status")
    assert response.status_code == 200
    assert "private host path" not in response.text
    assert response.json()["items"][2]["power_state"] == "unknown"
    assert all(not item["active"] for item in response.json()["items"])

    rig.host.state = state
    rig.host.states["vm_3"] = "saved"
    atomic_json(rig.controller.lease.path, {
        "owner_vm_id": "vm_1", "fencing_token": "private credential",
        "acquired_at": rig.clock.now.isoformat(), "ttl_seconds": 60,
    })
    response = http.get("/api/fleet/status")
    assert response.status_code == 200
    assert "private credential" not in response.text
    assert response.json()["telemetry"]["lease"]["live"] is False
    assert all(not item["active"] for item in response.json()["items"])
    with pytest.raises(ValueError, match="Invalid fleet lease"):
        rig.controller.failover()
    assert rig.host.calls == []


def test_incident_archive_serializes_writers_and_dedupes_after_cache_eviction(rig, monkeypatch):
    from orchestrator.fleet import incidents

    monkeypatch.setattr(incidents, "ARCHIVE_ID_CACHE", 3)
    archive = rig.controller.archive
    entries = [incident("vm_1", "TUN_RECOVERED", incident_id=f"{idx:032x}").model_copy(
        update={"timestamp": rig.clock.now}) for idx in range(12)]

    def record_and_read(row):
        result = archive.record(row)
        latest, recent = archive.snapshot(4)
        assert latest["vm_1"].incident_id in {item.incident_id for item in recent}
        return result

    with ThreadPoolExecutor(max_workers=8) as executor:
        assert sum(executor.map(record_and_read, entries + entries[::-1])) == len(entries)
    assert len(rig.events) == len(entries)
    assert archive.recent(0) == []
    reloaded = incidents.IncidentArchive(rig.root, rig.controller.shares, EventBus(), lambda *_: None)
    assert {row.incident_id for row in reloaded.history} == {row.incident_id for row in entries}
    assert reloaded.record(entries[0]) is False


def test_reloaded_incident_prose_and_foreign_screenshot_are_excluded(rig):
    from orchestrator.fleet.incidents import IncidentArchive

    row = incident("vm_1", "TUN_RECOVERED").model_copy(update={
        "message": "private test text", "auto_action_taken": "private test action",
        "screenshot_path": "e" * 32 + ".png",
    })
    atomic_bytes(rig.controller.archive.path, row.model_dump_json().encode("utf-8") + b"\n")
    archive = IncidentArchive(rig.root, rig.controller.shares, EventBus(), lambda *_: None)
    restored = archive.recent()[0]
    assert restored.message == "TUN restarted after failed probe"
    assert restored.auto_action_taken == "RESTART_TUN"
    assert restored.screenshot_path is None

