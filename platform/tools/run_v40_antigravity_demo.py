"""Reproducible G5 Antigravity Integration MVP end-to-end demonstration.

Executes inside an isolated temporary state & sandbox directory:
1. Probes the real installed ``agy.exe`` CLI (read-only ``--version`` / ``--help``)
   and runs the Windows OS isolation assessment.
2. Proves that ``mode="real_cli"`` fails closed as ``BLOCKED`` when OS isolation
   is not verified for built-in file tools.
3. Executes the 10-step synthetic integration flow in an isolated workspace:
   task creation -> human approval -> adapter claim -> Python project creation ->
   unit tests -> host-side independent unittest verification & SHA-256 bundle ->
   awaiting_review -> independent human acceptance -> succeeded + audit trail.

Usage:
    py -3 -X utf8 -B tools\\run_v40_antigravity_demo.py
"""
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.service import Platform  # noqa: E402
from core.v24_platform import PlatformV24  # noqa: E402
from core.v40_antigravity_adapter import AntigravityAdapter  # noqa: E402
from core.v40_antigravity_cli import inspect_installed_cli  # noqa: E402
from core.v40_control_plane import V40ControlPlane  # noqa: E402
from core.v40_workspace import assess_windows_isolation  # noqa: E402


def main() -> int:
    cli_info = inspect_installed_cli()
    iso_info = assess_windows_isolation()

    with TemporaryDirectory(prefix="jjh-v40-demo-") as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        state_dir.mkdir()
        sandbox_dir = root / "sandboxes"

        tokens = {
            s: secrets.token_urlsafe(32)
            for s in (
                "grokbot",
                "codex",
                "deepseek",
                "claude-cage",
                "mock-agent",
                "chatgpt-review",
                "operator",
                "antigravity-candidate",
            )
        }
        platform = Platform(state_dir)
        try:
            gw = PlatformV24(platform, tokens=tokens, enable_v40=True)
            cp_blocked = V40ControlPlane(
                gw,
                sandbox_base=sandbox_dir,
                cli_inspection=cli_info,
                isolation_assessment=iso_info,
                candidate_token=tokens["antigravity-candidate"],
                execution_mode="BLOCKED",
            )
            gw.v40 = cp_blocked

            # Part A: Real CLI gate proves Fail-Closed BLOCKED
            real_adapter = AntigravityAdapter(
                cp_blocked,
                candidate_token=tokens["antigravity-candidate"],
                gateway_token=tokens["operator"],
                reader_token=tokens["operator"],
                mode="real_cli",
            )
            t_blocked = real_adapter.submit_task(
                {"title": "Real CLI safety gate check", "task_description": "Verify fail-closed block"},
                idempotency_key="demo-real-blocked-01",
                submitter_token=tokens["grokbot"],
            )["task"]["task_id"]
            cp_blocked.approve_task(tokens["chatgpt-review"], t_blocked, approved=True)
            blocked_res = real_adapter.execute_task(t_blocked)

            # Part B: Synthetic CLI Harness 10-step E2E demonstration
            cp_synth = V40ControlPlane(
                gw,
                sandbox_base=sandbox_dir,
                cli_inspection=cli_info,
                isolation_assessment=iso_info,
                candidate_token=tokens["antigravity-candidate"],
                execution_mode="MOCK_SYNTHETIC",
            )
            gw.v40 = cp_synth
            synth_adapter = AntigravityAdapter(
                cp_synth,
                candidate_token=tokens["antigravity-candidate"],
                gateway_token=tokens["operator"],
                reader_token=tokens["operator"],
                mode="synthetic_cli_harness",
            )
            submitted = synth_adapter.submit_task(
                {
                    "title": "Build isolated mini_calc Python package",
                    "task_description": "Create mini_calc with unit tests and README inside isolated workspace",
                },
                idempotency_key="demo-synth-normal-01",
                submitter_token=tokens["grokbot"],
            )
            task_id = submitted["task"]["task_id"]
            approved = cp_synth.approve_task(tokens["chatgpt-review"], task_id, approved=True)
            delivered = synth_adapter.execute_task(task_id, scenario="normal")
            evidence = synth_adapter.collect_evidence(task_id, delivered["attempt_id"])
            accepted = cp_synth.accept_delivery(tokens["chatgpt-review"], task_id, accepted=True)
            audit_types = [
                e["type"]
                for e in reversed(gw.admin_audit(tokens["operator"], limit=200))
                if e["task_id"] == task_id
            ]

            report = {
                "real_cli_probe": cli_info.to_dict(),
                "windows_isolation_assessment": iso_info,
                "part_a_real_cli_gate": {
                    "label": "REAL_GATE_BLOCKED",
                    "task_id": t_blocked,
                    "verifier_status": blocked_res["verifier_status"],
                    "verifier_reason": blocked_res["verifier_reason"],
                },
                "part_b_synthetic_e2e": {
                    "label": "MOCK_SYNTHETIC_HARNESS_WITH_REAL_HOST_VERIFICATION",
                    "task_id": task_id,
                    "workspace_id": submitted["task"]["workspace_id"],
                    "approval_id": approved["approval_id"],
                    "attempt_id": delivered["attempt_id"],
                    "generation": delivered["generation"],
                    "post_execution_state": delivered["task_state"],
                    "verifier_status": delivered["verifier_status"],
                    "final_state": accepted["state"],
                    "bundle_sha256": evidence["evidence"]["bundle_sha256"],
                    "file_hashes": evidence["evidence"]["file_hashes"],
                    "host_test_receipt": evidence["evidence"]["test_receipt"],
                    "audit_event_sequence": audit_types,
                },
            }
            print(json.dumps(report, indent=2, ensure_ascii=False))
            assert blocked_res["verifier_status"] == "BLOCKED"
            assert delivered["verifier_status"] == "SUCCESS"
            assert delivered["task_state"] == "awaiting_review"
            assert accepted["state"] == "succeeded"
        finally:
            platform.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
