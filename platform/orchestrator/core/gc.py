"""Roll over run artifacts using explicit, local storage paths."""

import re
import stat
from time import time

from orchestrator.core.storage import DATABASE, local_info, tracked_paths
from orchestrator.state.event_store import _retry_locked

RUN_DIRECTORIES = ("history/snapshots", "history/races", "history/swarm")
REPORT_IMAGE = re.compile(r"(?:battle[-_]report|chaos[-_]drill)[\w.-]*\.png", re.IGNORECASE)


def _children(root, path):
    if not stat.S_ISDIR(local_info(root, path).st_mode):
        raise ValueError(f"Expected a directory at {path.relative_to(root).as_posix()}")
    for child in path.iterdir():
        try:
            info = local_info(root, child)
        except (FileNotFoundError, ValueError):
            continue
        if stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode):
            yield child, info


def _remove(root, path, before, tracked, report, dry_run):
    try:
        info = local_info(root, path)
        if (info.st_ino, info.st_dev, info.st_mtime_ns) != (before.st_ino, before.st_dev, before.st_mtime_ns):
            return False
        if path in tracked or DATABASE.search(path.name) or info.st_nlink > 1 and stat.S_ISREG(info.st_mode):
            return False
        if stat.S_ISDIR(info.st_mode):
            if (path / ".approval").exists():
                return False
            children = list(_children(root, path))
            # Preserve locks and artifacts for any run containing a resume database.
            if any(DATABASE.search(child.name) for child, _ in children):
                return False
            removed = [_remove(root, child, child_info, tracked, report, dry_run)
                       for child, child_info in children]
            if not all(removed) or len(children) != len(list(path.iterdir())) and dry_run:
                return False
            if not dry_run:
                local_info(root, path)
                if any(path.iterdir()):
                    return False
                _retry_locked(path.rmdir)
            return True
        if not stat.S_ISREG(info.st_mode):
            return False
        with path.open("rb") as source:
            if source.read(16) == b"SQLite format 3\0":
                return False
        local_info(root, path)
        if not dry_run:
            _retry_locked(path.unlink)
        report["released_bytes"] += info.st_size
        report["files"].append(path.relative_to(root).as_posix())
        return True
    except FileNotFoundError:
        return False
    except (OSError, ValueError) as exc:
        report["errors"].append({"path": path.relative_to(root).as_posix(), "error": type(exc).__name__})
        return False


def collect(settings, *, dry_run=False):
    root = settings.root
    tracked = tracked_paths(root, *RUN_DIRECTORIES, "reports")
    kept_runs = settings.keep_runs
    report = {"dry_run": dry_run, "keep_runs": kept_runs, "released_bytes": 0,
              "files": [], "runs": [], "protected": [], "errors": []}
    cutoff = time() - settings.report_stale_hours * 3600
    for name in (*RUN_DIRECTORIES, "reports"):
        try:
            entries = sorted(_children(root, root / name),
                             key=lambda item: (item[1].st_mtime_ns, item[0].name), reverse=True)
            if name == "reports":
                candidates = [(path, info) for path, info in entries if
                              stat.S_ISREG(info.st_mode) and REPORT_IMAGE.fullmatch(path.name)
                              and info.st_mtime < cutoff]
            else:
                candidates = []
                runs = []
                for path, info in entries:
                    if path in tracked or DATABASE.search(path.name):
                        report["protected"].append(path.relative_to(root).as_posix())
                    else:
                        runs.append((path, info))
                candidates = runs[kept_runs:]
            for path, info in candidates:
                relative = path.relative_to(root).as_posix()
                removed = _remove(root, path, info, tracked, report, dry_run)
                if removed:
                    if name != "reports":
                        report["runs"].append(relative)
                else:
                    report["protected"].append(relative)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            report["errors"].append({"path": name, "error": str(exc)})
    report["released_mb"] = round(report["released_bytes"] / 2**20, 3)
    return report
