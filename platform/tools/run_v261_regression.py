"""V2.6.1 regression runner: runs every suite and writes one log per command.

Safe: synthetic temp state only; no network, no production processes, no git
writes. Each log records the exact command, start/finish time and exit code.
"""
import datetime
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "docs" / "audits" / "v24-evidence"
PY = [sys.executable, "-X", "utf8", "-B"]

STEPS = [
    ("v261-full-platform.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests", "-v"]),
    ("v261-tests.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests", "-p", "test_v26_24x7.py", "-v"]),
    ("v261-p1-tests.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests", "-p", "test_v26_1_p1.py", "-v"]),
    ("v261-restored-v251-tests.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests",
      "-p", "test_v251_*.py", "-v"]),
    ("v261-restored-v25-takeover-tests.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests",
      "-p", "test_v25_codex_takeover.py", "-v"]),
    ("v261-migration-backup-restore.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests",
      "-p", "test_v24_models_ops.py", "-v"]),
    ("v261-v222-migration.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests", "-p", "test_v222_migration.py", "-v"]),
    ("v261-v231-integrity.log", ROOT,
     [*PY, "-m", "unittest", "discover", "-s", "tests", "-p", "test_v231_integrity.py", "-v"]),
    ("v261-v26-worker.log", ROOT / "worker",
     [*PY, "checks/verify.py"]),
    ("v261-worker-assets.log", ROOT / "worker",
     [*PY, "checks/verify_assets.py"]),
    ("v261-worker-cli-boundaries.log", ROOT / "worker",
     [*PY, "checks/verify_cli_boundaries.py"]),
    ("v261-worker-sqlite.log", ROOT / "worker",
     [*PY, "checks/verify_sqlite.py"]),
    ("v261-worker-recovery.log", ROOT / "worker",
     [*PY, "checks/verify_recovery.py"]),
    ("v261-dashboard-smoke.log", ROOT,
     ["node", "tests/v24_web_smoke.mjs", str(EVIDENCE)]),
    ("v261-v23-web-smoke.log", ROOT,
     ["node", "tests/v23_web_smoke.mjs", str(EVIDENCE)]),
]


def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    summary = []
    for name, cwd, args in STEPS:
        target = EVIDENCE / name
        started = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        try:
            completed = subprocess.run(args, cwd=str(cwd), capture_output=True,
                                       text=True, encoding="utf-8",
                                       errors="replace", timeout=1800)
            code, output = completed.returncode, completed.stdout
            if completed.stderr:
                output += "\n[stderr]\n" + completed.stderr
        except subprocess.TimeoutExpired as error:
            code = "TIMEOUT"
            output = (error.stdout or "") + "\nTIMEOUT after 1800s"
        finished = datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
        header = ("# V2.6.1 regression: {name}\n# cwd: {cwd}\n# command: {cmd}\n"
                  "# started: {started}\n# finished: {finished}\n# exit: {code}\n\n"
                  ).format(name=name, cwd=cwd, cmd=" ".join(args), started=started,
                           finished=finished, code=code)
        target.write_text(header + output, encoding="utf-8")
        summary.append((name, code))
        print("%-42s exit=%s" % (name, code), flush=True)
    summary_path = EVIDENCE / "v261-regression-summary.log"
    lines = ["# V2.6.1 regression summary @ "
             + datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")]
    for name, code in summary:
        lines.append("%-42s exit=%s" % (name, code))
    summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()
