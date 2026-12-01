"""Read-only Windows host checks for the 18767 rollout."""

import argparse
import importlib.util
import json
import locale
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
SLOTS = ("vm_1", "vm_2", "vm_3")
VBOX = Path(r"${PROGRAM_FILES}\Oracle\VirtualBox\VBoxManage.exe")
SECRETS = Path(r"${SECRETS_ROOT}\vm_fleet.json")
ACL_SIDS = ("S-1-1-0", "S-1-5-32-545", "S-1-5-11", "S-1-16-4096")
ACL_NAMES = ("Everyone", r"BUILTIN\Users", r"NT AUTHORITY\Authenticated Users",
             r"Mandatory Label\Low Mandatory Level")
PLAYWRIGHT_FIX = (
    r"$env:PLAYWRIGHT_BROWSERS_PATH = '${WORK_CACHE_ROOT}\Cache\ms-playwright'; "
    "python -m playwright install chromium"
)
ACL_FIX = (
    r"$private = '${PRIVATE_ROOT}'; "
    r'icacls $private /grant:r "$($env:USERDOMAIN)\$($env:USERNAME):(OI)(CI)F" '
    r'"*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"; '
    r'icacls $private /inheritance:r /remove:g "*S-1-1-0" "*S-1-5-32-545" "*S-1-5-11"'
)
VBOX_FIX = (
    "Copy-Item docs/deployment/fleet_host.json.example ${PRIVATE_ROOT}/fleet_host.json",
    "VBoxManage list vms",
    "VBoxManage showvminfo <uuid> --details",
    "VBoxManage sharedfolder add <uuid> --name=fleet_in --hostpath=<vm-in> "
    "--readonly --symlink-policy=forbidden",
    "VBoxManage sharedfolder add <uuid> --name=fleet_out --hostpath=<vm-out> "
    "--symlink-policy=forbidden",
    "VBoxManage sharedfolder add <uuid> --name=fleet_lease --hostpath=<lease> "
    "--readonly --symlink-policy=forbidden",
)
INSTALL = 'python -m pip install -e ".[race,devpulse]" -e tools/shipgate'


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str
    fix: tuple = ()


def output(*command):
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                env={**os.environ, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"})
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode:
        return None
    try:
        return result.stdout.decode("utf-8-sig")
    except UnicodeDecodeError:
        return result.stdout.decode(locale.getpreferredencoding(False), errors="replace")


def absolute(path, base=ROOT):
    return Path(os.path.abspath(base / Path(path).expanduser()))


def fleet_path(path, base):
    if ".." in Path(path).parts:
        raise ValueError("fleet paths cannot use parent traversal")
    return absolute(path, base)


def no_links(path):
    for part in (*reversed(path.parents), path):
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise ValueError("link or reparse point")
    return path


def overlaps(first, second):
    return first.is_relative_to(second) or second.is_relative_to(first)


def principal_names():
    # icacls renders translated account names. Use the well-known SIDs to
    # recognize those names on hosts with non-English Windows installations.
    script = (
        "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
        f"@({','.join(repr(sid) for sid in ACL_SIDS)}) | ForEach-Object {{ "
        "try { ([Security.Principal.SecurityIdentifier]$_).Translate("
        "[Security.Principal.NTAccount]).Value } catch { $_ = $null; '-' } }"
    )
    result = output("powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script)
    rows = result.splitlines() if result else []
    if len(rows) != len(ACL_SIDS) or "-" in rows[:3]:
        return None
    return [{sid.casefold(), name.casefold(), row.strip().casefold()} - {"-"}
            for sid, name, row in zip(ACL_SIDS, ACL_NAMES, rows)]


def acl_entries(path):
    result = output("icacls.exe", str(path))
    if result is None:
        return None
    entries = []
    for line in result.splitlines():
        if line.casefold().startswith(str(path).casefold() + " "):
            line = line[len(str(path)):]
        match = re.fullmatch(r"\s*(.*?):((?:\([^()]+\))+)\s*", line)
        if match:
            principal, flags = match.groups()
            entries.append((principal.casefold().lstrip("*"),
                            set(re.findall(r"[A-Z]+", flags.upper()))))
    return entries or None


def playwright_checks(env, names):
    configured = env.get("PLAYWRIGHT_BROWSERS_PATH")
    local = env.get("LOCALAPPDATA")
    default = absolute(Path(local) / "ms-playwright") if local else None
    if configured == "0":
        spec = importlib.util.find_spec("playwright")
        configured = (str(Path(spec.origin).parent / "driver" / "package" / ".local-browsers")
                      if spec and spec.origin else None)
    active = absolute(configured, Path.cwd()) if configured else default
    for name, path in (("playwright_active", active), ("playwright_default", default)):
        fixes = (PLAYWRIGHT_FIX,)
        if path is None:
            yield Check(name, "WARN", "Browser directory is undetermined.", fixes)
            continue
        try:
            no_links(path)
            if name == "playwright_default" and active != default and not path.exists():
                yield Check(name, "PASS", "Default browser directory is absent. An explicit path is selected.")
                continue
            entries = acl_entries(path) if path.is_dir() else None
        except (OSError, ValueError):
            yield Check(name, "FAIL", "Browser directory uses an unsafe or inaccessible path.", fixes)
            continue
        low = names[-1] if names else {ACL_NAMES[-1].casefold(), ACL_SIDS[-1].casefold()}
        known_higher = {rf"mandatory label\{level} mandatory level"
                        for level in ("medium", "medium plus", "high", "system", "protected process")}
        known_higher.update(f"s-1-16-{value}" for value in (8192, 8448, 12288, 16384, 20480))
        if entries and any(principal in low for principal, _ in entries):
            if name == "playwright_default":
                fixes += (r'icacls "$env:LOCALAPPDATA\ms-playwright" /setintegritylevel "(OI)(CI)M"',)
            yield Check(name, "FAIL", f"Low Mandatory Level detected on {path}.", fixes)
        elif entries and any(rights.intersection({"NW", "NR", "NX"}) and principal not in known_higher
                             for principal, rights in entries):
            yield Check(name, "FAIL", f"Unverified explicit mandatory integrity label on {path}.", fixes)
        elif entries is None:
            yield Check(name, "WARN", f"Browser directory or its integrity level is unverified at {path}.", fixes)
        else:
            yield Check(name, "PASS", f"No Low Mandatory Level on {path}.")


def read_mapping(path):
    with no_links(path).open(encoding="utf-8-sig") as stream:
        text = stream.read(1024 * 1024 + 1)
    if len(text) > 1024 * 1024:
        raise ValueError("configuration is too large")
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("expected an object")
    return value


def acl_checks(targets, repo, env, names):
    temp = [absolute(value) for key in ("TEMP", "TMP", "TMPDIR") if (value := env.get(key))]
    if windows := env.get("SystemRoot"):
        temp.append(absolute(Path(windows) / "Temp"))
    if public := env.get("PUBLIC"):
        temp.append(absolute(public))
    for label, path in targets.items():
        fix = (ACL_FIX, 'icacls "<candidate-directory>"',
               "python tools/preflight_host_check.py --fleet-config <file> --runtime-dir <dir>")
        if path is None:
            yield Check(label, "WARN", "Candidate directory is unspecified.", fix)
            continue
        try:
            no_links(path)
            if (not path.is_absolute() or path.drive.startswith("\\\\") or path == Path(path.anchor)
                    or any(path.is_relative_to(base) for base in (repo, *temp))
                    or any((parent / ".git").exists() for parent in (path, *path.parents))):
                yield Check(label, "FAIL", "Directory is inside a repository, public location or unsafe volume root.", fix)
                continue
            entries = acl_entries(path) if path.is_dir() else None
        except (OSError, ValueError):
            yield Check(label, "FAIL", "Directory uses a link, reparse point or inaccessible path.", fix)
            continue
        broad = set().union(*(names or [{sid.casefold(), name.casefold()}
                                        for sid, name in zip(ACL_SIDS, ACL_NAMES)])[:3])
        broad.add("authenticated users")
        grants = {principal for principal, rights in entries or () if principal in broad
                  and "DENY" not in rights
                  and rights.intersection({"F", "M", "RX", "R", "W", "GR", "GW", "GA",
                                           "RD", "WD", "AD", "D", "DC", "WO", "WDAC"})}
        if grants:
            yield Check(label, "FAIL", f"Broad NTFS grants detected for {', '.join(sorted(grants))}.", fix)
        elif entries is None or names is None:
            yield Check(label, "WARN", "Directory or NTFS ACL could not be verified.", fix)
        else:
            yield Check(label, "PASS", "Directory is outside repositories and public storage. ACL grants verified.")


def vbox_shares(executable, uid):
    info = output(executable, "showvminfo", uid, "--machinereadable")
    details = output(executable, "showvminfo", uid, "--details")
    if info is None or details is None:
        raise ValueError("share inspection failed")
    fields = dict((key, re.sub(r'\\(["\\])', r'\1', value)) for key, value in
                  re.findall(r'^([^=\r\n]+)="((?:\\.|[^"\\\r\n])*)"\r?$', info, re.M))
    if fields.get("UUID", "").strip("{}").lower() != uid:
        raise ValueError("VM identity could not be verified")
    access = {}
    for name, path, kind, mode, options in re.findall(
            r"^Name: '([^'\r\n]+)', Host path: '([^\r\n]+)' "
            r"\((global|machine|transient) mapping\), (readonly|writable)([^\r\n]*)", details, re.M):
        if name in access:
            raise ValueError("duplicate share name")
        mode_options = {option.strip() for option in options.split(",")}
        access[name] = (no_links(absolute(path)), kind, mode, "symlink-policy: forbidden" in mode_options)
    shares = {}
    for key, name in fields.items():
        match = re.fullmatch(r"SharedFolderName((Global|Machine|Transient)Mapping\d+)", key)
        if match:
            path = fields.get("SharedFolderPath" + match[1])
            if not path or name in shares:
                raise ValueError("share metadata could not be verified")
            shares[name] = (no_links(absolute(path)), match[2].lower())
    if shares != {name: row[:2] for name, row in access.items()}:
        raise ValueError("machine-readable and detailed share metadata differ")
    return access


def virtualbox_check(config, executable, fleet, lease, private):
    name = "virtualbox"
    executable = (str(executable) if executable else shutil.which("VBoxManage")
                  or (str(VBOX) if VBOX.is_file() else None))
    if not executable:
        return Check(name, "WARN", "VBoxManage unavailable. Pending slots: vm_1, vm_2, vm_3.", VBOX_FIX)
    listing = output(executable, "list", "vms")
    if listing is None:
        return Check(name, "WARN", "Cannot list registered VMs. Pending slots: vm_1, vm_2, vm_3.", VBOX_FIX)
    if not config:
        return Check(name, "WARN", "Fleet host configuration unspecified. Pending slots: vm_1, vm_2, vm_3.", VBOX_FIX)
    try:
        values = config["vm_uuids"]
        if set(values) != set(SLOTS):
            raise ValueError("slots")
        ids = {slot: UUID(values[slot]) for slot in SLOTS}
    except (KeyError, TypeError, ValueError, AttributeError):
        return Check(name, "FAIL", "Fleet host configuration must map the three slots to UUIDs.", VBOX_FIX)
    assigned = [uid for uid in ids.values() if uid.int]
    if len(set(assigned)) != len(assigned):
        return Check(name, "FAIL", "Multiple slots use the same VirtualBox UUID.", VBOX_FIX)
    registered = {uid.lower() for uid in re.findall(r'\{([a-fA-F0-9-]{36})\}\s*$', listing, re.M)}
    missing = [slot for slot, uid in ids.items() if not uid.int or str(uid) not in registered]
    if missing:
        return Check(name, "WARN", f"Unregistered or unassigned slots: {', '.join(missing)}.", VBOX_FIX)
    if fleet is None or lease is None or overlaps(fleet, lease):
        return Check(name, "FAIL", "Fleet root and lease share need distinct paths.", VBOX_FIX)
    previous = []
    for slot, uid in ids.items():
        try:
            shares = vbox_shares(executable, str(uid))
            required = {
                "fleet_in": (fleet / "vm_bus" / slot / "in", "machine", "readonly", True),
                "fleet_out": (fleet / "vm_bus" / slot / "out", "machine", "writable", True),
                "fleet_lease": (lease, "machine", "readonly", True),
            }
            if any(shares.get(key) != row for key, row in required.items()):
                raise ValueError("missing persistent share, wrong path/access mode, or symlink policy")
            for key, (path, _, _, forbidden) in shares.items():
                if not forbidden or any(overlaps(path, target) for target in private):
                    raise ValueError("unsafe symlink policy or overlap with private storage")
                if key in required:
                    if key == "fleet_lease":
                        continue
                elif overlaps(path, fleet) or overlaps(path, lease):
                    raise ValueError("additional share overlaps protected fleet storage")
                if any(overlaps(path, other) for other in previous):
                    raise ValueError("cross-VM shared path")
            previous.extend(row[0] for key, row in shares.items() if key != "fleet_lease")
        except (OSError, ValueError) as error:
            detail = str(error) if type(error) is ValueError else "shared folder metadata is inaccessible"
            return Check(name, "FAIL", f"{slot}: {detail}.", VBOX_FIX)
    return Check(name, "PASS", "All three slots use isolated, persistent shares with forbidden symlinks.")


def listener_check(ports):
    fixes = (
        "netstat -ano -p tcp",
        "netstat -ano -p tcpv6",
        "Set devpulse_host to 127.0.0.1 in the candidate platform.yaml.",
        "Use a loopback-only host port mapping, for example 127.0.0.1:8000:8000.",
    )
    found = set()
    for protocol in ("tcp", "tcpv6"):
        result = output("netstat.exe", "-ano", "-p", protocol)
        if result is None:
            return Check("listeners", "WARN", "TCP listener enumeration could not be verified.", fixes)
        for line in result.splitlines():
            columns = line.split()
            if len(columns) != 5 or columns[0] != "TCP":
                continue
            _, local, remote, _, _ = columns
            address, _, port = local.rpartition(":")
            # A TCP LISTEN row has no peer. Match its numeric wildcard to avoid
            # relying on the localized state label of netstat.
            if remote in ("0.0.0.0:0", "[::]:0", "*:*") and port.isdecimal() and int(port) in ports:
                found.add((int(port), address))
    exposed = sorted((port, address) for port, address in found if address != "127.0.0.1")
    if exposed:
        return Check("listeners", "FAIL",
                     "Non-loopback bindings: " + ", ".join(f"{address}:{port}" for port, address in exposed) + ".", fixes)
    if not found:
        return Check("listeners", "WARN", "No listener is active on the selected platform ports.", fixes)
    offline = sorted(set(ports) - {port for port, _ in found})
    detail = "Observed only 127.0.0.1 for active ports: " + ", ".join(map(str, sorted(port for port, _ in found))) + "."
    if offline:
        detail += " Ports without a listener: " + ", ".join(map(str, offline)) + "."
    return Check("listeners", "PASS", detail)


def template_check(repo):
    paths = {
        "platform.yaml.example": {"devpulse_enabled", "devpulse_host", "devpulse_port", "memory_db", "shipgate_enabled"},
        "tools/shipgate/shipgate.yaml.example": {"known_hosts", "remote_root", "keep_releases"},
        "docs/deployment/fleet_host.json.example": {"root", "lease_directory", "vm_uuids", "vboxmanage"},
        "docs/deployment/vm_fleet.json.example": set(SLOTS),
        "docs/deployment/d-drive-config.example.json": {"service", "d_drive_runtime"},
        "guest_agent/fleet_guard.json.example": {"account_programs", "probe_programs", "uplink_interfaces", "clash_service"},
        "guest_agent/fleet_guest.json.example": {"vm_id", "paths", "clash_secret_file", "drive_mounts"},
        "guest_agent/required_apps.json.example": set(),
    }
    invalid = []
    try:
        import yaml
    except ImportError:
        return Check("templates", "FAIL", "PyYAML is required to validate the YAML templates.", (INSTALL,))
    for relative, keys in paths.items():
        path = repo / relative
        try:
            if ".yaml." in relative:
                value = yaml.safe_load(no_links(path).read_text(encoding="utf-8"))
            else:
                with no_links(path).open(encoding="utf-8") as stream:
                    value = json.load(stream)
            if not value or (keys and (not isinstance(value, dict) or not keys <= value.keys())):
                invalid.append(relative)
        except (OSError, ValueError, yaml.YAMLError):
            invalid.append(relative)
    for relative, keys in ((".env.example", {"DEVPULSE_API_KEY", "IP_HASH_SALT", "JJH_FLEET_WEBHOOK_URL"}),
                           ("services/devpulse/.env.example", {"API_KEY", "IP_HASH_SALT"})):
        try:
            names = set(re.findall(r"^([A-Z_]+)=", no_links(repo / relative).read_text(encoding="utf-8"), re.M))
            if not keys <= names:
                invalid.append(relative)
        except (OSError, ValueError):
            invalid.append(relative)
    if invalid:
        return Check("templates", "FAIL", "Missing, invalid or incomplete: " + ", ".join(invalid) + ".",
                     tuple(f"git show HEAD:{path}" for path in invalid))
    return Check("templates", "PASS", f"{len(paths) + 2} core templates parsed with required fields.")


def environment_checks(repo):
    version = ".".join(map(str, sys.version_info[:3]))
    supported = sys.version_info >= (3, 11)
    yield Check("python", "PASS" if supported else "FAIL", f"Active Python {version}.",
                () if supported else ("py -3.11 tools/preflight_host_check.py",))
    names = ("httpx", "socksio", "certifi", "rich", "pydantic_settings", "yaml", "playwright",
             "fastapi", "uvicorn", "apscheduler", "slowapi", "PIL", "cv2", "skimage", "numpy",
             "python_multipart", "tzdata")
    missing = [module for module in names if importlib.util.find_spec(module) is None]
    if missing:
        yield Check("dependencies", "FAIL", "Missing modules: " + ", ".join(missing) + ".", (INSTALL,))
    elif output(sys.executable, "-B", "-c", "import " + ", ".join(names)) is None:
        yield Check("dependencies", "FAIL", "Core dependency imports failed.", (INSTALL,))
    else:
        yield Check("dependencies", "PASS", "Core dependency modules import successfully.")
    shipgate = output(sys.executable, "-B", "-m", "shipgate.cli", "--help")
    yield Check("shipgate", "PASS" if shipgate else "FAIL",
                "ShipGate CLI responds in this interpreter." if shipgate else "ShipGate CLI is unavailable.",
                () if shipgate else ("python -m pip install -e tools/shipgate",))
    yield template_check(repo)


def checks(args, env):
    yield from environment_checks(ROOT)
    if os.name != "nt":
        yield Check("host", "WARN", "NTFS, VirtualBox and Windows listener checks require a Windows host.",
                    ("py -3.11 tools/preflight_host_check.py",))
        return
    config = {}
    config_path = args.fleet_config or env.get("JJH_FLEET_HOST_CONFIG")
    base = ROOT
    fleet = lease = None
    if config_path:
        try:
            path = fleet_path(config_path, Path.cwd())
            base = path.parent
            config = read_mapping(path)
            if not all(isinstance(config.get(key), str) and config[key].strip()
                       for key in ("root", "lease_directory")):
                raise ValueError("required paths")
            if any(key in config and (not isinstance(config[key], str) or not config[key].strip())
                   for key in ("secrets_path", "vboxmanage")):
                raise ValueError("optional paths")
            fleet = fleet_path(config["root"], Path.cwd())
            lease = fleet_path(config["lease_directory"], Path.cwd())
        except (OSError, ValueError):
            config = {}
            fleet = lease = None
            yield Check("fleet_config", "FAIL", "Candidate fleet host config is unreadable or invalid.", VBOX_FIX)
    names = principal_names()
    yield from playwright_checks(env, names)
    configured_secrets = env.get("JJH_FLEET_SECRETS_PATH") or config.get("secrets_path")
    try:
        secrets = fleet_path(configured_secrets, base) if configured_secrets else SECRETS
    except ValueError:
        yield Check("fleet_credentials_path", "FAIL", "Candidate credential path is invalid.", (ACL_FIX,))
        secrets = None
    credentials = (absolute(args.credentials_dir, Path.cwd()) if args.credentials_dir else
                   secrets.parent if secrets is not None else None)
    runtime_arg = args.runtime_dir or env.get("JJH_RUNTIME_ROOT")
    runtime = absolute(runtime_arg, Path.cwd()) if runtime_arg else None
    targets = {"credentials_acl": credentials, "runtime_acl": runtime}
    if secrets is not None and (config or configured_secrets):
        targets["fleet_credentials_acl"] = secrets.parent
    if config:
        targets.update(fleet_config_acl=base, fleet_runtime_acl=fleet, fleet_lease_acl=lease)
    for prefix, root in (("runtime", runtime), ("fleet", fleet)):
        if root is None:
            continue
        layout = {"state": "state", "logs": "logs",
                  "screenshots": "screenshots" if prefix == "runtime" else "logs/fleet_screenshots"}
        for name, relative in layout.items():
            directory = root / relative
            try:
                if no_links(directory).exists():
                    targets[f"{prefix}_{name}_acl"] = directory
            except (OSError, ValueError):
                yield Check(f"{prefix}_{name}_acl", "FAIL",
                            "Directory uses a link, reparse point or inaccessible path.", (ACL_FIX,))
    yield from acl_checks(targets, ROOT, env, names)
    yield virtualbox_check(config, args.vboxmanage or config.get("vboxmanage"), fleet, lease,
                           [path for path in (credentials, targets.get("fleet_credentials_acl"),
                                             base if config else None, runtime) if path is not None])
    yield listener_check(args.port or (18767, 8000))


def _port(value):
    port = int(value)
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be in 1..65535")
    return port


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="Emit structured results.")
    parser.add_argument("--fleet-config", help="Candidate fleet_host.json path.")
    parser.add_argument("--credentials-dir", help="Candidate private credential directory.")
    parser.add_argument("--runtime-dir", help="Candidate platform runtime directory (or JJH_RUNTIME_ROOT).")
    parser.add_argument("--vboxmanage", help="Override the VBoxManage executable path.")
    parser.add_argument("--port", type=_port, action="append", help="TCP port to inspect, repeatable (defaults: 18767, 8000).")
    args = parser.parse_args(argv)
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        results = list(checks(args, os.environ))
    finally:
        sys.dont_write_bytecode = previous
    exit_code = max({"PASS": 0, "WARN": 1, "FAIL": 2}[row.status] for row in results)
    status = ("PASS", "WARN", "FAIL")[exit_code]
    if args.json:
        print(json.dumps({"status": status, "exit_code": exit_code,
                          "checks": [asdict(row) for row in results]}, ensure_ascii=True, indent=2))
    else:
        for row in results:
            print(f"[{row.status}] {row.name} - {row.detail}")
            for fix in row.fix:
                print(f"  {fix}")
        print(f"{status} (exit {exit_code})")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
