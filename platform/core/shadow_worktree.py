"""Multi-file shadow worktrees, sandbox validation, and asynchronous NTFS retirement."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import stat
import subprocess
import sys
from threading import Condition, Lock, Thread
from time import monotonic, perf_counter, sleep
from uuid import uuid4

from .quota_router import checked_quota_path
from .service import APIError
from .studio_shadow import _git
from .studio_storage import canonical, read_plain
from .studio_surgery import semantic_edit
from .win32_shadow import acl, appcontainer, run_contained


_PACKAGES = ("pytest", "_pytest", "pluggy", "iniconfig", "packaging", "pygments", "colorama", "py")
_RUNTIME_LOCK = Lock()
_REQUIRED_RUNTIME = ".ready"
_ALL_PACKAGES = "*S-1-15-2-1:(OI)(CI)(RX)"
_VALIDATOR = r"""
import ast, json, os, pathlib, sys
work, temp, request = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), json.loads(sys.argv[3])
for variable in ('TMP', 'TEMP', 'TMPDIR'):
    os.environ[variable] = str(temp)
sys.path.insert(0, str(work))
if request['kind'] == 'ast':
    paths = [p for p in request['paths'] if (work / p).is_file()]
    for path in paths:
        ast.parse((work / path).read_text(encoding='utf-8'))
    result = {'collected': paths, 'passed': len(paths), 'failed': 0, 'skipped': 0}
    code = 0
else:
    path = sys.path.pop(0)
    import pytest
    sys.path.insert(0, path)

    class Receipt:
        def __init__(self):
            self.collected = []
            self.results = {}
        def pytest_collection_finish(self, session):
            self.collected = [item.nodeid for item in session.items]
        def pytest_runtest_logreport(self, report):
            outcome = report.outcome
            if report.when == 'call' or outcome in ('failed', 'skipped'):
                previous = self.results.get(report.nodeid)
                self.results[report.nodeid] = previous if previous == 'failed' else outcome

    receipt = Receipt()
    code = int(pytest.main(['-q', '--capture=sys', '--basetemp', str(temp / 'pt'),
                            '--log-file', str(temp / 'p.log'),
                            '-c', str(temp / 'p.ini'), '-o', 'cache_dir=' + str(temp / 'pc'),
                            '--rootdir', str(work), '--confcutdir', str(work),
                            *request['paths']], plugins=[receipt]))
    result = {'collected': receipt.collected}
    result.update({outcome: list(receipt.results.values()).count(outcome) for outcome in ('passed', 'failed', 'skipped')})
(temp / 'receipt.json').write_text(json.dumps(result), encoding='utf-8')
raise SystemExit(code)
"""


class Graveyard:
    def __init__(self, root):
        self.root = checked_quota_path(root)
        self.grave = checked_quota_path(self.root / ".graveyard")
        self._pending = Queue()
        self._condition = Condition()
        self._worker = None
        self._count = 0
        self._gate = Lock()
        self.retries = 0

    def retire(self, branch):
        branch = checked_quota_path(branch)
        if branch.parent != self.root or not branch.name.startswith(".branch-"):
            raise ValueError("Invalid shadow retirement destination")
        with self._gate:
            self.grave.mkdir(parents=True, exist_ok=True)
            if self._worker is None:
                for old in self.grave.iterdir():
                    if old.name.startswith(".branch-"):
                        self._enqueue(old, old)
                self._worker = Thread(target=self._clean, name="studio-shadow-graveyard", daemon=True)
                self._worker.start()
        tomb = self.grave / branch.name
        try:
            os.replace(branch, tomb)
            self._enqueue(tomb, tomb)
        except PermissionError:
            self._enqueue(branch, tomb)

    def _enqueue(self, source, tomb):
        with self._condition:
            self._count += 1
        self._pending.put((source, tomb, .01, monotonic()))

    def _clean(self):
        delayed = []
        while True:
            try:
                item = self._pending.get(timeout=.01 if delayed else None)
                if item is None:
                    return
                delayed.append(item)
            except Empty:
                pass
            later = []
            for source, tomb, delay, ready in delayed:
                if ready > monotonic():
                    later.append((source, tomb, delay, ready))
                    continue
                try:
                    if source != tomb:
                        os.replace(source, tomb)
                        source = tomb
                    shutil.rmtree(tomb)
                except FileNotFoundError:
                    pass
                except OSError:
                    self.retries += 1
                    later.append((source, tomb, min(delay * 2, 1.), monotonic() + delay))
                    continue
                with self._condition:
                    self._count -= 1
                    self._condition.notify_all()
            delayed = later

    def drain(self, timeout=10):
        with self._condition:
            return self._condition.wait_for(lambda: self._count == 0, timeout=timeout)

    def close(self):
        if self.drain() and self._worker:
            self._pending.put(None)
            self._worker.join()
            self._worker = None


def _trusted_runtime(root):
    """Cache a minimal verification runtime once, then junction it into each branch."""
    specs = [importlib.util.find_spec(package) for package in _PACKAGES]
    if any(spec is None or not spec.origin for spec in specs[:6]):
        raise APIError(503, "STUDIO_SHADOW_PYTEST_UNAVAILABLE")
    base = Path(sys.base_prefix)
    binary = base / "python.exe"
    identity = [sha256(_VALIDATOR.encode()).hexdigest(), str(base), str(binary.stat().st_mtime_ns), sys.version,
                *(f"{spec.origin}:{Path(spec.origin).stat().st_mtime_ns}" for spec in specs if spec)]
    key = sha256(canonical(identity)).hexdigest()[:24]
    cache = checked_quota_path(root / ".dependencies" / key)
    with _RUNTIME_LOCK:
        if (cache / _REQUIRED_RUNTIME).is_file():
            return cache
        cache.mkdir(parents=True, exist_ok=True)
        for pattern in ("python.exe", "python*.dll", "vcruntime*.dll"):
            for file in base.glob(pattern):
                shutil.copy2(file, cache / file.name)
        shutil.copytree(base / "DLLs", cache / "DLLs", dirs_exist_ok=True)
        shutil.copytree(base / "Lib", cache / "Lib", dirs_exist_ok=True, ignore=shutil.ignore_patterns(
            "site-packages", "__pycache__", "test", "tests", "ensurepip", "idlelib", "tkinter",
        ))
        packages = cache / "packages"
        packages.mkdir(exist_ok=True)
        for name, spec in zip(_PACKAGES, specs):
            if spec and spec.submodule_search_locations:
                shutil.copytree(Path(spec.origin).parent, packages / name, dirs_exist_ok=True,
                                ignore=shutil.ignore_patterns("__pycache__", "tests"))
            elif spec:
                shutil.copy2(spec.origin, packages / Path(spec.origin).name)
        (cache / "verify.py").write_text(_VALIDATOR, encoding="utf-8")
        acl(cache, _ALL_PACKAGES)
        (cache / _REQUIRED_RUNTIME).touch()
    return cache


@dataclass(frozen=True)
class DetachedSnapshot:
    """Frozen, bounded private seed for detached linked worktrees.

    Each worktree has its own HEAD, index and writable source files. Only the
    Git object store and the immutable validation runtime are shared.
    """

    seed: Path
    head: str
    index: bytes
    files: tuple

    @classmethod
    def freeze(cls, seed):
        seed = checked_quota_path(seed)
        head = _git(seed, "rev-parse", "--verify", "HEAD^{commit}").strip()
        paths = _git(seed, "ls-files", "-z").strip("\0").split("\0")
        files = tuple((path, read_plain(checked_quota_path(seed / path), 96 * 1024)) for path in paths if path)
        return cls(seed, head, read_plain(seed / ".git/index", 256 * 1024), files)

    def checkout(self, work):
        # Standard gitrepository-layout for a detached linked worktree. Git reads
        # these same files for worktree list, diff, commit and bundle operations.
        work.mkdir()
        metadata = self.seed / ".git/worktrees" / work.parent.name
        metadata.mkdir(parents=True)
        (metadata / "HEAD").write_bytes((self.head + "\n").encode("ascii"))
        (metadata / "index").write_bytes(self.index)
        (metadata / "commondir").write_bytes(b"../..\n")
        (metadata / "gitdir").write_bytes((str(work / ".git") + "\n").encode("utf-8"))
        (work / ".git").write_bytes(("gitdir: " + metadata.as_posix() + "\n").encode("utf-8"))
        for relative, content in self.files:
            file = work / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)


class ShadowWorktree:
    def __init__(self, root, graveyard):
        self.root, self.graveyard = checked_quota_path(root), graveyard
        self.dependency = None

    def prepare(self):
        self.dependency = _trusted_runtime(self.root)

    @contextmanager
    def branch(self, seed, *, sandbox=True):
        snapshot = seed if isinstance(seed, DetachedSnapshot) else DetachedSnapshot.freeze(seed)
        started = perf_counter()
        area = self.root / (".branch-" + uuid4().hex[:12])
        area.mkdir(parents=True)
        try:
            work, temp = area / "w", area / "t"
            temp.mkdir()
            if sandbox:
                import _winapi
                dependency = self.dependency or _trusted_runtime(self.root)
                _winapi.CreateJunction(str(dependency), str(area / "d"))
            snapshot.checkout(work)
            yield area, work, temp, (perf_counter() - started) * 1000
        finally:
            self.graveyard.retire(area)

    @contextmanager
    def validation(self, area, work, temp):
        with appcontainer() as (sid, name):
            acl(area, f"*{name}:(RX)")
            acl(work, f"*{name}:(OI)(CI)(RX)")
            acl(temp, f"*{name}:(OI)(CI)(M)")
            acl(temp, "(OI)(CI)L", low=True)
            yield sid

    def verify(self, area, work, temp, check, *, sid):
        run = temp / uuid4().hex[:8]
        run.mkdir()
        (run / "p.ini").write_text("[pytest]\n", encoding="utf-8")
        deps = area / "d"
        system = os.environ.get("SystemRoot", r"${WINDIR}")
        env = {"SystemRoot": system, "WINDIR": system, "PATH": system + "\\System32",
               "TMP": str(run), "TEMP": str(run), "TMPDIR": str(run),
               "PYTEST_CACHE_DIR": str(run / "pc"), "PYTHONPYCACHEPREFIX": str(run / "pyc"),
               "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "PYTHONIOENCODING": "utf-8",
               "LOCALAPPDATA": os.environ["LOCALAPPDATA"],
               "PYTHONPATH": str(deps / "packages"), "USERPROFILE": str(run), "HOME": str(run)}
        # Explicitly bootstrap trusted dependencies because -I ignores PYTHONPATH.
        bootstrap = ("import sys;sys.path.insert(0,sys.argv.pop(1));"
                     "p=sys.argv.pop(1);exec(compile(open(p,'rb').read(),p,'exec'))")
        result = run_contained(
            [deps / "python.exe", "-I", "-S", "-B", "-X", "utf8", "-c", bootstrap,
             deps / "packages", deps / "verify.py", work, run, canonical(check).decode()],
            work, env, sid, run / "stdout.log", timeout=30,
        )
        try:
            data = json.loads(read_plain(run / "receipt.json", 64 * 1024))
            names = data["collected"]
            if (result["timed_out"] or result["returncode"] not in (0, 1) or not isinstance(names, list)
                    or not names or not all(isinstance(name, str) for name in names)
                    or len(set(names)) != len(names)
                    or any(type(data[key]) is not int or data[key] < 0 for key in ("passed", "failed", "skipped"))
                    or data["passed"] + data["failed"] + data["skipped"] != len(names)
                    or (result["returncode"] == 0) != (data["failed"] == 0)):
                raise ValueError
        except (OSError, KeyError, ValueError, TypeError):
            raise APIError(409, "STUDIO_SHADOW_VALIDATION_FAILED") from None
        return {"runner": "studio_appcontainer_" + check["kind"], "command": [check["kind"], *check["paths"]],
                "executed": len(names), "passed": data["passed"], "failed": data["failed"],
                "skipped": data["skipped"], "exit_code": result["returncode"], "duration_ms": result["duration_ms"],
                "job_object_used": result["job_object_used"],
                "suite_sha256": sha256(canonical([check, names])).hexdigest(),
                "log_text": f"{data['passed']}/{len(names)} isolated checks passed"}


def apply_changes(work, proposal, permitted):
    """Apply an indexed Unified Diff or validated, ordered AST TextEdits in the private tree."""
    if set(proposal) == {"patch"}:
        patch = proposal["patch"]
        if not isinstance(patch, str) or not 1 <= len(patch.encode()) <= 96 * 1024 or "\0" in patch:
            raise APIError(400, "STUDIO_SHADOW_PATCH_INVALID")
        temp_patch = work.parent / "candidate.patch"
        temp_patch.write_bytes(patch.encode())
        _git(work, "update-index", "-q", "--refresh")
        _git(work, "apply", "--index", "--whitespace=error-all", str(temp_patch))
    elif set(proposal) == {"edits"}:
        edits = proposal["edits"]
        if not isinstance(edits, list) or not 1 <= len(edits) <= 32:
            raise APIError(400, "STUDIO_SHADOW_PATCH_INVALID")
        changed = set()
        for item in edits:
            if (not isinstance(item, dict) or set(item) != {"path", "old", "new"}
                    or not all(isinstance(value, str) for value in item.values())
                    or not 0 < len(item["old"]) <= 8000 or not 0 < len(item["new"]) <= 8000):
                raise APIError(400, "STUDIO_SHADOW_PATCH_INVALID")
            path = item["path"]
            if path not in permitted or not path.endswith(".py"):
                raise APIError(403, "STUDIO_SHADOW_PATH_DENIED")
            file = checked_quota_path(work / path)
            source = read_plain(file, 96 * 1024).decode()
            semantic_edit(source, item["old"], item["new"])
            file.write_bytes(source.replace(item["old"], item["new"], 1).encode())
            changed.add(path)
        _git(work, "add", "--", *sorted(changed))
    else:
        raise APIError(400, "STUDIO_SHADOW_PATCH_INVALID")

    _git(work, "diff", "--cached", "--check")
    names = _git(work, "diff", "--cached", "--name-only", "--no-renames", "-z").rstrip("\0").split("\0")
    if not names or not all(path in permitted for path in names):
        raise APIError(403, "STUDIO_SHADOW_PATH_DENIED")
    artifacts = {}
    for path in names:
        file = checked_quota_path(work / path)
        if file.exists():
            info = file.lstat()
            if not stat.S_ISREG(info.st_mode) or file.is_symlink() or info.st_nlink != 1:
                raise APIError(403, "STUDIO_SHADOW_PATH_DENIED")
            artifacts[path] = read_plain(file, 96 * 1024).decode()
        else:
            artifacts[path] = None
    return artifacts, _git(work, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--no-renames")
