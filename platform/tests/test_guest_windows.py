import json
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from guest_agent import windows


@pytest.fixture
def guest_files(tmp_path, monkeypatch):
    client_exe = tmp_path / "client.exe"
    probe_exe = tmp_path / "python.exe"
    guard_script = tmp_path / "guard.ps1"
    guard_script.touch()
    guard_settings = tmp_path / "guard.json"
    programs = {"account_programs": [str(client_exe)], "probe_programs": [str(probe_exe)]}
    guard_settings.write_text(json.dumps(programs), encoding="utf-8")
    key = tmp_path / "clash.key"
    key.write_text("synthetic-token", encoding="utf-8")
    config = {
        "client_exe": str(client_exe),
        "guard_script": str(guard_script),
        "guard_settings": str(guard_settings),
        "clash_secret_file": str(key),
        "clash_controller_port": 9097,
        "nodes": {"Node 1": {"expected_network": "203.0.113.0/24",
                             "probe_url": "https://probe.example.invalid/ip"}},
        "windows_timezones": {"America/Los_Angeles": "Pacific Standard Time"},
    }
    desired = SimpleNamespace(node_label="Node 1", timezone="America/Los_Angeles")
    psutil, pywinauto = ModuleType("psutil"), ModuleType("pywinauto")
    psutil.Process = Mock(return_value=SimpleNamespace(exe=lambda: str(probe_exe)))
    pywinauto.Desktop = Mock()
    monkeypatch.setitem(sys.modules, "psutil", psutil)
    monkeypatch.setitem(sys.modules, "pywinauto", pywinauto)
    monkeypatch.setattr(windows.ctypes, "WinDLL", Mock(), raising=False)
    resume = Mock()
    monkeypatch.setattr(windows, "ResumeSignal", resume)
    runner = Mock(return_value="Pacific Standard Time\n")
    monkeypatch.setattr(windows, "run", runner)

    transport = Mock(return_value=httpx.Response(200, text="203.0.113.15"))
    real_client = httpx.Client
    client = Mock(side_effect=lambda **options: real_client(
        transport=httpx.MockTransport(transport), **options))
    monkeypatch.setattr(windows.httpx, "Client", client)
    return SimpleNamespace(config=config, desired=desired, programs=programs, runner=runner,
                           resume=resume, client=client, transport=transport)


@pytest.fixture
def guest(guest_files):
    return windows.WindowsGuest(guest_files.config, None)


@pytest.mark.parametrize("program", ["account_programs", "probe_programs"])
def test_guest_checks_firewall_program_coverage_before_running_guard(guest_files, program):
    rig = guest_files
    rig.programs[program] = []
    with open(rig.config["guard_settings"], "w", encoding="utf-8") as stream:
        json.dump(rig.programs, stream)
    with pytest.raises(ValueError, match="Guard must cover the client and probe programs"):
        windows.WindowsGuest(rig.config, None)
    rig.runner.assert_not_called()
    rig.resume.assert_not_called()


def test_guest_initializes_fenced_and_requires_a_valid_port_before_subscribing(guest_files):
    rig = guest_files
    rig.config["clash_controller_port"] = 65536
    with pytest.raises(ValueError, match="Invalid Clash controller port"):
        windows.WindowsGuest(rig.config, None)
    command = rig.runner.call_args.args[0]
    assert command[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-File"]
    assert command[5] == "fence"
    rig.resume.assert_not_called()
    rig.client.assert_not_called()


def test_guest_guard_failure_cannot_open_client_after_successful_probe(guest, guest_files):
    rig = guest_files
    guest.target_window = Mock(return_value=1)
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()
    assert guest.probe(rig.desired)["node_matches"]
    rig.client.assert_called_once_with(trust_env=False, timeout=5, follow_redirects=False)
    rig.runner.side_effect = OSError("Persistent uplink rules are required")
    with pytest.raises(OSError, match="Persistent uplink rules"):
        guest.launch_client()
    assert rig.runner.call_args.args[0][5] == "allow-client"
    guest.target_window.assert_not_called()
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()
    assert guest._paused_by_guard


@pytest.mark.parametrize("failure", [
    "unknown-node", "wrong-network", "wrong-timezone", "bad-address", "bad-url", "timeout",
])
def test_guest_discards_previous_tun_readiness_after_failed_probe(guest, guest_files, failure):
    rig = guest_files
    assert guest.probe(rig.desired)["timezone_matches"]
    match failure:
        case "unknown-node":
            rig.desired.node_label = "missing"
            assert guest.probe(rig.desired) is None
        case "wrong-network":
            rig.transport.return_value = httpx.Response(200, text="198.51.100.12")
            assert guest.probe(rig.desired)["node_matches"] is False
        case "wrong-timezone":
            rig.runner.return_value = "UTC"
            assert guest.probe(rig.desired)["timezone_matches"] is False
        case "bad-address" | "timeout":
            if failure == "bad-address":
                rig.transport.return_value = httpx.Response(200, text="synthetic-invalid-address")
            else:
                rig.transport.side_effect = httpx.ConnectTimeout("synthetic-probe-error")
            with pytest.raises(OSError, match="^Egress probe failed$"):
                guest.probe(rig.desired)
        case "bad-url":
            rig.config["nodes"]["Node 1"]["probe_url"] = "https://probe.example.invalid:broken/"
            with pytest.raises(ValueError, match="^Invalid egress probe configuration$"):
                guest.probe(rig.desired)
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()


def test_guest_tun_profile_is_guarded_before_authenticated_loopback_requests(
        guest, guest_files, tmp_path):
    rig = guest_files
    profile = tmp_path / "fleet.yaml"
    profile.write_text("mode: global", encoding="utf-8")
    assert guest.probe(rig.desired)["node_matches"]

    def controller_response(request):
        assert rig.runner.call_args.args[0][5:] == ["prepare-tun", guest.guard_settings, profile]
        assert request.url.host == "127.0.0.1"
        assert request.url.port == 9097
        assert request.headers["Authorization"] == "Bearer <REDACTED>"
        assert request.method == "PUT"
        return httpx.Response(204)

    rig.transport.reset_mock(side_effect=True)
    rig.transport.side_effect = controller_response
    guest.reload_profile(profile)
    requests = [entry.args[0] for entry in rig.transport.call_args_list]
    assert [request.url.raw_path for request in requests] == [
        b"/configs?force=true", b"/proxies/GLOBAL",
    ]
    assert [json.loads(request.content) for request in requests] == [
        {"payload": "mode: global"}, {"name": "fleet"},
    ]
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()


def test_guest_tun_controller_and_guard_errors_are_fail_closed(guest, guest_files, tmp_path):
    rig = guest_files
    profile = tmp_path / "fleet.yaml"
    profile.write_text("mode: global", encoding="utf-8")
    assert guest.probe(rig.desired)["node_matches"]
    rig.transport.reset_mock()
    rig.runner.side_effect = OSError("Unprotected guest uplink")
    with pytest.raises(OSError, match="Unprotected guest uplink"):
        guest.reload_profile(profile)
    rig.transport.assert_not_called()
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()

    rig.runner.side_effect = None
    rig.transport.return_value = httpx.Response(403, text="synthetic-token")
    with pytest.raises(OSError, match="^Local Clash controller request failed$") as rejected:
        guest.reload_profile(profile)
    assert rejected.value.__suppress_context__
    rig.transport.assert_called_once()
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()


def test_guest_tun_restart_and_timezone_change_require_fresh_probe(guest, guest_files):
    assert guest.probe(guest_files.desired)["node_matches"]
    guest.restart_tun()
    assert guest_files.runner.call_args.args[0][5] == "restart-tun"
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()

    assert guest.probe(guest_files.desired)["timezone_matches"]
    guest.set_timezone(guest_files.desired.timezone)
    guest_files.runner.assert_called_with(["tzutil.exe", "/s", "Pacific Standard Time"])
    with pytest.raises(ValueError, match="verified TUN route"):
        guest.launch_client()


def test_guest_close_unsubscribes_even_if_firewall_fence_fails(guest, guest_files):
    guest_files.runner.side_effect = OSError("Fence failure")
    with pytest.raises(OSError, match="Fence failure"):
        guest.close()
    guest_files.resume.return_value.close.assert_called_once_with()
    assert not guest._probe_ok and guest._paused_by_guard


@pytest.mark.parametrize("failure", ["nonzero-exit", "os-error", "timeout"])
def test_guest_command_errors_hide_child_process_details(monkeypatch, failure):
    runner = Mock()
    if failure == "nonzero-exit":
        runner.return_value = SimpleNamespace(returncode=1, stdout="sensitive", stderr="sensitive")
    elif failure == "os-error":
        runner.side_effect = OSError("sensitive")
    else:
        runner.side_effect = subprocess.TimeoutExpired(["sensitive"], 1, stderr="sensitive")
    monkeypatch.setattr(windows.subprocess, "run", runner)
    monkeypatch.setattr(windows.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    with pytest.raises(OSError, match="^Local guest operation") as rejected:
        windows.run(["guard-stub"], timeout=1)
    assert "sensitive" not in str(rejected.value)
    assert runner.call_args.kwargs["stdin"] == subprocess.DEVNULL
