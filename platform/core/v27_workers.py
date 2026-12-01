"""V2.7 worker manifests, static validation and lifecycle plans (no provisioning).

Three worker classes are modelled here: a Linux worker, a Windows VM worker and
a cloud worker.  This module only *describes* them.  Every plan it returns is
data: no operating-system call, no child process, no VM operation, no cloud
purchase and no deployment ever happens, and ``executable`` is hard-coded to
``False``.

Capability labels (honest scope of this module)
-----------------------------------------------
REAL
    * ``LinuxWorkerManifest`` / ``WindowsVmWorkerManifest`` /
      ``CloudWorkerManifest`` dataclasses with a shared ``WorkerManifest`` base.
    * ``validate_manifest``: required fields, safe paths, toolchain allowlist,
      network egress default deny, secrets-reference-only, resource ceilings,
      snapshot policy and heartbeat range, plus the explicit owner approval
      gate.
    * ``plan_worker``: ordered start / stop / health / cleanup /
      failure-recovery steps as data.  Approval is mandatory: without the
      owner approval flag and record the status is ``BLOCKED`` with reason
      ``OWNER_APPROVAL_REQUIRED`` - never a silent "ready".
    * ``estimate_monthly_cost``: deterministic arithmetic over unit prices and
      quantities supplied by the caller; ``purchased`` and ``quote`` stay
      ``False``.
    * ``WorkerRegistry``: in-memory registry for tests.
DESIGN
    * Linux worker: workspace root, toolchain bundle, resource budget,
      snapshot cadence, heartbeat, cleanup.
    * Windows VM worker: Hyper-V / VMware / KVM / VirtualBox image reference,
      checkpoint policy and T2 approval gate.
    * Cloud worker: provider / region / instance class, cost inputs, no
      purchase.
BLOCKED
    * Provisioning, starting, stopping, snapshotting or destroying any worker,
      VM or cloud instance in this round.
    * Windows VM start: requires T2 approval on top of owner approval and is
      blocked for this round regardless.
    * Any cloud purchase or deployment: the cost model is an estimate template,
      not a quote and not an order.
    * Real secrets: manifests carry a ``secrets_ref`` reference only, never a
      value.
"""

import dataclasses
import re
from typing import Dict, List, Mapping, Optional, Tuple

from .v27_cage import CagePolicyError, normalize_workspace_root

__all__ = [
    "BLOCKED",
    "BUDGET_CAPS",
    "COST_KEYS",
    "DEFAULT_CLOUD_QUANTITIES",
    "FORBIDDEN_TOOLCHAINS",
    "INVALID_MANIFEST",
    "Issue",
    "LinuxWorkerManifest",
    "ManifestError",
    "ManifestReport",
    "OWNER_APPROVAL_REQUIRED",
    "OwnerApproval",
    "PLAN_ONLY",
    "ResourceBudget",
    "STEP_PHASES",
    "SnapshotPolicy",
    "Step",
    "T2_APPROVAL_REQUIRED",
    "TOOLCHAIN_ALLOWLIST",
    "CloudWorkerManifest",
    "CostModel",
    "WorkerManifest",
    "WorkerPlan",
    "WorkerRegistry",
    "WindowsVmWorkerManifest",
    "WORKER_KINDS",
    "estimate_monthly_cost",
    "is_owner_approval_valid",
    "plan_worker",
    "validate_manifest",
]


# --------------------------------------------------------------- constants
WORKER_KINDS = ("linux_worker", "windows_vm_worker", "cloud_worker")
STEP_PHASES = ("preflight", "start", "health", "stop", "cleanup", "failure_recovery")

PLAN_ONLY = "PLAN_ONLY"
BLOCKED = "BLOCKED"
INVALID_MANIFEST = "INVALID_MANIFEST"
OWNER_APPROVAL_REQUIRED = "OWNER_APPROVAL_REQUIRED"
T2_APPROVAL_REQUIRED = "T2_APPROVAL_REQUIRED"

COST_KEYS = (
    "instance_hour",
    "storage_gb_month",
    "snapshot_gb_month",
    "egress_gb",
    "support_month",
)
DEFAULT_CLOUD_QUANTITIES = {
    "instance_hour": 730.0,
    "storage_gb_month": 100.0,
    "snapshot_gb_month": 50.0,
    "egress_gb": 20.0,
    "support_month": 1.0,
}

TOOLCHAIN_ALLOWLIST = {
    "linux_worker": frozenset(
        {
            "bash",
            "git",
            "python3",
            "python3.9",
            "python3.11",
            "pip",
            "pytest",
            "node18",
            "node20",
            "unzip",
        }
    ),
    "windows_vm_worker": frozenset(
        {
            "powershell-5.1",
            "powershell-7",
            "git",
            "python3.11",
            "dotnet-8",
            "nuget",
            "node20",
        }
    ),
    "cloud_worker": frozenset(
        {
            "bash",
            "git",
            "python3.11",
            "pip",
            "pytest",
            "node20",
            "unzip",
        }
    ),
}

FORBIDDEN_TOOLCHAINS = frozenset(
    {
        "curl",
        "wget",
        "ssh",
        "scp",
        "nc",
        "ncat",
        "socat",
        "telnet",
        "docker",
        "kubectl",
        "helm",
        "aws",
        "az",
        "gcloud",
        "terraform",
        "qemu-img",
        "vmrun",
        "vboxmanage",
        "virsh",
        "multipass",
        "boto3",
    }
)

BUDGET_CAPS = {
    "linux_worker": {
        "cpu_seconds": 3600.0,
        "memory_mb": 8192,
        "disk_mb": 102400,
        "wall_seconds": 21600.0,
    },
    "windows_vm_worker": {
        "cpu_seconds": 7200.0,
        "memory_mb": 16384,
        "disk_mb": 204800,
        "wall_seconds": 43200.0,
    },
    "cloud_worker": {
        "cpu_seconds": 7200.0,
        "memory_mb": 16384,
        "disk_mb": 204800,
        "wall_seconds": 43200.0,
    },
}

WINDOWS_ROOT = re.compile(
    r"^[A-Za-z]:\\[A-Za-z0-9._-]+(?:\\[A-Za-z0-9._-]+)*$"
)
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
TOOLCHAIN_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._+-]{0,31}$")
SECRETS_REF = re.compile(r"^(secret|vault|env|ref)://[A-Za-z0-9._/-]{1,120}$")
IMAGE_REF = re.compile(r"^image://[A-Za-z0-9._/-]{1,120}$")
SNAPSHOT_REF = re.compile(r"^(snapshot|backup)://[A-Za-z0-9._/-]{1,120}$")
T2_REF = re.compile(r"^t2://[A-Za-z0-9._/-]{1,120}$")
REGION_PATTERN = re.compile(r"^[a-z0-9-]{2,32}$")
INSTANCE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
EGRESS_ENTRY = re.compile(r"^[a-z0-9.-]{1,64}(?::\d{1,5})?$")


# ------------------------------------------------------------------ errors
class ManifestError(ValueError):
    """Structural manifest failure with a stable machine-readable code."""

    def __init__(self, code, detail=None):
        super().__init__(code if not detail else "%s: %s" % (code, detail))
        self.code = code
        self.detail = detail


# ------------------------------------------------------------- dataclasses
@dataclasses.dataclass(frozen=True)
class ResourceBudget:
    """Per-worker resource budget requested by a manifest."""

    cpu_seconds: float = 1800.0
    memory_mb: int = 4096
    disk_mb: int = 20480
    wall_seconds: float = 14400.0


@dataclasses.dataclass(frozen=True)
class SnapshotPolicy:
    """Snapshot / checkpoint cadence. Design only, nothing is executed."""

    enabled: bool = True
    interval_minutes: int = 60
    retain_count: int = 7
    target_ref: str = "snapshot://workspace/daily"


@dataclasses.dataclass(frozen=True)
class Issue:
    """One validation finding."""

    code: str
    field: str
    detail: str = ""

    def to_dict(self):
        return {"code": self.code, "field": self.field, "detail": self.detail}


@dataclasses.dataclass
class WorkerManifest:
    """Shared manifest fields; subclasses pin ``kind`` and add specifics."""

    manifest_id: str = ""
    kind: str = "linux_worker"
    toolchains: Tuple[str, ...] = ()
    workspace_root: str = ""
    resource_budget: ResourceBudget = dataclasses.field(default_factory=ResourceBudget)
    snapshot_policy: SnapshotPolicy = dataclasses.field(default_factory=SnapshotPolicy)
    heartbeat_seconds: int = 30
    approval_required: bool = True
    network_egress: str = "deny"
    egress_allowlist: Tuple[str, ...] = ()
    secrets_ref: str = ""


@dataclasses.dataclass
class LinuxWorkerManifest(WorkerManifest):
    kind: str = "linux_worker"
    distro: str = "ubuntu-22.04"


@dataclasses.dataclass
class WindowsVmWorkerManifest(WorkerManifest):
    kind: str = "windows_vm_worker"
    hypervisor: str = "hyper-v"
    vm_image_ref: str = ""
    t2_approval_ref: str = ""
    vm_cpu_count: int = 4
    vm_memory_mb: int = 8192


@dataclasses.dataclass
class CloudWorkerManifest(WorkerManifest):
    kind: str = "cloud_worker"
    provider: str = "unspecified"
    region: str = "unspecified"
    instance_class: str = "unspecified"
    currency: str = "USD"
    unit_prices: Dict[str, float] = dataclasses.field(default_factory=dict)
    quantities: Dict[str, float] = dataclasses.field(default_factory=dict)
    purchase_authorized: bool = False


@dataclasses.dataclass(frozen=True)
class OwnerApproval:
    """Owner (T1) approval record; a T2 reference is required for VM starts."""

    approved_by: str = ""
    approved_at: str = ""
    scope: str = "*"
    t2_ref: str = ""

    def to_dict(self):
        return {
            "approved_by": self.approved_by,
            "approved_at": self.approved_at,
            "scope": self.scope,
            "t2_ref": self.t2_ref,
        }


@dataclasses.dataclass(frozen=True)
class Step:
    """One lifecycle step. ``executed`` is always False: this is a plan."""

    phase: str
    order: int
    action: str
    detail: str = ""
    destructive: bool = False
    requires_approval: bool = False
    executed: bool = False

    def to_dict(self):
        return {
            "phase": self.phase,
            "order": self.order,
            "action": self.action,
            "detail": self.detail,
            "destructive": self.destructive,
            "requires_approval": self.requires_approval,
            "executed": self.executed,
        }


@dataclasses.dataclass(frozen=True)
class CostModel:
    """Monthly estimate. ``purchased`` and ``quote`` are always False."""

    currency: str
    unit_prices: Dict[str, float]
    quantities: Dict[str, float]
    lines: Dict[str, float]
    monthly_estimate: float
    formula: str
    purchased: bool = False
    quote: bool = False
    notes: Tuple[str, ...] = ()

    def to_dict(self):
        return {
            "currency": self.currency,
            "unit_prices": dict(self.unit_prices),
            "quantities": dict(self.quantities),
            "lines": dict(self.lines),
            "monthly_estimate": self.monthly_estimate,
            "formula": self.formula,
            "purchased": self.purchased,
            "quote": self.quote,
            "notes": list(self.notes),
        }


@dataclasses.dataclass
class ManifestReport:
    manifest_id: str
    kind: str
    ok: bool
    issues: Tuple[Issue, ...] = ()
    warnings: Tuple[Issue, ...] = ()
    normalized: Dict[str, object] = dataclasses.field(default_factory=dict)

    def codes(self):
        return [issue.code for issue in self.issues]

    def to_dict(self):
        return {
            "manifest_id": self.manifest_id,
            "kind": self.kind,
            "ok": self.ok,
            "issues": [issue.to_dict() for issue in self.issues],
            "warnings": [issue.to_dict() for issue in self.warnings],
        }


@dataclasses.dataclass
class WorkerPlan:
    """Lifecycle plan or blocked outcome. Never executable in this round."""

    manifest_id: str
    kind: str
    status: str
    reason: Optional[str] = None
    executable: bool = False
    steps: Tuple[Step, ...] = ()
    approval: Optional[Dict[str, object]] = None
    cost_model: Optional[CostModel] = None
    issues: Tuple[Issue, ...] = ()
    notes: Tuple[str, ...] = ()

    def phases(self):
        return [step.phase for step in self.steps]

    def to_dict(self):
        return {
            "manifest_id": self.manifest_id,
            "kind": self.kind,
            "status": self.status,
            "reason": self.reason,
            "executable": self.executable,
            "steps": [step.to_dict() for step in self.steps],
            "approval": self.approval,
            "cost_model": self.cost_model.to_dict() if self.cost_model else None,
            "issues": [issue.to_dict() for issue in self.issues],
            "notes": list(self.notes),
        }


# ------------------------------------------------------------- validation
def _is_number(value):
    return not isinstance(value, bool) and isinstance(value, (int, float))


def _normalize_workspace(root, kind):
    if not isinstance(root, str) or not root:
        raise ManifestError("WORKSPACE_ROOT_INVALID", "workspace_root must be a string")
    if WINDOWS_ROOT.match(root):
        if kind != "windows_vm_worker":
            raise ManifestError(
                "WORKSPACE_ROOT_INVALID",
                "a Windows drive path is only valid for a windows_vm_worker",
            )
        if ".." in root.split("\\"):
            raise ManifestError(
                "WORKSPACE_TRAVERSAL", "workspace_root contains a parent segment"
            )
        if len(root) > 200:
            raise ManifestError(
                "WORKSPACE_ROOT_INVALID", "workspace_root longer than 200 characters"
            )
        return root
    if "\\" in root:
        raise ManifestError(
            "WORKSPACE_ROOT_INVALID", "workspace_root must not mix separators"
        )
    try:
        return normalize_workspace_root(root)
    except CagePolicyError as error:
        raise ManifestError(error.code, error.detail)


def _validate_toolchains(manifest, add):
    toolchains = manifest.toolchains
    if isinstance(toolchains, (str, bytes)) or not isinstance(toolchains, (tuple, list)):
        add("TOOLCHAIN_INVALID", "toolchains", "must be a sequence of tool names")
        return
    if len(toolchains) == 0:
        add("TOOLCHAIN_REQUIRED", "toolchains", "at least one toolchain is required")
        return
    if len(toolchains) > 12:
        add("TOOLCHAIN_LIMIT", "toolchains", "at most 12 toolchains are supported")
        return
    seen = []
    allowed = TOOLCHAIN_ALLOWLIST[manifest.kind]
    for tool in toolchains:
        if not isinstance(tool, str) or not TOOLCHAIN_PATTERN.match(tool):
            add("TOOLCHAIN_INVALID", "toolchains", "unsafe toolchain name: %r" % (tool,))
            continue
        if tool in FORBIDDEN_TOOLCHAINS:
            add(
                "TOOLCHAIN_FORBIDDEN",
                "toolchains",
                "network or provisioning toolchain is not allowed: %s" % tool,
            )
            continue
        if tool not in allowed:
            add(
                "TOOLCHAIN_NOT_ALLOWED",
                "toolchains",
                "%s is not in the %s allowlist" % (tool, manifest.kind),
            )
            continue
        if tool in seen:
            add("TOOLCHAIN_DUPLICATE", "toolchains", "duplicate toolchain: %s" % tool)
            continue
        seen.append(tool)


def _validate_budget(manifest, add):
    budget = manifest.resource_budget
    if not isinstance(budget, ResourceBudget):
        add("BUDGET_INVALID", "resource_budget", "must be a ResourceBudget")
        return
    caps = BUDGET_CAPS[manifest.kind]
    for field in ("cpu_seconds", "memory_mb", "disk_mb", "wall_seconds"):
        value = getattr(budget, field)
        if not _is_number(value) or value <= 0:
            add("BUDGET_INVALID", "resource_budget.%s" % field, "must be a positive number")
            continue
        if float(value) > float(caps[field]):
            add(
                "RESOURCE_CAP_EXCEEDED",
                "resource_budget.%s" % field,
                "%s=%s exceeds the %s ceiling %s"
                % (field, value, manifest.kind, caps[field]),
            )
    if budget.memory_mb > budget.disk_mb:
        add(
            "BUDGET_INVALID",
            "resource_budget",
            "memory budget must not exceed disk budget",
        )


def _validate_snapshot(manifest, add, warn):
    snapshot = manifest.snapshot_policy
    if not isinstance(snapshot, SnapshotPolicy):
        add("SNAPSHOT_INVALID", "snapshot_policy", "must be a SnapshotPolicy")
        return
    if not isinstance(snapshot.enabled, bool):
        add("SNAPSHOT_INVALID", "snapshot_policy.enabled", "must be a boolean")
        return
    if not isinstance(snapshot.interval_minutes, int) or isinstance(
        snapshot.interval_minutes, bool
    ):
        add("SNAPSHOT_INVALID", "snapshot_policy.interval_minutes", "must be an integer")
    elif not 5 <= snapshot.interval_minutes <= 1440:
        add(
            "SNAPSHOT_INVALID",
            "snapshot_policy.interval_minutes",
            "must be between 5 and 1440 minutes",
        )
    if not isinstance(snapshot.retain_count, int) or isinstance(snapshot.retain_count, bool):
        add("SNAPSHOT_INVALID", "snapshot_policy.retain_count", "must be an integer")
    elif not 1 <= snapshot.retain_count <= 30:
        add(
            "SNAPSHOT_INVALID",
            "snapshot_policy.retain_count",
            "must be between 1 and 30",
        )
    if snapshot.enabled:
        if not isinstance(snapshot.target_ref, str) or not SNAPSHOT_REF.match(
            snapshot.target_ref
        ):
            add(
                "SNAPSHOT_REF_INVALID",
                "snapshot_policy.target_ref",
                "target_ref must be a snapshot:// or backup:// reference",
            )
    elif manifest.kind in ("windows_vm_worker", "cloud_worker"):
        add(
            "SNAPSHOT_POLICY_REQUIRED",
            "snapshot_policy.enabled",
            "%s requires snapshots before any start approval" % manifest.kind,
        )
    else:
        warn("SNAPSHOT_DISABLED", "snapshot_policy.enabled", "linux worker runs without snapshots")


def _validate_network(manifest, add, warn):
    egress = manifest.network_egress
    if not isinstance(egress, str) or egress not in ("deny", "allowlist"):
        add(
            "NETWORK_EGRESS_UNSAFE",
            "network_egress",
            "only 'deny' or 'allowlist' is supported",
        )
        return
    if egress == "deny":
        if manifest.egress_allowlist:
            warn(
                "EGRESS_ALLOWLIST_IGNORED",
                "egress_allowlist",
                "allowlist entries are ignored while egress is denied",
            )
        return
    entries = manifest.egress_allowlist
    if isinstance(entries, (str, bytes)) or not isinstance(entries, (tuple, list)):
        add("EGRESS_ALLOWLIST_REQUIRED", "egress_allowlist", "must be a sequence")
        return
    if not entries:
        add(
            "EGRESS_ALLOWLIST_REQUIRED",
            "egress_allowlist",
            "allowlist egress requires at least one destination",
        )
        return
    for entry in entries:
        if not isinstance(entry, str) or not EGRESS_ENTRY.match(entry):
            add(
                "EGRESS_ENTRY_UNSAFE",
                "egress_allowlist",
                "unsafe egress destination: %r" % (entry,),
            )


def _validate_secrets(manifest, add):
    value = manifest.secrets_ref
    if not value:
        add("SECRETS_REF_REQUIRED", "secrets_ref", "a secrets reference is required")
        return
    if not isinstance(value, str):
        add("SECRETS_VALUE_NOT_ALLOWED", "secrets_ref", "must be a string reference")
        return
    if not SECRETS_REF.match(value):
        add(
            "SECRETS_VALUE_NOT_ALLOWED",
            "secrets_ref",
            "secrets_ref must be a reference such as vault://... ; literal values are rejected",
        )


def validate_manifest(manifest):
    """Statically validate a manifest. Never provisions or executes anything."""
    if not isinstance(manifest, WorkerManifest):
        raise ManifestError("INVALID_MANIFEST", "manifest must be a WorkerManifest")

    issues: List[Issue] = []
    warnings: List[Issue] = []

    def add(code, field, detail=""):
        issues.append(Issue(code, field, detail))

    def warn(code, field, detail=""):
        warnings.append(Issue(code, field, detail))

    # The owner approval gate is checked first so a plan can never degrade
    # into a silent "ready".
    if manifest.approval_required is not True:
        add(
            OWNER_APPROVAL_REQUIRED,
            "approval_required",
            "manifest must set approval_required=True before any plan can leave BLOCKED",
        )

    if not isinstance(manifest.manifest_id, str) or not TOKEN_PATTERN.match(
        manifest.manifest_id
    ):
        add("INVALID_MANIFEST_ID", "manifest_id", "must be a safe identifier token")

    if manifest.kind not in WORKER_KINDS:
        add("UNKNOWN_KIND", "kind", "kind must be one of %s" % ", ".join(WORKER_KINDS))
        return ManifestReport(
            manifest_id=str(manifest.manifest_id),
            kind=str(manifest.kind),
            ok=False,
            issues=tuple(issues),
            warnings=tuple(warnings),
        )

    _validate_toolchains(manifest, add)
    try:
        workspace_root = _normalize_workspace(manifest.workspace_root, manifest.kind)
    except ManifestError as error:
        add(error.code, "workspace_root", error.detail or "")
        workspace_root = ""

    _validate_budget(manifest, add)
    _validate_snapshot(manifest, add, warn)
    _validate_network(manifest, add, warn)
    _validate_secrets(manifest, add)

    heartbeat = manifest.heartbeat_seconds
    if not isinstance(heartbeat, int) or isinstance(heartbeat, bool):
        add("HEARTBEAT_INVALID", "heartbeat_seconds", "must be an integer")
    elif not 5 <= heartbeat <= 300:
        add(
            "HEARTBEAT_INVALID",
            "heartbeat_seconds",
            "must be between 5 and 300 seconds",
        )

    _validate_kind_specific(manifest, add, warn)

    report = ManifestReport(
        manifest_id=manifest.manifest_id,
        kind=manifest.kind,
        ok=not issues,
        issues=tuple(issues),
        warnings=tuple(warnings),
        normalized=_normalized(manifest, workspace_root),
    )
    return report


def _validate_kind_specific(manifest, add, warn):
    if manifest.kind == "linux_worker":
        if not isinstance(manifest.distro, str) or not manifest.distro:
            add("DISTRO_INVALID", "distro", "distro must be a non-empty string")
        if manifest.network_egress == "allowlist":
            warn(
                "EGRESS_ALLOWLIST_PENDING_APPROVAL",
                "network_egress",
                "allowlist egress requires explicit owner approval",
            )
    elif manifest.kind == "windows_vm_worker":
        if manifest.hypervisor not in ("hyper-v", "vmware", "kvm", "virtualbox"):
            add(
                "HYPERVISOR_UNSUPPORTED",
                "hypervisor",
                "supported design targets: hyper-v, vmware, kvm, virtualbox",
            )
        if not isinstance(manifest.vm_image_ref, str) or not IMAGE_REF.match(
            manifest.vm_image_ref
        ):
            add(
                "VM_IMAGE_REF_INVALID",
                "vm_image_ref",
                "vm_image_ref must be an image:// reference",
            )
        if manifest.t2_approval_ref and not T2_REF.match(str(manifest.t2_approval_ref)):
            add(
                "T2_REF_INVALID",
                "t2_approval_ref",
                "t2_approval_ref must be a t2:// reference",
            )
        if not isinstance(manifest.vm_cpu_count, int) or not 2 <= manifest.vm_cpu_count <= 32:
            add("VM_SIZING_INVALID", "vm_cpu_count", "must be between 2 and 32")
        if (
            not isinstance(manifest.vm_memory_mb, int)
            or not 2048 <= manifest.vm_memory_mb <= 32768
        ):
            add("VM_SIZING_INVALID", "vm_memory_mb", "must be between 2048 and 32768")
    else:  # cloud_worker
        if manifest.provider not in ("aws", "gcp", "azure", "on_prem_other"):
            add(
                "PROVIDER_UNSUPPORTED",
                "provider",
                "provider must be one of aws, gcp, azure, on_prem_other",
            )
        if not isinstance(manifest.region, str) or not REGION_PATTERN.match(
            str(manifest.region)
        ):
            add("REGION_INVALID", "region", "region must be a short lowercase token")
        if not isinstance(manifest.instance_class, str) or not INSTANCE_PATTERN.match(
            str(manifest.instance_class)
        ):
            add(
                "INSTANCE_INVALID",
                "instance_class",
                "instance_class must be a short lowercase token",
            )
        _validate_cost_inputs(manifest, add, warn)
        if manifest.purchase_authorized is not False:
            add(
                "PURCHASE_NOT_PERMITTED",
                "purchase_authorized",
                "no cloud purchase is permitted in this round",
            )


def _validate_cost_inputs(manifest, add, warn):
    prices = manifest.unit_prices
    quantities = manifest.quantities
    if not isinstance(prices, Mapping):
        add("COST_INPUT_INVALID", "unit_prices", "must be a mapping")
        return
    if prices:
        for key, value in prices.items():
            if key not in COST_KEYS:
                add(
                    "COST_INPUT_INVALID",
                    "unit_prices",
                    "unknown unit price key: %r" % (key,),
                )
                continue
            if not _is_number(value) or float(value) < 0:
                add(
                    "COST_INPUT_INVALID",
                    "unit_prices",
                    "unit price %r must be a non-negative number" % (key,),
                )
    else:
        warn(
            "COST_PLACEHOLDER_ONLY",
            "unit_prices",
            "no unit prices supplied; the plan keeps the estimate template empty",
        )
    if quantities:
        for key, value in quantities.items():
            if key not in COST_KEYS:
                add(
                    "COST_INPUT_INVALID",
                    "quantities",
                    "unknown quantity key: %r" % (key,),
                )
                continue
            if not _is_number(value) or float(value) <= 0:
                add(
                    "COST_INPUT_INVALID",
                    "quantities",
                    "quantity %r must be a positive number" % (key,),
                )


def _normalized(manifest, workspace_root):
    budget = manifest.resource_budget
    snapshot = manifest.snapshot_policy
    payload = {
        "manifest_id": manifest.manifest_id,
        "kind": manifest.kind,
        "toolchains": tuple(manifest.toolchains)
        if isinstance(manifest.toolchains, (tuple, list))
        else (),
        "workspace_root": workspace_root,
        "resource_budget": {
            "cpu_seconds": getattr(budget, "cpu_seconds", None),
            "memory_mb": getattr(budget, "memory_mb", None),
            "disk_mb": getattr(budget, "disk_mb", None),
            "wall_seconds": getattr(budget, "wall_seconds", None),
        },
        "snapshot_policy": {
            "enabled": getattr(snapshot, "enabled", None),
            "interval_minutes": getattr(snapshot, "interval_minutes", None),
            "retain_count": getattr(snapshot, "retain_count", None),
            "target_ref": getattr(snapshot, "target_ref", None),
        },
        "heartbeat_seconds": manifest.heartbeat_seconds,
        "approval_required": manifest.approval_required,
        "network_egress": manifest.network_egress,
        "egress_allowlist": tuple(manifest.egress_allowlist)
        if isinstance(manifest.egress_allowlist, (tuple, list))
        else (),
        "secrets_ref": manifest.secrets_ref,
    }
    if manifest.kind == "windows_vm_worker":
        payload["vm"] = {
            "hypervisor": manifest.hypervisor,
            "vm_image_ref": manifest.vm_image_ref,
            "t2_approval_ref": manifest.t2_approval_ref,
            "vm_cpu_count": manifest.vm_cpu_count,
            "vm_memory_mb": manifest.vm_memory_mb,
        }
    if manifest.kind == "cloud_worker":
        payload["cloud"] = {
            "provider": manifest.provider,
            "region": manifest.region,
            "instance_class": manifest.instance_class,
            "currency": manifest.currency,
            "purchase_authorized": manifest.purchase_authorized,
        }
    return payload


# ---------------------------------------------------------------- approval
def is_owner_approval_valid(approval, manifest):
    """True only for a complete owner approval record scoped to the manifest."""
    if not isinstance(approval, OwnerApproval):
        return False
    if not isinstance(approval.approved_by, str) or not approval.approved_by.strip():
        return False
    if not isinstance(approval.approved_at, str) or not approval.approved_at.strip():
        return False
    if len(approval.approved_by) > 80 or len(approval.approved_at) > 40:
        return False
    if approval.scope not in ("*", manifest.manifest_id):
        return False
    if approval.t2_ref and not T2_REF.match(str(approval.t2_ref)):
        return False
    return True


# ------------------------------------------------------------ cost estimate
def estimate_monthly_cost(unit_prices, quantities=None, currency="USD"):
    """Deterministic monthly estimate from caller-supplied unit prices.

    This is arithmetic only: no provider call, no quote, no purchase.
    """
    if not isinstance(unit_prices, Mapping):
        raise ManifestError("COST_INPUT_INVALID", "unit_prices must be a mapping")
    if not unit_prices:
        raise ManifestError("COST_INPUT_INVALID", "at least one unit price is required")
    if not isinstance(currency, str) or not re.match(r"^[A-Z]{3}$", currency):
        raise ManifestError("COST_INPUT_INVALID", "currency must be a 3-letter code")

    resolved_quantities = {}
    for key, price in unit_prices.items():
        if key not in COST_KEYS:
            raise ManifestError("COST_INPUT_INVALID", "unknown unit price key: %r" % (key,))
        if not _is_number(price) or float(price) < 0:
            raise ManifestError(
                "COST_INPUT_INVALID",
                "unit price %r must be a non-negative number" % (key,),
            )
        supplied = None
        if isinstance(quantities, Mapping) and key in quantities:
            supplied = quantities[key]
        if supplied is None:
            if key not in DEFAULT_CLOUD_QUANTITIES:
                raise ManifestError(
                    "COST_INPUT_INVALID", "missing quantity for %r" % (key,)
                )
            supplied = DEFAULT_CLOUD_QUANTITIES[key]
        if not _is_number(supplied) or float(supplied) <= 0:
            raise ManifestError(
                "COST_INPUT_INVALID", "quantity %r must be positive" % (key,)
            )
        resolved_quantities[key] = float(supplied)

    if isinstance(quantities, Mapping):
        for key in quantities:
            if key not in unit_prices:
                raise ManifestError(
                    "COST_INPUT_INVALID",
                    "quantity %r has no matching unit price" % (key,),
                )

    lines = {
        key: round(float(price) * resolved_quantities[key], 6)
        for key, price in unit_prices.items()
    }
    total = round(sum(lines.values()), 4)
    formula = "sum(unit_prices[key] * quantities[key] for key in sorted(unit_prices))"
    return CostModel(
        currency=currency,
        unit_prices={key: float(value) for key, value in unit_prices.items()},
        quantities=dict(resolved_quantities),
        lines=dict(sorted(lines.items())),
        monthly_estimate=total,
        formula=formula,
        purchased=False,
        quote=False,
        notes=(
            "estimate template: unit prices are inputs supplied by the owner",
            "not a provider quote and not an order",
            "no cloud purchase or deployment happens in this round",
        ),
    )


# ------------------------------------------------------------ lifecycle plan
def _approval_echo(approval):
    return None if approval is None else approval.to_dict()


def _build_steps(manifest, approval):
    budget = manifest.resource_budget
    snapshot = manifest.snapshot_policy
    steps: List[Step] = []
    order = 0

    def append(phase, action, detail, destructive=False, requires_approval=False):
        nonlocal order
        order += 1
        steps.append(
            Step(
                phase=phase,
                order=order,
                action=action,
                detail=detail,
                destructive=destructive,
                requires_approval=requires_approval,
                executed=False,
            )
        )

    # preflight -----------------------------------------------------------
    append(
        "preflight",
        "verify_owner_approval",
        "owner approval record %s validated before any step"
        % approval.approved_by,
    )
    append(
        "preflight",
        "verify_secrets_reference_only",
        "secrets_ref %s resolved at runtime, never inlined" % manifest.secrets_ref,
    )
    append(
        "preflight",
        "verify_network_egress",
        "egress policy=%s destinations=%d"
        % (manifest.network_egress, len(manifest.egress_allowlist)),
    )
    append(
        "preflight",
        "verify_resource_budget",
        "cpu=%.0fs memory=%dmb disk=%dmb wall=%.0fs"
        % (
            budget.cpu_seconds,
            budget.memory_mb,
            budget.disk_mb,
            budget.wall_seconds,
        ),
    )

    # start ---------------------------------------------------------------
    append("start", "allocate_workspace", "workspace_root=%s" % manifest.workspace_root)
    append(
        "start",
        "install_toolchains",
        "allowlisted toolchains: %s" % ", ".join(manifest.toolchains),
    )
    append(
        "start",
        "capture_baseline_snapshot",
        "every %d min, retain %d via %s"
        % (snapshot.interval_minutes, snapshot.retain_count, snapshot.target_ref),
    )
    if manifest.kind == "windows_vm_worker":
        append(
            "start",
            "boot_worker",
            "BLOCKED this round: VM start requires T2 approval and performs no VM operation",
            destructive=False,
            requires_approval=True,
        )
    elif manifest.kind == "cloud_worker":
        append(
            "start",
            "provision_instance",
            "BLOCKED this round: no cloud purchase or deployment is performed",
            destructive=False,
            requires_approval=True,
        )
    else:
        append(
            "start",
            "boot_worker",
            "linux worker start is a plan step only; no process is spawned",
            requires_approval=True,
        )
    append(
        "start",
        "register_heartbeat",
        "interval=%ds, missed beats escalate to failure recovery"
        % manifest.heartbeat_seconds,
    )

    # health --------------------------------------------------------------
    append(
        "health",
        "probe_heartbeat",
        "expect a beat every %ds; 3 consecutive misses open failure recovery"
        % manifest.heartbeat_seconds,
    )
    append(
        "health",
        "check_resource_usage",
        "compare usage against cpu/memory/disk/wall budget",
    )
    append(
        "health",
        "verify_snapshot_freshness",
        "newest snapshot must be younger than %d minutes" % snapshot.interval_minutes,
    )

    # stop ----------------------------------------------------------------
    append("stop", "drain_tasks", "stop accepting tasks, wait for the active one")
    append("stop", "stop_worker", "graceful stop of the planned worker", destructive=True)
    append("stop", "verify_no_orphan_process", "confirm nothing survives the stop")

    # cleanup -------------------------------------------------------------
    append(
        "cleanup",
        "clean_ephemeral_workspace",
        "discard ephemeral files under %s" % manifest.workspace_root,
        destructive=True,
    )
    append("cleanup", "archive_audit_log", "keep the audit trail outside the workspace")
    append("cleanup", "release_secrets_handle", "drop the runtime handle only")

    # failure recovery ----------------------------------------------------
    append(
        "failure_recovery",
        "detect_missed_heartbeat",
        "3 missed beats OR failed health probe",
    )
    append(
        "failure_recovery",
        "restore_snapshot",
        "restore newest verified snapshot %s" % snapshot.target_ref,
        destructive=True,
    )
    append("failure_recovery", "rerun_health_probe", "re-run the health probe after restore")
    append(
        "failure_recovery",
        "escalate_to_owner",
        "owner decides whether to retry or abandon",
        requires_approval=True,
    )
    return tuple(steps)


def plan_worker(manifest, approval=None):
    """Return the lifecycle plan or a BLOCKED outcome. Never provisions."""
    report = validate_manifest(manifest)

    if not report.ok:
        reason = (
            OWNER_APPROVAL_REQUIRED
            if OWNER_APPROVAL_REQUIRED in report.codes()
            else INVALID_MANIFEST
        )
        return WorkerPlan(
            manifest_id=report.manifest_id,
            kind=report.kind,
            status=BLOCKED,
            reason=reason,
            executable=False,
            approval=_approval_echo(approval),
            issues=report.issues,
            notes=(
                "validation failed: %s" % reason,
                "no plan steps are produced for an invalid manifest",
            ),
        )

    if not is_owner_approval_valid(approval, manifest):
        return WorkerPlan(
            manifest_id=manifest.manifest_id,
            kind=manifest.kind,
            status=BLOCKED,
            reason=OWNER_APPROVAL_REQUIRED,
            executable=False,
            approval=_approval_echo(approval),
            issues=(
                Issue(
                    OWNER_APPROVAL_REQUIRED,
                    "approval",
                    "owner approval record is missing or not scoped to this manifest",
                ),
            ),
            notes=(
                "the approval gate is mandatory: a plan never becomes ready silently",
                "provide OwnerApproval(approved_by, approved_at, scope=manifest_id)",
            ),
        )

    if manifest.kind == "windows_vm_worker" and not approval.t2_ref:
        return WorkerPlan(
            manifest_id=manifest.manifest_id,
            kind=manifest.kind,
            status=BLOCKED,
            reason=T2_APPROVAL_REQUIRED,
            executable=False,
            approval=_approval_echo(approval),
            issues=(
                Issue(
                    T2_APPROVAL_REQUIRED,
                    "approval.t2_ref",
                    "starting a Windows VM needs a T2 approval reference",
                ),
            ),
            notes=(
                "owner approval alone is not enough for a Windows VM",
                "a T2 approval reference (t2://...) is required for any VM start",
                "VM provisioning remains BLOCKED in this round",
            ),
        )

    cost_model = None
    notes = [
        "plan only: no worker, VM, container or cloud instance is created or started",
        "executable is always False in this round",
    ]
    if manifest.kind == "cloud_worker":
        if manifest.unit_prices:
            cost_model = estimate_monthly_cost(
                manifest.unit_prices,
                manifest.quantities or None,
                manifest.currency,
            )
        else:
            cost_model = CostModel(
                currency=manifest.currency,
                unit_prices={},
                quantities={},
                lines={},
                monthly_estimate=0.0,
                formula="pending owner-supplied unit prices",
                notes=("placeholder template only; no unit prices were supplied",),
            )
        notes.append("cloud purchase and deployment remain BLOCKED this round")
    if manifest.kind == "windows_vm_worker":
        notes.append("VM start remains BLOCKED this round even with T2 approval")
        notes.append(
            "T2 approval reference recorded: %s" % (approval.t2_ref,)
        )

    return WorkerPlan(
        manifest_id=manifest.manifest_id,
        kind=manifest.kind,
        status=PLAN_ONLY,
        reason=None,
        executable=False,
        steps=_build_steps(manifest, approval),
        approval=_approval_echo(approval),
        cost_model=cost_model,
        issues=(),
        notes=tuple(notes),
    )


# ---------------------------------------------------------------- registry
class WorkerRegistry:
    """In-memory manifest registry used by tests and the dry-run report."""

    def __init__(self):
        self._manifests: Dict[str, WorkerManifest] = {}

    def register(self, manifest):
        if not isinstance(manifest, WorkerManifest):
            raise ManifestError("INVALID_MANIFEST", "manifest must be a WorkerManifest")
        key = manifest.manifest_id
        if not key:
            raise ManifestError("INVALID_MANIFEST_ID", "manifest_id must not be empty")
        if key in self._manifests:
            raise ManifestError("DUPLICATE_MANIFEST", "manifest already registered: %s" % key)
        self._manifests[key] = manifest
        return key

    def get(self, manifest_id):
        try:
            return self._manifests[manifest_id]
        except KeyError:
            raise ManifestError("UNKNOWN_MANIFEST", "no manifest %r" % (manifest_id,))

    def all(self):
        return {key: self._manifests[key] for key in sorted(self._manifests)}

    def remove(self, manifest_id):
        if manifest_id not in self._manifests:
            raise ManifestError("UNKNOWN_MANIFEST", "no manifest %r" % (manifest_id,))
        return self._manifests.pop(manifest_id)

    def validate_all(self):
        return {
            key: validate_manifest(self._manifests[key])
            for key in sorted(self._manifests)
        }

    def plan_all(self, approvals=None):
        approvals = approvals or {}
        return {
            key: plan_worker(self._manifests[key], approvals.get(key))
            for key in sorted(self._manifests)
        }

    def describe(self):
        counts: Dict[str, int] = {}
        for manifest in self._manifests.values():
            counts[manifest.kind] = counts.get(manifest.kind, 0) + 1
        return {"total": len(self._manifests), "by_kind": counts}

    def __len__(self):
        return len(self._manifests)