"""Coherent local session archives with a bounded retry and retention policy."""

import hashlib
import os
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
import shutil
from tempfile import NamedTemporaryFile, mkdtemp
from time import sleep
from zipfile import ZIP_DEFLATED, ZipFile

from orchestrator.fleet.files import checked
from orchestrator.fleet.models import utcnow


class SessionBackups:
    def __init__(self, directory, profiles, is_busy, *, clock=utcnow, wait=sleep):
        self.directory = checked(directory)
        self.profiles = {name: checked(path) for name, path in profiles.items()}
        if (not self.profiles or any(not name.isascii() or not name.isalnum() for name in self.profiles)
                or any(self.directory.is_relative_to(path) for path in self.profiles.values())
                or any(a.is_relative_to(b) for key, a in self.profiles.items()
                       for other, b in self.profiles.items() if key != other)):
            raise ValueError("Invalid profile backup locations")
        self.is_busy, self.clock, self.wait = is_busy, clock, wait

    def archives(self):
        return sorted((checked(path) for path in self.directory.glob("Session-*.zip")), reverse=True)

    def prune(self):
        for archive in self.archives()[3:]:
            archive.unlink()

    def _inventory(self):
        members = {}
        for name, root in self.profiles.items():
            if not root.is_dir():
                raise FileNotFoundError("Session profile unavailable")
            for parent, directories, files in os.walk(root, followlinks=False):
                for directory in directories:
                    checked(Path(parent) / directory)
                for filename in files:
                    path = checked(Path(parent) / filename)
                    if not path.is_file() or self.is_busy(path):
                        raise PermissionError("Session in use")
                    with path.open("rb") as stream:
                        digest = hashlib.file_digest(stream, "sha256").hexdigest()
                    members[name + "/" + path.relative_to(root).as_posix()] = (path, digest)
        if not members:
            raise ValueError("Session profile is empty")
        return members

    @staticmethod
    def _matches(archive, members):
        if set(archive.namelist()) != set(members):
            return False
        for name, (_, digest) in members.items():
            with archive.open(name) as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    return False
        return True

    def save(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        for attempt in range(4):
            try:
                return self._save()
            except PermissionError:
                if attempt == 3:
                    raise
                self.wait(0.25 * 2 ** attempt)

    def _save(self):
        members = self._inventory()
        previous = self.archives()
        if previous:
            with ZipFile(previous[0]) as archive:
                if self._matches(archive, members):
                    return self.clock()
        stamp = self.clock()
        dest = self.directory / f"Session-{stamp:%Y%m%dT%H%M%S%fZ}.zip"
        with NamedTemporaryFile(dir=self.directory, suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
        try:
            with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
                for name, (path, _) in sorted(members.items()):
                    archive.write(path, name)
            with ZipFile(temporary) as archive:
                if archive.testzip() or not self._matches(archive, members) or self._inventory() != members:
                    raise PermissionError("Session changed during backup")
            os.replace(temporary, checked(dest))
            self.prune()
            return stamp
        finally:
            temporary.unlink(missing_ok=True)

    def restore(self, archive):
        archive = checked(archive)
        if archive not in self.archives():
            raise ValueError("Backup is outside managed storage")
        with ExitStack() as stack, ZipFile(archive) as source:
            if source.testzip():
                raise ValueError("Invalid session archive")
            staging = {}
            for key, root in self.profiles.items():
                root.parent.mkdir(parents=True, exist_ok=True)
                stage = Path(mkdtemp(dir=root.parent, prefix=".fleet-restore-"))
                staged = stage / "restored"
                staged.mkdir()
                staging[key] = staged, stage / "previous"
                stack.callback(_cleanup_stage, stage)
            for name in source.namelist():
                parts = PurePosixPath(name).parts
                if len(parts) < 2 or parts[0] not in staging or any(
                        item in {".", ".."} or "\\" in item or ":" in item for item in parts):
                    raise ValueError("Invalid profile archive member")
                target = checked(staging[parts[0]][0].joinpath(*parts[1:]))
                target.parent.mkdir(parents=True, exist_ok=True)
                with source.open(name) as stream, target.open("xb") as dest:
                    shutil.copyfileobj(stream, dest)
            with ExitStack() as rollback:
                for key, root in self.profiles.items():
                    for parent, directories, files in os.walk(root):
                        for name in directories + files:
                            path = checked(Path(parent) / name)
                            if path.is_file() and self.is_busy(path):
                                raise PermissionError("Session in use")
                    staged, previous = staging[key]
                    if root.exists():
                        os.replace(checked(root), previous)
                    rollback.callback(_restore_previous, root, staged, previous)
                    os.replace(staged, root)
                rollback.pop_all()
            for _, previous in staging.values():
                if previous.exists():
                    shutil.rmtree(checked(previous))


def _cleanup_stage(stage):
    if not (stage / "previous").exists():
        shutil.rmtree(checked(stage))


def _restore_previous(root, staged, previous):
    if root.exists():
        os.replace(checked(root), staged)
    if previous.exists():
        os.replace(previous, root)
