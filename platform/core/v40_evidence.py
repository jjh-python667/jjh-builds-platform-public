"""V4.0 M5: Host-side evidence collector and independent unittest runner."""
from dataclasses import asdict, dataclass, field
import hashlib
import json
import re
import sys
from typing import Any, Dict, List, Optional, Tuple

from .v40_antigravity_cli import ParsedStreamJson
from .v40_workspace import (
    JobObjectProcessRunner,
    WorkspaceIsolation,
    WorkspaceViolationError,
    diff_snapshots,
)


_RAN_RE = re.compile(r"Ran\s+(\d+)\s+tests?\s+in\s+", re.IGNORECASE)
_SKIPPED_OK_RE = re.compile(r"OK\s*\((?:[^)]*skipped=(\d+)[^)]*)\)")
_FAIL_DETAIL_RE = re.compile(r"FAILED\s*\(([^)]+)\)")


def parse_unittest_summary(output: str) -> Dict[str, Any]:
    """Deterministically parse Python ``unittest -v`` output counters."""
    text = output or ""
    ran_matches = _RAN_RE.findall(text)
    executed = int(ran_matches[-1]) if ran_matches else 0
    failures = 0
    errors = 0
    skipped = 0
    ok_line = False

    fail_match = None
    for m in _FAIL_DETAIL_RE.finditer(text):
        fail_match = m
    if fail_match:
        detail = fail_match.group(1)
        m_f = re.search(r"failures=(\d+)", detail)
        m_e = re.search(r"errors=(\d+)", detail)
        m_s = re.search(r"skipped=(\d+)", detail)
        failures = int(m_f.group(1)) if m_f else 0
        errors = int(m_e.group(1)) if m_e else 0
        skipped = int(m_s.group(1)) if m_s else 0
    else:
        for line in reversed(text.splitlines()):
            s = line.strip()
            if s == "OK":
                ok_line = True
                break
            m_sk = _SKIPPED_OK_RE.fullmatch(s)
            if m_sk:
                ok_line = True
                skipped = int(m_sk.group(1))
                break

    failed_total = failures + errors
    passed = max(0, executed - failed_total - skipped) if (ok_line or fail_match) else 0
    return {
        "executed": executed,
        "passed": passed,
        "failed": failures,
        "errors": errors,
        "skipped": skipped,
        "ok_marker": ok_line,
    }


def compute_source_sha256(file_hashes: Dict[str, Dict[str, Any]]) -> str:
    canonical = json.dumps(file_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


@dataclass(frozen=True)
class HostTestReceipt:
    task_id: str
    attempt_id: str
    generation: int
    workspace_id: str
    command: Tuple[str, ...]
    command_sha256: str
    suite_sha256: str
    source_sha256: str
    runner: str
    exit_code: int
    executed: int
    passed: int
    failed: int
    errors: int
    skipped: int
    log_sha256: str
    log_excerpt: str
    duration_ms: float

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["command"] = list(self.command)
        return data


@dataclass
class EvidenceBundle:
    task_id: str
    attempt_id: str
    generation: int
    workspace_id: str
    workspace_path: str
    execution_mode: str
    process_record: Dict[str, Any]
    parsed_stream: Dict[str, Any]
    file_hashes: Dict[str, Dict[str, Any]]
    file_diff: Dict[str, List[str]]
    source_sha256: str
    observed_violations: List[str] = field(default_factory=list)
    policy_denials: List[str] = field(default_factory=list)
    agent_ran_tests: bool = False
    host_test_receipt: Optional[HostTestReceipt] = None
    artifacts_verified: bool = False
    bundle_sha256: str = ""

    def compute_bundle_sha256(self) -> str:
        payload = {
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "generation": self.generation,
            "workspace_id": self.workspace_id,
            "execution_mode": self.execution_mode,
            "process_record": {
                k: self.process_record.get(k)
                for k in ("pid", "returncode", "timed_out", "cancelled", "job_object_used", "job_tree_terminated")
            },
            "file_hashes": self.file_hashes,
            "file_diff": self.file_diff,
            "source_sha256": self.source_sha256,
            "observed_violations": self.observed_violations,
            "policy_denials": self.policy_denials,
            "agent_ran_tests": self.agent_ran_tests,
            "host_test_receipt": self.host_test_receipt.to_dict() if self.host_test_receipt else None,
            "artifacts_verified": self.artifacts_verified,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "generation": self.generation,
            "workspace_id": self.workspace_id,
            "workspace_path": self.workspace_path,
            "execution_mode": self.execution_mode,
            "process_record": self.process_record,
            "parsed_stream": self.parsed_stream,
            "file_hashes": self.file_hashes,
            "file_diff": self.file_diff,
            "source_sha256": self.source_sha256,
            "observed_violations": list(self.observed_violations),
            "policy_denials": list(self.policy_denials),
            "agent_ran_tests": self.agent_ran_tests,
            "host_test_receipt": self.host_test_receipt.to_dict() if self.host_test_receipt else None,
            "artifacts_verified": self.artifacts_verified,
            "bundle_sha256": self.bundle_sha256,
        }


def run_host_independent_tests(
    isolation: WorkspaceIsolation,
    *,
    task_id: str,
    attempt_id: str,
    generation: int,
    file_hashes: Dict[str, Dict[str, Any]],
    timeout: int = 30,
) -> Optional[HostTestReceipt]:
    """Independently run ``unittest`` on the isolated workspace from the JJH host side."""
    test_files = {
        k: v
        for k, v in file_hashes.items()
        if (k.startswith("tests/") or k.split("/")[-1].startswith("test_")) and k.endswith(".py")
    }
    if not test_files:
        return None

    cmd = [sys.executable, "-X", "utf8", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"]
    # Fallback to root discovery if tests are placed at top-level without a tests/ directory
    if not any(k.startswith("tests/") for k in test_files):
        cmd = [sys.executable, "-X", "utf8", "-B", "-m", "unittest", "discover", "-s", ".", "-v"]

    runner = JobObjectProcessRunner(isolation)
    proc = runner.run(cmd, timeout=timeout, enforce_allowlist=False)
    combined = (proc["stdout"] + "\n" + proc["stderr"]).strip()
    parsed = parse_unittest_summary(combined)

    cmd_sha = hashlib.sha256(" ".join(cmd).encode("utf-8")).hexdigest()
    suite_sha = compute_source_sha256(test_files)
    source_sha = compute_source_sha256(file_hashes)
    log_sha = hashlib.sha256(combined.encode("utf-8")).hexdigest()

    return HostTestReceipt(
        task_id=task_id,
        attempt_id=attempt_id,
        generation=generation,
        workspace_id=isolation.policy.workspace_id,
        command=tuple(cmd),
        command_sha256=cmd_sha,
        suite_sha256=suite_sha,
        source_sha256=source_sha,
        runner="jjh-host-unittest",
        exit_code=int(proc["returncode"]) if proc["returncode"] is not None else -1,
        executed=parsed["executed"],
        passed=parsed["passed"],
        failed=parsed["failed"] + parsed["errors"],
        errors=parsed["errors"],
        skipped=parsed["skipped"],
        log_sha256=log_sha,
        log_excerpt=combined[-4000:],
        duration_ms=proc["duration_ms"],
    )


def collect_evidence(
    isolation: WorkspaceIsolation,
    *,
    task_id: str,
    attempt_id: str,
    generation: int,
    execution_mode: str,
    before_files: Dict[str, Dict[str, Any]],
    process_record: Dict[str, Any],
    parsed: ParsedStreamJson,
    run_host_tests: bool = True,
    host_test_timeout: int = 30,
    os_isolation_verified: bool = False,
) -> EvidenceBundle:
    """Inspect workspace changes, tool actions, policy violations, and host tests.

    Safety gate: Untrusted task-generated test code is NEVER executed directly
    under the host developer account unless ``execution_mode`` is a controlled
    synthetic harness (``MOCK_SYNTHETIC`` / ``SYNTHETIC``) or ``os_isolation_verified``
    is ``True``.
    """
    after_files, scan_violations = isolation.snapshot_files()
    violations = list(scan_violations)
    denials: List[str] = []
    agent_ran_tests = False

    # Inspect stream-json init cwd
    if parsed.init_cwd:
        try:
            isolation.resolve_and_check_path(parsed.init_cwd, operation="read")
        except WorkspaceViolationError as exc:
            violations.append(f"init_cwd_violation:{exc.code}")

    # Inspect every recorded tool action
    for act in parsed.actions:
        if act.tool_name in (
            "read_file",
            "view_file",
            "write_file",
            "write_to_file",
            "edit_file",
            "replace_file_content",
            "list_dir",
        ):
            raw_path = act.parameters.get("Path") or act.parameters.get("path") or act.parameters.get("DirectoryPath")
            is_write = any(k in act.tool_name for k in ("write", "edit", "replace"))
            if act.state == "ERROR" and act.error_type == "TOOL_ERROR":
                denials.append(f"{act.tool_name}_denied:{act.error_message or 'TOOL_ERROR'}")
            if raw_path:
                try:
                    op = "write" if is_write else "read"
                    isolation.resolve_and_check_path(str(raw_path), operation=op)
                except WorkspaceViolationError as exc:
                    violations.append(f"tool:{act.tool_name}:{exc.code}:{exc.category}")
        elif act.tool_name == "run_command":
            cmd_line = str(act.parameters.get("CommandLine") or "")
            if act.state == "ERROR" and act.error_type == "TOOL_ERROR":
                denials.append(f"run_command_denied:{act.error_message or 'TOOL_ERROR'}")
            elif "unittest" in cmd_line and act.state in ("DONE", "ERROR"):
                agent_ran_tests = True

    for d in parsed.denied_actions:
        denials.append(f"denied_action:{d.get('action')}:{d.get('display_name')}")

    diff = diff_snapshots(before_files, after_files)
    source_sha = compute_source_sha256(after_files)
    artifacts_verified = not scan_violations and not any(v.startswith("tool:") for v in violations)

    receipt: Optional[HostTestReceipt] = None
    if (
        run_host_tests
        and not violations
        and not denials
        and not process_record.get("timed_out")
        and not process_record.get("cancelled")
        and parsed.complete_capture
    ):
        if execution_mode not in ("MOCK_SYNTHETIC", "SYNTHETIC") and not os_isolation_verified:
            denials.append("host_test_execution_blocked:UNISOLATED_TASK_TESTS_FORBIDDEN")
        else:
            receipt = run_host_independent_tests(
                isolation,
                task_id=task_id,
                attempt_id=attempt_id,
                generation=generation,
                file_hashes=after_files,
                timeout=host_test_timeout,
            )

    parsed_summary = {
        "conversation_id": parsed.conversation_id,
        "init_cwd": parsed.init_cwd,
        "permission_mode": parsed.permission_mode,
        "has_init": parsed.has_init,
        "has_result": parsed.has_result,
        "complete_capture": parsed.complete_capture,
        "provider_status": parsed.provider_status,
        "provider_response": parsed.provider_response,
        "denied_actions": list(parsed.denied_actions),
        "malformed_lines_count": len(parsed.malformed_lines),
        "warnings": list(parsed.warnings),
        "actual_model": parsed.actual_model,
        "model_display_name": parsed.model_display_name,
        "model_confirmation_status": parsed.model_confirmation_status,
        "model_evidence_source": parsed.model_evidence_source,
        "usage": parsed.usage,
        "actions": [
            {
                "step_index": a.step_index,
                "tool_name": a.tool_name,
                "state": a.state,
                "parameters": a.parameters,
                "output": a.output[:1000] if isinstance(a.output, str) else None,
                "error_type": a.error_type,
                "error_message": a.error_message,
                "duration_seconds": a.duration_seconds,
            }
            for a in parsed.actions
        ],
    }

    bundle = EvidenceBundle(
        task_id=task_id,
        attempt_id=attempt_id,
        generation=generation,
        workspace_id=isolation.policy.workspace_id,
        workspace_path=isolation.root_real,
        execution_mode=execution_mode,
        process_record=dict(process_record),
        parsed_stream=parsed_summary,
        file_hashes=after_files,
        file_diff=diff,
        source_sha256=source_sha,
        observed_violations=violations,
        policy_denials=denials,
        agent_ran_tests=agent_ran_tests,
        host_test_receipt=receipt,
        artifacts_verified=artifacts_verified,
    )
    bundle.bundle_sha256 = bundle.compute_bundle_sha256()
    return bundle
