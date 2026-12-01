"""V4.0 M1: Antigravity Candidate Executor Adapter.

Implements the eight required adapter operations:
  * register_agent()
  * get_capabilities()
  * health_check()
  * submit_task()
  * get_task_status()
  * collect_result()
  * collect_evidence()
  * cancel_task()
"""
import threading
from typing import Any, Dict, Optional

from .service import APIError, PROJECT
from .v40_antigravity_cli import (
    CliInspection,
    build_print_command,
    inspect_installed_cli,
    parse_stream_json,
)
from .v40_control_plane import TaskPackage, V40ControlPlane
from .v40_evidence import EvidenceBundle, collect_evidence, compute_source_sha256
from .v40_workspace import JobObjectProcessRunner, assess_windows_isolation


class AntigravityAdapter:
    """Candidate execution adapter bridging JJH Builds V4.0 and Antigravity CLI."""

    def __init__(
        self,
        control_plane: V40ControlPlane,
        *,
        candidate_token: str,
        gateway_token: Optional[str] = None,
        reader_token: Optional[str] = None,
        mode: str = "real_cli",
        cli_path: Optional[str] = None,
    ):
        if mode not in ("real_cli", "synthetic_cli_harness"):
            raise ValueError("INVALID_ADAPTER_MODE")
        self._cp = control_plane
        self._candidate_token = candidate_token
        self._gateway_token = gateway_token
        self._reader_token = reader_token or candidate_token
        self.mode = mode
        self._cli_path = cli_path
        self._last_inspection: Optional[CliInspection] = control_plane.cli_inspection
        self._last_isolation: Dict[str, Any] = control_plane.isolation_assessment

    # ------------------------------------------------------------- M1 8 methods
    def register_agent(self) -> Dict[str, Any]:
        """Register ``antigravity-candidate`` in JJH Agent Registry (M2)."""
        exec_mode = "MOCK_SYNTHETIC" if self.mode == "synthetic_cli_harness" else "BLOCKED"
        return self._cp.register_agent(token=self._candidate_token, execution_mode=exec_mode)

    def get_capabilities(self) -> Dict[str, Any]:
        """Return verified CLI capabilities, supported languages, and honest boundaries."""
        insp = self._last_inspection or inspect_installed_cli(self._cli_path)
        self._last_inspection = insp
        iso = assess_windows_isolation()
        self._last_isolation = iso
        return {
            "agent_id": "antigravity-candidate",
            "adapter_mode": self.mode,
            "real_cli_execution": "READY" if iso.get("os_sandbox_ready_for_real_cli") else "BLOCKED",
            "synthetic_harness": "MOCK_SYNTHETIC" if self.mode == "synthetic_cli_harness" else "AVAILABLE_FOR_TEST",
            "cli_available": insp.available,
            "cli_version": insp.version,
            "cli_binary_path": insp.binary_path,
            "cli_binary_sha256": insp.binary_sha256,
            "supported_flags": sorted(insp.supported_flags),
            "supported_subcommands": sorted(insp.supported_subcommands),
            "supported_languages": ["python"],
            "capabilities": ["python.write", "cli.stream_json.parse", "workspace.isolated"],
            "isolation_assessment": iso,
        }

    def health_check(self) -> Dict[str, Any]:
        """Probe host CLI binary (read-only), OS isolation state, and record heartbeat."""
        insp = inspect_installed_cli(self._cli_path, force_refresh=True)
        self._last_inspection = insp
        iso = assess_windows_isolation()
        self._last_isolation = iso
        hb = self._cp.heartbeat(self._candidate_token, note=f"health:{self.mode}")
        can_run_real = bool(insp.available and iso.get("os_sandbox_ready_for_real_cli"))
        status = "HEALTHY_MOCK" if (self.mode == "synthetic_cli_harness") else (
            "READY" if can_run_real else "BLOCKED"
        )
        return {
            "agent_id": "antigravity-candidate",
            "status": status,
            "cli_probe": insp.to_dict(),
            "isolation": iso,
            "heartbeat": hb,
        }

    def submit_task(
        self,
        task_package: Dict[str, Any],
        *,
        idempotency_key: str,
        submitter_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Submit or bind a task package via JJH gateway (requires submitter authority)."""
        tok = submitter_token or self._gateway_token
        if not tok:
            raise APIError(403, "SUBMITTER_TOKEN_REQUIRED")
        task_view, replayed = self._cp.create_task(
            tok,
            title=task_package["title"],
            task_description=task_package["task_description"],
            idempotency_key=idempotency_key,
            project_id=task_package.get("project_id", PROJECT),
            requested_model=task_package.get("requested_model", "default"),
            allowed_paths=task_package.get("allowed_paths", (".",)),
            allowed_commands=task_package.get("allowed_commands", ("python", "py", "unittest")),
            timeout=int(task_package.get("timeout", 30)),
            max_attempts=int(task_package.get("max_attempts", 2)),
            require_tests=bool(task_package.get("require_tests", True)),
            minimum_tests=int(task_package.get("minimum_tests", 1)),
            approval_required=bool(task_package.get("approval_required", True)),
            workspace_id=task_package.get("workspace_id"),
        )
        return {"task": task_view, "replayed": replayed}

    def get_task_status(self, task_id: str) -> Dict[str, Any]:
        """Query authoritative task state + latest V4.0 verification attempt."""
        task = self._cp.gw.get_task(self._reader_token, task_id)
        pkg = self._cp.get_task_package(self._reader_token, task_id)
        with self._cp.gw.transaction() as conn:
            attempts = [
                {
                    "attempt_id": r["attempt_id"],
                    "generation": r["generation"],
                    "verifier_status": r["verifier_status"],
                    "verifier_reason": r["verifier_reason"],
                    "reconciliation_state": r["reconciliation_state"],
                    "provider_conversation_id": r["provider_conversation_id"],
                    "requested_model": r["requested_model"],
                    "actual_model": r["actual_model"],
                    "model_confirmation_status": r["model_confirmation_status"],
                    "started_at": r["started_at"],
                    "finished_at": r["finished_at"],
                }
                for r in conn.execute(
                    "SELECT * FROM v40_execution_attempts WHERE task_id=? ORDER BY generation DESC",
                    (task_id,),
                ).fetchall()
            ]
        return {
            "task_id": task_id,
            "state": task["state"],
            "revision": task["revision"],
            "approval_id": pkg.approval_id,
            "workspace_id": pkg.workspace_id,
            "latest_attempt": attempts[0] if attempts else None,
            "attempts": attempts,
        }

    def collect_result(self, task_id: str) -> Dict[str, Any]:
        """Collect authoritative task result (only once task reaches ``succeeded``)."""
        return self._cp.gw.get_result(self._reader_token, task_id)

    def collect_evidence(
        self,
        task_id: str,
        attempt_id: Optional[str] = None,
        *,
        admin_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retrieve host-verified evidence bundle & SHA-256 records for an attempt."""
        tok = admin_token or self._reader_token
        if attempt_id is None:
            status = self.get_task_status(task_id)
            if not status["attempts"]:
                raise APIError(404, "EVIDENCE_NOT_FOUND")
            attempt_id = status["attempts"][0]["attempt_id"]
        return self._cp.get_attempt_detail(tok, attempt_id)

    def cancel_task(
        self,
        task_id: str,
        reason: str = "TASK_CANCELLED",
        *,
        operator_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Cancel task and terminate active sandbox process tree if running."""
        tok = operator_token or self._gateway_token
        if not tok:
            raise APIError(403, "CANCEL_TOKEN_REQUIRED")
        return self._cp.cancel_active_task(tok, task_id, reason=reason)

    # ------------------------------------------------------------- execution driver
    def execute_task(
        self,
        task_id: str,
        *,
        scenario: str = "normal",
        conversation_id: Optional[str] = None,
        escape_target: Optional[str] = None,
        junction_rel: Optional[str] = None,
        timeout_override: Optional[int] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Claim an approved task, execute in isolated workspace, and submit for host verification."""
        claimed = self._cp.claim_task_for_candidate(self._candidate_token, task_id=task_id)
        if claimed is None:
            raise APIError(409, "TASK_NOT_CLAIMABLE")

        attempt_id = claimed["attempt_id"]
        generation = claimed["generation"]
        pkg_dict = dict(claimed["task_package"])
        pkg_dict["allowed_paths"] = tuple(pkg_dict["allowed_paths"])
        pkg_dict["allowed_commands"] = tuple(pkg_dict["allowed_commands"])
        pkg = TaskPackage(**pkg_dict)
        isolation = self._cp.workspace_isolation_for(task_id)
        before_files, _ = isolation.snapshot_files()

        if self.mode == "real_cli":
            insp = self._last_inspection or inspect_installed_cli(self._cli_path)
            iso = self._last_isolation or assess_windows_isolation()
            cli_cmd_preview = None
            if insp.available:
                cli_cmd_preview = build_print_command(
                    insp,
                    prompt=pkg.task_description,
                    sandbox=True,
                    new_project=conversation_id is None,
                    conversation_id=conversation_id,
                    disable_slash_commands=True,
                )
            bundle = EvidenceBundle(
                task_id=task_id,
                attempt_id=attempt_id,
                generation=generation,
                workspace_id=pkg.workspace_id,
                workspace_path=isolation.root_real,
                execution_mode="REAL_CLI_BLOCKED",
                process_record={
                    "command": cli_cmd_preview,
                    "pid": None,
                    "returncode": None,
                    "timed_out": False,
                    "cancelled": False,
                    "job_object_used": False,
                    "job_tree_terminated": False,
                    "blocked_before_spawn": True,
                },
                parsed_stream={
                    "conversation_id": conversation_id,
                    "has_init": False,
                    "has_result": False,
                    "complete_capture": False,
                    "provider_status": None,
                    "denied_actions": [],
                },
                file_hashes=before_files,
                file_diff={"created": [], "modified": [], "deleted": []},
                source_sha256=compute_source_sha256(before_files),
                policy_denials=["real_cli_blocked:OS_ISOLATION_NOT_VERIFIED"],
                artifacts_verified=True,
            )
            bundle.bundle_sha256 = bundle.compute_bundle_sha256()
            return self._cp.submit_attempt_delivery(
                self._candidate_token,
                task_id=task_id,
                attempt_id=attempt_id,
                generation=generation,
                bundle=bundle,
                os_isolation_required=True,
                os_isolation_verified=bool(iso.get("os_sandbox_ready_for_real_cli", False)),
            )

        import sys
        from pathlib import Path
        runner = JobObjectProcessRunner(isolation)
        cancel_ev = cancel_event or threading.Event()
        self._cp._active_cancels[task_id] = cancel_ev
        try:
            cmd = [
                sys.executable,
                "-X",
                "utf8",
                "-B",
                "-m",
                "core.v40_synthetic_cli",
                "--scenario",
                scenario,
                "--workspace",
                isolation.root_real,
            ]
            if conversation_id:
                cmd.extend(["--conversation", conversation_id])
            if escape_target:
                cmd.extend(["--escape-target", escape_target])
            if junction_rel:
                cmd.extend(["--junction-rel", junction_rel])

            eff_timeout = timeout_override if timeout_override is not None else pkg.timeout
            proc_record = runner.run(
                cmd,
                timeout=eff_timeout,
                cancel_event=cancel_ev,
                enforce_allowlist=True,
                extra_env={"PYTHONPATH": str(Path(__file__).resolve().parent.parent)},
            )
        finally:
            self._cp._active_cancels.pop(task_id, None)

        parsed = parse_stream_json(proc_record.get("stdout", ""))
        bundle = collect_evidence(
            isolation,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            execution_mode="MOCK_SYNTHETIC",
            before_files=before_files,
            process_record=proc_record,
            parsed=parsed,
            run_host_tests=True,
            host_test_timeout=pkg.timeout,
            os_isolation_verified=False,
        )
        return self._cp.submit_attempt_delivery(
            self._candidate_token,
            task_id=task_id,
            attempt_id=attempt_id,
            generation=generation,
            bundle=bundle,
            os_isolation_required=False,
            os_isolation_verified=False,
        )
