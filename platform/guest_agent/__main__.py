"""Run the fleet agent in the provisioned interactive account."""

import argparse
from pathlib import Path
import sys
from threading import Event

from orchestrator.fleet.files import checked, read_json
from orchestrator.fleet.models import VM_IDS

from .agent import GuestAgent, GuestPaths
from .auth_backup import SessionBackups
from .provisioner import Provisioner
from .windows import WindowsGuest


def main():
    import msvcrt

    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--restore-session", type=Path)
    args = parser.parse_args()
    try:
        config = read_json(args.config)
        if config["vm_id"] not in VM_IDS:
            raise ValueError("Invalid guest identity")
        paths = GuestPaths(**{key: checked(value) for key, value in config["paths"].items()})
        directories = (paths.incoming, paths.outgoing, paths.local, paths.tools,
                       paths.workspace, paths.lease_directory)
        for index, path in enumerate(directories):
            if path is None or any(path.is_relative_to(other) or other.is_relative_to(path)
                                   for other in directories[:index]):
                raise ValueError("Guest paths must use separate locations")
        paths.local.mkdir(parents=True, exist_ok=True)
        with checked(paths.local / "agent.lock").open("a+b") as lock:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            adapter = WindowsGuest(config, paths)
            try:
                backups = SessionBackups(paths.local / "backups", config["profiles"], adapter.file_busy)
                provisioner = Provisioner(config["required_apps"], paths.tools, adapter)
                agent = GuestAgent(config["vm_id"], paths, adapter, provisioner, backups)
                if args.restore_session:
                    return int(agent.restore_session(args.restore_session) is None)
                agent.run(Event())
            finally:
                adapter.close()
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"Fleet guest could not start or remain active ({type(error).__name__})", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
