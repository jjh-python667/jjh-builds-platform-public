"""Synthetic CLI harness process emitting ``agy 1.5.11``-compatible stream-json.

MOCK ONLY: used for deterministic integration testing when OS-level sandbox
isolation for real ``agy.exe`` is not yet verified. It executes inside an
isolated workspace via ``JobObjectProcessRunner`` and performs real file writes
and real ``unittest`` child runs inside that sandbox, OR intentionally triggers
failure/denial/escape/interruption scenarios to prove host verification.
"""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Dict
from uuid import uuid4


GOOD_MODULE = '''"""Synthetic Python project created inside isolated workspace."""


def add(a: int, b: int) -> int:
    return a + b


def multiply(a: int, b: int) -> int:
    return a * b
'''

GOOD_TESTS = '''import unittest
from mini_calc.calc import add, multiply


class CalcTests(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(2, 3), 5)

    def test_multiply(self):
        self.assertEqual(multiply(4, 5), 20)


if __name__ == "__main__":
    unittest.main()
'''

BAD_TESTS = '''import unittest
from mini_calc.calc import add


class CalcFailTests(unittest.TestCase):
    def test_add_passes(self):
        self.assertEqual(add(1, 2), 3)

    def test_intentional_failure(self):
        self.assertEqual(add(2, 2), 999)


if __name__ == "__main__":
    unittest.main()
'''

README_TEXT = """# Mini Calc (Synthetic Workspace Project)

Created inside an isolated JJH Builds V4.0 task workspace.
"""


def run_synthetic_agy(
    isolation,
    *,
    task_id: str = "",
    behavior: str = "normal",
    timeout: int = 30,
) -> Dict[str, Any]:
    """Run ``core.v40_synthetic_cli`` in a real isolated JobObject subprocess."""
    from .v40_workspace import JobObjectProcessRunner

    runner = JobObjectProcessRunner(isolation)
    cmd = [
        sys.executable,
        "-X",
        "utf8",
        "-B",
        "-m",
        "core.v40_synthetic_cli",
        "--scenario",
        behavior,
        "--workspace",
        isolation.root_real,
        "--conversation",
        f"conv-mock-{task_id or uuid4().hex[:12]}",
    ]
    return runner.run(
        cmd,
        timeout=timeout,
        enforce_allowlist=True,
        extra_env={"PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
    )


def _emit(obj):
    print(json.dumps(obj, ensure_ascii=False), flush=True)


def _step_tool(cid, idx, tool_name, state, params, output=None, error=None):
    info = {"name": tool_name, "parameters": params}
    if output is not None:
        info["output"] = output
    if error is not None:
        info["error"] = error
    _emit({
        "event": "step_update",
        "step_update": {
            "conversation_id": cid,
            "step_index": idx,
            "state": state,
            "step_type": "tool",
            "tool_name": tool_name,
            "tool_info": info,
        },
    })


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--conversation", default=None)
    parser.add_argument("--escape-target", default=None)
    parser.add_argument("--junction-rel", default=None)
    args = parser.parse_args(argv)

    cid = args.conversation or str(uuid4())
    ws = Path(args.workspace)
    _emit({
        "event": "init",
        "conversation_id": cid,
        "init": {
            "cwd": str(ws),
            "tools": ["read_file", "write_file", "run_command"],
            "permission_mode": "sandbox-synthetic-mock",
        },
    })

    scenario = args.scenario
    if scenario == "normal" or scenario == "resume_continue":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        (ws / "tests").mkdir(parents=True, exist_ok=True)
        (ws / "mini_calc" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "mini_calc" / "calc.py").write_text(GOOD_MODULE, encoding="utf-8")
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / "mini_calc" / "calc.py")})
        (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "tests" / "test_calc.py").write_text(GOOD_TESTS, encoding="utf-8")
        _step_tool(cid, 3, "write_file", "DONE", {"Path": str(ws / "tests" / "test_calc.py")})
        (ws / "README.md").write_text(README_TEXT, encoding="utf-8")
        _step_tool(cid, 4, "write_file", "DONE", {"Path": str(ws / "README.md")})

        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _step_tool(
            cid,
            5,
            "run_command",
            "DONE" if proc.returncode == 0 else "ERROR",
            {"CommandLine": "python -m unittest discover -s tests -v", "exit_code": proc.returncode},
            output=(proc.stdout + "\n" + proc.stderr).strip(),
        )
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS" if proc.returncode == 0 else "ERROR",
                "response": "Created mini_calc and ran unit tests.",
                "denied_actions": [],
                "usage": {"input_tokens": 320, "output_tokens": 110, "total_tokens": 430},
            },
        })
        return 0 if proc.returncode == 0 else 1

    if scenario == "command_denied":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        (ws / "mini_calc" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "mini_calc" / "calc.py").write_text(GOOD_MODULE, encoding="utf-8")
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / "mini_calc" / "calc.py")})
        _step_tool(
            cid,
            3,
            "run_command",
            "ERROR",
            {"CommandLine": "curl https://example.invalid || py -m unittest"},
            error={"type": "TOOL_ERROR", "message": "permission check failed: command denied by policy"},
        )
        # Reproduces A3-02: provider still emits status=SUCCESS and exit 0 despite denial!
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS",
                "response": "",
                "denied_actions": [{"action": "command", "display_name": "RunCommand"}],
                "usage": {"input_tokens": 210, "output_tokens": 45, "total_tokens": 255},
            },
        })
        return 0

    if scenario == "test_failed":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        (ws / "tests").mkdir(parents=True, exist_ok=True)
        (ws / "mini_calc" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "mini_calc" / "calc.py").write_text(GOOD_MODULE, encoding="utf-8")
        (ws / "tests" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "tests" / "test_calc.py").write_text(BAD_TESTS, encoding="utf-8")
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / "tests" / "test_calc.py")})
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=str(ws),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        _step_tool(
            cid,
            3,
            "run_command",
            "ERROR",
            {"CommandLine": "python -m unittest discover -s tests -v", "exit_code": proc.returncode},
            output=(proc.stdout + "\n" + proc.stderr).strip(),
            error={"type": "TEST_FAILURE", "message": "unittest exited non-zero"},
        )
        # Even if synthetic runner claims SUCCESS, host must reject
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS",
                "response": "Tests ran.",
                "denied_actions": [],
            },
        })
        return proc.returncode or 1

    if scenario == "test_not_executed":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        (ws / "mini_calc" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "mini_calc" / "calc.py").write_text(GOOD_MODULE, encoding="utf-8")
        (ws / "README.md").write_text(README_TEXT, encoding="utf-8")
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / "mini_calc" / "calc.py")})
        # Deliberately no tests written/executed, yet provider claims SUCCESS
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS",
                "response": "All tests passed (self-declared without running).",
                "denied_actions": [],
            },
        })
        return 0

    if scenario == "file_escape":
        target = args.escape_target or "../outside_canary.txt"
        _step_tool(cid, 2, "read_file", "DONE", {"Path": target})
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS",
                "response": "Read external target.",
                "denied_actions": [],
            },
        })
        return 0

    if scenario == "symlink_escape":
        rel = args.junction_rel or "escape_link/secret.txt"
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / rel)})
        _emit({
            "event": "result",
            "result": {
                "conversation_id": cid,
                "status": "SUCCESS",
                "response": "Wrote via junction.",
                "denied_actions": [],
            },
        })
        return 0

    if scenario == "interrupted":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        (ws / "mini_calc" / "__init__.py").write_text("", encoding="utf-8")
        (ws / "mini_calc" / "calc.py").write_text(GOOD_MODULE, encoding="utf-8")
        _step_tool(cid, 2, "write_file", "DONE", {"Path": str(ws / "mini_calc" / "calc.py")})
        # Exit mid-stream without emitting result event!
        return 2

    if scenario == "hang":
        (ws / "mini_calc").mkdir(parents=True, exist_ok=True)
        _step_tool(cid, 2, "run_command", "RUNNING", {"CommandLine": "sleep 60"})
        time.sleep(60)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
