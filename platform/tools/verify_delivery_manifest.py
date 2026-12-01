"""Generate and verify docs/handoff/SHA256SUMS.txt for stable delivery files.

Distinguishes immutable delivery deliverables from volatile test/runtime
artifacts (worker check temp dirs, worker runtime logs/runs, v40 acceptance
outputs, SQLite demo state, Python caches, and the manifest itself).

Usage:
  py -3 -X utf8 -B tools/verify_delivery_manifest.py --check   # verify (default)
  py -3 -X utf8 -B tools/verify_delivery_manifest.py --write   # regenerate manifest
"""

import argparse
import hashlib
import json
from pathlib import Path
from typing import Dict, List, Tuple


ROOT = Path(__file__).resolve().parents[1]
MANIFEST_REL = "docs/handoff/SHA256SUMS.txt"
MANIFEST_PATH = ROOT / MANIFEST_REL

EXCLUDED_DIR_NAMES = frozenset({".git", "__pycache__", ".pytest_cache", ".venv"})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo", ".sqlite3", ".sqlite3-wal", ".sqlite3-shm"})
VOLATILE_PREFIXES = (
    "worker/pai-",
    "worker/runs/",
    "worker/evidence/",
    "demo-state/",
    "demo-state-",
    "docs/audits/v40-evidence/",
    ".jjh-d-runtime/",
    "jjh-runtime-d/",
)


def is_volatile_or_excluded(rel_posix: str) -> Tuple[bool, str]:
    rel = rel_posix.replace("\\", "/").lstrip("./")
    if rel == MANIFEST_REL:
        return True, "self_manifest"
    parts = rel.split("/")
    for part in parts[:-1]:
        if part in EXCLUDED_DIR_NAMES:
            return True, f"excluded_dir:{part}"
        if part.startswith("demo-state"):
            return True, f"volatile_state_dir:{part}"
    for prefix in VOLATILE_PREFIXES:
        if rel.startswith(prefix):
            return True, f"volatile_prefix:{prefix}"
    low = rel.lower()
    for suffix in EXCLUDED_SUFFIXES:
        if low.endswith(suffix):
            return True, f"excluded_suffix:{suffix}"
    return False, "stable"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def collect_workspace_files() -> Tuple[List[str], Dict[str, int]]:
    stable: List[str] = []
    excluded_reasons: Dict[str, int] = {}
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel_posix = p.relative_to(ROOT).as_posix()
        excluded, reason = is_volatile_or_excluded(rel_posix)
        if excluded:
            bucket = reason.split(":", 1)[0]
            excluded_reasons[bucket] = excluded_reasons.get(bucket, 0) + 1
        else:
            stable.append(rel_posix)
    return sorted(stable), excluded_reasons


def write_manifest() -> dict:
    stable, excluded_counts = collect_workspace_files()
    lines = [f"{sha256_file(ROOT / rel)}  {rel}" for rel in stable]
    MANIFEST_PATH.parent.mkdir(parents=True, exist_ok=True)
    MANIFEST_PATH.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))
    return {
        "ok": True,
        "action": "write",
        "manifest": MANIFEST_REL,
        "total_entries": len(stable),
        "excluded_present_on_disk": excluded_counts,
        "excluded_prefixes": list(VOLATILE_PREFIXES),
    }


def check_manifest() -> dict:
    if not MANIFEST_PATH.is_file():
        return {"ok": False, "action": "check", "error": "MANIFEST_MISSING", "manifest": MANIFEST_REL}

    entries: Dict[str, str] = {}
    malformed: List[str] = []
    volatile_in_manifest: List[str] = []
    for raw in MANIFEST_PATH.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or len(parts[0]) != 64:
            malformed.append(line)
            continue
        digest, rel = parts[0].lower(), parts[1].replace("\\", "/")
        entries[rel] = digest
        excluded, _ = is_volatile_or_excluded(rel)
        if excluded:
            volatile_in_manifest.append(rel)

    missing: List[str] = []
    mismatch: List[str] = []
    verified = 0
    for rel, expected in entries.items():
        target = ROOT / rel
        if not target.is_file():
            missing.append(rel)
            continue
        actual = sha256_file(target)
        if actual != expected:
            mismatch.append(rel)
        else:
            verified += 1

    stable, excluded_counts = collect_workspace_files()
    untracked_stable = sorted(set(stable) - set(entries))
    ok = (
        len(entries) > 0
        and not malformed
        and not volatile_in_manifest
        and not missing
        and not mismatch
        and not untracked_stable
    )
    return {
        "ok": ok,
        "action": "check",
        "manifest": MANIFEST_REL,
        "total_entries": len(entries),
        "verified_ok": verified,
        "missing_count": len(missing),
        "mismatch_count": len(mismatch),
        "untracked_stable_count": len(untracked_stable),
        "volatile_in_manifest_count": len(volatile_in_manifest),
        "malformed_count": len(malformed),
        "missing": missing,
        "mismatch": mismatch,
        "untracked_stable": untracked_stable,
        "volatile_in_manifest": volatile_in_manifest,
        "excluded_present_on_disk": excluded_counts,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate or verify stable delivery SHA256SUMS.txt.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="Verify docs/handoff/SHA256SUMS.txt against disk (default).")
    group.add_argument("--write", action="store_true", help="Regenerate docs/handoff/SHA256SUMS.txt for stable files.")
    args = parser.parse_args(argv)
    report = write_manifest() if args.write else check_manifest()
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
