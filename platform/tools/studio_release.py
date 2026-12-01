"""Build, stage, activate, verify, and roll back Studio without replacing source files."""

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.quota_router import checked_quota_path
from core.service import APIError
from core.studio_release import Releases
from core.studio_storage import STUDIO_ROOT


def build(releases, cache):
    source = checked_quota_path(ROOT / "studio-web")
    checked_quota_path(source / "node_modules")
    target = checked_quota_path(releases.root / "builds" / uuid4().hex)
    target.mkdir(parents=True)
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if npm is None:
        raise OSError("npm is required")
    env = {**os.environ, "npm_config_cache": str(cache)}
    subprocess.run([npm, "ci", "--prefer-offline", "--no-audit", "--no-fund"], cwd=source, env=env, check=True)
    subprocess.run([npm, "run", "build", "--", "--outDir", str(target)], cwd=source, env=env, check=True)
    return releases.stage(target)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=STUDIO_ROOT)
    commands = parser.add_subparsers(dest="action", required=True)
    b = commands.add_parser("build")
    b.add_argument("--cache", type=Path, default=Path(r"${STUDIO_ROOT}\caches\npm-cache"))
    s = commands.add_parser("stage")
    s.add_argument("source", type=Path)
    activate = commands.add_parser("activate")
    activate.add_argument("release")
    activate.add_argument(
        "--current",
        required=True,
        help="Expected currently active release id; refuse if the publish pointer already moved",
    )
    commands.add_parser("verify").add_argument("release")
    commands.add_parser("status")
    commands.add_parser("rollback")
    args = parser.parse_args(argv)
    try:
        releases = Releases(args.root)
        if args.action == "build":
            result = {"release": build(releases, checked_quota_path(args.cache))}
        elif args.action == "stage":
            result = {"release": releases.stage(args.source)}
        elif args.action == "activate":
            result = releases.activate(args.release, expected=args.current, fenced=True)
        elif args.action == "verify":
            manifest = releases.verify(args.release)
            result = {
                "release": args.release,
                "files": len(manifest["files"]),
                "backend_api": manifest.get("backend_api", 1),
                "backend_commit": manifest.get("backend_commit", ""),
            }
        elif args.action == "rollback":
            status = releases.status()
            if not status["previous"]:
                raise ValueError("No previous Studio release")
            result = releases.activate(status["previous"], expected=status["release"], fenced=True)
        else:
            result = releases.status()
    except (APIError, KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(exc.code if isinstance(exc, APIError) else str(exc), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
