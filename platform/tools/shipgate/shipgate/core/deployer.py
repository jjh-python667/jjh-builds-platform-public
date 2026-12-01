import hashlib
import json
import os
import re
import shlex
import stat
import tarfile
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import httpx
import paramiko

RELEASE_ID = re.compile(r"\d{8}_\d{6}_[a-f0-9]{6}")
MANIFEST = "manifest.json"
CHECKSUM = ".shipgate-checksums"
ARCHIVE = ".shipgate.tar.gz"


def release_files(dist):
    if not dist.is_dir() or not (dist / "index.html").is_file():
        raise ValueError("Distribution must contain index.html")
    files = []
    for folder, directories, names in os.walk(dist):
        for name in (*directories, *names):
            path = Path(folder) / name
            relative = path.relative_to(dist).as_posix()
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise ValueError("Distribution contains a symlink or special file")
            if relative in {MANIFEST, CHECKSUM, ARCHIVE} or any(c in relative for c in "\r\n\\"):
                raise ValueError("Distribution contains a reserved or unsupported filename")
            if path.is_file():
                files.append((relative, path))
    return sorted(files)


def manifest_for(files):
    manifest = {}
    for relative, path in files:
        with path.open("rb") as file:
            manifest[relative] = hashlib.file_digest(file, "sha256").hexdigest()
    return manifest


def release_id(manifest_text):
    short_hash = hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()[:6]
    return f"{datetime.now(timezone.utc):%Y%m%d_%H%M%S}_{short_hash}"


def quote(path):
    return shlex.quote(str(path))


def switch_command(root, target):
    temporary = root / "current_tmp"
    return f"ln -sfn {quote(target)} {quote(temporary)} && mv -Tf {quote(temporary)} {quote(root / 'current')}"


class Remote:
    def __init__(self, ssh, sftp, root):
        self.ssh, self.sftp, self.root = ssh, sftp, root
        self.releases = root / "releases"

    def run(self, command):
        _, stdout, stderr = self.ssh.exec_command(command, timeout=30)
        with stdout, stderr:
            if stdout.channel.recv_exit_status():
                raise RuntimeError("Remote release operation failed")

    def current(self):
        try:
            target = PurePosixPath(self.sftp.readlink(str(self.root / "current")))
        except FileNotFoundError:
            return None
        if not target.is_absolute():
            target = self.root / target
        if target.parent != self.releases or not RELEASE_ID.fullmatch(target.name):
            raise RuntimeError("Current symlink points outside managed releases")
        return target

    def list(self):
        return sorted((entry.filename for entry in self.sftp.listdir_attr(str(self.releases))
                       if RELEASE_ID.fullmatch(entry.filename) and stat.S_ISDIR(entry.st_mode)), reverse=True)


@contextmanager
def connection(settings):
    with paramiko.SSHClient() as ssh:
        ssh.load_system_host_keys()
        if settings.known_hosts:
            ssh.load_host_keys(str(settings.known_hosts))
        ssh.connect(settings.ssh_host, port=settings.ssh_port, username=settings.ssh_user,
                    key_filename=str(settings.ssh_key) if settings.ssh_key else None,
                    timeout=10, banner_timeout=10, auth_timeout=10, channel_timeout=30)
        with ssh.open_sftp() as sftp:
            sftp.get_channel().settimeout(30)
            yield Remote(ssh, sftp, settings.remote_root)


@contextmanager
def release_lock(remote):
    lock = str(remote.root / ".shipgate-lock")
    remote.sftp.mkdir(lock)
    try:
        yield
    finally:
        remote.sftp.rmdir(lock)


@contextmanager
def temporary_directory():
    directory = tempfile.TemporaryDirectory()
    try:
        yield Path(directory.name)
    finally:
        for attempt in range(5):
            try:
                directory.cleanup()
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.05 * 2 ** attempt)


def upload(remote, target, files, manifest, manifest_text):
    with temporary_directory() as local:
        archive = local / ARCHIVE
        (local / MANIFEST).write_text(manifest_text, encoding="utf-8", newline="\n")
        checksums = {**manifest, MANIFEST: hashlib.sha256(manifest_text.encode("utf-8")).hexdigest()}
        (local / CHECKSUM).write_text(
            "".join(f"{digest}  ./{name}\n" for name, digest in checksums.items()),
            encoding="utf-8", newline="\n",
        )
        with tarfile.open(archive, "w:gz", dereference=True) as tar:
            for name, path in [*files, (MANIFEST, local / MANIFEST), (CHECKSUM, local / CHECKSUM)]:
                tar.add(path, arcname=name, recursive=False)
        remote.sftp.put(str(archive), str(target / ARCHIVE))
        remote.run(f"cd {quote(target)} && tar -xzf {ARCHIVE} && "
                   f"sha256sum --quiet -c {CHECKSUM} && rm -f {ARCHIVE} {CHECKSUM}")


def probe(settings):
    time.sleep(1)
    try:
        with httpx.Client(timeout=10, trust_env=False) as client:
            response = client.get(str(settings.verify_url), headers={"Cache-Control": "no-cache"})
        return response.status_code, response.status_code == 200 and settings.verify_keyword in response.text
    except httpx.RequestError:
        return None, False


def record(settings, action, current, previous):
    settings.history_path.parent.mkdir(parents=True, exist_ok=True)
    item = {"action": action, "release_id": current.name,
            "previous": previous.name if previous else None,
            "timestamp": datetime.now(timezone.utc).isoformat()}
    with settings.history_path.open("a", encoding="utf-8", newline="\n") as file:
        file.write(json.dumps(item) + "\n")


def require_deployment_allowed():
    if "CHAOS_DRILL_ID" in os.environ:
        raise ValueError("Deployment is blocked while CHAOS_DRILL_ID is set")


def deploy(dist, settings, dry_run=False):
    require_deployment_allowed()
    files = release_files(dist)
    manifest = manifest_for(files)
    manifest_text = json.dumps(manifest, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    identifier = release_id(manifest_text)
    target = settings.remote_root / "releases" / identifier
    details = {"release_id": identifier, "manifest": manifest, "dry_run": dry_run}
    if dry_run:
        details.update(upload_path=str(target / ARCHIVE), switch_command=switch_command(settings.remote_root, target),
                       verify_url=str(settings.verify_url))
        return "PASS", details

    with connection(settings) as remote:
        remote.run(f"mkdir -p {quote(remote.releases)}")
        with release_lock(remote):
            previous = remote.current()
            if identifier in remote.list():
                time.sleep(1)
                identifier = release_id(manifest_text)
                target = remote.releases / identifier
                details["release_id"] = identifier
            remote.sftp.mkdir(str(target))
            try:
                upload(remote, target, files, manifest, manifest_text)
                remote.run(switch_command(remote.root, target))
            except Exception:
                # A transport interruption may arrive after the switch has committed.
                if remote.current() != target:
                    remote.run(f"rm -rf -- {quote(target)}")
                raise
            status_code, healthy = probe(settings)
            details["verify_status"] = status_code
            if not healthy:
                recovery = (switch_command(remote.root, previous) if previous
                            else f"rm -f -- {quote(remote.root / 'current')}")
                remote.run(recovery)
                remote.run(f"rm -rf -- {quote(target)}")
                details.update(rolled_back=True, restored_release=previous.name if previous else None)
                return "FAIL", details
            record(settings, "deploy", target, previous)
            inactive = [item for item in remote.list() if item != identifier]
            for obsolete in inactive[settings.keep_releases - 1:]:
                remote.run(f"rm -rf -- {quote(remote.releases / obsolete)}")
    return "PASS", details


def rollback(settings, identifier=None):
    require_deployment_allowed()
    if identifier is not None and not RELEASE_ID.fullmatch(identifier):
        raise ValueError("Invalid release ID")
    with connection(settings) as remote, release_lock(remote):
        current = remote.current()
        versions = remote.list()
        if identifier is None:
            identifier = next((name for name in versions if current is None or name < current.name), None)
        if identifier not in versions:
            return "FAIL", {"release_id": identifier, "reason": "No matching release"}
        target = remote.releases / identifier
        remote.run(switch_command(remote.root, target))
        record(settings, "rollback", target, current)
    return "PASS", {"release_id": identifier, "previous": current.name if current else None}


def history(settings):
    with connection(settings) as remote:
        current = remote.current()
        try:
            versions = remote.list()
        except FileNotFoundError:
            versions = []
    return {"current": current.name if current else None, "releases": versions}
