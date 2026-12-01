"""Read-only frozen-workspace verification for the V2.6.1 delivery.

For every frozen workspace: record HEAD and working-tree status, then verify
each path in its freeze manifest (SHA-256 + byte size). Never writes inside a
frozen workspace.
"""
import hashlib
import json
from pathlib import Path
import subprocess
import sys


WORKSPACE_ROOT = Path(r"${WORKSPACE_ROOT}")
EVIDENCE = WORKSPACE_ROOT / "jjh-builds-platform-v261" / "docs" / "audits" / "v24-evidence" / "v261-frozen-verification.log"
EXPECTED = {
    "jjh-builds-platform-v231": {"manifest": "docs/handoff/V2.3.1-FREEZE-SHA256.txt",
                                 "head": "e96f058", "modified": 12, "untracked": 25},
    "jjh-builds-platform-v23": {"manifest": None, "head": "e96f058",
                                "modified": 0, "untracked": 6},
    "jjh-builds-platform-v24": {"manifest": "docs/handoff/V2.4-FREEZE-SHA256.txt",
                                "head": "e96f058", "modified": 13, "untracked": 59},
    "jjh-builds-platform-v25": {"manifest": "docs/handoff/V2.5.1-RC2-FREEZE-SHA256.txt",
                                "head": "e96f058", "modified": 13, "untracked": 62},
    "jjh-builds-platform-v26": {"manifest": "docs/handoff/V2.6-FREEZE-SHA256.txt",
                                "head": "e96f058", "modified": 13, "untracked": 70},
    # RC2 authoritative reference: read-only during V2.6.1 (no manifest self-check).
    "jjh-builds-platform-v251-p1-fixes": {"manifest": None, "head": "e96f058",
                                          "modified": 13, "untracked": 75},
}


def git(workspace, *args):
    completed = subprocess.run(["git", "-C", str(workspace), *args],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace")
    return completed.stdout.strip(), completed.returncode


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main():
    lines = ["# V2.6.1 frozen-workspace verification "
             "(read-only; no writes inside frozen workspaces)"]
    failures = 0
    for name, expected in EXPECTED.items():
        workspace = WORKSPACE_ROOT / name
        lines.append("")
        lines.append("=== %s ===" % name)
        if not workspace.is_dir():
            failures += 1
            lines.append("MISSING WORKSPACE")
            continue
        head, code = git(workspace, "rev-parse", "HEAD")
        status, _ = git(workspace, "status", "--porcelain")
        entries = [line for line in status.splitlines() if line.strip()]
        modified = sum(1 for line in entries
                       if line[:2].strip() not in ("??", ""))
        untracked = sum(1 for line in entries if line.startswith("??"))
        lines.append("HEAD: %s (exit %d)" % (head, code))
        lines.append("git status: %d modified, %d untracked"
                     % (modified, untracked))
        head_ok = head.startswith(expected["head"])
        status_ok = (modified == expected["modified"]
                     and untracked == expected["untracked"])
        lines.append("expected: HEAD %s, %d modified, %d untracked -> %s"
                     % (expected["head"], expected["modified"],
                        expected["untracked"],
                        "PASS" if head_ok and status_ok else "FAIL"))
        if not (head_ok and status_ok):
            failures += 1
        manifest_name = expected["manifest"]
        if not manifest_name:
            lines.append("manifest: none (reference workspace; git status only)")
            continue
        manifest = workspace / manifest_name
        if not manifest.is_file():
            failures += 1
            lines.append("manifest MISSING: " + manifest_name)
            continue
        checked = bad = missing = self_reference = 0
        for raw in manifest.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw or raw.startswith("#"):
                continue
            parts = raw.split()
            if len(parts) < 3 or parts[0].upper() == "ORIG":
                # "ORIG  <sha>  <path>" lines are an appended original-snapshot
                # section of the V2.3.1 manifest, not live hashes.
                continue
            digest = parts[0].lower()
            size = parts[1]
            rel = " ".join(parts[2:])
            for annotation in ("(untracked)", "(modified-tracked)"):
                if rel.endswith(annotation):
                    rel = rel[:-len(annotation)].strip()
            rel = rel.replace("\\", "/").strip()
            if rel == manifest_name:
                # A manifest cannot list its own final hash: if the self line was
                # appended after hashing it is stale by construction. Reported
                # separately, never as a code/content mismatch.
                self_reference += 1
                path = workspace / rel
                actual = sha256(path) if path.is_file() else "<missing>"
                lines.append("SELF-REFERENCE (known freeze-bookkeeping defect): "
                             "listed %s/%s, actual %s/%s"
                             % (digest[:12], size, actual[:12],
                                path.stat().st_size if path.is_file() else "?"))
                continue
            path = workspace / rel
            checked += 1
            if not path.is_file():
                missing += 1
                lines.append("MISSING %s" % rel)
                continue
            actual = sha256(path)
            actual_size = path.stat().st_size
            if actual != digest or str(actual_size) != size:
                bad += 1
                lines.append("MISMATCH %s (sha %s/%s, size %s/%s)"
                             % (rel, actual[:12], digest[:12], actual_size, size))
        lines.append("manifest %s: checked=%d missing=%d mismatch=%d self=%d -> %s"
                     % (manifest_name, checked, missing, bad, self_reference,
                        "PASS" if missing == 0 and bad == 0 else "FAIL"))
        if missing or bad:
            failures += 1
    lines.append("")
    lines.append("frozen verification failures: %d" % failures)
    EVIDENCE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
