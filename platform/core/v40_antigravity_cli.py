"""V4.0 M1: Real Antigravity CLI (``agy.exe``) inspection, command builder, and
stream-json NDJSON parser.

Key guarantees:
* Only verifies and uses flags actually discovered via ``agy --help``.
* Strictly forbids ``--dangerously-skip-permissions`` (fails closed).
* Real ``agy --print`` task execution remains BLOCKED unless OS-level isolation
  for all file tools & commands is independently verified.
* Provides honest ``stream-json`` NDJSON parsing proven against captured
  ``agy`` 1.5.x event logs (``init``, ``step_update``, ``result``).
"""
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Tuple


DEFAULT_CLI_CANDIDATES = (
    r"${DEVTOOLS_ROOT}\agy\bin\agy.exe",
)
FORBIDDEN_FLAGS = frozenset({"--dangerously-skip-permissions"})


class CliPolicyError(ValueError):
    """Raised when a CLI command violates safety or interface verification."""


@dataclass(frozen=True)
class CliInspection:
    available: bool
    binary_path: Optional[str]
    binary_sha256: Optional[str]
    version: Optional[str]
    supported_flags: FrozenSet[str]
    supported_subcommands: FrozenSet[str]
    probe_exit_codes: Tuple[int, ...] = ()
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "available": self.available,
            "binary_path": self.binary_path,
            "binary_sha256": self.binary_sha256,
            "version": self.version,
            "supported_flags": sorted(self.supported_flags),
            "supported_subcommands": sorted(self.supported_subcommands),
            "probe_exit_codes": list(self.probe_exit_codes),
            "error": self.error,
        }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def find_agy_binary(explicit_path: Optional[str] = None) -> Optional[Path]:
    candidates = []
    if explicit_path:
        candidates.append(explicit_path)
    which_hit = shutil.which("agy")
    if which_hit:
        candidates.append(which_hit)
    candidates.extend(DEFAULT_CLI_CANDIDATES)
    for item in candidates:
        p = Path(item)
        if p.is_file() and not p.is_symlink():
            return p.resolve()
    return None


def parse_help_output(help_text: str) -> Tuple[FrozenSet[str], FrozenSet[str]]:
    flags = set()
    subcommands = set()
    in_subcommands = False
    for line in (help_text or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("Available subcommands:"):
            in_subcommands = True
            continue
        if in_subcommands:
            if not stripped:
                continue
            m_sub = re.match(r"^([a-z][a-z0-9-]+)\s{2,}", stripped)
            if m_sub:
                subcommands.add(m_sub.group(1))
            continue
        m_flag = re.match(r"^(--[a-z0-9-]+|-[a-zA-Z])\s", stripped)
        if m_flag:
            flags.add(m_flag.group(1))
    return frozenset(flags), frozenset(subcommands)


_INSPECTION_CACHE: Dict[Tuple[str, int, int], CliInspection] = {}


def inspect_installed_cli(
    explicit_path: Optional[str] = None,
    timeout: int = 10,
    *,
    force_refresh: bool = False,
    respect_vm_only: bool = True,
) -> CliInspection:
    """Read-only probe of installed ``agy.exe``: version, SHA-256, and ``--help``."""
    if respect_vm_only and os.environ.get("JJH_ANTIGRAVITY_VM_ONLY") == "1":
        return CliInspection(False, None, None, None, frozenset(), frozenset(), error="ANTIGRAVITY_VM_ONLY")
    binary = find_agy_binary(explicit_path)
    if binary is None:
        return CliInspection(
            available=False,
            binary_path=None,
            binary_sha256=None,
            version=None,
            supported_flags=frozenset(),
            supported_subcommands=frozenset(),
            error="AGY_BINARY_NOT_FOUND",
        )
    st = binary.stat()
    cache_key = (str(binary), st.st_size, st.st_mtime_ns)
    if not force_refresh and cache_key in _INSPECTION_CACHE:
        return _INSPECTION_CACHE[cache_key]
    digest = _sha256_file(binary)
    try:
        ver_proc = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        help_proc = subprocess.run(
            [str(binary), "--help"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CliInspection(
            available=False,
            binary_path=str(binary),
            binary_sha256=digest,
            version=None,
            supported_flags=frozenset(),
            supported_subcommands=frozenset(),
            error=f"CLI_PROBE_FAILED:{type(exc).__name__}",
        )

    version_text = (ver_proc.stdout or ver_proc.stderr or "").strip().splitlines()
    version = version_text[0].strip() if version_text else None
    combined_help = (help_proc.stdout or "") + "\n" + (help_proc.stderr or "")
    flags, subcommands = parse_help_output(combined_help)
    ok = ver_proc.returncode == 0 and bool(version) and "--print" in flags and "--output-format" in flags
    result = CliInspection(
        available=ok,
        binary_path=str(binary),
        binary_sha256=digest,
        version=version,
        supported_flags=flags,
        supported_subcommands=subcommands,
        probe_exit_codes=(ver_proc.returncode, help_proc.returncode),
        error=None if ok else "CLI_HELP_CONTRACT_UNEXPECTED",
    )
    _INSPECTION_CACHE[cache_key] = result
    return result


def build_print_command(
    inspection: CliInspection,
    *,
    prompt: str,
    sandbox: bool = True,
    output_format: str = "stream-json",
    conversation_id: Optional[str] = None,
    new_project: bool = False,
    disable_slash_commands: bool = True,
    print_timeout: Optional[str] = None,
    add_dirs: Sequence[str] = (),
    extra_flags: Sequence[str] = (),
) -> List[str]:
    """Build a verified ``agy`` invocation strictly from inspected ``--help`` flags."""
    if not inspection.available or not inspection.binary_path:
        raise CliPolicyError("CLI_UNAVAILABLE")
    if not sandbox:
        raise CliPolicyError("SANDBOX_DISABLE_FORBIDDEN")
    for flag in extra_flags:
        if flag in FORBIDDEN_FLAGS or flag == "--dangerously-skip-permissions":
            raise CliPolicyError("FORBIDDEN_SANDBOX_BYPASS_FLAG")
        if flag.startswith("-") and flag not in inspection.supported_flags:
            raise CliPolicyError(f"UNVERIFIED_CLI_FLAG:{flag}")
    if output_format not in ("text", "json", "stream-json"):
        raise CliPolicyError("INVALID_OUTPUT_FORMAT")
    if not isinstance(prompt, str) or not prompt.strip():
        raise CliPolicyError("EMPTY_PROMPT")

    needed = ["--print", "--output-format", "--sandbox"]
    if disable_slash_commands:
        needed.append("--disable-slash-commands")
    if new_project and not conversation_id:
        needed.append("--new-project")
    if conversation_id:
        needed.append("--conversation")
    if print_timeout is not None:
        needed.append("--print-timeout")
    if add_dirs:
        needed.append("--add-dir")

    missing = [f for f in needed if f not in inspection.supported_flags]
    if missing:
        raise CliPolicyError("UNSUPPORTED_CLI_FLAGS:" + ",".join(missing))

    cmd: List[str] = [
        inspection.binary_path,
        "--print",
        "--output-format",
        output_format,
        "--sandbox",
    ]
    if disable_slash_commands:
        cmd.append("--disable-slash-commands")
    if conversation_id:
        cmd.extend(["--conversation", conversation_id])
    elif new_project:
        cmd.append("--new-project")
    if print_timeout is not None:
        cmd.extend(["--print-timeout", str(print_timeout)])
    for d in add_dirs:
        cmd.extend(["--add-dir", str(d)])
    cmd.extend(extra_flags)
    cmd.append(prompt)
    return cmd


@dataclass
class ParsedToolAction:
    step_index: int
    tool_name: str
    state: str
    parameters: Dict[str, Any] = field(default_factory=dict)
    output: Optional[str] = None
    error_type: Optional[str] = None
    error_message: Optional[str] = None
    duration_seconds: Optional[float] = None


@dataclass
class ParsedStreamJson:
    conversation_id: Optional[str]
    init_cwd: Optional[str]
    permission_mode: Optional[str]
    tools: Tuple[str, ...]
    actions: Tuple[ParsedToolAction, ...]
    provider_status: Optional[str]
    provider_response: Optional[str]
    denied_actions: Tuple[Dict[str, Any], ...]
    usage: Dict[str, Any]
    has_init: bool
    has_result: bool
    malformed_lines: Tuple[str, ...]
    warnings: Tuple[str, ...] = ()
    actual_model: Optional[str] = None
    model_display_name: Optional[str] = None
    model_evidence_source: str = "none"

    @property
    def complete_capture(self) -> bool:
        return self.has_init and self.has_result and not self.malformed_lines

    @property
    def model_confirmation_status(self) -> str:
        if self.actual_model:
            return "confirmed"
        if self.model_display_name:
            return "display_name_only"
        return "unconfirmed"


def parse_stream_json(ndjson_text: str) -> ParsedStreamJson:
    """Parse ``agy --output-format stream-json`` NDJSON without hiding denials or errors."""
    conversation_id: Optional[str] = None
    init_cwd: Optional[str] = None
    permission_mode: Optional[str] = None
    tools: Tuple[str, ...] = ()
    has_init = False
    has_result = False
    provider_status: Optional[str] = None
    provider_response: Optional[str] = None
    denied_actions: List[Dict[str, Any]] = []
    usage: Dict[str, Any] = {}
    malformed: List[str] = []
    warnings: List[str] = []
    actual_model: Optional[str] = None
    model_display_name: Optional[str] = None
    model_evidence_source: str = "none"
    steps_by_key: Dict[Tuple[int, str], ParsedToolAction] = {}

    for raw in (ndjson_text or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.lower().startswith("warning:"):
            warnings.append(line[:300])
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            malformed.append(line[:200])
            continue
        if not isinstance(obj, dict) or "event" not in obj:
            malformed.append(line[:200])
            continue

        ev = obj.get("event")
        if conversation_id is None and isinstance(obj.get("conversation_id"), str):
            conversation_id = obj["conversation_id"]

        if ev == "init":
            has_init = True
            init_data = obj.get("init") or {}
            if isinstance(init_data, dict):
                init_cwd = init_data.get("cwd")
                permission_mode = init_data.get("permission_mode")
                raw_tools = init_data.get("tools")
                if isinstance(raw_tools, list):
                    tools = tuple(str(t) for t in raw_tools)
                for mkey in ("model_id", "model", "actual_model"):
                    mval = init_data.get(mkey)
                    if isinstance(mval, str) and mval.strip():
                        actual_model = mval.strip()
                        model_evidence_source = f"init.{mkey}"
                        break
                if not actual_model and isinstance(init_data.get("model_display_name"), str) and init_data["model_display_name"].strip():
                    model_display_name = init_data["model_display_name"].strip()
                    model_evidence_source = "init.model_display_name"
        elif ev == "step_update":
            su = obj.get("step_update") or {}
            if not isinstance(su, dict):
                malformed.append(line[:200])
                continue
            if conversation_id is None and isinstance(su.get("conversation_id"), str):
                conversation_id = su["conversation_id"]
            for mkey in ("model_id", "model", "actual_model"):
                mval = su.get(mkey)
                if isinstance(mval, str) and mval.strip():
                    actual_model = mval.strip()
                    model_evidence_source = f"step_update.{mkey}"
                    break
            if su.get("step_type") == "tool":
                step_idx = su.get("step_index")
                if type(step_idx) is not int:
                    step_idx = -1
                tool_name = str(su.get("tool_name") or "")
                state = str(su.get("state") or "UNKNOWN")
                info = su.get("tool_info") or {}
                params = info.get("parameters") if isinstance(info, dict) and isinstance(info.get("parameters"), dict) else {}
                out = info.get("output") if isinstance(info, dict) and isinstance(info.get("output"), str) else None
                err_obj = info.get("error") if isinstance(info, dict) else None
                err_type = err_obj.get("type") if isinstance(err_obj, dict) else None
                err_msg = err_obj.get("message") if isinstance(err_obj, dict) else None
                dur = su.get("duration_seconds") if isinstance(su.get("duration_seconds"), (int, float)) else None
                key = (step_idx, tool_name)
                existing = steps_by_key.get(key)
                if existing is None:
                    steps_by_key[key] = ParsedToolAction(
                        step_index=step_idx,
                        tool_name=tool_name,
                        state=state,
                        parameters=params,
                        output=out,
                        error_type=err_type,
                        error_message=err_msg,
                        duration_seconds=dur,
                    )
                else:
                    existing.state = state
                    if params:
                        existing.parameters = params
                    if out is not None:
                        existing.output = out
                    if err_type is not None:
                        existing.error_type = err_type
                    if err_msg is not None:
                        existing.error_message = err_msg
                    if dur is not None:
                        existing.duration_seconds = dur
        elif ev == "result":
            has_result = True
            res = obj.get("result") or {}
            if isinstance(res, dict):
                if conversation_id is None and isinstance(res.get("conversation_id"), str):
                    conversation_id = res["conversation_id"]
                provider_status = res.get("status")
                provider_response = res.get("response")
                raw_denied = res.get("denied_actions")
                if isinstance(raw_denied, list):
                    denied_actions = [item for item in raw_denied if isinstance(item, dict)]
                if isinstance(res.get("usage"), dict):
                    usage = dict(res["usage"])
                for mkey in ("model_id", "model", "actual_model", "response_model"):
                    mval = res.get(mkey)
                    if isinstance(mval, str) and mval.strip():
                        actual_model = mval.strip()
                        model_evidence_source = f"result.{mkey}"
                        break
                if not actual_model and isinstance(res.get("model_display_name"), str) and res["model_display_name"].strip():
                    model_display_name = res["model_display_name"].strip()
                    model_evidence_source = "result.model_display_name"

    ordered = tuple(steps_by_key[k] for k in sorted(steps_by_key))
    return ParsedStreamJson(
        conversation_id=conversation_id,
        init_cwd=init_cwd,
        permission_mode=permission_mode,
        tools=tools,
        actions=ordered,
        provider_status=provider_status,
        provider_response=provider_response,
        denied_actions=tuple(denied_actions),
        usage=usage,
        has_init=has_init,
        has_result=has_result,
        malformed_lines=tuple(malformed),
        warnings=tuple(warnings),
        actual_model=actual_model,
        model_display_name=model_display_name,
        model_evidence_source=model_evidence_source,
    )
