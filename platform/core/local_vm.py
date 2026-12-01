"""Manage a credential-free local VM inventory and serialize host actions."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time as midnight, timedelta
import json
import os
from pathlib import Path, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import subprocess
from threading import Lock
from time import monotonic, sleep, time
from uuid import uuid4
from urllib.parse import urlsplit

from .ai_ecosystem import _dpapi
from .ai_workbench import AIWorkbench
from .codex_dual_open import CodexDualOpen, VM_NAME as CODEX_VM_NAME, VM_UUID as CODEX_VM_UUID
from .dual_track import (
    PROFILE_KEY, asset_note, display_label, find_conflicts, format_proxy_address, label,
    legacy_proxy_note, native_profiles, parse_proxy_address, proxy_binding, proxy_endpoint, proxy_expiry, require_available,
    save_native_profile,
)
from .proxy_ping import INVALID_ADDRESS, ProxyPing, parse_probe_address, ping_result
from .service import APIError
from .vm_guest_setup import prepare_guest, send_guest_config
from .vmware_manager import VmwareManager, ZONES
from .vm_handoff import (
    CACHE_NAMES, CACHE_VAULT, HandoffRun, SECRET_VALUE, UUID, quarantine_caches, read_note, snapshots_from_output,
    write_note,
)


VBOX = r"${PROGRAM_FILES}\Oracle\VirtualBox\VBoxManage.exe"
CLONE = r"${VM_ROOT}\Scripts\clone-account-vm.ps1"
WORKSPACE_SHARE_ROOT = Path(r"${WORKSPACE_ROOT}")
VM_TOOLS_ROOT = Path(r"${VM_TOOLS_ROOT}")
ACCOUNT = re.compile(r"acc[0-9]{1,12}")
VM_NAME = re.compile(r"VM-acc[0-9]{1,12}")
TIMEZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")
VBOX_ROW = re.compile(r'^"((?:[^"\\]|\\.)+)"\s+\{[0-9A-Fa-f-]+\}$')
SYSTEM_FOLDERS = {"users", "windows", "program files", "program files (x86)",
                  "programdata", "$recycle.bin", "system volume information"}
DEFAULT_MEMORY_MB = 6 * 1024
BASE_SOFTWARE = ["Clash TUN", "Git / Node"]
SOFTWARE_NAME = re.compile(r"[\w .()+/#-]{1,48}")
CORE_SOFTWARE = {"antigravity", "codex", "cursor"}
HANDOFF_COOLDOWNS = {"none", "2h", "3h", "5h", "tomorrow"}
SNAPSHOT_NAME = re.compile(r"\w[\w .()\-]{0,63}")


def _run(argv, timeout):
    if os.name != "nt":
        raise APIError(503, "VM_WINDOWS_REQUIRED")
    if "-File" in argv and CLONE in argv and not Path(CLONE).is_file():
        raise APIError(503, "VM_CLONE_SCRIPT_MISSING")
    try:
        return subprocess.run(
            argv, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", check=True, timeout=timeout,
        ).stdout
    except FileNotFoundError:
        raise APIError(503, "VM_HOST_TOOL_MISSING") from None
    except subprocess.TimeoutExpired:
        raise APIError(504, "VM_COMMAND_TIMEOUT") from None
    except subprocess.CalledProcessError as exc:
        message = (exc.stderr or "").upper()
        if "VBOX_E_INVALID_SESSION_STATE" in message or "VBOX_E_OBJECT_IN_USE" in message:
            raise APIError(409, "VM_HOST_LOCKED") from None
        if "VERR_DISK_FULL" in message:
            raise APIError(507, "VM_HOST_DISK_FULL") from None
        raise APIError(502, "VM_COMMAND_FAILED") from None
    except OSError:
        raise APIError(502, "VM_COMMAND_FAILED") from None


def _vm_names(output):
    rows = [VBOX_ROW.fullmatch(line.strip()) for line in output.splitlines() if line.strip()]
    if not all(rows):
        raise APIError(502, "VM_STATUS_UNREADABLE")
    return {row[1].replace(r'\"', '"').replace(r"\\", "\\") for row in rows}


def _local_share_path(value):
    if not isinstance(value, str) or len(value) > 260:
        raise APIError(400, "VM_INVALID_SHARE_PATH")
    path = PureWindowsPath(value.strip())
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or len(path.parts) < 2 or path.parts[1].casefold() in SYSTEM_FOLDERS
            or any(part.casefold() in (".", "..", CACHE_VAULT) or part.rstrip(" .") != part
                   or any(c in part for c in ':*?"<>|') or not part.isprintable()
                   for part in path.parts[1:])):
        raise APIError(400, "VM_INVALID_SHARE_PATH")
    return Path(str(path))


def _resolve_share(value):
    path = _local_share_path(value)
    try:
        for part in (*reversed(path.parents), path):
            info = part.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise APIError(400, "VM_INVALID_SHARE_PATH")
        real = path.resolve(strict=True)
        if not real.is_dir():
            raise APIError(400, "VM_INVALID_SHARE_PATH")
        return real
    except OSError:
        raise APIError(400, "VM_INVALID_SHARE_PATH") from None


def _share_argv(name, path):
    return [VBOX, "sharedfolder", "add", name, "--name=project_work",
            "--hostpath=" + str(path), "--automount", "--auto-mount-point=Z:"]


def _tools_share_path():
    try:
        VM_TOOLS_ROOT.lstat()
    except FileNotFoundError:
        return None
    except OSError:
        raise APIError(400, "VM_TOOLS_SHARE_INVALID") from None
    try:
        return _resolve_share(str(VM_TOOLS_ROOT))
    except APIError:
        raise APIError(400, "VM_TOOLS_SHARE_INVALID") from None


class LocalVMs:
    def __init__(self, state_dir, *, vm_manager=None, safety=None):
        state = Path(state_dir)
        self._path = state / "local-vms.sqlite3"
        self.vmware = VmwareManager(vm_manager, state, safety=safety) if vm_manager else None
        self._registries = (
            ("fp-managed", state.parent / "jjh-browser-v2" / "registry.sqlite3"),
            ("fp-local", Path(r"${DATA_ROOT}\registry.sqlite3")),
        )
        self._share_roots = [state.parent / "vm-project-shares", WORKSPACE_SHARE_ROOT]
        self._share_roots.extend(Path(p) for p in os.environ.get("JJH_VM_SHARE_ROOTS", "").split(os.pathsep) if p)
        self._lock = Lock()
        self._runtime = None
        self.codex_dual = CodexDualOpen(self._start_codex_vm, self._codex_guest_property)
        self.handoff = HandoffRun()
        self._proxy_ping = ProxyPing()
        self._ai_secret_path = state.parent / "secrets" / ".ai_secrets.local.json"
        self.ai_workbench = AIWorkbench(self._ai_secret_path, self._guard_ai_secret_location,
                                        self.ai_projects, self.ai_project)

    @contextmanager
    def _access(self, *, wait=0.0):
        acquired = self._lock.acquire(timeout=wait) if wait > 0 else self._lock.acquire(blocking=False)
        if not acquired:
            raise APIError(409, "VM_OPERATION_IN_PROGRESS")
        try:
            with closing(sqlite3.connect(self._path)) as db:
                with db:
                    db.execute("""CREATE TABLE IF NOT EXISTS environments (
                        name TEXT PRIMARY KEY, proxy_note TEXT NOT NULL, timezone TEXT NOT NULL
                    )""")
                    db.execute("INSERT OR IGNORE INTO environments VALUES (?, ?, ?)", ("VM-vm-alpha", "", "UTC"))
                    if self.vmware:
                        db.executemany("INSERT OR IGNORE INTO environments VALUES (?, '', ?)", ZONES.items())
                    db.execute("""CREATE TABLE IF NOT EXISTS asset_details (
                        id TEXT PRIMARY KEY, endpoint TEXT NOT NULL, region TEXT NOT NULL,
                        purpose TEXT NOT NULL, share_path TEXT NOT NULL
                    )""")
                    db.execute("""CREATE TABLE IF NOT EXISTS vm_preferences (
                        name TEXT PRIMARY KEY, software_json TEXT NOT NULL,
                        cooldown_until INTEGER, proxy_expires_on TEXT NOT NULL
                    )""")
                yield db
        except sqlite3.Error:
            raise APIError(503, "VM_STORAGE_UNAVAILABLE") from None
        finally:
            self._lock.release()

    def _share_path(self, value):
        if value == "":
            return ""
        resolved = _resolve_share(value)
        protected_dirs = (self._path.parent.resolve(), self._ai_secret_path.parent.resolve())
        if (resolved == WORKSPACE_SHARE_ROOT.resolve()
                or any(resolved == directory or resolved in directory.parents or directory in resolved.parents
                       for directory in protected_dirs)):
            raise APIError(400, "VM_SHARE_NOT_ALLOWED")
        for root in self._share_roots:
            try:
                allowed = _resolve_share(str(root))
            except APIError:
                continue
            if allowed in resolved.parents:
                if any(part.startswith(".") for part in resolved.relative_to(allowed).parts):
                    raise APIError(400, "VM_SHARE_NOT_ALLOWED")
                return str(resolved)
        raise APIError(400, "VM_SHARE_NOT_ALLOWED")

    def _vms(self, db):
        runtime = self._runtime or {}
        items = []
        for name, note, zone, endpoint, region, purpose, share, software, cooldown, expiry in db.execute("""
            SELECT e.name, e.proxy_note, e.timezone, a.endpoint, a.region, a.purpose, a.share_path,
                   p.software_json, p.cooldown_until, p.proxy_expires_on
            FROM environments e LEFT JOIN asset_details a ON a.id = 'vm:' || e.name
            LEFT JOIN vm_preferences p ON p.name = e.name ORDER BY e.name
        """):
            old_note, old_endpoint = legacy_proxy_note(note)
            live = runtime.get(name, {})
            items.append({"id": "vm:" + name, "name": name, "track": "vm", "source": "vm",
                          "proxy_note": old_note or old_endpoint, "timezone": zone,
                          "endpoint": old_endpoint if endpoint is None else endpoint,
                          "region": region or "", "purpose": purpose or "",
                          "share_path": share or "", "mounted_path": live.get("mounted_path", ""),
                          "software": json.loads(software) if software is not None else [],
                          "cooldown_until": cooldown, "proxy_expires_on": expiry or "",
                          "status": live.get("status", "unknown"),
                          "memory_mb": live.get("memory_mb")})
        return items

    def _inventory(self, db, legacy):
        details = {row[0]: row[1:] for row in db.execute(
            "SELECT id, endpoint, region FROM asset_details WHERE id LIKE 'fp-platform:%'"
        )}
        fps, unavailable = native_profiles(self._registries)
        for item in legacy() if callable(legacy) else legacy:
            ident = "fp-platform:" + item["profile_id"]
            endpoint, region = details.get(ident, ("", ""))
            fps.append({"id": ident, "track": "fp", "source": "fp-platform",
                        "name": display_label(item["name"]) or "未命名",
                        "purpose": display_label(item["purpose"]), "endpoint": endpoint,
                        "region": region, "archived": bool(item["archived"])})
        vms = self._vms(db)
        accounts = set()
        if self._table_exists(db, "vm_account_profiles"):
            accounts = {row[0] for row in db.execute("SELECT name FROM vm_account_profiles")}
        quick = {ident: (note, address) for ident, note, address in db.execute(
            "SELECT asset_id, note, proxy_address FROM asset_quick_settings"
        )} if self._table_exists(db, "asset_quick_settings") else {}
        expiries = dict(db.execute("SELECT asset_id, proxy_expires_on FROM browser_proxy_expiries")
                        ) if self._table_exists(db, "browser_proxy_expiries") else {}
        for item in vms + fps:
            note, address = quick.get(item["id"], ("", ""))
            if item["source"] in ("fp-managed", "fp-local"):
                address = format_proxy_address(item["scheme"], item["endpoint"], item["port"])
            item["note"] = note
            item["proxy_address"] = address
            if address and not item.get("port"):
                try:
                    _, _, item["port"] = parse_proxy_address(address)
                except APIError:
                    pass
            if item["track"] == "vm" and item["name"] in accounts:
                item["has_proxy_auth"] = True
            if item["track"] == "fp":
                item["proxy_expires_on"] = expiries.get(item["id"], "")
        return vms, fps, unavailable

    @staticmethod
    def _table_exists(db, name):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    @staticmethod
    def _ensure_quick_settings(db):
        db.execute("""CREATE TABLE IF NOT EXISTS asset_quick_settings (
            asset_id TEXT PRIMARY KEY, note TEXT NOT NULL DEFAULT '',
            proxy_address TEXT NOT NULL DEFAULT ''
        )""")

    @staticmethod
    def _save_browser_expiry(db, ident, expiry):
        db.execute("""CREATE TABLE IF NOT EXISTS browser_proxy_expiries (
            asset_id TEXT PRIMARY KEY, proxy_expires_on TEXT NOT NULL
        )""")
        db.execute("""INSERT INTO browser_proxy_expiries VALUES (?, ?)
                      ON CONFLICT(asset_id) DO UPDATE SET proxy_expires_on=excluded.proxy_expires_on""",
                   (ident, expiry))

    def import_accounts(self, records):
        """Update tracked VM records and seal credentials in the same SQLite transaction."""
        with self._access(wait=5.0) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tracked = {row["name"]: row for row in self._vms(db)}
            db.execute("""CREATE TABLE IF NOT EXISTS vm_account_profiles (
                name TEXT PRIMARY KEY, vmx_path TEXT NOT NULL, account_label TEXT NOT NULL,
                credentials BLOB NOT NULL
            )""")
            self._ensure_quick_settings(db)
            for record in records:
                name = record["name"]
                current = tracked.get(name)
                if current is None:
                    raise APIError(404, "VM_NOT_FOUND")
                vmx = PureWindowsPath(record["vmx_path"])
                if not vmx.is_absolute() or vmx.name.casefold() != (name + ".vmx").casefold():
                    raise APIError(400, "VM_INVALID_CONFIG_PATH")
                secrets = {field: record[field] for field in ("gmail", "password", "recovery_email", "totp_secret", "proxy")}
                if any(not isinstance(value, str) or len(value) > 512 for value in secrets.values()):
                    raise APIError(400, "VM_INVALID_ACCOUNT_PROFILE")
                try:
                    proxy = urlsplit(secrets["proxy"])
                    if not proxy.username or not proxy.password or proxy.path or proxy.query or proxy.fragment:
                        raise ValueError
                    host = proxy_endpoint(proxy.hostname or "")
                    address = format_proxy_address(proxy.scheme, host, proxy.port)
                    if not address:
                        raise ValueError
                except ValueError:
                    raise APIError(400, "INVALID_PROXY_ADDRESS") from None
                sealed = _dpapi(json.dumps(secrets).encode("utf-8"), encrypt=True)
                db.execute("""INSERT INTO vm_account_profiles VALUES (?, ?, ?, ?)
                              ON CONFLICT(name) DO UPDATE SET vmx_path=excluded.vmx_path,
                                  account_label=excluded.account_label, credentials=excluded.credentials""",
                           (name, str(vmx), asset_note(record["account_label"]), sealed))
                self._write_details(db, "vm:" + name, host, label(record["region"], region=True),
                                    current["purpose"], current["share_path"])
                db.execute("""INSERT INTO asset_quick_settings VALUES (?, ?, ?)
                              ON CONFLICT(asset_id) DO UPDATE SET note=excluded.note,
                                  proxy_address=excluded.proxy_address""",
                           ("vm:" + name, asset_note(record["note"]), address))

    def account_profile(self, name):
        with self._access(wait=5.0) as db:
            row = None
            if self._table_exists(db, "vm_account_profiles"):
                row = db.execute("""SELECT p.vmx_path, p.account_label, p.credentials
                                    FROM vm_account_profiles p JOIN environments e ON p.name=e.name
                                    WHERE p.name=?""", (name,)).fetchone()
        if row is None:
            raise APIError(404, "VM_ACCOUNT_PROFILE_NOT_FOUND")
        try:
            credentials = json.loads(_dpapi(row[2], encrypt=False))
        except (OSError, ValueError):
            raise APIError(503, "VM_ACCOUNT_PROFILE_UNAVAILABLE") from None
        return {"vmx_path": row[0], "account_label": row[1], **credentials}

    def _proxy_presets(self, db):
        if not self._table_exists(db, "proxy_presets"):
            return []
        return [{"name": name, "address": address} for name, address in db.execute(
            "SELECT name, address FROM proxy_presets ORDER BY name COLLATE NOCASE"
        )]

    def _snapshot(self, db, legacy):
        vms, fps, unavailable = self._inventory(db, legacy)
        items = vms + fps
        conflicts = find_conflicts(items)
        for item in items:
            conflicting = conflicts.get(proxy_binding(item), ())
            item["conflict"] = bool(conflicting)
            item["conflict_names"] = sorted({other["name"] for other in conflicting
                                             if other["id"] != item["id"]})
            if item["track"] == "vm":
                checks = []
                if not item["endpoint"]:
                    checks.append("未登记代理端点")
                if item["conflict"]:
                    checks.append("代理端点重复")
                if unavailable:
                    checks.append("浏览器登记库未读全")
                if item["timezone"] in ("", "UTC", "Etc/UTC"):
                    checks.append("未设置非默认时区")
                if not item["purpose"]:
                    checks.append("未填写用途")
                item["missing_checks"] = checks
        active = [row for row in vms if row["status"] in ("running", "paused", "active_unknown")]
        return {"items": items, "vms": vms, "fps": fps, "unavailable_sources": unavailable,
                "endpoint_count": len({row["endpoint"] for row in items if row["endpoint"]}),
                "conflict_count": len(conflicts), "vm_status_sampled": self._runtime is not None,
                "active_vms": active, "estimated_memory_mb": sum(
                    row["memory_mb"] or DEFAULT_MEMORY_MB for row in active
                ),
                "share_roots": [str(root) for root in self._share_roots],
                "proxy_presets": self._proxy_presets(db)}

    def snapshot(self, legacy):
        with self._access(wait=5.0) as db:
            return self._snapshot(db, legacy)

    def ping_proxy(self, body, legacy):
        target = parse_probe_address(body.get("proxy_address")) if set(body) == {"proxy_address"} else None
        if target is None:
            return ping_result("invalid", INVALID_ADDRESS)
        with self._access() as db:
            vms, fps, _ = self._inventory(db, legacy)
            registered = {parse_probe_address(row["proxy_address"]) for row in vms + fps}
            registered.update((row["endpoint"], row["port"]) for row in fps if type(row.get("port")) is int)
            registered.update(parse_probe_address(row["address"]) for row in self._proxy_presets(db))
        if target not in registered:
            return ping_result("invalid", "请先登记这个代理地址和端口。")
        return self._proxy_ping.check(target)

    def backup_inventory(self, legacy):
        snapshot = self.snapshot(legacy)
        if snapshot["unavailable_sources"]:
            raise APIError(503, "PROXY_INVENTORY_UNAVAILABLE")

        def safe_label(value, *, region=False):
            label = display_label(value, region=region)
            return "" if SECRET_VALUE.search(label) else label

        def metadata(row):
            address = row["proxy_address"]
            safe_address = ""
            if address:
                try:
                    safe_address = format_proxy_address(*parse_proxy_address(address))
                except APIError:
                    pass
            return {"id": row["id"], "name": safe_label(row["name"]) or "未命名",
                    "source": row["source"], "purpose": safe_label(row["purpose"]),
                    "proxy_address": safe_address, "endpoint": proxy_endpoint(row["endpoint"]),
                    "region": safe_label(row["region"], region=True), "conflict": row["conflict"],
                    "proxy_expires_on": row["proxy_expires_on"]}

        return {"schema_version": 1, "exported_at": int(time()),
                "vms": [{**metadata(row), "timezone": row["timezone"],
                         "software": [value for value in row["software"] if not SECRET_VALUE.search(value)],
                         "cooldown_until": row["cooldown_until"], "share_configured": bool(row["share_path"])}
                        for row in snapshot["vms"]],
                "fingerprints": [{**metadata(row), "archived": row["archived"]} for row in snapshot["fps"]],
                "proxy_presets": [{"name": safe_label(preset["name"]),
                                   "address": format_proxy_address(*parse_proxy_address(preset["address"]))}
                                  for preset in snapshot["proxy_presets"]]}

    def save_proxy_preset(self, body):
        if set(body) != {"name", "address"}:
            raise APIError(400, "INVALID_PROXY_PRESET")
        name = label(body["name"])
        if not name or len(name) > 48:
            raise APIError(400, "INVALID_PROXY_PRESET")
        address = format_proxy_address(*parse_proxy_address(body["address"]))
        with self._access() as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS proxy_presets (
                    name TEXT PRIMARY KEY COLLATE NOCASE, address TEXT NOT NULL
                )""")
                db.execute("""INSERT INTO proxy_presets VALUES (?, ?)
                              ON CONFLICT(name) DO UPDATE SET name=excluded.name, address=excluded.address""",
                           (name, address))
            return {"proxy_presets": self._proxy_presets(db)}

    def update_asset_quick_settings(self, body, legacy, console):
        validators = {"proxy_address": parse_proxy_address, "note": asset_note, "proxy_expires_on": proxy_expiry}
        fields = body.keys() & validators.keys()
        if len(fields) != 1 or not isinstance(body.get("asset_id"), str):
            raise APIError(400, "INVALID_ASSET_SETTINGS")
        field = fields.pop()
        allowed = {"asset_id", field}
        if field == "proxy_address":
            allowed.add("force_proxy_conflict")
        if set(body) - allowed:
            raise APIError(400, "INVALID_ASSET_SETTINGS")
        ident = body["asset_id"]
        value = validators[field](body[field])
        with self._access() as db:
            vms, fps, unavailable = self._inventory(db, legacy)
            items = vms + fps
            current = next((row for row in items if row["id"] == ident), None)
            if current is None:
                raise APIError(404, "ASSET_NOT_FOUND")
            if field == "proxy_address":
                self._change_asset_proxy(db, current, value, items, unavailable, body, console)
            elif field == "proxy_expires_on":
                with db:
                    if current["track"] == "vm":
                        db.execute("""INSERT INTO vm_preferences VALUES (?, ?, ?, ?)
                                      ON CONFLICT(name) DO UPDATE SET proxy_expires_on=excluded.proxy_expires_on""",
                                   (current["name"], *self._preferences({field: value}, current, False)))
                    else:
                        self._save_browser_expiry(db, ident, value)
            else:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    self._ensure_quick_settings(db)
                    db.execute("""INSERT INTO asset_quick_settings(asset_id, note) VALUES (?, ?)
                                  ON CONFLICT(asset_id) DO UPDATE SET note=excluded.note""", (ident, value))
            return self._snapshot(db, legacy)

    def _change_asset_proxy(self, db, current, value, items, unavailable, body, console):
        source = current["source"]
        if source == "fp-local":
            raise APIError(409, "FP_LOCAL_PROXY_READ_ONLY")
        if current.get("has_proxy_auth"):
            code = "VM_AUTHENTICATED_PROXY_RETAINED" if source == "vm" else "FP_AUTHENTICATED_PROXY_RETAINED"
            raise APIError(409, code)
        scheme, endpoint, port = value
        address = format_proxy_address(*value)
        if address == current["proxy_address"]:
            return
        require_available(endpoint, current["id"], items, unavailable, body, port=port)
        if source == "fp-managed":
            if console is None:
                raise APIError(503, "BROWSER_CONSOLE_UNAVAILABLE")
            save_native_profile(console, current["profile_key"], {
                "proxy": {"scheme": scheme, "host": endpoint, "port": port, "fail_closed": True, "remote_dns": True}
            })
        else:
            with db:
                db.execute("""INSERT INTO asset_details(id, endpoint, region, purpose, share_path)
                              VALUES (?, ?, '', '', '')
                              ON CONFLICT(id) DO UPDATE SET endpoint=excluded.endpoint""",
                           (current["id"], endpoint))
                self._ensure_quick_settings(db)
                db.execute("""INSERT INTO asset_quick_settings(asset_id, proxy_address) VALUES (?, ?)
                              ON CONFLICT(asset_id) DO UPDATE SET proxy_address=excluded.proxy_address""",
                           (current["id"], address))

    def _clear_old_proxy_address(self, db, ident):
        if self._table_exists(db, "asset_quick_settings"):
            db.execute("UPDATE asset_quick_settings SET proxy_address='' WHERE asset_id=?", (ident,))

    def guard_browser_save(self, profile_id, body, legacy, save):
        """Serialize metadata writes with VM writes. The existing profile grant check stays in save."""
        with self._access() as db:
            vms, fps, unavailable = self._inventory(db, legacy)
            existing = next((row for row in fps if row["id"] == "fp-platform:" + (profile_id or "")), None)
            current = existing or {}
            endpoint = proxy_endpoint(body.get("proxy_endpoint", current.get("endpoint", "")))
            region = label(body.get("proxy_region", current.get("region", "")), region=True)
            expiry = proxy_expiry(body["proxy_expires_on"]) if "proxy_expires_on" in body else None
            if existing is None or "proxy_endpoint" in body:
                require_available(endpoint, existing["id"] if existing else None,
                                  vms + fps, unavailable, body)
            profile = save()
            with db:
                ident = "fp-platform:" + profile["profile_id"]
                self._write_details(db, ident, endpoint, region, "", "")
                if endpoint != current.get("endpoint", ""):
                    self._clear_old_proxy_address(db, ident)
                if expiry is not None:
                    self._save_browser_expiry(db, ident, expiry)
        return profile

    def save_managed_profile(self, body, legacy, console):
        with self._access() as db:
            vms, fps, unavailable = self._inventory(db, legacy)
            key = body.get("profile_key", "")
            if not isinstance(key, str) or (key and not PROFILE_KEY.fullmatch(key)):
                raise APIError(400, "INVALID_PROFILE_ID")
            existing = next((row for row in fps if row["id"] == "fp-managed:" + key), None)
            if key and existing is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            current = existing or {}
            expiry = proxy_expiry(body["proxy_expires_on"]) if "proxy_expires_on" in body else None
            name = label(body.get("name", current.get("name", "")))
            if not name or len(name) > 60:
                raise APIError(400, "INVALID_PROFILE_NAME")
            purpose = label(body.get("purpose", current.get("purpose", "")))
            endpoint = proxy_endpoint(body.get("proxy_endpoint", current.get("endpoint", "")))
            port = body.get("proxy_port", current.get("port") or 1080)
            if type(port) is not int or not 1 <= port <= 65535:
                raise APIError(400, "INVALID_PROXY_ENDPOINT")
            changed = endpoint != current.get("endpoint", "") or (
                bool(endpoint) and port != current.get("port")
            )
            if changed and current.get("has_proxy_auth"):
                raise APIError(409, "FP_AUTHENTICATED_PROXY_RETAINED")
            if changed or "proxy_endpoint" in body:
                require_available(endpoint, current.get("id"), vms + fps, unavailable, body, port=port)
            payload = {"name": name, "group_name": purpose or "default"}
            if not key:
                payload["profile_id"] = uuid4().hex
            if changed:
                payload["proxy"] = {
                    "scheme": (current.get("scheme") or "socks5") if endpoint else "direct",
                    "host": endpoint, "port": port if endpoint else 0,
                    "fail_closed": True, "remote_dns": True,
                }
            save_native_profile(console, key, payload)
            if expiry is not None:
                with db:
                    self._save_browser_expiry(db, "fp-managed:" + (key or payload["profile_id"]), expiry)
            return self._snapshot(db, legacy)

    @staticmethod
    def _write_details(db, ident, endpoint, region, purpose, share):
        db.execute("INSERT OR REPLACE INTO asset_details VALUES (?, ?, ?, ?, ?)",
                   (ident, endpoint, region, purpose, share))

    @staticmethod
    def _machine_details(name):
        output = _run([VBOX, "showvminfo", name, "--machinereadable"], 12)
        return {key.strip('"'): value.strip('"') for key, value in (
            line.split("=", 1) for line in output.splitlines() if "=" in line
        )}

    def _sample(self, registered, tracked, *, parallel=False):
        self._runtime = None
        active = _vm_names(_run([VBOX, "list", "runningvms"], 15))
        info = {}
        names = sorted(registered.intersection(tracked) | active.intersection(tracked))

        def read_details(name):
            try:
                return self._machine_details(name)
            except APIError:
                return {}

        if parallel and len(names) > 1:
            with ThreadPoolExecutor(max_workers=2) as pool:
                details = dict(zip(names, pool.map(read_details, names)))
        else:
            details = {name: read_details(name) for name in names}
        for name in sorted(active | registered.intersection(tracked)):
            vm = {"status": "active_unknown" if name in active else "unknown",
                  "memory_mb": None, "mounted_path": ""}
            if details.get(name):
                values = details[name]
                state = values.get("VMState")
                vm["powered_off"] = state == "poweroff"
                if state in ("paused", "teleporting-paused"):
                    vm["status"] = "paused"
                    active.add(name)
                elif state == "running":
                    vm["status"] = "running"
                    active.add(name)
                elif state in ("poweroff", "saved", "aborted", "aborted-saved") and name not in active:
                    vm["status"] = "stopped"
                memory = values.get("memory", "")
                if memory.isdecimal():
                    vm["memory_mb"] = int(memory)
                for key, value in values.items():
                    match = re.fullmatch(r"SharedFolderName(Machine|Transient)Mapping([0-9]+)", key)
                    if match and value == "project_work":
                        path_key = "SharedFolderPath" + match[1] + "Mapping" + match[2]
                        vm["mounted_path"] = values.get(path_key, "")
                        break
            info[name] = vm
        self._runtime = info
        return active

    def _confirm_parallel(self, active, target, body):
        others = sorted(active - {target})
        if others and (body.get("allow_parallel") is not True or body.get("confirmed_vms") != others):
            raise APIError(409, "VM_PARALLEL_CONFIRM", {"running": others})

    def _vm_settings(self, body, old):
        if "proxy_note" in body:
            if not isinstance(body["proxy_note"], str) or len(body["proxy_note"]) > 160:
                raise APIError(400, "VM_INVALID_PROXY_NOTE")
            note, inferred_host = legacy_proxy_note(body["proxy_note"])
            if body["proxy_note"] and not note and not inferred_host:
                raise APIError(400, "VM_INVALID_PROXY_NOTE")
        else:
            note, inferred_host = legacy_proxy_note(old.get("proxy_note", ""))
        endpoint = (proxy_endpoint(body["proxy_endpoint"]) if "proxy_endpoint" in body
                    else inferred_host if "proxy_note" in body else old.get("endpoint", inferred_host))
        region = label(body.get("proxy_region", old.get("region", "")), region=True)
        purpose = label(body.get("purpose", old.get("purpose", "")))
        zone = body.get("timezone", old.get("timezone", "UTC"))
        if not isinstance(zone, str) or len(zone) > 80 or not TIMEZONE.fullmatch(zone):
            raise APIError(400, "VM_INVALID_TIMEZONE")
        share = self._share_path(body["share_path"]) if "share_path" in body else old.get("share_path", "")
        return note or inferred_host, endpoint, region, purpose, zone, share

    @staticmethod
    def _preferences(body, previous, creating):
        software = body.get("software", previous.get("software", BASE_SOFTWARE if creating else []))
        if not isinstance(software, list) or len(software) > 24:
            raise APIError(400, "VM_INVALID_SOFTWARE")
        unique = {}
        for tool in software:
            if not isinstance(tool, str) or not SOFTWARE_NAME.fullmatch(tool.strip()):
                raise APIError(400, "VM_INVALID_SOFTWARE")
            unique.setdefault(tool.strip().casefold(), tool.strip())
        cooldown = body.get("cooldown_until", previous.get("cooldown_until"))
        if cooldown is not None and (type(cooldown) is not int or not 0 < cooldown <= 253402300799):
            raise APIError(400, "VM_INVALID_COOLDOWN")
        expiry = proxy_expiry(body.get("proxy_expires_on", previous.get("proxy_expires_on", "")))
        return json.dumps(list(unique.values()), ensure_ascii=False), cooldown, expiry

    def _save_vm(self, db, action, body, legacy, old):
        if action == "create":
            account = body.get("account_id")
            if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
                raise APIError(400, "VM_INVALID_ACCOUNT")
            name = "VM-" + account
            if name in old:
                raise APIError(409, "VM_ALREADY_LISTED")
        else:
            name = self._tracked_name(body, old)
        previous = old.get(name, {})
        note, endpoint, region, purpose, zone, share = self._vm_settings(body, previous)
        preferences = self._preferences(body, previous, action == "create")
        system = Path(os.environ.get("SystemRoot", r"${WINDIR}"))
        powershell = system / "System32/WindowsPowerShell/v1.0/powershell.exe"
        guest = None
        if action == "create" and body.get("provision_guest") is True:
            guest = prepare_guest(body, zone, VM_TOOLS_ROOT, powershell)
            if guest[2]:
                endpoint = guest[2]
        if "proxy_endpoint" in body or endpoint != previous.get("endpoint", ""):
            vms, fps, unavailable = self._inventory(db, legacy)
            current = next((row for row in vms if row["name"] == name), {})
            if current.get("has_proxy_auth") and endpoint != previous.get("endpoint", ""):
                raise APIError(409, "VM_AUTHENTICATED_PROXY_RETAINED")
            require_available(endpoint, "vm:" + name, vms + fps, unavailable, body, port=current.get("port"))

        if action == "create":
            tools_share = _tools_share_path()
            registered = _vm_names(_run([VBOX, "list", "vms"], 15))
            if name in registered:
                raise APIError(409, "VM_ALREADY_REGISTERED")
            self._confirm_parallel(self._sample(registered, set(old)), name, body)
            command = [str(powershell), "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
                       "Bypass", "-File", CLONE, "-AccountId", account]
            if guest:
                command.extend(("-SnapshotName", guest[0]))
            _run(command, 240)
        with db:
            db.execute("""INSERT INTO environments VALUES (?, ?, ?)
                          ON CONFLICT(name) DO UPDATE SET proxy_note=excluded.proxy_note, timezone=excluded.timezone""",
                       (name, note, zone))
            self._write_details(db, "vm:" + name, endpoint, region, purpose, share)
            if endpoint != previous.get("endpoint", ""):
                self._clear_old_proxy_address(db, "vm:" + name)
            db.execute("""INSERT INTO vm_preferences VALUES (?, ?, ?, ?)
                          ON CONFLICT(name) DO UPDATE SET software_json=excluded.software_json,
                          cooldown_until=excluded.cooldown_until, proxy_expires_on=excluded.proxy_expires_on""",
                       (name, *preferences))
        if action == "create":
            self._runtime = None
            try:
                _run([VBOX, "modifyvm", name, f"--memory={DEFAULT_MEMORY_MB}", "--cpus=4", "--vram=128",
                      "--accelerate-3d=off", "--clipboard-mode=bidirectional", "--drag-and-drop=bidirectional"], 25)
                if share:
                    _run(_share_argv(name, self._share_path(share)), 25)
                if tools_share is not None:
                    if _tools_share_path() != tools_share:
                        raise APIError(409, "VM_TOOLS_SHARE_INVALID")
                    _run([VBOX, "sharedfolder", "add", name, "--name=vm_tools", "--hostpath=" + str(tools_share),
                          "--readonly", "--automount", "--auto-mount-point=Y:"], 25)
                self._confirm_parallel(self._sample(registered | {name}, set(old) | {name}), name, body)
                _run([VBOX, "startvm", name, "--type", "gui"], 35)
                if guest:
                    send_guest_config(_run, VBOX, name, guest[1])
            except APIError as error:
                raise APIError(error.status, "VM_CLONED_FOLLOWUP_REQUIRED",
                               {"name": name, "reason": error.code}) from None
            self._refresh_after_write(registered | {name}, set(old) | {name})

    @staticmethod
    def _tracked_name(body, records, key="name"):
        name = body.get(key)
        if not isinstance(name, str) or not VM_NAME.fullmatch(name):
            raise APIError(400, "VM_INVALID_NAME")
        if name not in records:
            raise APIError(404, "VM_NOT_FOUND")
        return name

    def execute(self, action, body, legacy=()):
        with self._access(wait=5.0 if action == "list" else 0.0) as db:
            old = {row["name"]: row for row in self._vms(db)}
            if self.vmware and action in ("list", "refresh", "start", "shutdown"):
                if action in ("start", "shutdown"):
                    self.vmware.invoke("start" if action == "start" else "stop", self.vmware.name(body))
                sampled = self.vmware.status()
                self._runtime = {
                    row["name"]: {"status": "stopped" if row["state"] == "off" else "running"}
                    for row in sampled["vms"]
                }
                result = self._snapshot(db, legacy)
                result["vms"] = [row for row in result["vms"] if row["name"] in ZONES]
                return {**result, "items": result["vms"], "vm_manager": sampled}
            if action in ("create", "settings"):
                self._save_vm(db, action, body, legacy, old)
            elif action == "share-preview":
                account = body.get("account_id")
                if not isinstance(account, str) or not ACCOUNT.fullmatch(account):
                    raise APIError(400, "VM_INVALID_ACCOUNT")
                share = self._share_path(body.get("share_path", ""))
                result = {"command": subprocess.list2cmdline(_share_argv("VM-" + account, share)) if share else ""}
                if body.get("provision_guest") is True:
                    result["guest_setup"] = True
                return result
            elif action in ("refresh", "start", "handoff", "shutdown"):
                self._runtime_action(action, body, old)
            elif action != "list":
                raise APIError(404, "NOT_FOUND")
            result = self._snapshot(db, legacy)
            return {**result, "items": result["vms"]}

    def _project(self, row):
        return Path(self._share_path(row["share_path"])) if row["share_path"] else None

    def ai_projects(self):
        with self._access(wait=5.0) as db:
            projects = []
            for row in self._vms(db):
                try:
                    project = self._project(row)
                except APIError:
                    continue
                if project is not None:
                    label = display_label(row["purpose"]) or display_label(project.name) or row["name"]
                    projects.append({"vm_name": row["name"], "label": label})
            return projects

    @contextmanager
    def ai_project(self, name):
        with self._access(wait=5.0) as db:
            rows = {row["name"]: row for row in self._vms(db)}
            project = self._project(rows[self._tracked_name({"name": name}, rows)])
            if project is None:
                raise APIError(409, "VM_HANDOFF_PROJECT_REQUIRED")
            yield project

    def _guard_ai_secret_location(self):
        """The runtime secret file and anything shared with a guest must be disjoint."""
        try:
            secret = self._ai_secret_path.resolve()
            if secret.drive.casefold() == "z:":
                raise APIError(409, "AI_SECRETS_UNSAFE")
            with self._access(wait=5.0) as db:
                roots = [*self._share_roots]
                roots.extend(Path(path) for row in self._vms(db)
                             for path in (row["share_path"], row["mounted_path"]) if path)
                for root in roots:
                    root = root.resolve()
                    if root == secret or root in secret.parents or secret.parent in root.parents:
                        raise APIError(409, "AI_SECRETS_UNSAFE")
        except (OSError, RuntimeError):
            raise APIError(409, "AI_SECRETS_UNSAFE") from None

    def handoff_note(self, body, *, save=False):
        expected = {"name", "revision", "content"} if save else {"name"}
        if body.keys() != expected:
            raise APIError(400, "VM_HANDOFF_NOTE_INVALID")
        with self._access() as db:
            rows = {row["name"]: row for row in self._vms(db)}
            project = self._project(rows[self._tracked_name(body, rows)])
            return write_note(project, body["revision"], body["content"]) if save else read_note(project)

    def _active_fleet(self, db):
        registered = _vm_names(_run([VBOX, "list", "vms"], 15))
        tracked = {row["name"] for row in self._vms(db)}
        return registered, tracked, self._sample(registered, tracked)

    def _handoff_options(self, fleet, source):
        tools = {tool.casefold() for tool in source["software"]} & CORE_SOFTWARE
        options = []
        today = date.today().isoformat()
        for row in fleet:
            if (row["name"] == source["name"] or row["status"] != "stopped"
                    or not self._runtime[row["name"]].get("powered_off") or row["missing_checks"]
                    or (row["cooldown_until"] or 0) > time()
                    or (row["proxy_expires_on"] and row["proxy_expires_on"] < today)):
                continue
            matched = [tool for tool in row["software"] if tool.casefold() in tools]
            mounted = source["mounted_path"]
            same_project = bool(mounted and row["mounted_path"]) and Path(mounted) == Path(row["mounted_path"])
            options.append({"name": row["name"], "matched_software": matched, "same_project": same_project})
        return sorted(options, key=lambda item: (not item["matched_software"], not item["same_project"], item["name"]))

    def _handoff_source(self, db, body, legacy):
        registered, tracked, active = self._active_fleet(db)
        name = self._tracked_name(body, tracked)
        view = self._snapshot(db, legacy)
        source = next(row for row in view["vms"] if row["name"] == name)
        if name not in registered or active != {name} or source["status"] != "running":
            raise APIError(409, "VM_HANDOFF_RECHECK")
        return source, self._handoff_options(view["vms"], source)

    def handoff_plan(self, body, legacy):
        with self._access() as db:
            source, options = self._handoff_source(db, body, legacy)
            recommended = next((item["name"] for item in options if item["matched_software"]), "")
            try:
                project = self._project(source)
                note = read_note(project)
                note_error = ""
            except APIError as error:
                project, note, note_error = None, read_note(None), error.code
            cleanup_available = (project is not None and bool(source["mounted_path"])
                                 and project == Path(source["mounted_path"]))
            return {"name": source["name"], "options": options, "recommended": recommended,
                    "cleanup_available": cleanup_available, "note": note, "note_error": note_error}

    def start_handoff(self, body, legacy):
        if (body.keys() != {"name", "next_name", "cooldown", "clean_cache", "confirmed"}
                or not isinstance(body["name"], str) or not VM_NAME.fullmatch(body["name"])
                or not isinstance(body["next_name"], str)
                or (body["next_name"] and not VM_NAME.fullmatch(body["next_name"]))
                or body["next_name"] == body["name"]
                or not isinstance(body["cooldown"], str) or body["cooldown"] not in HANDOFF_COOLDOWNS
                or type(body["clean_cache"]) is not bool or body["confirmed"] is not True):
            raise APIError(400, "VM_HANDOFF_REQUEST_INVALID")
        # Resolve project grants here. The background operation receives a fixed inventory.
        browser_rows = legacy() if callable(legacy) else legacy
        return self.handoff.start(body, lambda request, update: self._run_handoff(request, update, browser_rows))

    @staticmethod
    def _check_cache_not_tracked(project):
        git = shutil.which("git")
        if not git:
            raise APIError(409, "VM_CACHE_TRACKING_UNKNOWN")
        try:
            code = _run([git, "--no-optional-locks", "-c", "core.fsmonitor=false",
                         "-C", str(project), "ls-files", "-z", "--", *CACHE_NAMES], 6)
        except APIError:
            raise APIError(409, "VM_CACHE_TRACKING_UNKNOWN") from None
        if code:
            raise APIError(409, "VM_CACHE_TRACKED")

    def _clean_handoff_cache(self, db, source):
        project = self._project(source)
        mounted = source["mounted_path"]
        if project is None or not mounted or Path(self._share_path(mounted)) != project:
            raise APIError(409, "VM_CACHE_MOUNT_MISMATCH")
        shares = []
        for row in self._vms(db):
            for path in (row["share_path"], row["mounted_path"]):
                if path and Path(path).is_absolute():
                    shares.append(Path(path))
        quarantine_caches(project, shares, self._check_cache_not_tracked)

    @staticmethod
    def _set_handoff_cooldown(db, row, choice):
        deadline = (int(datetime.combine(date.today() + timedelta(days=1), midnight()).timestamp())
                    if choice == "tomorrow" else int(time()) + int(choice[0]) * 3600)
        with db:
            db.execute("""INSERT INTO vm_preferences VALUES (?, ?, ?, ?)
                          ON CONFLICT(name) DO UPDATE SET cooldown_until=excluded.cooldown_until""",
                       (row["name"], *LocalVMs._preferences({"cooldown_until": deadline}, row, False)))

    def _vm_identity(self, name):
        values = self._machine_details(name)
        identity = values.get("UUID", "").strip("{}").lower()
        if not UUID.fullmatch(identity):
            raise APIError(502, "VM_STATUS_UNREADABLE")
        return identity, values.get("VMState")

    def _run_handoff(self, body, update, legacy):
        with self._access() as db:
            source, options = self._handoff_source(db, body, legacy)
            name, target = source["name"], body["next_name"]
            if target and target not in {item["name"] for item in options}:
                raise APIError(409, "VM_HANDOFF_TARGET_INELIGIBLE")
            source_id, state = self._vm_identity(name)
            if state != "running":
                raise APIError(409, "VM_HANDOFF_RECHECK")
            target_id = None
            if target:
                target_id, state = self._vm_identity(target)
                if state != "poweroff":
                    raise APIError(409, "VM_HANDOFF_TARGET_INELIGIBLE")

            update("cache", "running" if body["clean_cache"] else "skipped")
            if body["clean_cache"]:
                self._clean_handoff_cache(db, source)
                update("cache", "done")
            update("cooldown", "running" if body["cooldown"] != "none" else "skipped")
            if body["cooldown"] != "none":
                self._set_handoff_cooldown(db, source, body["cooldown"])
                update("cooldown", "done")

            update("shutdown", "running")
            if (_vm_names(_run([VBOX, "list", "runningvms"], 15)) != {name}
                    or self._vm_identity(name) != (source_id, "running")):
                raise APIError(409, "VM_HANDOFF_RECHECK")
            self._runtime = None
            _run([VBOX, "controlvm", source_id, "acpipowerbutton"], 20)
            deadline = monotonic() + 45
            while self._vm_identity(source_id)[1] != "poweroff":
                if monotonic() >= deadline:
                    raise APIError(409, "VM_HANDOFF_WAITING")
                sleep(0.7)
            update("shutdown", "done")

            update("start", "running" if target else "skipped")
            if not target:
                try:
                    self._active_fleet(db)
                except APIError:
                    self._runtime = None
                return
            registered, tracked, active = self._active_fleet(db)
            options = self._handoff_options(self._snapshot(db, legacy)["vms"], source)
            if (active or self._vm_identity(name) != (source_id, "poweroff")
                    or target not in {item["name"] for item in options}
                    or self._vm_identity(target) != (target_id, "poweroff")):
                raise APIError(409, "VM_HANDOFF_TARGET_INELIGIBLE")
            self._runtime = None
            _run([VBOX, "startvm", target_id, "--type", "gui"], 35)
            self._refresh_after_write(registered, tracked)
            if (self._runtime or {}).get(target, {}).get("status") != "running":
                raise APIError(409, "VM_HANDOFF_START_UNCONFIRMED")
            update("start", "done")

    def vm_snapshots(self, body, action="list"):
        fields = {"list": {"name"}, "take": {"name", "snapshot_name"},
                  "restore": {"name", "snapshot_id", "confirm_vm", "confirmed"}}
        if action not in fields or body.keys() - fields[action]:
            raise APIError(400, "VM_SNAPSHOT_REQUEST_INVALID")
        with self._access() as db:
            name = self._tracked_name(body, {row["name"] for row in self._vms(db)})
            if name not in _vm_names(_run([VBOX, "list", "vms"], 15)):
                raise APIError(404, "VM_NOT_REGISTERED")
            identity, state = self._vm_identity(name)
            args = [VBOX, "snapshot", identity]
            snapshots = snapshots_from_output(_run([*args, "list", "--machinereadable"], 15))
            if action == "list":
                return {"name": name, "powered_off": state == "poweroff", "snapshots": snapshots}
            if state != "poweroff" or self._vm_identity(name) != (identity, "poweroff"):
                raise APIError(409, "VM_SNAPSHOT_REQUIRES_POWEROFF")
            if action == "take":
                label = body.get("snapshot_name", "Clean-Ready")
                if not isinstance(label, str) or not SNAPSHOT_NAME.fullmatch(label) or label != label.strip():
                    raise APIError(400, "VM_SNAPSHOT_NAME_INVALID")
                if not any(row["name"] == label for row in snapshots):
                    _run([*args, "take", label], 120)
            elif action == "restore":
                if body.get("confirmed") is not True or body.get("confirm_vm") != name:
                    raise APIError(400, "VM_SNAPSHOT_CONFIRM_REQUIRED")
                selected = next((row for row in snapshots if row["id"] == body.get("snapshot_id")), None)
                if selected is None:
                    raise APIError(404, "VM_SNAPSHOT_NOT_FOUND")
                self._runtime = None
                _run([*args, "restore", selected["id"]], 120)
            return {"name": name, "powered_off": self._vm_identity(name)[1] == "poweroff",
                    "snapshots": snapshots_from_output(_run([*args, "list", "--machinereadable"], 15))}

    def _start_codex_vm(self):
        with self._access() as db:
            tracked = {row["name"] for row in self._vms(db)}
            self._runtime_action("start", {"name": CODEX_VM_NAME}, tracked, expected_uuid=CODEX_VM_UUID)
            if (self._runtime or {}).get(CODEX_VM_NAME, {}).get("status") != "running":
                raise APIError(409, "CODEX_VM_NOT_RUNNING")

    @staticmethod
    def _codex_guest_property(*args):
        return _run([VBOX, "guestproperty", *args], 6)

    def _runtime_action(self, action, body, old, *, expected_uuid=None):
        registered = _vm_names(_run([VBOX, "list", "vms"], 15))
        if action == "refresh":
            self._sample(registered, set(old), parallel=True)
            return
        active = self._sample(registered, set(old))
        name = self._tracked_name(body, old)
        if name not in registered:
            raise APIError(404, "VM_NOT_REGISTERED")
        if expected_uuid:
            identity = self._machine_details(name).get("UUID", "").strip("{}").lower()
            if identity != expected_uuid:
                raise APIError(409, "CODEX_VM_BINDING_CHANGED")
        if action == "shutdown":
            if name in active:
                _run([VBOX, "controlvm", name, "acpipowerbutton"], 20)
                self._refresh_after_write(registered, set(old))
            return
        if name in active:
            if action == "handoff":
                raise APIError(409, "VM_HANDOFF_TARGET_ACTIVE")
            return
        if action == "handoff":
            source = self._tracked_name(body, old, "from_name")
            if (source == name or active != {source} or body.get("cache_checked") is not True
                    or self._runtime[source]["status"] != "running"):
                raise APIError(409, "VM_HANDOFF_RECHECK")
            self._runtime = None
            _run([VBOX, "controlvm", source, "acpipowerbutton"], 20)
            deadline = monotonic() + 35
            while True:
                active = self._sample(registered, set(old))
                if not active:
                    if self._runtime[source]["status"] == "stopped":
                        break
                    raise APIError(409, "VM_HANDOFF_WAITING")
                if active != {source} or monotonic() >= deadline:
                    raise APIError(409, "VM_HANDOFF_WAITING")
                sleep(0.7)
        else:
            self._confirm_parallel(active, name, body)
        self._runtime = None
        _run([VBOX, "startvm", expected_uuid or name, "--type", "gui"], 35)
        self._refresh_after_write(registered, set(old))

    def _refresh_after_write(self, registered, tracked):
        # Preserve the success of a host operation if the follow-up read is unavailable.
        try:
            self._sample(registered, tracked)
        except APIError:
            self._runtime = None
