"""Check the platform and repair only generated workspace artifacts."""

import importlib.util
import os
import re
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

import httpx
from dotenv.parser import parse_stream

from orchestrator.config import ConfigurationError, PlatformSettings, load_config
from orchestrator.core.storage import DATABASE, git_command, local_info, managed_entries, sqlite_files, tracked_paths
from orchestrator.memory.hierarchical_store import ACTIVE, ARCHIVES, validate_memory_file
from orchestrator.state.event_store import _retry_locked

DRILL = re.compile(r"drill_[A-Za-z0-9_-]+")
INITIAL_DIRS = ("state", "logs", "history/snapshots", "history/races", "history/swarm",
                "reports", "sandbox", "memories")


def _result(check, status, message, **details):
    return {"check": check, "status": status, "message": message, **details}


def _configuration(root, settings, config_error):
    results = []
    path = root / ".env"
    try:
        with path.open(encoding="utf-8") as source:
            bad = [item.original.line for item in parse_stream(source) if item.error]
        results.append(_result("dotenv", "red" if bad else "green",
                               "Invalid .env syntax" if bad else ".env syntax is valid", lines=bad))
    except FileNotFoundError:
        results.append(_result("dotenv", "yellow", ".env is absent; process environment and defaults apply"))
    except (OSError, UnicodeError):
        results.append(_result("dotenv", "red", "Make .env readable as UTF-8"))
    try:
        if config_error:
            raise config_error
        if settings.devpulse_enabled:
            settings.require_devpulse()
    except ConfigurationError as exc:
        results.append(_result("configuration", "red", str(exc)))
    else:
        results.append(_result("configuration", "green" if (root / "platform.yaml").is_file() else "yellow",
                               "platform.yaml is valid" if (root / "platform.yaml").is_file() else
                               "platform.yaml is absent; defaults apply"))
    return results


def _environment(settings):
    packages = {"httpx", "pydantic_settings", "yaml", "rich", "certifi"}
    if settings.devpulse_enabled:
        packages.update(("fastapi", "uvicorn", "apscheduler", "slowapi", "cv2", "PIL", "skimage", "numpy", "multipart"))
    if settings.shipgate_enabled and not (settings.shipgate_isolated or settings.shipgate_executable):
        packages.update(("shipgate", "paramiko", "pathspec", "pydantic"))
    missing = sorted(name for name in packages if importlib.util.find_spec(name) is None)
    results = [
        _result("python", "green" if sys.version_info >= (3, 11) else "red", sys.version.split()[0]),
        _result("dependencies", "red" if missing else "green",
                "Install missing packages" if missing else "Core dependencies are present", missing=missing),
    ]
    if settings.shipgate_enabled and (settings.shipgate_isolated or settings.shipgate_executable):
        executable = str(settings.path("shipgate_executable")) if settings.shipgate_executable else "shipgate"
        found = shutil.which(executable) is not None
        results.append(_result("shipgate", "green" if found else "yellow",
                               "External ShipGate found" if found else "External ShipGate unavailable"))
    return results


def _chromium():
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            path = Path(playwright.chromium.executable_path)
        directory = next(parent for parent in path.parents if re.fullmatch(r"chromium-\d+", parent.name))
        shell = directory.with_name(directory.name.replace("chromium-", "chromium_headless_shell-"))
        ready = any(file.is_file() and os.access(file, os.X_OK)
                    for pattern in ("headless_shell", "chrome-headless-shell", "chrome-headless-shell.exe")
                    for file in shell.glob(f"*/{pattern}"))
    except (ImportError, OSError, RuntimeError, StopIteration):
        ready = False
    return [_result("chromium", "green" if ready else "yellow",
                    "Playwright Chromium headless executable is ready" if ready else
                    "Install Chromium with python -m playwright install chromium")]


def _database(path, deadline):
    uri = path.as_uri()
    with path.open("rb") as source:
        header = source.read(100)
    # An idle WAL-mode database can be read without opening or creating sidecars.
    wal = header[18:20] == b"\x02\x02"
    wal_files = wal and all(path.with_name(path.name + suffix).is_file() for suffix in ("-wal", "-shm"))
    immutable = wal and not wal_files
    with closing(sqlite3.connect(uri + "?mode=ro" + ("&immutable=1" if immutable else ""),
                                 uri=True, timeout=0.08)) as reader:
        reader.set_progress_handler(lambda: int(monotonic() >= deadline), 200)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM sqlite_schema").fetchone()
        if immutable:
            return "wal"
        mode = reader.execute("PRAGMA journal_mode").fetchone()[0]
        # The read transaction prevents checkpoint-on-close during the write-lock probe.
        with closing(sqlite3.connect(uri + "?mode=rw", uri=True, timeout=0.08)) as probe:
            probe.execute("BEGIN IMMEDIATE")
            probe.rollback()
        return mode


def _databases(settings, deadline):
    results = []
    for path in sqlite_files(settings):
        name = path.relative_to(settings.root).as_posix() if path.is_relative_to(settings.root) else str(path)
        if monotonic() >= deadline:
            results.append(_result("sqlite", "yellow", "SQLite check time budget reached", path=name))
            break
        try:
            mode = _database(path, deadline)
        except sqlite3.Error as exc:
            code = getattr(exc, "sqlite_errorname", "")
            warning = code.startswith(("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_READONLY", "SQLITE_INTERRUPT"))
            results.append(_result("sqlite", "yellow" if warning else "red",
                                   code or type(exc).__name__, path=name))
        except OSError as exc:
            results.append(_result("sqlite", "red", type(exc).__name__, path=name))
        else:
            results.append(_result("sqlite", "green", "SQLite readable and lock check passed",
                                   path=name, journal_mode=mode))
    return results or [_result("sqlite", "yellow", "No initialized SQLite databases")]


def _memory(root):
    base = root / "memories"
    results = []
    try:
        local_info(root, base)
        paths = set(base.glob("*.md"))
    except FileNotFoundError:
        paths = set()
    except ValueError as exc:
        return [_result("memory", "red", str(exc), path="memories")]
    for path in sorted(paths | {base / name for name in ACTIVE}):
        name = path.relative_to(root).as_posix()
        try:
            if not stat.S_ISREG(local_info(root, path).st_mode):
                raise ValueError("Expected a regular memory file")
            validate_memory_file(path)
        except FileNotFoundError:
            results.append(_result("memory", "yellow", "Memory template is missing", path=name))
        except (OSError, ValueError) as exc:
            diagnosis = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
            line = re.match(r"Line (\d+):", diagnosis)
            results.append(_result("memory", "red", diagnosis, path=name,
                                   **({"line": int(line[1])} if line else {})))
        else:
            results.append(_result("memory", "green", "Memory block syntax is valid", path=name))
    return results


def _workspace(settings):
    root = settings.root
    results = []
    git = git_command(root, "worktree", "prune", "--dry-run", "--verbose", "--expire", "now")
    if git.returncode:
        results.append(_result("worktree", "yellow", "Git worktree metadata unavailable"))
    else:
        for line in git.stderr.splitlines() + git.stdout.splitlines():
            if line.strip():
                results.append(_result("orphan_worktree", "yellow", line.strip()))
    for path in sorted((root / ".worktrees").glob("*")):
        results.append(_result("worktree_directory", "yellow", "Worktree directory is present",
                               path=path.relative_to(root).as_posix()))
    cutoff = time() - settings.drill_stale_hours * 3600
    for path in sorted((root / "sandbox").glob("drill_*")):
        try:
            info = local_info(root, path)
            if not DRILL.fullmatch(path.name) or not stat.S_ISDIR(info.st_mode):
                continue
            newest = max(info.st_mtime, max((item.st_mtime for _, item in managed_entries(root, path)), default=0))
            status = "stale" if newest < cutoff else "recent"
            results.append(_result("drill_sandbox", "yellow", f"Drill sandbox is {status}",
                                   path=path.relative_to(root).as_posix(), stale=status == "stale"))
        except (OSError, ValueError) as exc:
            results.append(_result("drill_sandbox", "yellow", str(exc), path=path.relative_to(root).as_posix()))
    return results or [_result("workspace", "green", "No orphan worktrees or drill sandboxes")]


def _connectivity(settings):
    results = []
    if settings.devpulse_enabled:
        family = socket.AF_INET6 if ":" in settings.devpulse_host else socket.AF_INET
        try:
            with socket.socket(family, socket.SOCK_STREAM) as listener:
                listener.bind((settings.devpulse_host, settings.devpulse_port))
            occupied = False
        except OSError:
            occupied = True
        results.append(_result("devpulse_port", "yellow" if occupied else "green",
                               "DevPulse bind address is unavailable" if occupied else "DevPulse bind address is free",
                               port=settings.devpulse_port, occupied=occupied))
        url = str(settings.devpulse_url or settings.local_url).rstrip("/")
        try:
            reply = httpx.get(url + "/api/status", timeout=0.4, trust_env=False)
            reply.raise_for_status()
            online = isinstance(reply.json().get("state"), str)
        except (httpx.HTTPError, ValueError, AttributeError):
            online = False
        results.append(_result("devpulse_status", "green" if online else "yellow",
                               "DevPulse /api/status is reachable" if online else "DevPulse /api/status is unavailable"))
    else:
        results.append(_result("devpulse_status", "green", "DevPulse is disabled"))
    for key, value in (("notification", settings.webhook_url), ("visual_notification", settings.visual_review_webhook),
                       ("memory_notification", settings.memory_review_webhook)):
        results.append(_result(key, "green" if value else "yellow",
                               "Optional notification URL is configured" if value else "Optional notification is unset"))
    return results


def _repair(settings, checks):
    root = settings.root
    fixed, errors = [], []
    for name in INITIAL_DIRS:
        try:
            current = root
            for part in Path(name).parts:
                current /= part
                try:
                    current.mkdir()
                except FileExistsError:
                    if not stat.S_ISDIR(local_info(root, current).st_mode):
                        raise ValueError("Expected a directory") from None
                else:
                    fixed.append(current.relative_to(root).as_posix())
        except (OSError, ValueError) as exc:
            errors.append(_result("repair", "red", type(exc).__name__, path=name))
    for name in (*ACTIVE, *ARCHIVES):
        path = root / "memories" / name
        try:
            local_info(root, path.parent)
            with path.open("x", encoding="utf-8"):
                fixed.append(path.relative_to(root).as_posix())
        except FileExistsError:
            continue
        except (OSError, ValueError) as exc:
            errors.append(_result("repair", "red", type(exc).__name__, path=path.relative_to(root).as_posix()))
    try:
        if any(check["check"] == "orphan_worktree" for check in checks):
            result = git_command(root, "worktree", "prune", "--expire", "now")
            if result.returncode == 0:
                fixed.append("git worktree prune")
            else:
                errors.append(_result("repair", "red", "Git could not prune orphan worktree metadata"))
        tracked = tracked_paths(root, "sandbox")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        errors.append(_result("repair", "yellow", type(exc).__name__))
        return fixed, errors
    for check in checks:
        if not check.get("stale"):
            continue
        path = root / check["path"]
        try:
            members = list(managed_entries(root, path))
            cutoff = time() - settings.drill_stale_hours * 3600
            if local_info(root, path).st_mtime >= cutoff or any(info.st_mtime >= cutoff for _, info in members):
                continue
            if any(item.is_relative_to(path) for item in tracked) or any(
                    DATABASE.search(item.name) or stat.S_ISREG(info.st_mode) and info.st_nlink > 1
                    for item, info in members):
                errors.append(_result("repair", "yellow", "Preserved sandbox containing protected files",
                                      path=check["path"]))
                continue
            local_info(root, path)
            quarantine = root / "sandbox" / ".doctor-quarantine"
            quarantine.mkdir(exist_ok=True)
            local_info(root, quarantine)
            destination = quarantine / f"{path.name}-{uuid4().hex}"
            _retry_locked(path.rename, destination)
            fixed.append(f"{check['path']} → {destination.relative_to(root).as_posix()}")
        except (OSError, ValueError) as exc:
            errors.append(_result("repair", "yellow", type(exc).__name__, path=check["path"]))
    return fixed, errors


def diagnose(root, *, fix=False):
    root = Path(root).resolve()
    deadline = monotonic() + 2.6
    config_error = None
    try:
        settings = load_config(root)
    except ConfigurationError as exc:
        config_error = exc
        settings = PlatformSettings.model_construct(root=root, devpulse_enabled=False)
    checks = _configuration(root, settings, config_error)
    fixed = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        jobs = [(label, pool.submit(function, *args)) for label, function, args in (
            ("environment", _environment, (settings,)), ("chromium", _chromium, ()),
            ("sqlite", _databases, (settings, deadline)), ("workspace", _workspace, (settings,)),
            ("memory", _memory, (root,)), ("connectivity", _connectivity, (settings,)),
        )]
        for label, job in jobs:
            try:
                checks.extend(job.result())
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                checks.append(_result(label, "yellow", type(exc).__name__))
    if fix and config_error is None:
        fixed, repair_checks = _repair(settings, checks)
        checks.extend(repair_checks)
    status = "red" if any(check["status"] == "red" for check in checks) else (
        "yellow" if any(check["status"] == "yellow" for check in checks) else "green")
    return {"status": status, "checks": checks, "fixed": fixed}
