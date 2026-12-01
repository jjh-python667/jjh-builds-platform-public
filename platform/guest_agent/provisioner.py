"""Validate installed versions and run pinned installers from the tools share."""

import hashlib
from pathlib import Path

from orchestrator.fleet.files import checked, read_json


class Provisioner:
    def __init__(self, manifest, tools, adapter):
        self.manifest, self.tools, self.adapter = Path(manifest), checked(tools), adapter

    def run(self, progress):
        installed = []
        entries = read_json(self.manifest)
        if not isinstance(entries, list) or not entries:
            raise ValueError("Required applications manifest unavailable")
        for app in entries:
            binary = checked(Path(app["executable"]).expanduser())
            minimum = tuple(map(int, app["min_version"].split(".")))

            def valid():
                return binary.is_file() and self.adapter.version(binary) >= minimum

            if not valid():
                name = app["installer"]
                if Path(name).name != name or ":" in name:
                    raise ValueError("Invalid installer name")
                installer = checked(self.tools / name)
                with installer.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() != app["sha256"]:
                        raise ValueError("Installer digest mismatch")
                self.adapter.install(installer, app["silent_args"])
                if not valid():
                    raise ValueError("Installed version does not meet requirements")
            installed.append(app["name"])
            progress(list(installed))
        return installed
