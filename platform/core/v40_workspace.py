"""V4.0 M4: Isolated per-task workspaces, path/reparse-point enforcement, Windows
OS-isolation assessment, and JobObject-backed process tree execution.

Honest capability boundary:
* REAL: Python path normalization, traversal rejection, symlink AND NTFS
  junction (``FILE_ATTRIBUTE_REPARSE_POINT``) rejection across every ancestor,
  protected host/project directory blocking, minimal sanitized env, and Windows
  ``CreateJobObjectW`` (``KILL_ON_JOB_CLOSE``) process-tree termination.
* BLOCKED (real CLI): Python path checks and JobObjects alone do NOT stop an
  external ``agy.exe`` process's built-in file tools from reading files owned by
  the same Windows user outside the workspace. Until a dedicated low-privilege
  Windows identity / verified AppContainer / isolated VM guest is proven,
  ``os_sandbox_ready_for_real_cli`` evaluates to ``False``.
"""
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple


SENSITIVE_ENV_PREFIXES = (
    "JJH_",
    "GEMINI_",
    "GOOGLE_",
    "OPENAI_",
    "DEEPSEEK_",
    "ANTHROPIC_",
    "CLAUDE_",
    "GITHUB_",
    "GIT_ASKPASS",
    "SSH_",
    "AWS_",
    "AZURE_",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)

SAFE_ENV_KEYS = (
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "OS",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "LANG",
    "LC_ALL",
)

WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)

FORBIDDEN_SHELL_METACHARS = set("&|;><`$\n\r")
DEFAULT_PROTECTED_PREFIXES = (
    r"${WORKSPACE_ROOT}\jjh-builds-platform",
    r"${WORKSPACE_ROOT}\2026-11-14\new-chat\outputs",
    r"${WORK_CACHE_ROOT}\Projects\SurfCore",
)


class WorkspaceViolationError(PermissionError):
    """Raised when a path, symlink/junction, or command violates workspace isolation."""

    def __init__(self, code: str, category: str, detail: str = ""):
        super().__init__(f"{code}: {category}" + (f" ({detail})" if detail else ""))
        self.code = code
        self.category = category
        self.detail = detail


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        # Fail closed on unreadable/ambiguous filesystem objects.
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400))


def _path_is_within(child_path: str, parent_path: str) -> bool:
    try:
        c_norm = os.path.normcase(os.path.abspath(child_path))
        p_norm = os.path.normcase(os.path.abspath(parent_path))
        return os.path.commonpath([c_norm, p_norm]) == p_norm
    except (ValueError, OSError):
        return False


def _same_or_under(candidate: Path, root: Path) -> bool:
    try:
        return _path_is_within(os.path.realpath(str(candidate)), os.path.realpath(str(root)))
    except OSError:
        return False


def _matches_protected(candidate_real: str, protected_roots: Sequence[str], workspace_real: str) -> Optional[str]:
    cand_norm = os.path.normcase(candidate_real)
    ws_norm = os.path.normcase(workspace_real)
    for raw_root in protected_roots:
        if not raw_root:
            continue
        prot_real = os.path.realpath(raw_root)
        if cand_norm == ws_norm:
            continue
        if _path_is_within(candidate_real, prot_real):
            return raw_root
    return None


def _build_default_protected_paths(workspace_real: str) -> Tuple[str, ...]:
    items: List[str] = list(DEFAULT_PROTECTED_PREFIXES)
    home = os.path.expanduser("~")
    if home and os.path.isdir(home):
        home_real = os.path.realpath(home)
        for sub in (".ssh", ".gemini", ".aws", ".kube", "Desktop", "Documents", os.path.join("AppData", "Roaming")):
            cand = os.path.join(home_real, sub)
            if not _path_is_within(workspace_real, cand):
                items.append(cand)
        if not _path_is_within(workspace_real, home_real):
            items.append(home_real)
    return tuple(dict.fromkeys(items))


def _query_windows_isolation() -> Dict[str, Any]:
    """Read-only probe of real Windows host isolation primitives."""
    if os.name != "nt":
        return {
            "platform": sys.platform,
            "is_admin": False,
            "job_object_supported": False,
            "reparse_point_detection_supported": True,
            "windows_sandbox_available": False,
            "hyperv_vm_available": False,
            "wsl_present": False,
            "os_sandbox_ready_for_real_cli": False,
            "reason": "NON_WINDOWS_HOST_OR_UNVERIFIED_GUEST",
        }
    is_admin = False
    job_supported = False
    try:
        shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        is_admin = bool(shell32.IsUserAnAdmin())
    except OSError:
        pass
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.CreateJobObjectW(None, None)
        if handle:
            job_supported = True
            kernel32.CloseHandle(handle)
    except OSError:
        pass

    windows_sandbox = shutil.which("WindowsSandbox") is not None
    vm_tools = any(shutil.which(cmd) is not None for cmd in ("vmconnect", "VBoxManage", "vmrun"))
    wsl_present = shutil.which("wsl") is not None

    return {
        "platform": sys.platform,
        "is_admin": is_admin,
        "current_user_medium_il": not is_admin,
        "job_object_supported": job_supported,
        "reparse_point_detection_supported": hasattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT"),
        "windows_sandbox_available": windows_sandbox,
        "vm_guest_tool_available": vm_tools,
        "wsl_present": wsl_present,
        "os_sandbox_ready_for_real_cli": False,
        "reason": (
            "NO_OS_ISOLATION_BOUNDARY_FOR_AGY_FILE_TOOLS: WindowsSandbox/VM unavailable, "
            "and current HP user SID has read access to user/workspace directories outside "
            "an isolated workspace."
        ),
    }


def assess_windows_isolation() -> Dict[str, Any]:
    """Return a structured, honest evaluation of OS-level isolation on this host."""
    return _query_windows_isolation()


@dataclass(frozen=True)
class WorkspacePolicy:
    workspace_id: str
    workspace_root: Path
    allowed_paths: Tuple[str, ...] = (".",)
    allowed_commands: Tuple[str, ...] = ("python", "py", "unittest")
    network_policy: str = "deny"
    protected_paths: Tuple[str, ...] = ()

    @classmethod
    def create(
        cls,
        workspace_id: str,
        workspace_root: Path,
        allowed_paths: Sequence[str] = (".",),
        allowed_commands: Sequence[str] = ("python", "py", "unittest"),
        extra_protected_paths: Sequence[str] = (),
    ) -> "WorkspacePolicy":
        if not re.fullmatch(r"[A-Za-z0-9._-]{3,64}", workspace_id or ""):
            raise ValueError("INVALID_WORKSPACE_ID")
        root = Path(workspace_root)
        if _is_reparse_or_symlink(root):
            raise WorkspaceViolationError("REPARSE_POINT_DENIED", "workspace_root")
        root.mkdir(parents=True, exist_ok=True)
        real_root = Path(os.path.realpath(str(root)))
        if _is_reparse_or_symlink(real_root):
            raise WorkspaceViolationError("REPARSE_POINT_DENIED", "workspace_root")
        defaults = _build_default_protected_paths(str(real_root))
        protected = tuple(dict.fromkeys([*defaults, *extra_protected_paths]))
        return cls(
            workspace_id=workspace_id,
            workspace_root=real_root,
            allowed_paths=tuple(allowed_paths) or (".",),
            allowed_commands=tuple(allowed_commands),
            network_policy="deny",
            protected_paths=protected,
        )


class WorkspaceIsolation:
    """Enforces strict workspace isolation for paths, commands, env, and processes."""

    def __init__(self, policy: WorkspacePolicy):
        self.policy = policy
        self.root_real = os.path.realpath(str(policy.workspace_root))
        self.tmp_dir = Path(self.root_real) / ".jjh_tmp"
        self.tmp_dir.mkdir(exist_ok=True)

    def resolve_and_check_path(self, raw_path: str, operation: str = "read") -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip() or "\x00" in raw_path:
            raise WorkspaceViolationError("INVALID_PATH", "empty_or_null")
        cleaned = raw_path.strip()
        if cleaned.startswith(("\\\\", "//")):
            raise WorkspaceViolationError("DEVICE_OR_UNC_PATH_DENIED", "unc_or_device")

        normalized_slashes = cleaned.replace("\\", "/")
        parts = [p for p in normalized_slashes.split("/") if p not in ("", ".")]
        if any(p == ".." for p in parts):
            raise WorkspaceViolationError("PATH_TRAVERSAL_DENIED", "dotdot_segment")
        for seg in parts:
            stem = seg.split(".", 1)[0].upper()
            if stem in WINDOWS_RESERVED_NAMES:
                raise WorkspaceViolationError("RESERVED_NAME_DENIED", "windows_device")

        candidate = Path(cleaned)
        if not candidate.is_absolute():
            candidate = Path(self.root_real) / candidate

        # Check protected paths before even trusting filesystem resolution
        cand_abs = os.path.abspath(str(candidate))
        hit_prot = _matches_protected(cand_abs, self.policy.protected_paths, self.root_real)
        if hit_prot is not None:
            raise WorkspaceViolationError("PROTECTED_PATH_DENIED", "protected_target")

        # Check containment on lexical abspath first (handles cross-drive safely)
        if not _path_is_within(cand_abs, self.root_real):
            raise WorkspaceViolationError("OUTSIDE_WORKSPACE_DENIED", "external_path")

        # Walk every component inside workspace to catch symlinks and NTFS Junctions
        rel_parts = Path(cand_abs).relative_to(Path(self.root_real)).parts
        cursor = Path(self.root_real)
        for seg in rel_parts:
            cursor = cursor / seg
            if _is_reparse_or_symlink(cursor):
                raise WorkspaceViolationError("SYMLINK_OR_JUNCTION_DENIED", "reparse_point")

        # Resolve final target on disk (even for non-existent leaf, realpath resolves existing parents)
        real_target = os.path.realpath(str(candidate))
        if not _path_is_within(real_target, self.root_real):
            raise WorkspaceViolationError("REALPATH_ESCAPE_DENIED", "symlink_or_junction_escape")
        hit_prot_real = _matches_protected(real_target, self.policy.protected_paths, self.root_real)
        if hit_prot_real is not None:
            raise WorkspaceViolationError("PROTECTED_PATH_DENIED", "protected_target")

        # Enforce allowed relative subpaths if restricted beyond "."
        rel_posix = Path(real_target).relative_to(Path(self.root_real)).as_posix()
        if "." not in self.policy.allowed_paths:
            allowed_match = False
            for prefix in self.policy.allowed_paths:
                norm_prefix = prefix.replace("\\", "/").strip("/")
                if not norm_prefix or rel_posix == norm_prefix or rel_posix.startswith(norm_prefix + "/"):
                    allowed_match = True
                    break
            if not allowed_match:
                raise WorkspaceViolationError("PATH_OUTSIDE_ALLOWED_SCOPE", f"{operation}_scope")

        return Path(real_target)

    def validate_command(self, argv: Sequence[str]) -> List[str]:
        if isinstance(argv, str) or not isinstance(argv, (list, tuple)) or not argv:
            raise WorkspaceViolationError("COMMAND_DENIED", "must_be_nonempty_argv")
        args = [str(item) for item in argv]
        if any(any(ch in FORBIDDEN_SHELL_METACHARS for ch in item) or "\x00" in item for item in args):
            raise WorkspaceViolationError("COMMAND_DENIED", "shell_metachar_forbidden")
        exe_name = Path(args[0]).name.lower()
        exe_stem = Path(args[0]).stem.lower()
        allowed = {cmd.lower() for cmd in self.policy.allowed_commands}
        if exe_name not in allowed and exe_stem not in allowed:
            # Also allow exact python interpreter path if "python" or "py" is allowed
            if not (os.path.normcase(os.path.realpath(args[0])) == os.path.normcase(os.path.realpath(sys.executable)) and ("python" in allowed or "py" in allowed)):
                raise WorkspaceViolationError("COMMAND_DENIED", f"disallowed_command:{exe_stem}")
        return args

    def sanitized_env(self) -> Dict[str, str]:
        env: Dict[str, str] = {}
        for key in SAFE_ENV_KEYS:
            if key in os.environ:
                env[key] = os.environ[key]
        # Minimal PATH containing system directories and current Python directory only
        sys_root = os.environ.get("SYSTEMROOT", r"${WINDIR}")
        py_dir = str(Path(sys.executable).resolve().parent)
        env["PATH"] = os.pathsep.join([py_dir, os.path.join(sys_root, "System32"), sys_root])
        tmp_str = str(self.tmp_dir)
        env["TEMP"] = tmp_str
        env["TMP"] = tmp_str
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["JJH_SANDBOX_WORKSPACE_ID"] = self.policy.workspace_id
        env["JJH_SANDBOX_NETWORK_POLICY"] = self.policy.network_policy
        # Explicitly double-check no sensitive keys leaked
        for k in list(env):
            if any(k.upper().startswith(p.upper()) for p in SENSITIVE_ENV_PREFIXES):
                if k not in ("JJH_SANDBOX_WORKSPACE_ID", "JJH_SANDBOX_NETWORK_POLICY"):
                    env.pop(k, None)
        return env

    def snapshot_files(self) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Hash all regular files in the workspace; detect any symlink/junction violations."""
        files: Dict[str, Dict[str, Any]] = {}
        violations: List[str] = []
        root_path = Path(self.root_real)

        for current_root, dirnames, filenames in os.walk(self.root_real, topdown=True, followlinks=False):
            cur = Path(current_root)
            # Never descend into internal temp scratch dir or reparse dirs
            kept_dirs = []
            for d in sorted(dirnames):
                if d == ".jjh_tmp" and cur == root_path:
                    continue
                dp = cur / d
                if _is_reparse_or_symlink(dp) or not _same_or_under(dp, root_path):
                    rel = dp.relative_to(root_path).as_posix()
                    violations.append(f"reparse_or_escape_dir:{rel}")
                    continue
                kept_dirs.append(d)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                fp = cur / fname
                rel = fp.relative_to(root_path).as_posix()
                if _is_reparse_or_symlink(fp) or not _same_or_under(fp, root_path):
                    violations.append(f"reparse_or_escape_file:{rel}")
                    continue
                if not fp.is_file():
                    continue
                digest = hashlib.sha256()
                with fp.open("rb") as handle:
                    for chunk in iter(lambda: handle.read(65536), b""):
                        digest.update(chunk)
                files[rel] = {"sha256": digest.hexdigest(), "size_bytes": fp.stat().st_size}
        return files, violations


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JobObjectProcessRunner:
    """Executes an approved command inside the isolated workspace with JobObject cleanup."""

    def __init__(self, isolation: WorkspaceIsolation):
        self.isolation = isolation

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: int = 30,
        cancel_event: Optional[threading.Event] = None,
        enforce_allowlist: bool = True,
        extra_env: Optional[Dict[str, str]] = None,
        require_job: bool = False,
    ) -> Dict[str, Any]:
        if enforce_allowlist:
            cmd = self.isolation.validate_command(argv)
        else:
            cmd = [str(a) for a in argv]
        env = self.isolation.sanitized_env()
        if extra_env:
            for k, v in extra_env.items():
                if not any(k.upper().startswith(p.upper()) for p in SENSITIVE_ENV_PREFIXES):
                    env[k] = str(v)

        started = time.monotonic()
        timed_out = False
        cancelled = False
        job_handle = None
        job_used = False
        job_terminated = False
        kernel32 = None

        popen_kwargs: Dict[str, Any] = {
            "cwd": self.isolation.root_real,
            "env": env,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "shell": False,
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)

        if require_job and os.name == "nt":
            popen_kwargs["creationflags"] |= 0x00000004  # CREATE_SUSPENDED
        proc = subprocess.Popen(cmd, **popen_kwargs)
        if os.name == "nt":
            try:
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                kernel32.CreateJobObjectW.restype = wintypes.HANDLE
                kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
                kernel32.SetInformationJobObject.argtypes = (
                    wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
                )
                kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
                kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
                job_handle = kernel32.CreateJobObjectW(None, None)
                if job_handle:
                    info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
                    info.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                    if kernel32.SetInformationJobObject(job_handle, 9, ctypes.byref(info), ctypes.sizeof(info)):
                        job_used = bool(kernel32.AssignProcessToJobObject(
                            job_handle, wintypes.HANDLE(int(proc._handle)),
                        ))
            except OSError:
                job_used = False

        def terminate_tree():
            nonlocal job_terminated
            if job_handle and kernel32 is not None:
                try:
                    kernel32.TerminateJobObject(job_handle, 1)
                    job_terminated = True
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass

        try:
            if require_job and os.name == "nt":
                if not job_used:
                    raise ctypes.WinError(ctypes.get_last_error())
                resume = ctypes.WinDLL("ntdll").NtResumeProcess
                resume.argtypes = (wintypes.HANDLE,)
                if resume(wintypes.HANDLE(int(proc._handle))) != 0:
                    raise OSError("Could not resume supervised process")
            deadline = started + max(1, int(timeout))
            while proc.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    terminate_tree()
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    terminate_tree()
                    break
                time.sleep(0.02)
            if require_job and job_used:
                from .win32_shadow import drain_job

                drain_job(kernel32, job_handle)
                job_terminated = True
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            terminate_tree()
            stdout, stderr = proc.communicate()
        except OSError:
            terminate_tree()
            proc.communicate()
            raise
        finally:
            if job_handle and kernel32 is not None:
                try:
                    kernel32.CloseHandle(job_handle)
                except OSError:
                    pass

        duration_ms = round((time.monotonic() - started) * 1000.0, 2)
        return {
            "command": cmd,
            "pid": proc.pid,
            "returncode": proc.returncode,
            "timed_out": timed_out,
            "cancelled": cancelled,
            "duration_ms": duration_ms,
            "job_object_used": job_used,
            "job_tree_terminated": job_terminated,
            "stdout": stdout or "",
            "stderr": stderr or "",
        }


def diff_snapshots(before: Dict[str, Dict[str, Any]], after: Dict[str, Dict[str, Any]]) -> Dict[str, List[str]]:
    created = sorted(k for k in after if k not in before)
    deleted = sorted(k for k in before if k not in after)
    modified = sorted(k for k in after if k in before and after[k]["sha256"] != before[k]["sha256"])
    return {"created": created, "modified": modified, "deleted": deleted}
