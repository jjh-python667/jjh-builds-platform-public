"""CLI boundary regressions for the local asset-validation trial."""
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

repo = Path(__file__).resolve().parents[1]
cli = repo / "worker" / "pai_cli.py"
original = (repo / "demo-repo" / "asset-record.json").read_text(encoding="utf-8")

def call(root, *args):
    response = subprocess.run(
        [sys.executable, "-X", "utf8", str(cli), "--root", str(root), *args],
        capture_output=True, text=True, encoding="utf-8", check=False,
    )
    assert response.stdout and not response.stderr, (args, response.returncode)
    return response.returncode, json.loads(response.stdout)

def submit(root, contents):
    inputs = root / "inputs"
    inputs.mkdir(parents=True)
    record = inputs / "demo.json"
    record.write_text(contents, encoding="utf-8")
    code, state = call(root, "submit", "--record", "inputs/demo.json")
    assert code == 0 and state["state"] == "QUEUED"
    return record, state["task_id"]

with TemporaryDirectory(dir=repo, prefix="codex-edge-cases-") as work:
    root = Path(work)
    changed, changed_id = submit(root / "change", original)
    edited = json.loads(original)
    edited["fields"]["cpu_vcpu"]["value"] += 1
    changed.write_text(json.dumps(edited), encoding="utf-8")
    code, task = call(root / "change", "run", "--task", changed_id)
    assert code == 1 and task["error"]["code"] == "INPUTS_DIGEST_MISMATCH"
    print("PASS changed asset refused")

    for name, contents in {
        "surrogate": original.replace('"fields":', '"source":"\\ud800","fields":'),
        "duplicate": '{"schema":"overwritten",' + original.lstrip()[1:],
        "oversize-number": original.replace('"fields":', '"unknown":' + '9' * 5000 + ',"fields":'),
    }.items():
        _, task_id = submit(root / name, contents)
        code, task = call(root / name, "run", "--task", task_id)
        assert code == 1 and task["state"] == "FAILED", (name, code, task.get("state"))
        assert task["error"]["code"] == "ASSET_VALIDATION_FAILED"
        print(f"PASS rejected malformed JSON {name}")

    marker = "FAKE-PRIVATE-FIXTURE-62C"
    invalid = json.loads(original)
    invalid["fields"]["cpu_vcpu"]["unit"] = marker
    _, invalid_id = submit(root / "invalid", json.dumps(invalid))
    code, task = call(root / "invalid", "run", "--task", invalid_id)
    assert code == 1 and task["state"] == "FAILED"
    for output in (root / "invalid" / "runs" / invalid_id).iterdir():
        assert marker not in output.read_text(encoding="utf-8"), output.name
    print("PASS failed report and task files do not echo invalid unit")

    _, valid_id = submit(root / "valid", original)
    code, task = call(root / "valid", "status", "--task", "../../change/runs/" + changed_id)
    assert code == 2 and task["code"] == "BAD_TASK_ID"
    print("PASS task path traversal rejected")

    incomplete = root / "valid" / "runs" / valid_id / "result.json"
    incomplete.write_text('{"exit_code":0,"fixture":"never published"}', encoding="utf-8")
    code, task = call(root / "valid", "result", "--task", valid_id)
    assert code == 1 and task["state"] == "QUEUED" and "result" not in task
    print("PASS unpublished result suppressed")
