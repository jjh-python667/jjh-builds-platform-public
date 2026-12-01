"""Independent synthetic coverage of the V2.7 infrastructure layer.

The suite covers the Claude Cage policy/mock-runner contract and the worker
manifest/lifecycle-plan contract with stdlib only.  Every case is offline and
synthetic: no worker, VM, container, cloud instance, network call or real
secret is involved, and the last test class proves that by scanning the two
``core/v27_*.py`` modules themselves.
"""

import ast
import io
import json
from pathlib import Path
import re
import unittest

from core.v27_cage import (
    CAPABILITIES,
    CagePolicyError,
    CageRequest,
    IsolationPolicy,
    LocalMockCage,
    describe_capabilities,
    normalize_relative_path,
    normalize_workspace_root,
    validate_policy,
    validate_request,
)
from core.v27_workers import (
    BLOCKED,
    FORBIDDEN_TOOLCHAINS,
    OWNER_APPROVAL_REQUIRED,
    PLAN_ONLY,
    T2_APPROVAL_REQUIRED,
    WORKER_KINDS,
    CloudWorkerManifest,
    CostModel,
    LinuxWorkerManifest,
    ManifestError,
    OwnerApproval,
    ResourceBudget,
    SnapshotPolicy,
    WindowsVmWorkerManifest,
    WorkerRegistry,
    estimate_monthly_cost,
    is_owner_approval_valid,
    plan_worker,
    validate_manifest,
)

ROOT = Path(__file__).resolve().parents[1]
CAGE_MODULE = ROOT / "core" / "v27_cage.py"
WORKER_MODULE = ROOT / "core" / "v27_workers.py"

WORKSPACE = "/workspace/jjh/cage-01"


def make_policy(**overrides):
    spec = {
        "workspace_root": WORKSPACE,
        "allowed_write_paths": ("out", "logs/run-1"),
        "env_allowlist": ("LANG", "TZ"),
        "network_policy": "deny",
        "cpu_seconds": 30,
        "memory_mb": 256,
        "wall_seconds": 60,
        "cleanup": True,
    }
    spec.update(overrides)
    return IsolationPolicy(**spec)


def make_request(**overrides):
    spec = {
        "task_id": "task-001",
        "workspace_root": WORKSPACE,
        "command": ("mock-task", "--synthetic-task"),
        "env": {"LANG": "C.UTF-8"},
        "write_paths": ("out", "logs/run-1"),
        "simulate": "success",
        "cpu_seconds": 5,
        "memory_mb": 64,
        "wall_seconds": 10,
        "cleanup": True,
    }
    spec.update(overrides)
    return CageRequest(**spec)


def make_linux_manifest(**overrides):
    spec = {
        "manifest_id": "worker-linux-01",
        "toolchains": ("bash", "git", "python3.11"),
        "workspace_root": "/workspace/jjh/worker-linux-01",
        "resource_budget": ResourceBudget(
            cpu_seconds=600, memory_mb=2048, disk_mb=10240, wall_seconds=3600
        ),
        "snapshot_policy": SnapshotPolicy(
            enabled=True,
            interval_minutes=30,
            retain_count=5,
            target_ref="snapshot://jjh/linux-01",
        ),
        "heartbeat_seconds": 30,
        "approval_required": True,
        "network_egress": "deny",
        "secrets_ref": "vault://jjh/worker-linux-01",
        "distro": "ubuntu-22.04",
    }
    spec.update(overrides)
    return LinuxWorkerManifest(**spec)


def make_vm_manifest(**overrides):
    spec = {
        "manifest_id": "worker-vm-01",
        "toolchains": ("powershell-7", "git", "python3.11"),
        "workspace_root": r"${GUEST_WORK_ROOT}\jjh-vm-01",
        "resource_budget": ResourceBudget(
            cpu_seconds=1200, memory_mb=8192, disk_mb=51200, wall_seconds=7200
        ),
        "snapshot_policy": SnapshotPolicy(
            enabled=True,
            interval_minutes=60,
            retain_count=7,
            target_ref="snapshot://jjh/vm-01",
        ),
        "heartbeat_seconds": 60,
        "approval_required": True,
        "network_egress": "deny",
        "secrets_ref": "vault://jjh/worker-vm-01",
        "hypervisor": "hyper-v",
        "vm_image_ref": "image://jjh/windows-11-base",
        "t2_approval_ref": "",
        "vm_cpu_count": 4,
        "vm_memory_mb": 8192,
    }
    spec.update(overrides)
    return WindowsVmWorkerManifest(**spec)


def make_cloud_manifest(**overrides):
    spec = {
        "manifest_id": "worker-cloud-01",
        "toolchains": ("bash", "git", "python3.11"),
        "workspace_root": "/workspace/jjh/worker-cloud-01",
        "resource_budget": ResourceBudget(
            cpu_seconds=900, memory_mb=4096, disk_mb=20480, wall_seconds=5400
        ),
        "snapshot_policy": SnapshotPolicy(
            enabled=True,
            interval_minutes=120,
            retain_count=7,
            target_ref="backup://jjh/cloud-01",
        ),
        "heartbeat_seconds": 45,
        "approval_required": True,
        "network_egress": "deny",
        "secrets_ref": "vault://jjh/worker-cloud-01",
        "provider": "aws",
        "region": "ap-east-1",
        "instance_class": "c6.large",
        "unit_prices": {
            "instance_hour": 0.10,
            "storage_gb_month": 0.02,
            "snapshot_gb_month": 0.01,
            "egress_gb": 0.08,
        },
        "quantities": {
            "instance_hour": 730,
            "storage_gb_month": 100,
            "snapshot_gb_month": 50,
            "egress_gb": 20,
        },
    }
    spec.update(overrides)
    return CloudWorkerManifest(**spec)


def owner_approval(manifest_id, t2_ref=""):
    return OwnerApproval(
        approved_by="owner-t1",
        approved_at="2026-11-17T18:00:00+08:00",
        scope=manifest_id,
        t2_ref=t2_ref,
    )


class CagePolicyTests(unittest.TestCase):
    """The policy model must accept one safe shape and reject every violation."""

    def test_valid_policy_is_normalised(self):
        normalised = validate_policy(make_policy())
        self.assertEqual(normalised["workspace_root"], WORKSPACE)
        self.assertEqual(normalised["allowed_write_paths"], ("out", "logs/run-1"))
        self.assertEqual(normalised["env_allowlist"], ("LANG", "TZ"))
        self.assertEqual(normalised["network_policy"], "deny")
        self.assertEqual(normalised["memory_mb"], 256)
        self.assertTrue(normalised["cleanup"])
        self.assertEqual(len(normalised["policy_digest"]), 64)

    def test_policy_digest_is_stable_and_sensitive(self):
        first = validate_policy(make_policy())["policy_digest"]
        second = validate_policy(make_policy())["policy_digest"]
        third = validate_policy(make_policy(memory_mb=128))["policy_digest"]
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)

    def test_reject_write_path_traversal(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(allowed_write_paths=("../escape",)))
        self.assertEqual(caught.exception.code, "WORKSPACE_TRAVERSAL")

    def test_reject_absolute_write_path_outside_root(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(allowed_write_paths=("/etc/cron.d/x",)))
        self.assertEqual(caught.exception.code, "PATH_OUTSIDE_ROOT")

    def test_reject_network_requested_when_denied(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(network_policy="allow"))
        self.assertEqual(caught.exception.code, "NETWORK_DENIED")
        self.assertIn("deny", caught.exception.detail)

    def test_reject_resource_beyond_supported_cap(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(cpu_seconds=99999))
        self.assertEqual(caught.exception.code, "RESOURCE_CAP_EXCEEDED")

    def test_reject_non_positive_resource(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(memory_mb=0))
        self.assertEqual(caught.exception.code, "INVALID_RESOURCE")

    def test_reject_missing_cleanup(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy(make_policy(cleanup=False))
        self.assertEqual(caught.exception.code, "MISSING_CLEANUP")

    def test_reject_bad_workspace_roots(self):
        for root in ("/", "workspace/jjh", "${GUEST_WORK_ROOT}\\jjh", "/workspace/../etc"):
            with self.subTest(root=root):
                with self.assertRaises(CagePolicyError):
                    normalize_workspace_root(root)

    def test_reject_non_policy_object(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_policy({"workspace_root": WORKSPACE})
        self.assertEqual(caught.exception.code, "INVALID_POLICY")

    def test_normalize_relative_path_drops_self_segments(self):
        self.assertEqual(normalize_relative_path("out/./run-1", WORKSPACE), "out/run-1")


class CageMockRunnerTests(unittest.TestCase):
    """The mock runner must stay deterministic and never touch the machine."""

    def setUp(self):
        self.cage = LocalMockCage(make_policy())

    def test_policy_accessors(self):
        self.assertEqual(self.cage.policy["workspace_root"], WORKSPACE)
        self.assertEqual(self.cage.policy_digest, validate_policy(make_policy())["policy_digest"])

    def test_success_result_is_structured_and_synthetic(self):
        result = self.cage.run(make_request())
        self.assertEqual(result.status, "success")
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.simulated)
        self.assertFalse(result.process_started)
        self.assertFalse(result.container_started)
        self.assertIsNone(result.reason)
        self.assertIn("[mock] task=task-001", result.stdout)
        self.assertIn("/workspace/jjh/cage-01/out", result.artifacts)
        self.assertIn("/workspace/jjh/cage-01/mock-output.log", result.artifacts)

    def test_success_is_deterministic(self):
        first = self.cage.run(make_request())
        second = self.cage.run(make_request())
        self.assertEqual(first.duration_seconds, second.duration_seconds)
        self.assertEqual(first.stdout, second.stdout)
        self.assertEqual(first.audit["request_digest"], second.audit["request_digest"])
        self.assertEqual([first.audit["sequence"], second.audit["sequence"]], [0, 1])

    def test_timeout_is_simulated_from_request_flag(self):
        result = self.cage.run(make_request(simulate="timeout"))
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.exit_code, 124)
        self.assertEqual(result.duration_seconds, 60.0)
        self.assertEqual(result.reason, "SIMULATED_TIMEOUT")
        self.assertIn("simulated timeout", result.stderr)
        self.assertFalse(result.process_started)

    def test_failure_is_simulated(self):
        result = self.cage.run(make_request(simulate="failure"))
        self.assertEqual(result.status, "failure")
        self.assertEqual(result.exit_code, 1)
        self.assertEqual(result.reason, "SIMULATED_FAILURE")

    def test_cleanup_plan_and_record_per_run(self):
        result = self.cage.run(make_request())
        cleanup = result.cleanup
        self.assertEqual(cleanup["mode"], "ephemeral_reset")
        self.assertTrue(cleanup["verified"])
        self.assertTrue(cleanup["complete"])
        self.assertEqual(len(cleanup["records"]), len(cleanup["targets"]))
        for record in cleanup["records"]:
            self.assertTrue(record["verified"])
            self.assertEqual(record["action"], "discard")

    def test_timeout_cleanup_is_marked_incomplete(self):
        result = self.cage.run(make_request(simulate="timeout"))
        self.assertFalse(result.cleanup["complete"])
        self.assertTrue(result.cleanup["verified"])

    def test_audit_record_is_appended_and_serialisable(self):
        result = self.cage.run(make_request())
        audit = result.audit
        self.assertEqual(audit["sequence"], 0)
        self.assertEqual(audit["status"], "success")
        self.assertEqual(audit["network_policy"], "deny")
        self.assertFalse(audit["process_started"])
        self.assertFalse(audit["container_started"])
        self.assertEqual(audit["limits"]["wall_seconds"], 10.0)
        self.assertEqual(len(self.cage.audit_records()), 1)
        json.dumps(result.to_dict())
        json.dumps(self.cage.audit_records())

    def test_rejected_request_does_not_append_audit(self):
        with self.assertRaises(CagePolicyError):
            self.cage.run(make_request(network=True))
        self.assertEqual(self.cage.audit_records(), [])
        self.assertEqual(self.cage.snapshot()["runs"], 0)

    def test_snapshot_counts_statuses(self):
        self.cage.run(make_request())
        self.cage.run(make_request(task_id="task-002", simulate="timeout"))
        snapshot = self.cage.snapshot()
        self.assertEqual(snapshot["runs"], 2)
        self.assertEqual(snapshot["statuses"], {"success": 1, "timeout": 1})
        self.assertFalse(snapshot["process_started_any"])
        self.assertFalse(snapshot["container_started_any"])

    def test_preflight_reports_no_real_execution(self):
        preflight = self.cage.preflight()
        self.assertTrue(preflight["ready"])
        self.assertFalse(preflight["real_execution"])
        self.assertEqual(preflight["network_policy"], "deny")
        self.assertEqual(
            set(preflight["capabilities"]), {"REAL", "DESIGN", "BLOCKED"}
        )

    def test_run_all_batch(self):
        results = self.cage.run_all([make_request(), make_request(task_id="task-003")])
        self.assertEqual([item.status for item in results], ["success", "success"])
        self.assertEqual(len(self.cage.audit_records()), 2)

    def test_request_network_is_rejected(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(network=True), make_policy())
        self.assertEqual(caught.exception.code, "NETWORK_DENIED")

    def test_request_write_path_outside_allowlist(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(write_paths=("secrets",)), make_policy())
        self.assertEqual(caught.exception.code, "WRITE_PATH_NOT_ALLOWED")

    def test_request_write_path_traversal(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(write_paths=("../escape",)), make_policy())
        self.assertEqual(caught.exception.code, "WORKSPACE_TRAVERSAL")

    def test_request_workspace_mismatch(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(
                make_request(workspace_root="/workspace/jjh/other"), make_policy()
            )
        self.assertEqual(caught.exception.code, "WORKSPACE_MISMATCH")

    def test_request_resource_beyond_policy(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(cpu_seconds=9999), make_policy())
        self.assertEqual(caught.exception.code, "RESOURCE_CAP_EXCEEDED")

    def test_request_missing_cleanup(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(cleanup=False), make_policy())
        self.assertEqual(caught.exception.code, "MISSING_CLEANUP")

    def test_request_env_not_allowlisted(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(env={"PATH": "/usr/bin"}), make_policy())
        self.assertEqual(caught.exception.code, "ENV_VAR_NOT_ALLOWED")

    def test_request_env_value_unsafe(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(env={"LANG": "a\nb"}), make_policy())
        self.assertEqual(caught.exception.code, "ENV_VALUE_UNSAFE")

    def test_request_real_command_is_rejected(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(
                make_request(command=("bash", "-c", "id")), make_policy()
            )
        self.assertEqual(caught.exception.code, "COMMAND_NOT_ALLOWED")

    def test_request_unsafe_command_token(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(command=("mock-task", ";rm")), make_policy())
        self.assertEqual(caught.exception.code, "UNSAFE_COMMAND")

    def test_request_bad_simulation_flag(self):
        with self.assertRaises(CagePolicyError) as caught:
            validate_request(make_request(simulate="explode"), make_policy())
        self.assertEqual(caught.exception.code, "INVALID_REQUEST")

    def test_capability_labels_are_explicit(self):
        labels = describe_capabilities()
        self.assertEqual(set(labels), {"REAL", "DESIGN", "BLOCKED"})
        self.assertEqual(set(CAPABILITIES), set(labels))
        joined = " ".join(labels["BLOCKED"]).lower()
        self.assertIn("real claude cage execution", joined)
        self.assertIn("vm", joined)


class WorkerManifestValidationTests(unittest.TestCase):
    """Static manifest validation: valid, unsafe and gate-blocked shapes."""

    def test_valid_linux_manifest_passes(self):
        report = validate_manifest(make_linux_manifest())
        self.assertTrue(report.ok, [issue.to_dict() for issue in report.issues])
        self.assertEqual(report.kind, "linux_worker")
        self.assertEqual(report.normalized["toolchains"], ("bash", "git", "python3.11"))
        self.assertEqual(report.normalized["network_egress"], "deny")
        self.assertEqual(report.normalized["resource_budget"]["memory_mb"], 2048)

    def test_valid_vm_and_cloud_manifests_pass(self):
        for manifest in (make_vm_manifest(), make_cloud_manifest()):
            with self.subTest(kind=manifest.kind):
                report = validate_manifest(manifest)
                self.assertTrue(report.ok, [issue.to_dict() for issue in report.issues])

    def test_missing_toolchains_rejected(self):
        report = validate_manifest(make_linux_manifest(toolchains=()))
        self.assertFalse(report.ok)
        self.assertIn("TOOLCHAIN_REQUIRED", report.codes())

    def test_forbidden_toolchain_rejected(self):
        report = validate_manifest(make_linux_manifest(toolchains=("bash", "curl")))
        self.assertFalse(report.ok)
        self.assertIn("TOOLCHAIN_FORBIDDEN", report.codes())
        self.assertIn("curl", FORBIDDEN_TOOLCHAINS)

    def test_toolchain_outside_allowlist_rejected(self):
        report = validate_manifest(
            make_linux_manifest(toolchains=("bash", "ruby2.7"))
        )
        self.assertFalse(report.ok)
        self.assertIn("TOOLCHAIN_NOT_ALLOWED", report.codes())

    def test_unsafe_workspace_root_rejected(self):
        report = validate_manifest(
            make_linux_manifest(workspace_root="/workspace/../etc")
        )
        self.assertFalse(report.ok)
        self.assertIn("WORKSPACE_TRAVERSAL", report.codes())

    def test_windows_path_only_for_vm_worker(self):
        report = validate_manifest(make_linux_manifest(workspace_root=r"${GUEST_WORK_ROOT}\jjh"))
        self.assertFalse(report.ok)
        self.assertIn("WORKSPACE_ROOT_INVALID", report.codes())

    def test_resource_cap_exceeded_rejected(self):
        budget = ResourceBudget(
            cpu_seconds=99999, memory_mb=2048, disk_mb=10240, wall_seconds=3600
        )
        report = validate_manifest(make_linux_manifest(resource_budget=budget))
        self.assertFalse(report.ok)
        self.assertIn("RESOURCE_CAP_EXCEEDED", report.codes())

    def test_network_egress_must_be_deny_or_allowlist(self):
        report = validate_manifest(make_linux_manifest(network_egress="open"))
        self.assertFalse(report.ok)
        self.assertIn("NETWORK_EGRESS_UNSAFE", report.codes())

    def test_allowlist_egress_requires_destinations(self):
        report = validate_manifest(
            make_linux_manifest(network_egress="allowlist", egress_allowlist=())
        )
        self.assertFalse(report.ok)
        self.assertIn("EGRESS_ALLOWLIST_REQUIRED", report.codes())

    def test_secrets_reference_only(self):
        report = validate_manifest(
            make_linux_manifest(secrets_ref="sk-<REDACTED>")
        )
        self.assertFalse(report.ok)
        self.assertIn("SECRETS_VALUE_NOT_ALLOWED", report.codes())

    def test_secrets_ref_required(self):
        report = validate_manifest(make_linux_manifest(secrets_ref=""))
        self.assertFalse(report.ok)
        self.assertIn("SECRETS_REF_REQUIRED", report.codes())

    def test_heartbeat_range_enforced(self):
        report = validate_manifest(make_linux_manifest(heartbeat_seconds=9999))
        self.assertFalse(report.ok)
        self.assertIn("HEARTBEAT_INVALID", report.codes())

    def test_vm_requires_snapshot_policy(self):
        snapshot = SnapshotPolicy(
            enabled=False,
            interval_minutes=60,
            retain_count=7,
            target_ref="snapshot://jjh/vm-01",
        )
        report = validate_manifest(make_vm_manifest(snapshot_policy=snapshot))
        self.assertFalse(report.ok)
        self.assertIn("SNAPSHOT_POLICY_REQUIRED", report.codes())

    def test_linux_snapshot_disabled_is_only_a_warning(self):
        snapshot = SnapshotPolicy(
            enabled=False,
            interval_minutes=60,
            retain_count=7,
            target_ref="snapshot://jjh/linux-01",
        )
        report = validate_manifest(make_linux_manifest(snapshot_policy=snapshot))
        self.assertTrue(report.ok)
        self.assertIn("SNAPSHOT_DISABLED", [item.code for item in report.warnings])

    def test_owner_approval_flag_is_mandatory(self):
        report = validate_manifest(make_linux_manifest(approval_required=False))
        self.assertFalse(report.ok)
        self.assertIn(OWNER_APPROVAL_REQUIRED, report.codes())

    def test_cloud_purchase_flag_is_rejected(self):
        report = validate_manifest(make_cloud_manifest(purchase_authorized=True))
        self.assertFalse(report.ok)
        self.assertIn("PURCHASE_NOT_PERMITTED", report.codes())

    def test_unknown_kind_rejected(self):
        manifest = make_linux_manifest()
        manifest.kind = "gpu_worker"
        report = validate_manifest(manifest)
        self.assertFalse(report.ok)
        self.assertIn("UNKNOWN_KIND", report.codes())
        self.assertEqual(WORKER_KINDS, ("linux_worker", "windows_vm_worker", "cloud_worker"))

    def test_non_manifest_rejected(self):
        with self.assertRaises(ManifestError) as caught:
            validate_manifest({"manifest_id": "x"})
        self.assertEqual(caught.exception.code, "INVALID_MANIFEST")


class WorkerLifecyclePlanTests(unittest.TestCase):
    """Plans are ordered data: start/stop/health/cleanup/failure recovery."""

    def test_linux_plan_contains_all_phases_and_no_execution(self):
        plan = plan_worker(
            make_linux_manifest(), owner_approval("worker-linux-01")
        )
        self.assertEqual(plan.status, PLAN_ONLY)
        self.assertIsNone(plan.reason)
        self.assertFalse(plan.executable)
        self.assertEqual(
            set(plan.phases()),
            {"preflight", "start", "health", "stop", "cleanup", "failure_recovery"},
        )
        self.assertTrue(all(step.executed is False for step in plan.steps))
        actions = [step.action for step in plan.steps]
        for expected in (
            "verify_owner_approval",
            "boot_worker",
            "probe_heartbeat",
            "drain_tasks",
            "clean_ephemeral_workspace",
            "restore_snapshot",
            "escalate_to_owner",
        ):
            self.assertIn(expected, actions)
        self.assertEqual([step.order for step in plan.steps], list(range(1, len(plan.steps) + 1)))

    def test_linux_plan_without_approval_is_blocked(self):
        plan = plan_worker(make_linux_manifest())
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)
        self.assertFalse(plan.executable)
        self.assertEqual(plan.steps, ())
        self.assertIn("never becomes ready silently", " ".join(plan.notes))

    def test_plan_without_approval_flag_is_blocked(self):
        plan = plan_worker(
            make_linux_manifest(approval_required=False),
            owner_approval("worker-linux-01"),
        )
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)

    def test_invalid_manifest_plan_is_blocked(self):
        plan = plan_worker(
            make_linux_manifest(toolchains=("bash", "curl")),
            owner_approval("worker-linux-01"),
        )
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, "INVALID_MANIFEST")
        self.assertEqual(plan.steps, ())

    def test_approval_scope_must_match_manifest(self):
        wrong_scope = OwnerApproval(
            approved_by="owner-t1",
            approved_at="2026-11-17T18:00:00+08:00",
            scope="some-other-manifest",
        )
        self.assertFalse(is_owner_approval_valid(wrong_scope, make_linux_manifest()))
        plan = plan_worker(make_linux_manifest(), wrong_scope)
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)

    def test_approval_wildcard_scope_accepted(self):
        wildcard = OwnerApproval(
            approved_by="owner-t1",
            approved_at="2026-11-17T18:00:00+08:00",
            scope="*",
        )
        self.assertTrue(is_owner_approval_valid(wildcard, make_linux_manifest()))
        self.assertEqual(plan_worker(make_linux_manifest(), wildcard).status, PLAN_ONLY)

    def test_plan_is_json_serialisable(self):
        payload = plan_worker(
            make_linux_manifest(), owner_approval("worker-linux-01")
        ).to_dict()
        json.dumps(payload)
        self.assertFalse(payload["executable"])
        self.assertEqual(payload["status"], PLAN_ONLY)


class VmCloudApprovalGateTests(unittest.TestCase):
    """VM and cloud starts stay blocked unless every gate is satisfied."""

    def test_vm_without_owner_approval_is_blocked(self):
        plan = plan_worker(make_vm_manifest())
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)

    def test_vm_with_only_owner_approval_needs_t2(self):
        plan = plan_worker(make_vm_manifest(), owner_approval("worker-vm-01"))
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, T2_APPROVAL_REQUIRED)
        self.assertEqual(plan.steps, ())
        self.assertIn("T2", " ".join(plan.notes))

    def test_vm_with_owner_and_t2_is_plan_only(self):
        approval = owner_approval("worker-vm-01", t2_ref="t2://jjh/change-42")
        plan = plan_worker(make_vm_manifest(), approval)
        self.assertEqual(plan.status, PLAN_ONLY)
        self.assertFalse(plan.executable)
        self.assertIn("BLOCKED this round", " ".join(plan.notes))
        boot = [step for step in plan.steps if step.action == "boot_worker"]
        self.assertEqual(len(boot), 1)
        self.assertTrue(boot[0].requires_approval)
        self.assertFalse(boot[0].executed)
        self.assertIn("no VM operation", boot[0].detail)

    def test_cloud_without_approval_is_blocked(self):
        plan = plan_worker(make_cloud_manifest())
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)
        self.assertIsNone(plan.cost_model)

    def test_cloud_with_approval_is_plan_only_and_never_purchased(self):
        plan = plan_worker(
            make_cloud_manifest(), owner_approval("worker-cloud-01")
        )
        self.assertEqual(plan.status, PLAN_ONLY)
        self.assertFalse(plan.executable)
        self.assertIsNotNone(plan.cost_model)
        self.assertFalse(plan.cost_model.purchased)
        self.assertFalse(plan.cost_model.quote)
        provision = [step for step in plan.steps if step.action == "provision_instance"]
        self.assertEqual(len(provision), 1)
        self.assertTrue(provision[0].requires_approval)
        self.assertIn("no cloud purchase", provision[0].detail)
        self.assertIn("purchase", " ".join(plan.notes).lower())

    def test_cloud_plan_without_unit_prices_keeps_placeholder(self):
        plan = plan_worker(
            make_cloud_manifest(unit_prices={}, quantities={}),
            owner_approval("worker-cloud-01"),
        )
        self.assertEqual(plan.status, PLAN_ONLY)
        self.assertEqual(plan.cost_model.monthly_estimate, 0.0)
        self.assertEqual(plan.cost_model.unit_prices, {})


class CloudCostEstimateTests(unittest.TestCase):
    """Cost arithmetic is local, deterministic and never a quote."""

    def test_monthly_estimate_arithmetic(self):
        prices = {
            "instance_hour": 0.10,
            "storage_gb_month": 0.02,
            "snapshot_gb_month": 0.01,
            "egress_gb": 0.08,
        }
        quantities = {
            "instance_hour": 730,
            "storage_gb_month": 100,
            "snapshot_gb_month": 50,
            "egress_gb": 20,
        }
        model = estimate_monthly_cost(prices, quantities)
        self.assertIsInstance(model, CostModel)
        self.assertEqual(model.currency, "USD")
        self.assertEqual(model.lines["instance_hour"], 73.0)
        self.assertEqual(model.lines["storage_gb_month"], 2.0)
        self.assertEqual(model.lines["snapshot_gb_month"], 0.5)
        self.assertEqual(model.lines["egress_gb"], 1.6)
        self.assertEqual(model.monthly_estimate, 77.1)
        self.assertFalse(model.purchased)
        self.assertFalse(model.quote)

    def test_default_quantities_are_used_when_omitted(self):
        model = estimate_monthly_cost({"instance_hour": 1.0})
        self.assertEqual(model.quantities["instance_hour"], 730.0)
        self.assertEqual(model.monthly_estimate, 730.0)

    def test_scaling_is_linear(self):
        base = estimate_monthly_cost({"instance_hour": 0.5}, {"instance_hour": 100})
        doubled = estimate_monthly_cost({"instance_hour": 1.0}, {"instance_hour": 100})
        self.assertEqual(doubled.monthly_estimate, base.monthly_estimate * 2)

    def test_empty_prices_rejected(self):
        with self.assertRaises(ManifestError) as caught:
            estimate_monthly_cost({})
        self.assertEqual(caught.exception.code, "COST_INPUT_INVALID")

    def test_negative_price_rejected(self):
        with self.assertRaises(ManifestError) as caught:
            estimate_monthly_cost({"instance_hour": -1})
        self.assertEqual(caught.exception.code, "COST_INPUT_INVALID")

    def test_quantity_without_price_rejected(self):
        with self.assertRaises(ManifestError) as caught:
            estimate_monthly_cost({"instance_hour": 1.0}, {"egress_gb": 10})
        self.assertEqual(caught.exception.code, "COST_INPUT_INVALID")

    def test_unknown_key_rejected(self):
        with self.assertRaises(ManifestError) as caught:
            estimate_monthly_cost({"gpu_hour": 1.0})
        self.assertEqual(caught.exception.code, "COST_INPUT_INVALID")

    def test_cost_model_serialises(self):
        model = estimate_monthly_cost({"instance_hour": 0.10}, {"instance_hour": 730})
        payload = model.to_dict()
        json.dumps(payload)
        self.assertEqual(payload["monthly_estimate"], 73.0)
        self.assertFalse(payload["purchased"])


class WorkerRegistryTests(unittest.TestCase):
    """The in-memory registry is the test harness surface, nothing more."""

    def test_register_validate_and_plan(self):
        registry = WorkerRegistry()
        registry.register(make_linux_manifest())
        registry.register(make_vm_manifest())
        registry.register(make_cloud_manifest())
        self.assertEqual(len(registry), 3)
        self.assertEqual(registry.describe()["total"], 3)
        reports = registry.validate_all()
        self.assertTrue(all(report.ok for report in reports.values()))
        plans = registry.plan_all(
            {
                "worker-linux-01": owner_approval("worker-linux-01"),
                "worker-vm-01": owner_approval(
                    "worker-vm-01", t2_ref="t2://jjh/change-42"
                ),
                "worker-cloud-01": owner_approval("worker-cloud-01"),
            }
        )
        self.assertEqual(set(plans), {"worker-linux-01", "worker-vm-01", "worker-cloud-01"})
        self.assertTrue(all(plan.status == PLAN_ONLY for plan in plans.values()))
        self.assertTrue(all(plan.executable is False for plan in plans.values()))

    def test_duplicate_registration_rejected(self):
        registry = WorkerRegistry()
        registry.register(make_linux_manifest())
        with self.assertRaises(ManifestError) as caught:
            registry.register(make_linux_manifest())
        self.assertEqual(caught.exception.code, "DUPLICATE_MANIFEST")

    def test_unknown_manifest_rejected(self):
        registry = WorkerRegistry()
        with self.assertRaises(ManifestError) as caught:
            registry.get("missing")
        self.assertEqual(caught.exception.code, "UNKNOWN_MANIFEST")

    def test_registry_plans_default_to_blocked_without_approvals(self):
        registry = WorkerRegistry()
        registry.register(make_linux_manifest())
        plan = registry.plan_all()["worker-linux-01"]
        self.assertEqual(plan.status, BLOCKED)
        self.assertEqual(plan.reason, OWNER_APPROVAL_REQUIRED)


class SourceIsolationScanTests(unittest.TestCase):
    """The modules themselves must not contain any execution or egress path."""

    BANNED_SUBSTRINGS = (
        "socket",
        "http",
        "urllib",
        "requests",
        "subprocess",
        "os.system",
        "ctypes",
    )
    BANNED_MODULES = {
        "os",
        "socket",
        "http",
        "urllib",
        "requests",
        "subprocess",
        "ctypes",
        "shutil",
        "multiprocessing",
        "threading",
        "asyncio",
        "ftplib",
        "telnetlib",
        "smtplib",
        "paramiko",
    }
    PROVISIONING_PATTERNS = (
        r"\b(?:docker|podman)\s+(?:run|create|start|pull)\b",
        r"\bkubectl\s+(?:apply|create|run|delete|exec)\b",
        r"\bvmrun\b",
        r"\bvboxmanage\b",
        r"\bvirsh\s+start\b",
        r"\bmultipass\s+launch\b",
        r"\bqemu-img\b",
        r"\bnew-vm\b",
        r"\bstart-vm\b",
        r"\b(?:aws|az|gcloud)\s+[a-z]",
        r"\bterraform\s+apply\b",
        r"\bboto3\b",
        r"\bparamiko\b",
        r"\b(?:socket|requests|urllib)\s*\.",
        r"\bsubprocess\s*\.",
    )

    def _sources(self):
        files = sorted((ROOT / "core").glob("v27_*.py"))
        self.assertGreaterEqual(len(files), 2)
        return files

    def test_modules_exist(self):
        self.assertTrue(CAGE_MODULE.is_file())
        self.assertTrue(WORKER_MODULE.is_file())

    def test_no_banned_substrings(self):
        for path in self._sources():
            text = path.read_text(encoding="utf-8").lower()
            for token in self.BANNED_SUBSTRINGS:
                with self.subTest(path=path.name, token=token):
                    self.assertNotIn(token, text)

    def test_no_banned_imports(self):
        for path in self._sources():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0]
                        self.assertNotIn(root, self.BANNED_MODULES, path.name)
                elif isinstance(node, ast.ImportFrom):
                    root = (node.module or "").split(".")[0]
                    self.assertNotIn(root, self.BANNED_MODULES, path.name)

    def test_no_banned_attribute_calls(self):
        for path in self._sources():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                target = node.func
                root = None
                parts = []
                while isinstance(target, ast.Attribute):
                    parts.append(target.attr)
                    target = target.value
                if isinstance(target, ast.Name):
                    root = target.id
                if root is None:
                    continue
                self.assertNotIn(root, self.BANNED_MODULES, path.name)
                dotted = ".".join([root] + list(reversed(parts)))
                self.assertNotEqual(dotted, "os.system", path.name)

    def test_no_provisioning_calls_in_code(self):
        for path in self._sources():
            skeleton = _code_skeleton(path.read_text(encoding="utf-8")).lower()
            for pattern in self.PROVISIONING_PATTERNS:
                with self.subTest(path=path.name, pattern=pattern):
                    self.assertIsNone(
                        re.search(pattern, skeleton),
                        "%s matches %s" % (path.name, pattern),
                    )

    def test_module_docstrings_declare_scope_labels(self):
        for path in self._sources():
            text = path.read_text(encoding="utf-8")
            self.assertIn("REAL", text)
            self.assertIn("DESIGN", text)
            self.assertIn("BLOCKED", text)


def _code_skeleton(source):
    """Return source with string literals blanked, keeping identifiers only."""
    import tokenize

    pieces = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.STRING:
            pieces.append('""')
        elif token.type in (tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT):
            pieces.append(" ")
        else:
            pieces.append(token.string)
    return " ".join(pieces)


if __name__ == "__main__":
    unittest.main()