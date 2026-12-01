"""Inspect managed paths without following symlinks or Windows junctions."""

import os
import re
import stat
import subprocess
from pathlib import Path


DATABASE = re.compile(r"\.(?:db|sqlite|sqlite3)(?:$|[-.])", re.IGNORECASE)


def local_info(root, path):
    relative = path.relative_to(root)
    current = root
    info = root.lstat()
    device = info.st_dev
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Managed root cannot be a linked path")
    for part in relative.parts:
        current /= part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"Linked path {current.relative_to(root).as_posix()}")
        if info.st_dev != device:
            raise ValueError(f"Mounted path {current.relative_to(root).as_posix()}")
    return info


def managed_entries(root, root_dir):
    """Yield regular files and directories under a managed directory."""
    try:
        if not stat.S_ISDIR(local_info(root, root_dir).st_mode):
            return
    except FileNotFoundError:
        return
    for directory, folders, files in os.walk(root_dir):
        base = Path(directory)
        for name in sorted(folders + files):
            path = base / name
            try:
                info = local_info(root, path)
            except (FileNotFoundError, ValueError):
                if name in folders:
                    folders.remove(name)
                continue
            if stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
                yield path, info


def git_command(root, *args, timeout=0.8):
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", "-C", str(root), "-c", "core.fsmonitor=false", *args], env=env,
        capture_output=True, encoding="utf-8", errors="replace", timeout=timeout,
    )


def tracked_paths(root, *directories):
    result = git_command(root, "ls-files", "-z", "--", *directories)
    if result.returncode:
        if "not a git repository" in result.stderr.lower():
            return set()
        raise ValueError("Git index is unavailable")
    return {root / path for path in result.stdout.split("\0") if path}


def sqlite_files(settings):
    root = settings.root
    result = set()
    for directory in (root / "state", settings.path("devpulse_data")):
        base = root if directory.is_relative_to(root) else directory.resolve()
        for path, info in managed_entries(base, directory):
            if stat.S_ISREG(info.st_mode) and path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                result.add(path)
    explicit = (settings.path("memory_db"), root / ".git" / "m7-chaos-topology.db")
    for path in explicit:
        if path.is_file() and path.resolve() == path:
            result.add(path)
    return sorted(result)
