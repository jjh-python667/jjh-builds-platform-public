"""Package portable components from the platform snapshot."""
import argparse
import ast
from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


MODULES = {
    "approval-identity": (
        "platform/core/approval_identity.py",
        ("README.md", "test_approval_identity.py"),
    ),
    "radar-frame": (
        "platform/studio-web/src/telemetry/radar-frame.ts",
        ("README.md", "package.json", "radar-frame.test.mjs"),
    ),
    "release-preflight": (
        "platform/core/cold_start_precheck.py",
        ("README.md", "test_release_preflight.py"),
    ),
    "route-health": (
        "platform/core/route_health.py",
        ("README.md", "test_route_health.py"),
    ),
}


def source_fragments(path, names):
    """Copy selected top-level source definitions in their original order."""
    text = path.read_text(encoding="utf-8")
    lines = text.splitlines(keepends=True)
    fragments = []
    found = set()
    for node in ast.parse(text).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
        else:
            continue
        if name in names:
            decorators = getattr(node, "decorator_list", [])
            start = min(item.lineno for item in [node, *decorators])
            fragments.append("".join(lines[start - 1:node.end_lineno]).rstrip())
            found.add(name)
    if found != set(names):
        raise ValueError(f"{path.name} is missing definitions {set(names) - found}")
    return "\n\n".join(fragments) + "\n"


def swap_import(text, before, after):
    if text.count(before) != 1:
        raise ValueError(f"Expected one source import matching {before}")
    return text.replace(before, after)


def additional_modules(root, modules):
    core = root / "platform/core"
    fingerprint = source_fragments(core / "studio_release.py", {
        "BACKEND_COMMIT_RE", "_git_short_head", "_BACKEND_SOURCE_ROOTS",
        "_EXCLUDED_DIR_NAMES", "_collect_backend_source_files", "backend_build_id",
    })
    fingerprint_header = ("from __future__ import annotations\n\n"
                          "from hashlib import sha256\nimport os\nfrom pathlib import Path\n"
                          "import re\nimport subprocess\n\n")
    fingerprint_cli = """
if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Compute a backend checkout fingerprint")
    parser.add_argument("repo_root", type=Path)
    root = parser.parse_args().repo_root.resolve()
    if not root.is_dir():
        parser.error("repo_root must be a directory")
    print(backend_build_id(repo_root=root))
"""

    rubric = source_fragments(core / "evolution_model.py", {
        "RUBRIC_VERSION", "DAY", "Metric", "METRICS", "Dimension", "DIMENSIONS", "utc_iso", "score_radar",
    })
    rubric = swap_import(rubric, "from .intelligence.autonomous_evolver import half_life_credit",
                         "from radar_evolution import half_life_credit")
    rubric = "from dataclasses import dataclass\nfrom datetime import datetime, timezone\n\n" + rubric
    radar = (core / "radar_evolution.py").read_text(encoding="utf-8")
    radar = swap_import(radar, "from .evolution_model import", "from evolution_model import")
    cases = (
        "test_score_radar_seven_axis_formula_is_unchanged",
        "test_zero_sample_snapshot_stays_seven_axes_and_lists_pending",
        "test_evolution_7_8_9_10_and_activation_timestamps",
        "test_stale_evidence_after_activation_stays_in_place_as_recheck",
        "test_source_interruption_marks_activated_axis_for_recheck",
        "test_trend_alignment_marks_unsampled_dimensions",
        "test_collect_extended_evidence_from_sqlite_and_old_receipt_table",
        "test_evidence_items_are_traceable",
        "test_activation_progress_does_not_invent_live_samples_or_zero_scores",
        "test_channel_requires_fresh_official_usage_and_excludes_estimates_and_cache",
    )
    fixtures = {
        "NOW", "LEGACY_IDS", "_core_snapshot", "_bridge_row", "_enough_bridge",
        "_channel_row", "_enough_channel", "_workflow_bundle", "_bundle",
    }
    tests = source_fragments(root / "platform/tests/test_radar_evolution.py", {*cases, *fixtures})
    tests_header = """import json
import sqlite3
import unittest

from evolution_model import DIMENSIONS, METRICS, RUBRIC_VERSION, score_radar
from radar_evolution import (
    AXIS_SPECS, LEGACY_ACTIVATION_NOTE, SCORING_VERSION, STATUS_ACTIVE, STATUS_PENDING,
    STATUS_STALE, STATUS_UNSAMPLED, activation_progress, align_radar_trend,
    collect_extended_evidence, extend_radar_snapshot, project_legacy_v2, snapshot_view,
)

"""
    case_list = "".join(f"        {case},\n" for case in cases)
    tests_loader = ("\n\ndef load_tests(loader, suite, pattern):\n"
                    f"    cases = (\n{case_list}    )\n"
                    "    return unittest.TestSuite(unittest.FunctionTestCase(case) for case in cases)\n")

    return {
        "backend-fingerprint": {
            "backend_fingerprint.py": fingerprint_header + fingerprint + fingerprint_cli,
            "README.md": (modules / "backend-fingerprint/README.md").read_text(encoding="utf-8"),
            "test_backend_fingerprint.py": (modules / "backend-fingerprint/test_backend_fingerprint.py").read_text(encoding="utf-8"),
        },
        "radar-evolution": {
            "radar_evolution.py": radar, "evolution_model.py": rubric,
            "README.md": (modules / "radar-evolution/README.md").read_text(encoding="utf-8"),
            "test_radar_evolution.py": tests_header + tests + tests_loader,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="Directory for module ZIPs and SHA256SUMS")
    output = parser.parse_args().output
    modules = Path(__file__).resolve().parent
    root = modules.parent
    output.mkdir(parents=True, exist_ok=True)

    contents = {}
    for name, (source, support_files) in MODULES.items():
        files = [root / source, *(modules / name / item for item in support_files)]
        contents[name] = {path.name: path.read_text(encoding="utf-8") for path in files}
    contents.update(additional_modules(root, modules))

    checksums = []
    for name, files in sorted(contents.items()):
        archive = output / f"{name}.zip"
        with ZipFile(archive, "w") as bundle:
            for filename, text in files.items():
                entry = ZipInfo(filename)
                entry.compress_type = ZIP_DEFLATED
                bundle.writestr(entry, text.encode("utf-8"))
        checksums.append(f"{sha256(archive.read_bytes()).hexdigest()}  {archive.name}")

    with (output / "SHA256SUMS").open("w", encoding="ascii", newline="\n") as fh:
        fh.write("\n".join(checksums) + "\n")


if __name__ == "__main__":
    main()
