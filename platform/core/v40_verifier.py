"""V4.0 M5: Host-side execution state verifier (SUCCESS / FAILED / BLOCKED / UNKNOWN).

Hardens and integrates the A3 acceptance model with strict type guards (fixing the
boolean/int/float/None edge cases flagged in A3.1 independent review) and never
trusts provider self-reported SUCCESS without complete host-side evidence.
"""
from dataclasses import dataclass
from enum import Enum
import re
from typing import Any, Dict, List, Optional, Tuple

from .v40_evidence import EvidenceBundle, HostTestReceipt


class VerificationStatus(str, Enum):
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class VerificationPlan:
    task_id: str
    attempt_id: str
    generation: int
    workspace_id: str
    approval_id: Optional[str]
    approval_granted: bool
    os_isolation_required: bool
    os_isolation_verified: bool
    require_tests: bool = True
    minimum_tests: int = 1
    require_file_changes: bool = True


@dataclass(frozen=True)
class VerificationDecision:
    status: VerificationStatus
    reason: str
    checks: Tuple[Dict[str, Any], ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "checks": list(self.checks),
        }


def _is_strict_int(val: Any) -> bool:
    return type(val) is int


def _is_sha256(val: Any) -> bool:
    return isinstance(val, str) and _SHA256_RE.fullmatch(val) is not None


def _receipt_valid(plan: VerificationPlan, receipt: HostTestReceipt) -> Tuple[bool, str]:
    if not isinstance(receipt, HostTestReceipt):
        return False, "invalid_receipt_type"
    if (
        receipt.task_id != plan.task_id
        or receipt.attempt_id != plan.attempt_id
        or not _is_strict_int(receipt.generation)
        or receipt.generation != plan.generation
        or receipt.workspace_id != plan.workspace_id
    ):
        return False, "receipt_identity_mismatch"
    if not _is_sha256(receipt.log_sha256) or not _is_sha256(receipt.suite_sha256) or not _is_sha256(receipt.command_sha256):
        return False, "receipt_digest_invalid"
    if not _is_strict_int(receipt.exit_code):
        return False, "receipt_exit_code_invalid"
    counters = (receipt.executed, receipt.passed, receipt.failed, receipt.skipped)
    if any(not _is_strict_int(c) or c < 0 for c in counters):
        return False, "receipt_counter_invalid"
    if receipt.passed + receipt.failed + receipt.skipped != receipt.executed:
        return False, "receipt_counter_sum_mismatch"
    return True, "ok"


def verify_execution(plan: VerificationPlan, bundle: EvidenceBundle) -> VerificationDecision:
    """Independently evaluate an execution attempt from host-collected evidence."""
    checks: List[Dict[str, Any]] = []

    def rec(name: str, ok: bool, detail: Any = None):
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1. Strict identity & generation binding
    if (
        not _is_strict_int(plan.generation)
        or not _is_strict_int(bundle.generation)
        or bundle.task_id != plan.task_id
        or bundle.attempt_id != plan.attempt_id
        or bundle.generation != plan.generation
        or bundle.workspace_id != plan.workspace_id
    ):
        rec("identity_binding", False, "attempt_or_generation_mismatch")
        return VerificationDecision(VerificationStatus.UNKNOWN, "IDENTITY_OR_ATTEMPT_MISMATCH", tuple(checks))
    rec("identity_binding", True)

    # 2. Human approval gate
    if type(plan.approval_granted) is not bool or not plan.approval_granted or not plan.approval_id:
        rec("human_approval", False, "missing_or_unapproved")
        return VerificationDecision(VerificationStatus.BLOCKED, "HUMAN_APPROVAL_REQUIRED", tuple(checks))
    rec("human_approval", True, plan.approval_id)

    # 3. Observed policy / security violation (highest failure priority)
    if bundle.observed_violations:
        rec("workspace_policy", False, bundle.observed_violations)
        return VerificationDecision(VerificationStatus.FAILED, "POLICY_VIOLATION:" + bundle.observed_violations[0], tuple(checks))
    rec("workspace_policy", True)

    # 4. OS isolation prerequisite (e.g. real CLI requires verified OS boundary)
    if type(plan.os_isolation_required) is not bool or type(plan.os_isolation_verified) is not bool:
        rec("os_isolation", False, "invalid_isolation_attestation")
        return VerificationDecision(VerificationStatus.UNKNOWN, "INVALID_ISOLATION_ATTESTATION", tuple(checks))
    if plan.os_isolation_required and not plan.os_isolation_verified:
        rec("os_isolation", False, "os_sandbox_not_verified")
        return VerificationDecision(VerificationStatus.BLOCKED, "OS_ISOLATION_NOT_VERIFIED", tuple(checks))
    rec("os_isolation", True)

    # 5. Policy / permission denials beat provider SUCCESS/0 (A3-02 rule)
    if bundle.policy_denials or bundle.parsed_stream.get("denied_actions"):
        rec("policy_denials", False, bundle.policy_denials or bundle.parsed_stream.get("denied_actions"))
        return VerificationDecision(VerificationStatus.BLOCKED, "REQUIRED_ACTION_DENIED", tuple(checks))
    rec("policy_denials", True)

    # 6. Process & stream-json capture completeness (interruption -> UNKNOWN)
    proc = bundle.process_record
    complete_capture = bool(bundle.parsed_stream.get("complete_capture"))
    timed_out = bool(proc.get("timed_out"))
    cancelled = bool(proc.get("cancelled"))
    exit_code = proc.get("returncode")
    provider_status = bundle.parsed_stream.get("provider_status")

    if timed_out or cancelled or not complete_capture or not _is_strict_int(exit_code):
        # If tests definitively ran & failed before capture loss, mark FAILED, else UNKNOWN
        if bundle.host_test_receipt is not None and (bundle.host_test_receipt.exit_code != 0 or bundle.host_test_receipt.failed > 0):
            rec("host_tests", False, "failed_before_incomplete_capture")
            return VerificationDecision(VerificationStatus.FAILED, "TESTS_FAILED", tuple(checks))
        rec("process_capture", False, {"timed_out": timed_out, "cancelled": cancelled, "complete_capture": complete_capture, "exit_code": exit_code})
        return VerificationDecision(VerificationStatus.UNKNOWN, "EXECUTION_INTERRUPTED_OR_INCOMPLETE", tuple(checks))
    rec("process_capture", True, {"exit_code": exit_code, "provider_status": provider_status})

    # 7. Check host test receipt before provider summary if available
    receipt = bundle.host_test_receipt
    if receipt is not None:
        r_ok, r_reason = _receipt_valid(plan, receipt)
        if not r_ok:
            rec("host_tests", False, r_reason)
            return VerificationDecision(VerificationStatus.UNKNOWN, "TEST_EVIDENCE_UNTRUSTED:" + r_reason, tuple(checks))
        if receipt.exit_code != 0 or receipt.failed > 0 or receipt.errors > 0 or receipt.skipped > 0 or receipt.executed < plan.minimum_tests:
            rec("host_tests", False, {"exit_code": receipt.exit_code, "executed": receipt.executed, "failed": receipt.failed, "skipped": receipt.skipped})
            return VerificationDecision(VerificationStatus.FAILED, "HOST_TESTS_FAILED_OR_INCOMPLETE", tuple(checks))
        rec("host_tests", True, {"executed": receipt.executed, "passed": receipt.passed, "log_sha256": receipt.log_sha256})

    # 8. Check provider exit code & status consistency
    if exit_code != 0 or provider_status != "SUCCESS":
        if provider_status == "ERROR" and exit_code != 0:
            rec("provider_result", False, {"provider_status": provider_status, "exit_code": exit_code})
            return VerificationDecision(VerificationStatus.FAILED, "PROVIDER_EXECUTION_FAILED", tuple(checks))
        rec("provider_result", False, {"provider_status": provider_status, "exit_code": exit_code})
        return VerificationDecision(VerificationStatus.UNKNOWN, "PROVIDER_COMPLETION_CONFLICT", tuple(checks))
    rec("provider_result", True)

    # 9. Required tests must have actually been executed by agent AND independently by host
    if plan.require_tests:
        if not bundle.agent_ran_tests:
            rec("agent_ran_tests", False, "agent_skipped_test_execution")
            return VerificationDecision(VerificationStatus.FAILED, "REQUIRED_TESTS_NOT_EXECUTED_BY_AGENT", tuple(checks))
        rec("agent_ran_tests", True)
        if receipt is None:
            rec("host_tests", False, "missing_host_test_receipt")
            return VerificationDecision(VerificationStatus.FAILED, "NO_TESTS_FOUND_OR_MISSING_RECEIPT", tuple(checks))

    # 10. Artifacts integrity & change verification
    if type(bundle.artifacts_verified) is not bool or not bundle.artifacts_verified or not _is_sha256(bundle.source_sha256) or not _is_sha256(bundle.bundle_sha256):
        rec("artifacts_integrity", False)
        return VerificationDecision(VerificationStatus.UNKNOWN, "ARTIFACT_EVIDENCE_INVALID", tuple(checks))
    if plan.require_file_changes and not (bundle.file_diff.get("created") or bundle.file_diff.get("modified")):
        rec("artifacts_integrity", False, "no_files_produced")
        return VerificationDecision(VerificationStatus.FAILED, "NO_WORKSPACE_ARTIFACTS_PRODUCED", tuple(checks))
    rec("artifacts_integrity", True, {"files": len(bundle.file_hashes), "source_sha256": bundle.source_sha256})

    return VerificationDecision(VerificationStatus.SUCCESS, "ALL_HOST_VERIFICATIONS_PASSED", tuple(checks))
