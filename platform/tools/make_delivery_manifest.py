"""Generate or verify the V2.6.1 delivery SHA-256 manifest.

Usage:
    py -3 -X utf8 -B tools\\make_delivery_manifest.py          # write manifest
    py -3 -X utf8 -B tools\\make_delivery_manifest.py --check  # verify manifest

The manifest lists every workspace file except VCS/cache artifacts and itself,
with SHA-256, byte size and git origin (tracked / modified / untracked).
"""
import hashlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "docs" / "handoff" / "V2.6.1-DELIVERY-SHA256.txt"
EXCLUDED_DIRS = {".git", "__pycache__", ".pytest_cache"}
EXCLUDED_SUFFIXES = {".pyc", ".pyo"}


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def workspace_files():
    paths = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        if any(part in EXCLUDED_DIRS for part in rel.parts):
            continue
        if path.suffix in EXCLUDED_SUFFIXES:
            continue
        if path == MANIFEST:
            continue
        paths.append(rel.as_posix())
    return sorted(paths)


def git_origins():
    completed = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--untracked-files=all"],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    origins = {}
    for raw in completed.stdout.splitlines():
        if not raw.strip():
            continue
        status, _, path = raw[:2], raw[2:3], raw[3:].strip().strip('"')
        if status.strip() == "??":
            origins[path.replace("\\", "/")] = "untracked"
        else:
            origins[path.replace("\\", "/")] = "modified"
    return origins


def header():
    branch = subprocess.run(["git", "-C", str(ROOT), "branch", "--show-current"],
                            capture_output=True, text=True).stdout.strip()
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                          capture_output=True, text=True).stdout.strip()
    now = datetime.now().strftime("%Y-%m-%dT%H:%M:%S%z")
    return [
        "# JJH Builds V2.6.1 delivery manifest",
        "# workspace: %s" % ROOT,
        "# branch: %s" % branch,
        "# HEAD: %s (uncommitted working tree)" % head,
        "# generated_at: %s" % now,
        "# format: SHA256  bytes  relative-path  (git-origin)",
        "# note: this manifest excludes itself, .git/, __pycache__/, *.pyc",
        "",
    ]


def write_manifest():
    origins = git_origins()
    files = workspace_files()
    lines = header()
    for rel in files:
        path = ROOT / rel
        lines.append("%s  %d  %s  (%s)"
                     % (sha256(path), path.stat().st_size, rel,
                        origins.get(rel, "tracked")))
    MANIFEST.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("wrote %s (%d files)" % (MANIFEST, len(files)))


def check_manifest():
    if not MANIFEST.is_file():
        print("FAIL: manifest missing")
        return 1
    expected = {}
    for raw in MANIFEST.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split()
        if len(parts) < 3:
            continue
        digest, size, rel = parts[0].lower(), parts[1], parts[2]
        expected[rel] = (digest, size)
    actual_files = set(workspace_files())
    missing = sorted(set(expected) - actual_files)
    extra = sorted(actual_files - set(expected))
    bad = []
    for rel, (digest, size) in sorted(expected.items()):
        path = ROOT / rel
        if not path.is_file():
            continue
        if sha256(path) != digest or str(path.stat().st_size) != size:
            bad.append(rel)
    print("checked=%d missing=%d extra=%d mismatch=%d"
          % (len(expected), len(missing), len(extra), len(bad)))
    for label, items in (("MISSING", missing), ("EXTRA", extra), ("MISMATCH", bad)):
        for item in items[:20]:
            print("%s %s" % (label, item))
    return 0 if not (missing or extra or bad) else 1


if __name__ == "__main__":
    if "--check" in sys.argv[1:]:
        sys.exit(check_manifest())
    write_manifest()
