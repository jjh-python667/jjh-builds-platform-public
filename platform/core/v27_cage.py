"""V2.7 Claude Cage adapter interface, isolation policy model, and mock runner.

Capability labels (honest scope of this module)
-----------------------------------------------
REAL
    * ``IsolationPolicy`` / ``CageRequest`` / ``CageResult`` dataclasses with
      fail-closed validation and stable reason codes.
    * ``CagePolicyError`` carrying ``code`` + ``detail`` for every violation.
    * ``LocalMockCage``: a deterministic, in-process synthetic task runner that
      starts no process, no container and no VM, and opens no connection. It
      returns a structured result, one append-only audit record per run, and a
      cleanup plan/record.
DESIGN
    * The modelled isolation layers: workspace-root confinement, write-path
      allowlist, environment allowlist, network deny, CPU / memory / wall
      ceilings, ephemeral cleanup, audit trail.
    * ``IsolationPolicy`` is the contract a real adapter has to honour; the
      mock runner is the reference behaviour for that contract.
BLOCKED
    * Real Claude Cage execution: no cage binary, runtime, image or credential
      exists in this round.
    * OS-level enforcement of the filesystem, environment, network and
      resource ceilings (design only, see the V2.7 design document).
    * VM, container or sandbox provisioning of any kind.
    * Live network egress: ``network_policy`` accepts ``"deny"`` only.

Public surface::

    IsolationPolicy / CageRequest / CageResult
    CagePolicyError
    LocalMockCage
    validate_policy / validate_request
    normalize_workspace_root
    normalize_relative_path
    describe_capabilities

The module imports nothing that can reach the network, spawn a child process,
load foreign code, or touch the operating system; all state is in memory.
"""

import dataclasses
import hashlib
import json
import re
from typing import Dict, List, Mapping, Optional, Tuple

__all__ = [
    "CAPABILITIES",
    "CagePolicyError",
    "CageRequest",
    "CageResult",
    "IsolationPolicy",
    "LocalMockCage",
    "POLICY_DIGEST_FIELDS",
    "describe_capabilities",
    "normalize_relative_path",
    "normalize_workspace_root",
    "validate_policy",
    "validate_request",
]


# --------------------------------------------------------------- constants
NETWORK_DENY_ONLY = "deny"
SIMULATIONS = ("success", "timeout", "failure")
STATUS_EXIT_CODE = {"success": 0, "timeout": 124, "failure": 1}
ALLOWED_MOCK_COMMANDS = frozenset({"mock-task", "echo", "python-synthetic"})

MAX_CPU_SECONDS = 900.0
MAX_MEMORY_MB = 4096
MAX_WALL_SECONDS = 1800.0
MAX_POLICY_WRITE_PATHS = 64
MAX_ENV_ALLOWLIST = 16
MAX_REQUEST_WRITE_PATHS = 32
MAX_COMMAND_TOKENS = 16

POLICY_DIGEST_FIELDS = (
    "workspace_root",
    "allowed_write_paths",
    "env_allowlist",
    "network_policy",
    "cpu_seconds",
    "memory_mb",
    "wall_seconds",
    "cleanup",
)

CAPABILITIES = {
    "REAL": (
        "isolation policy model with fail-closed validation",
        "deterministic in-process synthetic mock runner",
        "structured result plus append-only audit record",
        "cleanup plan and cleanup record per run",
    ),
    "DESIGN": (
        "filesystem isolation: workspace root plus write allowlist",
        "environment isolation: allowlist only",
        "network isolation: deny only",
        "resource ceilings: cpu seconds, memory mb, wall seconds",
        "ephemeral cleanup and audit trail",
    ),
    "BLOCKED": (
        "real Claude Cage execution (no runtime, binary, image or credential)",
        "OS-level filesystem, environment, network and resource enforcement",
        "VM or container sandbox creation, start, snapshot or destroy",
        "any live network egress",
    ),
}

_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_ROOT = re.compile(r"^/[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_ARG = re.compile(r"^[-A-Za-z0-9._:/=+@]{1,120}$")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


# ------------------------------------------------------------------ errors
class CagePolicyError(ValueError):
    """Fail-closed cage violation with a stable machine-readable code."""

    def __init__(self, code, detail=None):
        super().__init__(code if not detail else "%s: %s" % (code, detail))
        self.code = code
        self.detail = detail

    def as_dict(self):
        return {"code": self.code, "detail": self.detail}


# ------------------------------------------------------------- dataclasses
@dataclasses.dataclass
class IsolationPolicy:
    """Declarative isolation contract for one cage workspace."""

    workspace_root: str
    allowed_write_paths: Tuple[str, ...] = ()
    env_allowlist: Tuple[str, ...] = ()
    network_policy: str = NETWORK_DENY_ONLY
    cpu_seconds: float = 60.0
    memory_mb: int = 512
    wall_seconds: float = 300.0
    cleanup: bool = True


@dataclasses.dataclass
class CageRequest:
    """One synthetic task submitted to a cage. Never executed for real."""

    task_id: str
    workspace_root: str
    command: Tuple[str, ...] = ("mock-task", "--synthetic-task", "--no-network")
    env: Dict[str, str] = dataclasses.field(default_factory=dict)
    write_paths: Tuple[str, ...] = ()
    simulate: str = "success"
    network: bool = False
    cpu_seconds: float = 1.0
    memory_mb: int = 64
    wall_seconds: float = 5.0
    cleanup: bool = True


@dataclasses.dataclass
class CageResult:
    """Structured outcome of a mock run (always synthetic)."""

    task_id: str
    status: str
    exit_code: int
    duration_seconds: float
    stdout: str
    stderr: str
    artifacts: Tuple[str, ...]
    cleanup: Dict[str, object]
    audit: Dict[str, object]
    reason: Optional[str] = None
    simulated: bool = True
    process_started: bool = False
    container_started: bool = False

    def to_dict(self):
        payload = dataclasses.asdict(self)
        payload["artifacts"] = list(self.artifacts)
        return payload


# ----------------------------------------------------------- path helpers
def _has_control_chars(value):
    return any(ord(ch) < 32 for ch in value)


def normalize_workspace_root(path):
    """Return a normalised absolute workspace root or raise ``CagePolicyError``."""
    if not isinstance(path, str):
        raise CagePolicyError("INVALID_WORKSPACE_ROOT",
                              "workspace root must be a string")
    if not path or path != path.strip():
        raise CagePolicyError("INVALID_WORKSPACE_ROOT",
                              "workspace root must be non-empty without padding")
    if "\\" in path:
        raise CagePolicyError("INVALID_WORKSPACE_ROOT",
                              "workspace root must use forward slashes")
    if _has_control_chars(path):
        raise CagePolicyError("UNSAFE_PATH", "control characters in workspace root")
    trimmed = path.rstrip("/")
    parts = trimmed.split("/")
    if ".." in parts:
        raise CagePolicyError("WORKSPACE_TRAVERSAL",
                              "workspace root contains a parent segment")
    if not trimmed or trimmed == "" or not _ROOT.match(trimmed):
        raise CagePolicyError("INVALID_WORKSPACE_ROOT",
                              "workspace root must be an absolute posix-style path")
    if len(trimmed) > 200:
        raise CagePolicyError("INVALID_WORKSPACE_ROOT",
                              "workspace root longer than 200 characters")
    return trimmed


def _contains(root, candidate):
    if candidate == root:
        return True
    if not candidate.startswith(root + "/"):
        return False
    return ".." not in candidate.split("/")


def normalize_relative_path(path, root):
    """Normalise a relative write path confined to ``root`` or raise."""
    if not isinstance(path, str):
        raise CagePolicyError("UNSAFE_PATH", "write path must be a string")
    if not path or path != path.strip():
        raise CagePolicyError("UNSAFE_PATH", "write path must be non-empty without padding")
    if "\\" in path:
        raise CagePolicyError("UNSAFE_PATH", "write path must use forward slashes")
    if _has_control_chars(path):
        raise CagePolicyError("UNSAFE_PATH", "control characters in write path")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise CagePolicyError("PATH_OUTSIDE_ROOT",
                              "absolute write path escapes the workspace root")
    raw_parts = path.split("/")
    if ".." in raw_parts:
        raise CagePolicyError("WORKSPACE_TRAVERSAL",
                              "write path contains a parent segment")
    parts = [part for part in raw_parts if part not in ("", ".")]
    if not parts:
        raise CagePolicyError("UNSAFE_PATH", "write path refers to the workspace root")
    for part in parts:
        if not _SEGMENT.match(part):
            raise CagePolicyError("UNSAFE_PATH",
                                  "unsafe write path segment: %r" % (part,))
    candidate = root + "/" + "/".join(parts)
    if not _contains(root, candidate):
        raise CagePolicyError("PATH_OUTSIDE_ROOT",
                              "resolved write path escapes the workspace root")
    return "/".join(parts)


def _positive_number(value, field, ceiling):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CagePolicyError("INVALID_RESOURCE", "%s must be numeric" % field)
    if value <= 0:
        raise CagePolicyError("INVALID_RESOURCE", "%s must be greater than zero" % field)
    if float(value) > float(ceiling):
        raise CagePolicyError(
            "RESOURCE_CAP_EXCEEDED",
            "%s=%s exceeds the supported ceiling %s" % (field, value, ceiling),
        )
    return float(value)


# ---------------------------------------------------------- policy checks
def validate_policy(policy):
    """Validate a policy and return its normalised form (raise on violation)."""
    if not isinstance(policy, IsolationPolicy):
        raise CagePolicyError("INVALID_POLICY",
                              "policy must be an IsolationPolicy instance")

    root = normalize_workspace_root(policy.workspace_root)

    if not isinstance(policy.network_policy, str):
        raise CagePolicyError("INVALID_POLICY", "network_policy must be a string")
    network = policy.network_policy.strip().lower()
    if network != NETWORK_DENY_ONLY:
        raise CagePolicyError(
            "NETWORK_DENIED",
            "network_policy=%r is not permitted; only %r is supported"
            % (policy.network_policy, NETWORK_DENY_ONLY),
        )

    if not isinstance(policy.cleanup, bool) or policy.cleanup is not True:
        raise CagePolicyError("MISSING_CLEANUP",
                              "policy must request ephemeral cleanup")

    cpu_seconds = _positive_number(policy.cpu_seconds, "cpu_seconds", MAX_CPU_SECONDS)
    memory_mb = _positive_number(policy.memory_mb, "memory_mb", MAX_MEMORY_MB)
    wall_seconds = _positive_number(policy.wall_seconds, "wall_seconds", MAX_WALL_SECONDS)

    if isinstance(policy.allowed_write_paths, (str, bytes)):
        raise CagePolicyError("INVALID_POLICY",
                              "allowed_write_paths must be a sequence of strings")
    write_paths: List[str] = []
    for entry in policy.allowed_write_paths:
        normalised = normalize_relative_path(entry, root)
        if normalised not in write_paths:
            write_paths.append(normalised)
    if len(write_paths) > MAX_POLICY_WRITE_PATHS:
        raise CagePolicyError("INVALID_POLICY",
                              "too many allowed write paths (max %d)"
                              % MAX_POLICY_WRITE_PATHS)

    if isinstance(policy.env_allowlist, (str, bytes)):
        raise CagePolicyError("INVALID_POLICY",
                              "env_allowlist must be a sequence of strings")
    env_names: List[str] = []
    for name in policy.env_allowlist:
        if not isinstance(name, str) or not _ENV_NAME.match(name):
            raise CagePolicyError("INVALID_POLICY",
                                  "unsafe environment variable name: %r" % (name,))
        if name not in env_names:
            env_names.append(name)
    if len(env_names) > MAX_ENV_ALLOWLIST:
        raise CagePolicyError("INVALID_POLICY",
                              "too many allowlisted variables (max %d)" % MAX_ENV_ALLOWLIST)

    normalised = {
        "workspace_root": root,
        "allowed_write_paths": tuple(write_paths),
        "env_allowlist": tuple(env_names),
        "network_policy": network,
        "cpu_seconds": cpu_seconds,
        "memory_mb": int(memory_mb),
        "wall_seconds": wall_seconds,
        "cleanup": True,
    }
    normalised["policy_digest"] = _policy_digest(normalised)
    return normalised


def _policy_digest(normalised):
    payload = {}
    for field in POLICY_DIGEST_FIELDS:
        value = normalised[field]
        payload[field] = list(value) if isinstance(value, tuple) else value
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


# --------------------------------------------------------- request checks
def _request_token(value, field):
    if not isinstance(value, str) or not _TOKEN.match(value):
        raise CagePolicyError("INVALID_REQUEST",
                              "%s must be a safe identifier token" % field)
    return value


def _validate_command(command):
    if isinstance(command, (str, bytes)) or not isinstance(command, tuple):
        raise CagePolicyError("INVALID_REQUEST", "command must be a tuple of strings")
    if not command or len(command) > MAX_COMMAND_TOKENS:
        raise CagePolicyError("INVALID_REQUEST",
                              "command must contain 1..%d tokens" % MAX_COMMAND_TOKENS)
    for token in command:
        if not isinstance(token, str) or not token or not _ARG.match(token):
            raise CagePolicyError("UNSAFE_COMMAND",
                                  "unsafe command token: %r" % (token,))
    if command[0] not in ALLOWED_MOCK_COMMANDS:
        raise CagePolicyError(
            "COMMAND_NOT_ALLOWED",
            "only synthetic mock commands are accepted: %s"
            % ", ".join(sorted(ALLOWED_MOCK_COMMANDS)),
        )
    return tuple(command)


def _validate_request_against(request, policy):
    if not isinstance(request, CageRequest):
        raise CagePolicyError("INVALID_REQUEST",
                              "request must be a CageRequest instance")
    root = policy["workspace_root"]
    task_id = _request_token(request.task_id, "task_id")

    request_root = normalize_workspace_root(request.workspace_root)
    if request_root != root:
        raise CagePolicyError(
            "WORKSPACE_MISMATCH",
            "request root %r does not match policy root %r" % (request_root, root),
        )

    if request.network:
        raise CagePolicyError("NETWORK_DENIED",
                              "request asked for network access while policy denies it")

    cpu_seconds = _positive_number(request.cpu_seconds, "cpu_seconds",
                                   policy["cpu_seconds"])
    memory_mb = _positive_number(request.memory_mb, "memory_mb",
                                 policy["memory_mb"])
    wall_seconds = _positive_number(request.wall_seconds, "wall_seconds",
                                    policy["wall_seconds"])

    if not isinstance(request.cleanup, bool) or request.cleanup is not True:
        raise CagePolicyError("MISSING_CLEANUP",
                              "request must request ephemeral cleanup")

    if request.simulate not in SIMULATIONS:
        raise CagePolicyError("INVALID_REQUEST",
                              "simulate must be one of %s" % ", ".join(SIMULATIONS))

    if not isinstance(request.env, Mapping):
        raise CagePolicyError("INVALID_REQUEST", "env must be a mapping")
    env = {}
    for name, value in request.env.items():
        if not isinstance(name, str) or name not in policy["env_allowlist"]:
            raise CagePolicyError("ENV_VAR_NOT_ALLOWED",
                                  "environment variable %r is not allowlisted" % (name,))
        if not isinstance(value, str) or len(value) > 128 or _has_control_chars(value):
            raise CagePolicyError("ENV_VALUE_UNSAFE",
                                  "unsafe value for environment variable %r" % (name,))
        env[name] = value
    if len(env) > MAX_ENV_ALLOWLIST:
        raise CagePolicyError("INVALID_REQUEST", "too many environment variables")

    if isinstance(request.write_paths, (str, bytes)):
        raise CagePolicyError("INVALID_REQUEST", "write_paths must be a sequence")
    write_paths: List[str] = []
    for entry in request.write_paths:
        normalised = normalize_relative_path(entry, root)
        if normalised not in policy["allowed_write_paths"]:
            raise CagePolicyError(
                "WRITE_PATH_NOT_ALLOWED",
                "write path %r is outside the policy allowlist" % (normalised,),
            )
        if normalised not in write_paths:
            write_paths.append(normalised)
    if len(write_paths) > MAX_REQUEST_WRITE_PATHS:
        raise CagePolicyError("INVALID_REQUEST",
                              "too many write paths (max %d)" % MAX_REQUEST_WRITE_PATHS)

    command = _validate_command(request.command)

    return {
        "task_id": task_id,
        "workspace_root": root,
        "command": command,
        "env": env,
        "write_paths": tuple(write_paths),
        "simulate": request.simulate,
        "cpu_seconds": cpu_seconds,
        "memory_mb": int(memory_mb),
        "wall_seconds": wall_seconds,
        "cleanup": True,
    }


def validate_request(request, policy):
    """Validate ``request`` against ``policy``; return its normalised form."""
    if isinstance(policy, IsolationPolicy):
        normalised_policy = validate_policy(policy)
    elif isinstance(policy, dict) and "policy_digest" in policy:
        normalised_policy = dict(policy)
    else:
        raise CagePolicyError("INVALID_POLICY",
                              "policy must be an IsolationPolicy or validated policy")
    return _validate_request_against(request, normalised_policy)


# ------------------------------------------------------------- mock runner
class LocalMockCage:
    """Deterministic synthetic runner used to exercise the policy contract.

    The runner deliberately has no execution path: results are derived from a
    hash of the request identity, so two runs of the same request are identical
    and nothing outside this process is ever touched.
    """

    def __init__(self, policy):
        self._policy = validate_policy(policy)
        self._audit: List[Dict[str, object]] = []
        self._sequence = 0

    # ---------------------------------------------------------- accessors
    @property
    def policy(self):
        return dict(self._policy)

    @property
    def policy_digest(self):
        return self._policy["policy_digest"]

    def audit_records(self):
        return [json.loads(json.dumps(record)) for record in self._audit]

    def snapshot(self):
        statuses: Dict[str, int] = {}
        for record in self._audit:
            status = str(record.get("status"))
            statuses[status] = statuses.get(status, 0) + 1
        return {
            "policy_digest": self._policy["policy_digest"],
            "workspace_root": self._policy["workspace_root"],
            "network_policy": self._policy["network_policy"],
            "runs": len(self._audit),
            "statuses": statuses,
            "process_started_any": False,
            "container_started_any": False,
            "last_status": self._audit[-1]["status"] if self._audit else None,
        }

    def capabilities(self):
        return describe_capabilities()

    # ------------------------------------------------------------ runner
    def _work_units(self, normalised):
        seed = "|".join(
            (normalised["task_id"], self._policy["workspace_root"]) +
            normalised["write_paths"]
        )
        digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()
        return 1 + int(digest[:8], 16) % 5

    def _artifacts(self, normalised):
        root = self._policy["workspace_root"]
        artifacts = [root + "/" + path for path in normalised["write_paths"]]
        artifacts.append(root + "/" + "mock-output.log")
        return tuple(artifacts)

    def _cleanup_plan(self, normalised, status):
        artifacts = self._artifacts(normalised)
        return {
            "mode": "ephemeral_reset",
            "targets": list(artifacts),
            "retention": "none",
            "verified": True,
            "status": "performed",
            "complete": status != "timeout",
            "records": [
                {"target": artifact, "action": "discard", "verified": True}
                for artifact in artifacts
            ],
            "notes": (
                "simulated cleanup only; no filesystem object exists"
            ),
        }

    def _audit_record(self, normalised, status, exit_code, duration, cleanup):
        record = {
            "sequence": self._sequence,
            "task_id": normalised["task_id"],
            "status": status,
            "exit_code": exit_code,
            "simulated_duration_seconds": duration,
            "policy_digest": self._policy["policy_digest"],
            "request_digest": hashlib.sha256(
                json.dumps(
                    {
                        "task_id": normalised["task_id"],
                        "command": list(normalised["command"]),
                        "write_paths": list(normalised["write_paths"]),
                        "simulate": normalised["simulate"],
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
            ).hexdigest(),
            "workspace_root": self._policy["workspace_root"],
            "write_paths": list(normalised["write_paths"]),
            "network_policy": self._policy["network_policy"],
            "limits": {
                "cpu_seconds": normalised["cpu_seconds"],
                "memory_mb": normalised["memory_mb"],
                "wall_seconds": normalised["wall_seconds"],
            },
            "cleanup_status": cleanup["status"],
            "cleanup_verified": cleanup["verified"],
            "simulated": True,
            "process_started": False,
            "container_started": False,
        }
        return record

    def run(self, request):
        """Validate and run one synthetic task. No real execution happens."""
        normalised = _validate_request_against(request, self._policy)
        units = self._work_units(normalised)
        artifacts = self._artifacts(normalised)
        simulate = normalised["simulate"]

        if simulate == "timeout":
            status = "timeout"
            exit_code = STATUS_EXIT_CODE["timeout"]
            duration = float(self._policy["wall_seconds"])
            stdout = (
                "[mock] task=%s units=%d started=false\n" % (normalised["task_id"], units)
            )
            stderr = "[mock] simulated timeout: wall budget exhausted at %.1fs" % duration
            reason = "SIMULATED_TIMEOUT"
        elif simulate == "failure":
            status = "failure"
            exit_code = STATUS_EXIT_CODE["failure"]
            duration = round(0.25 * units, 3)
            stdout = (
                "[mock] task=%s units=%d started=false\n" % (normalised["task_id"], units)
            )
            stderr = "[mock] simulated failure: synthetic step aborted"
            reason = "SIMULATED_FAILURE"
        else:
            status = "success"
            exit_code = STATUS_EXIT_CODE["success"]
            duration = round(0.25 * units, 3)
            stdout = (
                "[mock] task=%s units=%d started=false\n"
                "[mock] write_paths=%d artifacts=%d\n"
                "[mock] process_started=false container_started=false network=deny\n"
                % (
                    normalised["task_id"],
                    units,
                    len(normalised["write_paths"]),
                    len(artifacts),
                )
            )
            stderr = ""
            reason = None

        cleanup = self._cleanup_plan(normalised, status)
        record = self._audit_record(
            normalised, status, exit_code, duration, cleanup
        )
        self._sequence += 1
        self._audit.append(record)

        result = CageResult(
            task_id=normalised["task_id"],
            status=status,
            exit_code=exit_code,
            duration_seconds=duration,
            stdout=stdout,
            stderr=stderr,
            artifacts=artifacts,
            cleanup=cleanup,
            audit=json.loads(json.dumps(record)),
            reason=reason,
            simulated=True,
            process_started=False,
            container_started=False,
        )
        return result

    def run_all(self, batch):
        """Run a sequence of synthetic tasks, stopping on the first violation."""
        return [self.run(item) for item in batch]

    def preflight(self):
        """Return the read-only policy/capability summary used by the docs."""
        return {
            "ready": True,
            "policy_digest": self._policy["policy_digest"],
            "workspace_root": self._policy["workspace_root"],
            "network_policy": self._policy["network_policy"],
            "limits": {
                "cpu_seconds": self._policy["cpu_seconds"],
                "memory_mb": self._policy["memory_mb"],
                "wall_seconds": self._policy["wall_seconds"],
            },
            "write_paths": list(self._policy["allowed_write_paths"]),
            "env_allowlist": list(self._policy["env_allowlist"]),
            "cleanup": self._policy["cleanup"],
            "capabilities": describe_capabilities(),
            "real_execution": False,
        }


def describe_capabilities():
    """Return a copy of the REAL / DESIGN / BLOCKED capability labels."""
    return {label: tuple(items) for label, items in CAPABILITIES.items()}