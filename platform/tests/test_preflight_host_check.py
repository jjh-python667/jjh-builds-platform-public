import json
import subprocess
from pathlib import Path
from uuid import UUID

import pytest

from tools import preflight_host_check as preflight


PRINCIPALS = [{name.casefold()} for name in preflight.ACL_NAMES]


@pytest.mark.parametrize("status, code", [("PASS", 0), ("WARN", 1), ("FAIL", 2)])
def test_cli_human_and_json(monkeypatch, capsys, status, code):
    def checks(args, env):
        assert args.port == [18769]
        yield preflight.Check("python", "PASS", "Available.")
        yield preflight.Check("example", status, "Result.", ("repair command",))

    monkeypatch.setattr(preflight, "checks", checks)
    assert preflight.main(["--port", "18769", "--json"]) == code
    result = json.loads(capsys.readouterr().out)
    assert (result["status"], result["exit_code"]) == (status, code)
    assert result["checks"][1] == {
        "name": "example", "status": status, "detail": "Result.", "fix": ["repair command"],
    }
    assert preflight.main(["--port", "18769"]) == code
    assert capsys.readouterr().out.endswith(f"{status} (exit {code})\n")


@pytest.mark.parametrize("failure", ["missing", "timeout", "nonzero", None])
def test_read_only_command_runner_handles_unavailability(monkeypatch, failure):
    def run(command, **kwargs):
        assert command == ("icacls.exe", "fixture")
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["env"]["PYTHONDONTWRITEBYTECODE"] == "1"
        if failure == "missing":
            raise FileNotFoundError
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, timeout=15)
        return subprocess.CompletedProcess(command, int(failure == "nonzero"), stdout=b"ok")

    monkeypatch.setattr(preflight.subprocess, "run", run)
    assert preflight.output("icacls.exe", "fixture") == (None if failure else "ok")


def test_localized_principal_names(monkeypatch):
    localized = ["Todos", "BUILTIN\\Usuarios", "Usuarios autentificados", "Modelo\\Bajo"]
    monkeypatch.setattr(preflight, "output", lambda *_: "\n".join(localized))
    assert "todos" in preflight.principal_names()[0]
    assert preflight.ACL_SIDS[-1].casefold() in preflight.principal_names()[-1]
    monkeypatch.setattr(preflight, "output", lambda *_: "incomplete")
    assert preflight.principal_names() is None


@pytest.mark.parametrize("entries, expected", [
    (r"NT AUTHORITY\SYSTEM:(OI)(CI)(F)", "PASS"),
    (r"Mandatory Label\Low Mandatory Level:(I)(OI)(CI)(NW)", "FAIL"),
    (None, "WARN"),
])
def test_browser_checks_both_configured_and_default(tmp_path, monkeypatch, entries, expected):
    local = tmp_path / "local"
    default = local / "ms-playwright"
    active = tmp_path / "active"
    default.mkdir(parents=True)
    active.mkdir()
    commands = []

    def output(*command):
        commands.append(command)
        if command[1] == str(active):
            return None if entries is None else f"{active} {entries}\n"
        return f"{default} NT AUTHORITY\\SYSTEM:(F)\n"

    monkeypatch.setattr(preflight, "output", output)
    rows = list(preflight.playwright_checks({"LOCALAPPDATA": str(local),
                                             "PLAYWRIGHT_BROWSERS_PATH": str(active)}, PRINCIPALS))
    assert [(row.name, row.status) for row in rows] == [
        ("playwright_active", expected), ("playwright_default", "PASS"),
    ]
    assert commands == [("icacls.exe", str(active)), ("icacls.exe", str(default))]
    assert bool(rows[0].fix) == (expected != "PASS")


def test_default_low_level_prevents_pass_even_with_medium_override(tmp_path, monkeypatch):
    default = tmp_path / "ms-playwright"
    active = tmp_path / "medium"
    default.mkdir()
    active.mkdir()
    monkeypatch.setattr(preflight, "acl_entries", lambda path: [
        (r"mandatory label\low mandatory level", {"I", "NW"}) if path == default else ("admin", {"F"}),
    ])
    rows = list(preflight.playwright_checks({"LOCALAPPDATA": str(tmp_path),
                                             "PLAYWRIGHT_BROWSERS_PATH": str(active)}, PRINCIPALS))
    assert [row.status for row in rows] == ["PASS", "FAIL"]
    assert any("/setintegritylevel" in command for command in rows[1].fix)
    assert all(row.status == "WARN" for row in preflight.playwright_checks({}, PRINCIPALS))


def test_explicit_medium_path_can_pass_with_default_absent(tmp_path, monkeypatch):
    monkeypatch.setattr(preflight, "acl_entries", lambda path: [("administrator", {"F"})])
    env = {"LOCALAPPDATA": str(tmp_path / "local"), "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path)}
    assert [row.status for row in preflight.playwright_checks(env, PRINCIPALS)] == ["PASS", "PASS"]


@pytest.mark.parametrize("entry, expected", [
    (r"BUILTIN\Administrators:(F)", "PASS"),
    (r"Everyone:(DENY)(RX)", "PASS"),
    (r"Everyone:(I)(OI)(CI)(RX)", "FAIL"),
    (r"BUILTIN\Users:(RD,WD)", "FAIL"),
    (r"NT AUTHORITY\Authenticated Users:(M)", "FAIL"),
    (r"*S-1-5-11:(GR)", "FAIL"),
    (r"Everyone:(S)", "PASS"),
    (None, "WARN"),
])
def test_credentials_acl_permissions(tmp_path, monkeypatch, entry, expected):
    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(preflight, "output", lambda *cmd: None if entry is None else
                        f"{cmd[1]} BUILTIN\\Administrators:(F)\n   {entry}\n")
    names = [{sid.casefold(), *aliases} for sid, aliases in zip(preflight.ACL_SIDS, PRINCIPALS)]
    rows = list(preflight.acl_checks({"credentials_acl": private}, tmp_path / "repo", {}, names))
    assert rows[0].status == expected


def test_acl_path_policy_short_circuits_icacls(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    actual_temp = tmp_path / "public"
    targets = {"checkout": repo / "private", "temp": actual_temp / "private", "unknown": None}
    monkeypatch.setattr(preflight, "output", lambda *_: pytest.fail("icacls on unsafe target"))
    rows = list(preflight.acl_checks(targets, tmp_path / "different_checkout",
                                     {"TEMP": str(actual_temp)}, PRINCIPALS))
    assert [row.status for row in rows] == ["FAIL", "FAIL", "WARN"]


@pytest.fixture
def vbox(tmp_path, monkeypatch):
    fleet = tmp_path / "fleet"
    lease = tmp_path / "lease"
    private = tmp_path / "private"
    ids = {slot: str(UUID(int=index)) for index, slot in enumerate(preflight.SLOTS, 1)}
    config = {"vm_uuids": ids}
    options = {
        slot: {
            "fleet_in": (fleet / "vm_bus" / slot / "in", "Machine", "readonly", "forbidden"),
            "fleet_out": (fleet / "vm_bus" / slot / "out", "Machine", "writable", "forbidden"),
            "fleet_lease": (lease, "Machine", "readonly", "forbidden"),
        }
        for slot in ids
    }
    selectors = ["VBoxManage.exe", "list", "vms"]
    commands = []

    def output(*command):
        commands.append(command)
        if list(command) == selectors:
            return "\n".join(f'"{slot}" {{{uid}}}' for slot, uid in ids.items())
        executable, operation, uid, mode = command
        assert executable == selectors[0] and operation == "showvminfo"
        slot = next(slot for slot, vm_id in ids.items() if vm_id == uid)
        if mode == "--machinereadable":
            lines = [f'UUID="{uid}"']
            for index, (name, (path, kind, _, _)) in enumerate(options[slot].items(), 1):
                lines.extend((f'SharedFolderName{kind}Mapping{index}="{name}"',
                              f'SharedFolderPath{kind}Mapping{index}="{path}"'))
            return "\n".join(lines)
        assert mode == "--details"
        return "\n".join(f"Name: '{name}', Host path: '{path}' ({kind.lower()} mapping), "
                         f"{access}, symlink-policy: {policy}"
                         for name, (path, kind, access, policy) in options[slot].items())

    monkeypatch.setattr(preflight, "output", output)
    return (config, selectors[0], fleet, lease, [private]), options, commands


def test_vbox_read_only_three_slot_check(vbox):
    args, _, commands = vbox
    assert preflight.virtualbox_check(*args).status == "PASS"
    assert len(commands) == 7
    assert {command[1] for command in commands} == {"list", "showvminfo"}


@pytest.mark.parametrize("case", ["symlink", "read_write", "other_slot", "credential", "extra_cross_mount",
                                  "transient", "missing_share"])
def test_vbox_detects_unsafe_shares(vbox, tmp_path, case):
    args, shares, _ = vbox
    slot = shares["vm_2"]
    path, kind, access, policy = slot["fleet_in"]
    if case == "symlink":
        slot["fleet_in"] = (path, kind, access, "allowed")
    elif case == "read_write":
        slot["fleet_in"] = (path, kind, "writable", policy)
    elif case == "other_slot":
        slot["fleet_in"] = shares["vm_1"]["fleet_in"]
    elif case == "credential":
        slot["extra"] = (args[-1][0], kind, access, policy)
    elif case == "extra_cross_mount":
        slot["extra"] = shares["vm_1"]["extra"] = (tmp_path / "shared", kind, access, policy)
    elif case == "transient":
        slot["fleet_in"] = (path, "Transient", access, policy)
    elif case == "missing_share":
        del slot["fleet_in"]
    assert preflight.virtualbox_check(*args).status == "FAIL"


def test_vbox_unavailable_and_unregistered(vbox, monkeypatch):
    args, _, _ = vbox
    assert preflight.virtualbox_check({}, *args[1:]).status == "WARN"
    args[0]["vm_uuids"]["vm_2"] = str(UUID(int=0))
    result = preflight.virtualbox_check(*args)
    assert result.status == "WARN" and "vm_2" in result.detail
    monkeypatch.setattr(preflight, "output", lambda *_: None)
    assert preflight.virtualbox_check(*args).status == "WARN"
    monkeypatch.setattr(preflight.shutil, "which", lambda *_: None)
    monkeypatch.setattr(preflight, "VBOX", Path("nonexistent-vbox"))
    assert preflight.virtualbox_check(args[0], None, *args[2:]).status == "WARN"


@pytest.mark.parametrize("rows, expected", [
    (("TCP 127.0.0.1:18767 0.0.0.0:0 LISTENING 7128", ""), "PASS"),
    (("TCP 0.0.0.0:8000 0.0.0.0:0 LISTENING 2", ""), "FAIL"),
    (("", "TCP [::]:8000 [::]:0 LISTENING 3"), "FAIL"),
    (("", "TCP [::1]:8000 [::]:0 LISTENING 3"), "FAIL"),
    (("TCP 192.0.2.10:8000 0.0.0.0:0 LISTENING 2", ""), "FAIL"),
    (("TCP 192.0.2.10:8000 192.0.2.12:50505 ESTABLISHED 2", ""), "WARN"),
    (("TCP bad", None), "WARN"),
])
def test_listener_checks_ipv4_ipv6_and_selected_ports(monkeypatch, rows, expected):
    def output(*command):
        assert command[:3] == ("netstat.exe", "-ano", "-p")
        return rows[("tcp", "tcpv6").index(command[-1])]

    monkeypatch.setattr(preflight, "output", output)
    assert preflight.listener_check([18767, 8000]).status == expected


def test_templates_missing_and_actual(tmp_path):
    assert preflight.template_check(preflight.ROOT).status == "PASS"
    result = preflight.template_check(tmp_path)
    assert result.status == "FAIL" and "platform.yaml.example" in result.detail


@pytest.mark.parametrize("mode", ["healthy", "missing", "broken"])
def test_dependency_and_shipgate_health(monkeypatch, mode):
    monkeypatch.setattr(preflight.importlib.util, "find_spec",
                        lambda name: None if mode == "missing" and name == "socksio" else object())
    monkeypatch.setattr(preflight, "output", lambda *_: None if mode == "broken" else "ok")
    results = {row.name: row.status for row in preflight.environment_checks(preflight.ROOT)}
    assert results == {"python": "PASS", "dependencies": "PASS" if mode == "healthy" else "FAIL",
                       "shipgate": "FAIL" if mode == "broken" else "PASS", "templates": "PASS"}


@pytest.mark.parametrize("valid", [True, False])
def test_candidate_config_and_relative_credential_path(tmp_path, monkeypatch, valid):
    import types

    config_path = tmp_path / "fleet_host.json"
    config = {"root": str(tmp_path / "fleet"), "lease_directory": str(tmp_path / "lease"),
              "secrets_path": "ignored/credentials.json"}
    config_path.write_text(json.dumps(config) if valid else '{"root": 1}', encoding="utf-8")
    monkeypatch.setattr(preflight, "os", types.SimpleNamespace(name="nt", path=preflight.os.path))
    monkeypatch.setattr(preflight, "environment_checks", lambda *_: iter(()))
    monkeypatch.setattr(preflight, "principal_names", lambda: PRINCIPALS)
    monkeypatch.setattr(preflight, "playwright_checks", lambda *_: iter(()))
    monkeypatch.setattr(preflight, "listener_check", lambda *_: preflight.Check("listeners", "PASS", ""))
    targets = {}

    def acl_checks(paths, *_):
        targets.update(paths)
        return iter(())

    monkeypatch.setattr(preflight, "acl_checks", acl_checks)
    monkeypatch.setattr(preflight, "virtualbox_check", lambda *_: preflight.Check("virtualbox", "WARN", ""))
    args = types.SimpleNamespace(fleet_config=str(config_path), credentials_dir=None,
                                 runtime_dir=None, vboxmanage=None, port=None)
    rows = list(preflight.checks(args, {"JJH_FLEET_SECRETS_PATH": "overridden/credentials.json"}))
    assert ("fleet_config" in [row.name for row in rows]) == (not valid)
    assert targets["credentials_acl"] == tmp_path / "overridden"
    assert targets.get("fleet_runtime_acl") == (tmp_path / "fleet" if valid else None)
