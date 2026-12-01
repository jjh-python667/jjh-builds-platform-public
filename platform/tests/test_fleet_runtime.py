import json
import sqlite3
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from orchestrator.fleet import files, host
from orchestrator.fleet.models import VM_IDS, utcnow


def write_json(path, document):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


@pytest.fixture
def runtime_files(tmp_path, monkeypatch):
    root, lease = tmp_path / "fleet", tmp_path / "lease"
    root.mkdir()
    config = {
        "root": str(root),
        "lease_directory": str(lease),
        "vboxmanage": str(tmp_path / "VBoxManage.exe"),
        "vm_uuids": {vm_id: f"00000000-0000-4000-8000-00000000000{index}"
                     for index, vm_id in enumerate(VM_IDS, 1)},
    }
    path = write_json(tmp_path / "host" / "fleet_host.json", config)
    default_secrets = tmp_path / "default" / "vm_fleet.json"
    pulse = Mock()
    monkeypatch.delenv("JJH_FLEET_SECRETS_PATH", raising=False)
    monkeypatch.setattr(host, "SECRETS", default_secrets)
    monkeypatch.setattr(host, "load_config", lambda root: SimpleNamespace(
        pulse=lambda: pulse, visual_review_webhook=None))
    monkeypatch.setattr(host, "platform_bus", Mock())
    return SimpleNamespace(path=path, config=config, root=root, lease=lease,
                           default_secrets=default_secrets, pulse=pulse)


def test_read_only_runtime_never_creates_shared_state_or_starts_workers(runtime_files, monkeypatch):
    rig = runtime_files
    monkeypatch.setattr(host.VBoxFleet, "state", lambda self, slot: "poweroff")
    runtime = host.FleetRuntime(rig.path, read_only=True)
    with runtime as controller:
        assert controller.read_only
        assert len(controller.status()["items"]) == 3
        assert not runtime.thread.is_alive()
        assert not runtime.clock_thread.is_alive()
    assert list(rig.root.iterdir()) == []
    assert not rig.lease.exists()
    assert not runtime.writer_lock_path.exists()
    host.platform_bus.assert_not_called()


def test_runtime_secrets_precedence_and_credentials_never_in_public_config(
        runtime_files, monkeypatch):
    rig = runtime_files
    assert host.FleetRuntime(rig.path).controller.secret_path == rig.default_secrets
    rig.config.update(secrets_path="private/canary.json", heartbeat_timeout_s=41)
    write_json(rig.path, rig.config)
    configured = host.FleetRuntime(rig.path)
    assert configured.controller.secret_path == rig.path.parent / "private" / "canary.json"
    assert configured.controller.heartbeat_timeout_s == 41

    injected = rig.path.parent / "override" / "vm_fleet.json"
    monkeypatch.setenv("JJH_FLEET_SECRETS_PATH", str(injected))
    proxy = "socks5://tester:synthetic-only@127.0.0.1:18880"
    write_json(injected, {"vm_1": {
        "vm_id": "vm_1", "vm_name": "Canary", "priority": 1, "node_label": "Canary",
        "proxy_uri": proxy, "issued_at": utcnow().isoformat(),
    }})
    runtime = host.FleetRuntime(rig.path)
    assert runtime.controller.secret_path == injected
    assert runtime.writer_lock_path == injected.with_suffix(".lock.db")
    configs = runtime.controller.configs()
    assert configs["vm_1"].proxy_uri == proxy
    assert configs["vm_2"].proxy_uri == ""
    public = runtime.controller._public(configs["vm_1"], configs)
    assert "synthetic-only" not in str(public)
    assert "proxy_uri" not in public

    write_json(injected, {"unknown": {}})
    with pytest.raises(ValueError, match="Invalid fleet secret file"):
        runtime.controller.configs()


@pytest.mark.parametrize("document", [None, [], 1])
def test_runtime_rejects_non_object_config(runtime_files, document):
    with pytest.raises(ValueError, match="configuration must be a JSON object"):
        host.FleetRuntime(write_json(runtime_files.path, document))


@pytest.mark.parametrize("timeout", [True, 0, -1, "3", 1.5])
def test_runtime_rejects_invalid_heartbeat_timeout(runtime_files, timeout):
    runtime_files.config["heartbeat_timeout_s"] = timeout
    with pytest.raises(ValueError, match="heartbeat timeout"):
        host.FleetRuntime(write_json(runtime_files.path, runtime_files.config))


@pytest.mark.parametrize("setting", ["guest-root", "lease", "config-itself", "traversal", "empty"])
def test_runtime_rejects_unsafe_secret_locations(runtime_files, setting):
    rig = runtime_files
    values = {
        "guest-root": str(rig.root / "vm_bus" / "credentials.json"),
        "lease": str(rig.lease / "credentials.json"),
        "config-itself": rig.path.name,
        "traversal": "../credentials.json",
        "empty": " ",
    }
    rig.config["secrets_path"] = values[setting]
    with pytest.raises(ValueError, match="outside guest-accessible|credentials or locks|traversal|nonempty"):
        host.FleetRuntime(write_json(rig.path, rig.config))


def test_runtime_rejects_reparse_points_without_creating_one(runtime_files, monkeypatch):
    rig = runtime_files
    candidate = rig.path.parent / "secrets" / "credentials.json"
    rig.config["secrets_path"] = str(candidate)
    path_type = type(candidate)
    lstat = path_type.lstat

    def lstat_with_reparse(self):
        if self == candidate.parent:
            return SimpleNamespace(st_mode=0, st_file_attributes=0x400)
        return lstat(self)

    monkeypatch.setattr(path_type, "lstat", lstat_with_reparse)
    with pytest.raises(ValueError, match="links and reparse points"):
        host.FleetRuntime(write_json(rig.path, rig.config))


@pytest.mark.parametrize("path_kind", ["secrets", "writer-lock"])
def test_runtime_share_validation_protects_injected_files(runtime_files, monkeypatch, path_kind):
    rig = runtime_files
    injected = rig.path.parent / "protected" / "canary.json"
    monkeypatch.setenv("JJH_FLEET_SECRETS_PATH", str(injected))
    runtime = host.FleetRuntime(rig.path)
    adapter = runtime.controller.host
    slot = "vm_1"
    mounts = {
        "fleet_in": (adapter.shares.area(slot, "in"), "readonly"),
        "fleet_out": (adapter.shares.area(slot, "out"), "writable"),
        "fleet_lease": (rig.lease, "readonly"),
    }
    fields = {}
    for index, (name, (path, _)) in enumerate(mounts.items(), 1):
        fields[f"SharedFolderNameMachineMapping{index}"] = name
        fields[f"SharedFolderPathMachineMapping{index}"] = str(path)
    details = "\n".join(f"Name: '{name}', Host path: '{path}' (machine mapping), "
                        f"{mode}, symlink-policy: forbidden" for name, (path, mode) in mounts.items())
    adapter._info = Mock(return_value=fields)
    adapter._run = Mock(return_value=details)
    adapter.check_shares(slot)
    paths = {"secrets": injected.parent, "writer-lock": runtime.writer_lock_path}
    fields.update(SharedFolderNameGlobalMapping1="overlap",
                  SharedFolderPathGlobalMapping1=str(paths[path_kind]))
    with pytest.raises(ValueError, match="share overlaps fleet authority"):
        adapter.check_shares(slot)


def test_runtime_starts_workers_checks_shares_and_holds_writer_lock(runtime_files, monkeypatch):
    rig = runtime_files
    runtime = host.FleetRuntime(rig.path)
    competing = host.FleetRuntime(rig.path)
    checked_shares = Mock()
    runtime.controller.host.check_shares = checked_shares
    competing.controller.host.check_shares = Mock()
    polled, clock_written = Event(), Event()
    runtime.controller.poll = polled.set
    original_atomic = files.atomic_json

    def clock_write(path, data):
        original_atomic(path, data)
        if path == runtime.clock_path:
            clock_written.set()

    monkeypatch.setattr(files, "atomic_json", clock_write)
    with runtime as controller:
        assert controller is runtime.controller
        assert polled.wait(3) and clock_written.wait(3)
        assert set(json.loads(runtime.clock_path.read_text(encoding="utf-8"))) == {"utc"}
        assert checked_shares.call_args_list == [call(vm_id) for vm_id in VM_IDS]
        assert all(controller.shares.area(vm_id, direction).is_dir()
                   for vm_id in VM_IDS for direction in ("in", "out"))
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            competing.__enter__()
        competing.controller.host.check_shares.assert_not_called()
        with pytest.raises(RuntimeError, match="only be entered once"):
            runtime.__enter__()

    assert runtime.stop.is_set()
    assert not runtime.thread.is_alive() and not runtime.clock_thread.is_alive()
    assert runtime.writer_lock is None and competing.writer_lock is None
    assert rig.pulse.close.call_args_list == [call(timeout=2), call(timeout=2)]
    with closing(sqlite3.connect(runtime.writer_lock_path, timeout=0)) as connection:
        connection.execute("BEGIN IMMEDIATE")


@pytest.mark.parametrize("point", ["connect", "share-check", "thread-start"])
def test_runtime_rolls_back_partial_startup(runtime_files, monkeypatch, point):
    rig = runtime_files
    runtime = host.FleetRuntime(rig.path)
    runtime.controller.host.check_shares = Mock()
    failure = OSError("synthetic startup failure")
    if point == "connect":
        monkeypatch.setattr(host.sqlite3, "connect", Mock(side_effect=failure))
    elif point == "share-check":
        runtime.controller.host.check_shares.side_effect = failure
    else:
        monkeypatch.setattr(runtime.thread, "start", Mock(side_effect=failure))

    with pytest.raises(OSError, match="synthetic startup failure"):
        with runtime:
            pytest.fail("partial startup entered runtime")
    assert runtime.stop.is_set()
    assert not runtime.thread.is_alive() and not runtime.clock_thread.is_alive()
    assert runtime.writer_lock is None
    rig.pulse.close.assert_called_once_with(timeout=2)


def test_runtime_worker_logs_error_type_and_keeps_running(runtime_files, caplog):
    runtime = host.FleetRuntime(runtime_files.path)
    runtime.controller.poll = Mock(side_effect=ValueError("synthetic-secret"))
    runtime.stop = Mock()
    runtime.stop.is_set.side_effect = [False, True]

    runtime._run()

    runtime.controller.poll.assert_called_once_with()
    runtime.stop.wait.assert_called_once_with(runtime.poll_interval)
    assert "Fleet supervisor could not poll (ValueError)" in caplog.text
    assert "synthetic-secret" not in caplog.text
