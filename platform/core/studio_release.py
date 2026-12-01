"""Stage, verify, and switch immutable Studio bundles on the host data drive with full backend fingerprint binding."""

from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from threading import RLock
from uuid import uuid4

from .quota_router import checked_quota_path
from .service import APIError
from .studio_storage import RECORD_ID, atomic_document, canonical, now, read_plain, studio_root


ASSET = re.compile(r"assets/[A-Za-z0-9_-][A-Za-z0-9_.-]{0,180}\.(?:js|css|woff2|png|webp|svg)")
INDEX_LINK = re.compile(rb'((?:src|href)=")\./(assets/[A-Za-z0-9_.-]+)"')
BACKEND_COMMIT_RE = re.compile(r"[A-Za-z0-9._-]{4,64}")
ASSET_LIMIT = 12 * 1024 * 1024
MANIFEST_LIMIT = 64 * 1024
STUDIO_BACKEND_API_VERSION = 2
MIME_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
              ".woff2": "font/woff2", ".svg": "image/svg+xml", ".png": "image/png", ".webp": "image/webp"}
STUDIO_CSP = ("default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; "
              "form-action 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'")


def _git_short_head(repo_root: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short=12", "HEAD"],
            capture_output=True, text=True, timeout=3, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode == 0 and BACKEND_COMMIT_RE.fullmatch(res.stdout.strip()):
            return res.stdout.strip()
    except OSError:
        pass
    return ""


_BACKEND_SOURCE_ROOTS = ("core", "orchestrator", "worker", "tools", "guest_agent", "services")
_EXCLUDED_DIR_NAMES = frozenset({
    "__pycache__", ".pytest_cache", ".git", ".venv", "venv",
    "node_modules", "tests", "test", "tmp", "temp", "dist", "build",
})


def _collect_backend_source_files(root: Path) -> list[Path]:
    """Deterministically collect ALL backend runtime source files across the repo tree."""
    collected: dict[str, Path] = {}
    for dir_name in _BACKEND_SOURCE_ROOTS:
        base = root / dir_name
        if not base.is_dir():
            continue
        for cur_root, dirs, files in os.walk(base, followlinks=False):
            dirs[:] = sorted(
                d for d in dirs
                if not d.startswith(".") and d.casefold() not in _EXCLUDED_DIR_NAMES
            )
            cur_path = Path(cur_root)
            for fname in sorted(files):
                if not fname.endswith((".py", ".sql")):
                    continue
                fpath = cur_path / fname
                try:
                    rel = fpath.relative_to(root).as_posix()
                except ValueError:
                    continue
                collected[rel] = fpath
    # Include root-level launchers & VBS entry scripts (e.g. jjh_bg_service.vbs, jjh_open_app.vbs)
    if root.is_dir():
        for entry in sorted(root.iterdir()):
            if entry.is_file() and entry.suffix.lower() in (".vbs", ".py", ".sql") and not entry.name.startswith("."):
                try:
                    rel = entry.relative_to(root).as_posix()
                except ValueError:
                    continue
                collected[rel] = entry
    return [collected[k] for k in sorted(collected)]


def backend_build_id(*, repo_root: Path | None = None) -> str:
    """Compute deterministic full-tree backend build identity across core/, orchestrator/, worker/, tools/, and root *.vbs."""
    core_dir = (repo_root / "core") if repo_root is not None else Path(__file__).resolve().parent
    root = repo_root if repo_root is not None else core_dir.parent
    commit = _git_short_head(root)

    tracked_files = _collect_backend_source_files(root)

    hasher = sha256()
    for path in tracked_files:
        rel_label = path.relative_to(root).as_posix()
        data = path.read_bytes()
        hasher.update(rel_label.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(str(len(data)).encode("ascii"))
        hasher.update(b"\x00")
        hasher.update(data)
        hasher.update(b"\n")

    fp = hasher.hexdigest()[:16]
    tag = f"{commit}-{fp}" if commit else f"fp-{fp}"
    return tag[:64]


def _bound_release_id(files: dict[str, str], backend_api: int, backend_commit: str) -> str:
    identity = {
        "files": files,
        "backend_api": int(backend_api),
        "backend_commit": str(backend_commit),
    }
    return sha256(canonical(identity)).hexdigest()[:32]


class Releases:
    def __init__(self, root, *, backend_api: int = STUDIO_BACKEND_API_VERSION, backend_commit: str | None = None):
        self.root = studio_root(root)
        self.directory = self.root / "releases"
        self.pointer = self.root / "current.json"
        self.backend_api = int(backend_api)
        self.backend_commit = backend_commit if backend_commit is not None else backend_build_id()
        if not isinstance(self.backend_commit, str) or not BACKEND_COMMIT_RE.fullmatch(self.backend_commit):
            raise ValueError("Invalid Studio backend_commit")
        self.lock = RLock()

    def _switch_lock(self):
        # The operator CLI and the live API can switch the same pointer.
        if os.name == "nt":
            from tools.start_console import startup_lock
            return startup_lock(r"Local\ExamplePlatform-Studio-Release", timeout_ms=5000)
        return nullcontext()

    def _manifest(self, release):
        if not isinstance(release, str) or not RECORD_ID.fullmatch(release):
            raise ValueError("Invalid Studio release identifier")
        folder = self.directory / release
        doc = json.loads(read_plain(folder / "manifest.json", MANIFEST_LIMIT))
        files = doc["files"]
        allowed_keys = {"files", "created_at", "backend_api", "backend_commit"}
        if (not {"files", "created_at"} <= set(doc) or not set(doc) <= allowed_keys
                or not isinstance(files, dict)
                or not 2 <= len(files) <= 160 or "index.html" not in files
                or not isinstance(doc["created_at"], str) or len(doc["created_at"]) > 32
                or any((name != "index.html" and not ASSET.fullmatch(name)) or not isinstance(digest, str)
                       or not re.fullmatch(r"[a-f0-9]{64}", digest) for name, digest in files.items())):
            raise ValueError("Invalid Studio release manifest")
        if "backend_api" in doc:
            if type(doc["backend_api"]) is not int or doc["backend_api"] < 1:
                raise ValueError("Invalid Studio backend_api")
        if "backend_commit" in doc:
            if not isinstance(doc["backend_commit"], str) or not BACKEND_COMMIT_RE.fullmatch(doc["backend_commit"]):
                raise ValueError("Invalid Studio backend_commit")

        # Validate release ID against full backend-bound identity (with read-only recognition of legacy files-only IDs)
        files_only_id = sha256(canonical(files)).hexdigest()[:32]
        bound_id = (
            _bound_release_id(files, doc.get("backend_api", 1), doc["backend_commit"])
            if "backend_commit" in doc
            else None
        )
        if release != bound_id and release != files_only_id:
            raise ValueError("Invalid Studio release manifest")
        return folder, doc

    @staticmethod
    def _file(folder, name, digest):
        data = read_plain(folder / name, ASSET_LIMIT if name != "index.html" else MANIFEST_LIMIT)
        if sha256(data).hexdigest() != digest:
            raise ValueError("Studio release checksum mismatch")
        return data

    @staticmethod
    def _index_links(index, files):
        links = INDEX_LINK.findall(index)
        if not links or not any(name.endswith(b".js") for _, name in links):
            raise ValueError("Missing Studio entry script")
        if any(name.decode("ascii") not in files for _, name in links):
            raise ValueError("Studio index references a missing asset")

    def _current(self):
        try:
            data = json.loads(read_plain(self.pointer, 4096))
        except FileNotFoundError:
            return {"release": None, "previous": None, "activated_at": None}
        if (set(data) != {"release", "previous", "activated_at"}
                or not isinstance(data["release"], str) or not RECORD_ID.fullmatch(data["release"])
                or (data["previous"] is not None and (
                    not isinstance(data["previous"], str) or not RECORD_ID.fullmatch(data["previous"])))
                or not isinstance(data["activated_at"], str)):
            raise ValueError("Invalid Studio release pointer")
        return data

    def is_compatible(self, doc) -> bool:
        """Strictly require matching backend_api AND complete backend_commit fingerprint."""
        return (
            doc.get("backend_api", 1) == self.backend_api
            and doc.get("backend_commit", "") == self.backend_commit
        )

    def check_compatible(self, doc):
        if not self.is_compatible(doc):
            raise APIError(409, "STUDIO_BACKEND_INCOMPATIBLE")

    def verify(self, release, *, require_compatible: bool = False):
        folder, doc = self._manifest(release)
        files = doc["files"]
        index = self._file(folder, "index.html", files["index.html"])
        self._index_links(index, files)
        for name in files.keys() - {"index.html"}:
            self._file(folder, name, files[name])
        if require_compatible:
            self.check_compatible(doc)
        return doc

    def stage(self, source):
        source = checked_quota_path(source)
        asset_dir = checked_quota_path(source / "assets")
        names = ["index.html", *sorted("assets/" + path.name for path in asset_dir.iterdir())]
        if not 2 <= len(names) <= 160 or any(not ASSET.fullmatch(name) for name in names[1:]):
            raise ValueError("Unexpected Studio build output")
        bundle = {name: read_plain(source / name, ASSET_LIMIT if name != "index.html" else MANIFEST_LIMIT)
                  for name in names}
        if sum(map(len, bundle.values())) > 48 * 1024 * 1024:
            raise ValueError("Studio build exceeds 48 MiB")
        files = {name: sha256(data).hexdigest() for name, data in bundle.items()}
        self._index_links(bundle["index.html"], files)

        # Bind release identity strictly to (files, backend_api, backend_commit) — never reuse stale manifests!
        release = _bound_release_id(files, self.backend_api, self.backend_commit)
        with self.lock, self._switch_lock():
            target = checked_quota_path(self.directory / release)
            if target.exists():
                existing_doc = self.verify(release)
                self.check_compatible(existing_doc)
                # Refresh manifest timestamp atomically only if identical files & backend identity already verified;
                # forbid silently returning a mismatched/legacy manifest!
                if existing_doc.get("files") != files:
                    raise APIError(409, "STUDIO_BACKEND_INCOMPATIBLE")
                return release
            candidate = checked_quota_path(self.directory / (".staging-" + uuid4().hex))
            candidate.mkdir(parents=True)
            try:
                (candidate / "assets").mkdir()
                for name, data in bundle.items():
                    with (candidate / name).open("xb") as file:
                        file.write(data)
                        file.flush()
                        os.fsync(file.fileno())
                manifest = {
                    "created_at": now(),
                    "files": files,
                    "backend_api": self.backend_api,
                    "backend_commit": self.backend_commit,
                }
                atomic_document(candidate / "manifest.json", manifest, MANIFEST_LIMIT)
                candidate.rename(target)
            finally:
                if candidate.exists():
                    checked_quota_path(candidate)
                    for name in [*names, "manifest.json"]:
                        checked_quota_path(candidate / name).unlink(missing_ok=True)
                    checked_quota_path(candidate / "assets").rmdir()
                    candidate.rmdir()
            return release

    def status(self):
        current = self._current()
        items = []
        directory = checked_quota_path(self.directory)
        if directory.is_dir():
            for folder in directory.iterdir():
                if not RECORD_ID.fullmatch(folder.name):
                    continue
                try:
                    _, doc = self._manifest(folder.name)
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    continue
                items.append({
                    "id": folder.name,
                    "created_at": doc["created_at"],
                    "backend_api": doc.get("backend_api", 1),
                    "backend_commit": doc.get("backend_commit", ""),
                    "compatible": self.is_compatible(doc),
                })
        return {
            **current,
            "backend_api": self.backend_api,
            "backend_commit": self.backend_commit,
            "items": sorted(items, key=lambda item: item["created_at"], reverse=True),
        }

    def activate(self, release, *, expected=None, fenced=False):
        with self.lock, self._switch_lock():
            current = self._current()
            if fenced and current["release"] != expected:
                raise APIError(409, "STUDIO_RELEASE_CHANGED")
            doc = self.verify(release)
            self.check_compatible(doc)
            if current["release"] == release:
                return current
            pointer = {"release": release, "previous": current["release"], "activated_at": now()}
            atomic_document(self.pointer, pointer, 4096)
            return pointer

    def index(self):
        active = self._current()["release"]
        if active is None:
            raise APIError(503, "STUDIO_RELEASE_MISSING")
        folder, doc = self._manifest(active)
        self.check_compatible(doc)
        index = self._file(folder, "index.html", doc["files"]["index.html"])
        self._index_links(index, doc["files"])
        prefix = ("/studio-assets/" + active + "/").encode()
        index = INDEX_LINK.sub(lambda match: match[1] + prefix + match[2] + b'"', index)
        return 200, (index, "text/html; charset=utf-8", (
            ("Content-Security-Policy", STUDIO_CSP), ("Referrer-Policy", "no-referrer"),
        ))

    def asset(self, path):
        release, _, name = path.partition("/")
        if not RECORD_ID.fullmatch(release) or not ASSET.fullmatch(name):
            raise APIError(404, "NOT_FOUND")
        try:
            folder, doc = self._manifest(release)
            self.check_compatible(doc)
            digest = doc["files"].get(name)
            if not digest:
                raise APIError(404, "NOT_FOUND")
            data = self._file(folder, name, digest)
        except FileNotFoundError:
            raise APIError(404, "NOT_FOUND") from None
        return 200, (data, MIME_TYPES[Path(name).suffix])
