"""V2.6.1 compatibility check: a V2.6-era database upgrades to 0007 on open.

Step 1 runs the frozen V2.6 code (read-only workspace) inside a temp state dir to
create a real V2.6 database; step 2 opens that database with the V2.6.1 code and
verifies schema 0007 + evidence backup + existing data survive. Nothing is written
inside either workspace.
"""
from pathlib import Path
import json
import shutil
import sqlite3
import subprocess
import sys
from tempfile import mkdtemp


WORKSPACE_ROOT = Path(r"${WORKSPACE_ROOT}")
V26 = WORKSPACE_ROOT / "jjh-builds-platform-v26"
V261 = WORKSPACE_ROOT / "jjh-builds-platform-v261"
EVIDENCE = V261 / "docs" / "audits" / "v24-evidence" / "v261-upgrade-from-v26.log"
PY = sys.executable

CREATE_V26 = r"""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from core.service import Platform
from core.v24_platform import PlatformV24

root = Path(sys.argv[1])
tokens = {name: (name.replace("-", "_") + "up" * 20)[:40]
          for name in ("grokbot", "codex", "deepseek", "claude-cage",
                       "mock-agent", "chatgpt-review", "operator")}
platform = Platform(root)
gateway = PlatformV24(platform, tokens=tokens, clock=lambda: 1000.0)
task, _replay = gateway.submit_task(tokens["grokbot"], {"title": "v26 era task"},
                                    "v26-era-task-0001")
print(json.dumps({"task_id": task["task_id"], "state": task["state"]}))
platform.close()
"""


def run(args, cwd):
    completed = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=300)
    return completed.returncode, completed.stdout.strip(), completed.stderr.strip()


def main():
    work = Path(mkdtemp(prefix="jjh-v261-upgrade-"))
    state = work / "v26-state"
    lines = ["# V2.6.1 compatibility: V2.6 database upgraded to schema 0007",
             "# temp state dir: %s" % state,
             "# frozen source workspace (read-only): %s" % V26]
    failures = 0
    try:
        code, out, err = run([PY, "-X", "utf8", "-B", "-c", CREATE_V26,
                              str(state)], V26)
        lines.append("step1 v2.6 create: exit=%d" % code)
        lines.append("  stdout: " + out.replace("\n", " "))
        if err:
            lines.append("  stderr: " + err.replace("\n", " ")[:800])
        if code != 0:
            failures += 1
            raise RuntimeError("v2.6 create failed")
        created = json.loads(out.splitlines()[-1])
        lines.append("  created task: " + created["task_id"])

        db = state / "v22-mock.sqlite3"   # core.storage.DEMO_DATABASE
        if not db.is_file():
            lines.append("FAIL: v2.6 database %s missing" % db)
            failures += 1
            raise RuntimeError("v2.6 database missing")
        with sqlite3.connect(str(db)) as conn:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        lines.append("step2 v2.6 tables: v27_migration_present=%s v27_attempts_present=%s"
                     % ("v27_migration" in tables, "v27_send_attempts" in tables))
        if "v27_migration" in tables:
            lines.append("FAIL: the v2.6 database unexpectedly already has 0007")
            failures += 1

        probe = r"""
import json
import sqlite3
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from core.service import Platform
from core.v24_platform import PlatformV24

root = Path(sys.argv[1])
tokens = {name: (name.replace("-", "_") + "up" * 20)[:40]
          for name in ("grokbot", "codex", "deepseek", "claude-cage",
                       "mock-agent", "chatgpt-review", "operator")}
platform = Platform(root)
gateway = PlatformV24(platform, tokens=tokens, clock=lambda: 1100.0)
with gateway.transaction() as conn:
    ledger = conn.execute("SELECT step,backup_name,backup_sha256 FROM v27_migration").fetchall()
    attempts = conn.execute("SELECT COUNT(*) FROM v27_send_attempts").fetchone()[0]
    tasks = conn.execute("SELECT COUNT(*) FROM v24_task_links").fetchone()[0]
    audit = gateway.audit_export_csv(tokens["operator"])[0].decode("utf-8")
print(json.dumps({
    "ledger": [tuple(row) for row in ledger],
    "attempt_rows": attempts,
    "tasks": tasks,
    "audit_lines": len([line for line in audit.splitlines() if line]),
    "health": gateway.health(tokens["operator"])["status"],
}))
platform.close()
"""
        code, out, err = run([PY, "-X", "utf8", "-B", "-c", probe, str(state)], V261)
        lines.append("step3 v2.6.1 open: exit=%d" % code)
        if err:
            lines.append("  stderr: " + err.replace("\n", " ")[:800])
        if code != 0:
            failures += 1
            raise RuntimeError("v2.6.1 open failed")
        result = json.loads(out.splitlines()[-1])
        lines.append("  ledger: " + json.dumps(result["ledger"]))
        lines.append("  attempt_rows=%d tasks=%d audit_lines=%d health=%s"
                     % (result["attempt_rows"], result["tasks"],
                        result["audit_lines"], result["health"]))
        if len(result["ledger"]) != 1 or result["ledger"][0][0] != "0007":
            lines.append("FAIL: 0007 ledger row missing/incorrect")
            failures += 1
        if result["tasks"] != 1:
            lines.append("FAIL: v2.6 task did not survive the upgrade")
            failures += 1
        backup_name, backup_sha = result["ledger"][0][1], result["ledger"][0][2]
        backup = state / backup_name
        import hashlib
        actual = hashlib.sha256(backup.read_bytes()).hexdigest() if backup.is_file() else ""
        lines.append("  evidence backup %s present=%s sha_match=%s"
                     % (backup_name, backup.is_file(), actual == backup_sha))
        if actual != backup_sha:
            lines.append("FAIL: 0007 evidence backup hash mismatch")
            failures += 1
        lines.append("UPGRADE CHECK: " + ("PASS" if failures == 0 else "FAIL"))
    except RuntimeError as error:
        lines.append("UPGRADE CHECK: FAIL (%s)" % error)
        failures = failures or 1
    finally:
        shutil.rmtree(work, ignore_errors=True)
    EVIDENCE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
