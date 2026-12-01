"""Project handoff files and progress for serialized VM transitions."""
from hashlib import sha256
import os
import re
import stat
from threading import Lock, Thread
from time import monotonic, time
from uuid import uuid4

from .dual_track import NOTE_CREDENTIAL
from .service import APIError


HANDOFF_MAX_BYTES = 16 * 1024
CACHE_NAMES = (".gemini", ".antigravity")
CACHE_VAULT = ".jjh-vm-cache-quarantine"
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
STEPS = ("cache", "cooldown", "shutdown", "start")
SECRET_VALUE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,})")


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _plain(info, directory):
    is_type = stat.S_ISDIR if directory else stat.S_ISREG
    return (is_type(info.st_mode)
            and not getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            and (directory or info.st_nlink == 1))


def read_note(project):
    empty = {"available": project is not None, "exists": False, "content": "",
             "updated_at": None, "stale": True, "revision": ""}
    if project is None:
        return empty
    path = project / "HANDOFF.md"
    try:
        before = path.lstat()
    except FileNotFoundError:
        return empty
    except OSError:
        raise APIError(409, "VM_HANDOFF_NOTE_UNREADABLE") from None
    if not _plain(before, False) or before.st_size > HANDOFF_MAX_BYTES:
        raise APIError(409, "VM_HANDOFF_NOTE_UNSAFE")
    try:
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not _plain(opened, False) or _identity(opened) != _identity(before):
                raise APIError(409, "VM_HANDOFF_NOTE_CHANGED")
            data = stream.read(HANDOFF_MAX_BYTES + 1)
            if len(data) > HANDOFF_MAX_BYTES or _identity(path.lstat()) != _identity(before):
                raise APIError(409, "VM_HANDOFF_NOTE_CHANGED")
        content = data.decode("utf-8-sig")
        if "\0" in content:
            raise UnicodeError
    except (OSError, UnicodeError):
        raise APIError(409, "VM_HANDOFF_NOTE_UNREADABLE") from None
    if NOTE_CREDENTIAL.search(content) or SECRET_VALUE.search(content):
        raise APIError(409, "VM_HANDOFF_NOTE_UNSAFE")
    revision = sha256(str(_identity(before)).encode("ascii") + b"\0" + data).hexdigest()
    return {"available": True, "exists": True, "content": content, "updated_at": int(before.st_mtime),
            "stale": not content.strip() or time() - before.st_mtime > 30 * 60, "revision": revision}


def write_note(project, revision, content):
    if project is None:
        raise APIError(409, "VM_HANDOFF_PROJECT_REQUIRED")
    if (not isinstance(revision, str) or (revision and not re.fullmatch(r"[a-f0-9]{64}", revision))
            or not isinstance(content, str) or len(content) > HANDOFF_MAX_BYTES):
        raise APIError(400, "VM_HANDOFF_NOTE_INVALID")
    content = content.replace("\r\n", "\n").strip()
    if (len(content) > 300 or NOTE_CREDENTIAL.search(content) or SECRET_VALUE.search(content)
            or any(not char.isprintable() and char not in "\n\t" for char in content)):
        raise APIError(400, "VM_HANDOFF_NOTE_INVALID")
    temporary = project / (".jjh-handoff-" + uuid4().hex + ".tmp")
    wrote_temp = False
    try:
        root = project.lstat()
        if not _plain(root, True):
            raise APIError(409, "VM_HANDOFF_NOTE_UNSAFE")
        if read_note(project)["revision"] != revision:
            raise APIError(409, "VM_HANDOFF_NOTE_CHANGED")
        with temporary.open("xb") as stream:
            wrote_temp = True
            stream.write((content + ("\n" if content else "")).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        current = project.lstat()
        if not _plain(current, True) or (current.st_dev, current.st_ino) != (root.st_dev, root.st_ino):
            raise APIError(409, "VM_HANDOFF_NOTE_UNSAFE")
        if read_note(project)["revision"] != revision:
            raise APIError(409, "VM_HANDOFF_NOTE_CHANGED")
        if os.name == "nt" and not revision:
            # On Windows rename fails if another editor created the destination first.
            temporary.rename(project / "HANDOFF.md")
        else:
            temporary.replace(project / "HANDOFF.md")
        wrote_temp = False
        return read_note(project)
    except FileExistsError:
        raise APIError(409, "VM_HANDOFF_NOTE_CHANGED") from None
    except OSError:
        raise APIError(409, "VM_HANDOFF_NOTE_UNWRITABLE") from None
    finally:
        if wrote_temp:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def quarantine_caches(project, shares, check_tracked):
    """Move only named, untracked project caches to a same-disk sibling."""
    moved = []
    try:
        sources = []
        for name in CACHE_NAMES:
            cache = project / name
            try:
                info = cache.lstat()
            except FileNotFoundError:
                continue
            if not (_plain(info, True) or _plain(info, False)):
                raise APIError(409, "VM_CACHE_PATH_UNSAFE")
            sources.append((cache, info))
        if not sources:
            return
        check_tracked(project)
        vault = project.parent / CACHE_VAULT
        if any(share == vault or share in vault.parents for share in shares):
            raise APIError(409, "VM_CACHE_VAULT_SHARED")
        vault.mkdir(exist_ok=True)
        if not _plain(vault.lstat(), True):
            raise APIError(409, "VM_CACHE_PATH_UNSAFE")
        batch = vault / (project.name + "-" + uuid4().hex)
        batch.mkdir()
        for source, before in sources:
            after = source.lstat()
            if not (_plain(after, True) or _plain(after, False)) or _identity(after) != _identity(before):
                raise APIError(409, "VM_CACHE_PATH_UNSAFE")
            target = batch / source.name
            source.rename(target)
            moved.append((source, target))
    except (OSError, APIError) as error:
        for source, target in reversed(moved):
            try:
                if source.exists() or source.is_symlink():
                    raise OSError
                target.rename(source)
            except OSError:
                raise APIError(409, "VM_CACHE_QUARANTINE_PARTIAL") from None
        if isinstance(error, APIError):
            raise
        raise APIError(409, "VM_CACHE_QUARANTINE_FAILED") from None


def snapshots_from_output(output):
    fields = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    fields = {key.strip('"'): value.removeprefix('"').removesuffix('"') for key, value in fields.items()}
    snapshots = []
    for key, name in fields.items():
        match = re.fullmatch(r"SnapshotName((?:-[0-9]+)*)", key)
        if match:
            identity = fields.get("SnapshotUUID" + match[1], "").strip("{}")
            if not UUID.fullmatch(identity) or not name or not name.isprintable():
                raise APIError(502, "VM_SNAPSHOT_UNREADABLE")
            snapshots.append({"id": identity.lower(), "name": name})
    if not snapshots and output.strip() not in ("", "This machine does not have any snapshots"):
        raise APIError(502, "VM_SNAPSHOT_UNREADABLE")
    return snapshots


class HandoffRun:
    def __init__(self):
        self._lock = Lock()
        self._result = {"id": None, "status": "idle", "steps": {step: "pending" for step in STEPS}}
        self._request = None
        self._started = 0.0

    def status(self):
        with self._lock:
            return {**self._result, "steps": dict(self._result["steps"])}

    def start(self, body, operation):
        with self._lock:
            existing = self._result["status"] == "running"
            duplicate = self._request == body and monotonic() - self._started < 3
            if existing and self._request != body:
                raise APIError(409, "VM_OPERATION_IN_PROGRESS")
            if not existing and not duplicate:
                self._request = dict(body)
                self._started = monotonic()
                self._result = {"id": uuid4().hex, "name": body["name"], "next_name": body["next_name"],
                                "status": "running", "steps": {step: "pending" for step in STEPS}}
                try:
                    Thread(target=self._execute, args=(body, operation), daemon=True).start()
                except RuntimeError:
                    self._result.update(status="failed", code="VM_HANDOFF_FAILED")
        return self.status()

    def _update(self, step, status):
        with self._lock:
            self._result["steps"][step] = status

    def _execute(self, body, operation):
        code = None
        try:
            operation(body, self._update)
        except APIError as error:
            code = error.code
        except Exception:
            code = "VM_HANDOFF_FAILED"
        with self._lock:
            if code:
                for step, state in self._result["steps"].items():
                    if state == "running":
                        self._result["steps"][step] = "failed"
                self._result.update(status="failed", code=code)
            else:
                self._result["status"] = "completed"
