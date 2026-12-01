"""Local Codex CLI (`codex`) auto-discovery, health probing, and isolated execution adapter.

Provides:
  * Auto-discovery of local `codex` CLI executables (PATH, npm-global vendored native
    `codex.exe`, and Windows Store OpenAI.Codex app) without shell invocation.
  * TTL-cached, credential-free & host-path-free runtime health and login probing.
  * Isolated, concurrency-bounded, timeout- and cancel-enforced `codex exec --json`
    adapter wired into both Studio chat (`@codex` / `auto`) and Autonomy Pro business tasks.

Safety invariants:
  * Privacy hard gate: Codex CLI transmits prompts to OpenAI cloud; any `local_only` /
    `private` label, privacy-marked text, or `allow_cloud=False` is rejected with
    HTTP 403 `STUDIO_PRIVACY_CLOUD_BLOCKED` BEFORE spawning any subprocess.
  * Secret screening: prompts and streamed/final outputs are screened via
    `contains_sensitive_content`; hits immediately kill the child process tree and abort.
  * Isolation: each run executes inside an isolated ephemeral working directory keyed
    by `(workspace_id, account_id, run_id)` with scrubbed environment variables and
    Windows Job Object `KILL_ON_JOB_CLOSE` process-tree containment.
  * Non-blocking cancel: cancelling via `CancelToken` kills the child process tree
    immediately so caller cancellation finishes well under 100ms.
"""

from __future__ import annotations

from contextlib import suppress
import ctypes
from ctypes import wintypes
from hashlib import sha256
import json
import os
from pathlib import Path
from queue import Empty, Full, Queue
import re
import shutil
import signal
import subprocess
import tempfile
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic
from typing import Any, Callable, Iterator
from uuid import uuid4

from .ai_project_memory import redact_local_paths
from .quota_router import parse_quota_output
from .service import APIError
from .studio_security import (
    CancelToken,
    contains_sensitive_content,
    detect_privacy_text,
    enforce_cloud_privacy_gate,
    is_private_label,
    screen_and_whitelist_dict,
    validate_scope_id,
)
from .studio_storage import now as iso_now
from .studio_stream import elapsed_ms


_VERSION_RE = re.compile(r"codex(?:[-_ ]cli)?\s+([0-9]+\.[0-9]+\.[0-9A-Za-z._-]+)", re.IGNORECASE)
_AUTH_ERROR_RE = re.compile(
    r"(not logged in|unauthorized|invalid[_\s-]*api[_\s-]*key|authentication failed|401|please run codex login|session expired)",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"(429|rate[_\s-]*limit|too many requests|usage limit|quota exceeded|try again later)",
    re.IGNORECASE,
)
_ENV_ALLOWLIST = frozenset({
    "SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "LANG", "LC_ALL",
})
_DEFAULT_MODEL_ALIASES = frozenset({"", "codex", "codex-cli", "default", "auto"})
ALLOWED_CODEX_CHAT_FIELDS = frozenset({"content", "model", "provider", "receipt_id", "latency_ms", "usage", "quota_cost_pct"})


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)


def _scrubbed_env(
    *,
    workdir: Path | None = None,
    codex_home: Path | str | None = None,
) -> dict[str, str]:
    """Build strictly isolated child env with ZERO fallback to host CODEX_HOME or host user directories."""
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_ALLOWLIST}
    # Explicitly strip any proxy / secret / host codex-home variables
    for key in list(env):
        up = key.upper()
        if any(bad in up for bad in ("SECRET", "TOKEN", "PASSWORD", "KEY", "COOKIE", "PROXY", "JJH_", "CODEX_")):
            env.pop(key, None)

    if workdir is not None:
        iso_home = workdir / ".home"
        iso_app = workdir / ".appdata"
        iso_local = workdir / ".localappdata"
        iso_tmp = workdir / ".tmp"
        iso_codex = workdir / ".codex"
        for sub in (iso_home, iso_app, iso_local, iso_tmp, iso_codex):
            sub.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(iso_home)
        env["USERPROFILE"] = str(iso_home)
        env["APPDATA"] = str(iso_app)
        env["LOCALAPPDATA"] = str(iso_local)
        env["TEMP"] = str(iso_tmp)
        env["TMP"] = str(iso_tmp)
        env["CODEX_HOME"] = str(iso_codex)

    # ONLY override CODEX_HOME when explicitly configured by caller — NEVER fall back to host ~/.codex!
    if codex_home is not None and str(codex_home).strip():
        env["CODEX_HOME"] = str(Path(codex_home).resolve())
    return env


def _resolve_npm_vendored_codex(wrapper_path: Path) -> Path | None:
    """Resolve the native vendored `codex.exe` adjacent to an npm-global `codex.cmd`/`codex` shim."""
    base = wrapper_path.parent
    candidates = (
        base / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
        base / "node_modules" / "@openai" / "codex" / "node_modules" / "@openai" / "codex-win32-arm64" / "vendor" / "aarch64-pc-windows-msvc" / "bin" / "codex.exe",
        base / "node_modules" / "@openai" / "codex-win32-x64" / "vendor" / "x86_64-pc-windows-msvc" / "bin" / "codex.exe",
        base / "node_modules" / "@openai" / "codex-win32-arm64" / "vendor" / "aarch64-pc-windows-msvc" / "bin" / "codex.exe",
    )
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _windows_store_codex_binary() -> Path | None:
    if os.name != "nt":
        return None
    system_root = Path(os.environ.get("SystemRoot", r"${WINDIR}"))
    shell = system_root / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if not shell.is_file():
        return None
    script = (
        "$app = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue | Select-Object -First 1; "
        "if ($app) { $cli = Join-Path $app.InstallLocation 'app\\resources\\codex.exe'; "
        "if (Test-Path -LiteralPath $cli -PathType Leaf) { [Console]::Write($cli) } }"
    )
    try:
        res = subprocess.run(
            [str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=_scrubbed_env(),
            creationflags=_creation_flags(),
            timeout=5,
            check=False,
            text=True,
        )
        raw = res.stdout.strip()
        if res.returncode == 0 and raw:
            cand = Path(raw)
            if cand.is_absolute() and cand.name.lower() == "codex.exe" and cand.is_file():
                return cand.resolve()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def discover_codex_binary(override: str | Path | None = None) -> Path | None:
    """Discover a real local Codex CLI binary (preferring native `codex.exe` over cmd shims)."""
    explicit = override or os.environ.get("JJH_CODEX_BINARY")
    if explicit:
        cand = Path(str(explicit)).expanduser()
        if cand.is_file():
            if cand.suffix.lower() in (".cmd", ".bat", ""):
                vendored = _resolve_npm_vendored_codex(cand)
                if vendored is not None:
                    return vendored
            return cand.resolve()
        return None

    if os.name == "nt":
        direct_exe = shutil.which("codex.exe")
        if direct_exe and Path(direct_exe).is_file():
            return Path(direct_exe).resolve()
        for shim_name in ("codex.cmd", "codex"):
            found = shutil.which(shim_name)
            if found:
                shim_path = Path(found).resolve()
                vendored = _resolve_npm_vendored_codex(shim_path)
                if vendored is not None:
                    return vendored
                if shim_path.suffix.lower() in (".exe", ".cmd"):
                    return shim_path
        store_bin = _windows_store_codex_binary()
        if store_bin is not None:
            return store_bin
        return None

    found = shutil.which("codex")
    return Path(found).resolve() if found and Path(found).is_file() else None


def _attach_windows_job_kill_on_close(pid: int):
    """Attach a Windows Job Object with KILL_ON_JOB_CLOSE so closing the handle kills the entire subtree."""
    if os.name != "nt":
        return None
    try:
        from .v40_workspace import _JOBOBJECT_EXTENDED_LIMIT_INFORMATION

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]

        job = kernel.CreateJobObjectW(None, None)
        if not job:
            return None
        opt = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        opt.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(opt), ctypes.sizeof(opt)):
            kernel.CloseHandle(job)
            return None
        # AssignProcessToJobObject REQUIRES PROCESS_SET_QUOTA (0x0100) | PROCESS_TERMINATE (0x0001)!
        p_handle = kernel.OpenProcess(0x0100 | 0x0001 | 0x1000, False, int(pid))
        if not p_handle:
            kernel.CloseHandle(job)
            return None
        try:
            if not kernel.AssignProcessToJobObject(job, p_handle):
                kernel.CloseHandle(job)
                return None
        finally:
            kernel.CloseHandle(p_handle)
        return [kernel, job, False]
    except Exception:
        return None


def _close_windows_job(job_pair) -> None:
    if not job_pair or job_pair[2]:
        return
    job_pair[2] = True
    kernel, job, _ = job_pair
    with suppress(Exception):
        kernel.TerminateJobObject(job, 1)
    with suppress(Exception):
        kernel.CloseHandle(job)


def _kill_process_tree(proc: subprocess.Popen, job_pair=None) -> None:
    """Hard-reclaim subprocess and ALL descendants without blocking reader pipes."""
    had_job = bool(job_pair)
    _close_windows_job(job_pair)
    if os.name == "nt":
        # Always run taskkill /F /T if Job attach was unavailable OR process still alive after TerminateJobObject
        if not had_job or proc.poll() is None:
            with suppress(Exception):
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=_creation_flags(),
                    timeout=1.5,
                    check=False,
                )
    else:
        with suppress(Exception):
            os.killpg(proc.pid, signal.SIGKILL)
    with suppress(Exception):
        if proc.poll() is None:
            proc.kill()
    # Close stdin only; never close stdout/stderr cross-thread while reader owns readline()!
    with suppress(Exception):
        if proc.stdin:
            proc.stdin.close()


def _resume_windows_primary_thread(pid: int) -> None:
    class ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("size", wintypes.DWORD),
            ("usage", wintypes.DWORD),
            ("thread_id", wintypes.DWORD),
            ("owner_pid", wintypes.DWORD),
            ("base_priority", wintypes.LONG),
            ("delta_priority", wintypes.LONG),
            ("flags", wintypes.DWORD),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    for walk_threads in (kernel.Thread32First, kernel.Thread32Next):
        walk_threads.argtypes = [wintypes.HANDLE, ctypes.POINTER(ThreadEntry)]
        walk_threads.restype = wintypes.BOOL
    kernel.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenThread.restype = wintypes.HANDLE
    kernel.GetProcessIdOfThread.argtypes = [wintypes.HANDLE]
    kernel.GetProcessIdOfThread.restype = wintypes.DWORD
    kernel.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel.ResumeThread.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]

    snapshot = kernel.CreateToolhelp32Snapshot(0x00000004, 0)  # TH32CS_SNAPTHREAD
    if snapshot == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        entry = ThreadEntry()
        entry.size = ctypes.sizeof(entry)
        found = kernel.Thread32First(snapshot, ctypes.byref(entry))
        threads = []
        while found:
            if entry.owner_pid == pid:
                threads.append(entry.thread_id)
            entry.size = ctypes.sizeof(entry)
            found = kernel.Thread32Next(snapshot, ctypes.byref(entry))
        if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(snapshot)

    if len(threads) != 1:
        raise OSError("Expected one initial thread in suspended Codex process")
    thread = kernel.OpenThread(0x0002 | 0x0800, False, threads[0])
    if not thread:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if kernel.GetProcessIdOfThread(thread) != pid or kernel.ResumeThread(thread) != 1:
            raise OSError("Could not resume the contained Codex process")
    finally:
        kernel.CloseHandle(thread)


def _spawn_contained(cmd, **kwargs):
    windows = os.name == "nt"
    if windows:
        kwargs["creationflags"] = _creation_flags() | 0x00000004  # CREATE_SUSPENDED
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    job = None
    if windows:
        try:
            job = _attach_windows_job_kill_on_close(proc.pid)
            if job is None:
                raise OSError("Could not assign suspended Codex to its Job Object")
            _resume_windows_primary_thread(proc.pid)
        except BaseException as exc:
            try:
                _close_windows_job(job)
                # A failed assignment leaves a suspended, never-started primary thread.
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            finally:
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None:
                        pipe.close()
            if not isinstance(exc, Exception):
                raise
            raise APIError(503, "STUDIO_CODEX_ISOLATION_FAILED") from exc
    return proc, job


class CodexCliAdapter:
    """Secure local personal Codex CLI adapter for Studio `@codex` / `auto` chat ONLY.

    Strictly NOT permitted as a hard-proxy multi-account Autonomy business executor because
    third-party user-space `codex.exe` cannot enforce kernel-level proxy exit isolation from Python.
    """

    def __init__(
        self,
        scratch_root: Path | None = None,
        *,
        binary_override: Path | str | None = None,
        codex_home: Path | str | None = None,
        probe_fn: Callable[[Path | None], dict[str, Any]] | None = None,
        runner_fn: Callable[..., Iterator[dict[str, Any]]] | None = None,
        clock: Callable[[], float] = monotonic,
        max_concurrent: int = 2,
        chat_timeout_s: float = 90.0,
        step_timeout_s: float = 120.0,
    ):
        self._scratch_root = Path(scratch_root) if scratch_root is not None else None
        self._binary_override = binary_override
        self._codex_home = Path(codex_home).resolve() if codex_home is not None and str(codex_home).strip() else None
        self._probe_fn = probe_fn
        self._runner_fn = runner_fn
        self._clock = clock
        self._slots = BoundedSemaphore(max(1, int(max_concurrent)))
        self.chat_timeout_s = max(1.0, float(chat_timeout_s))
        self.step_timeout_s = max(1.0, float(step_timeout_s))
        self._lock = Lock()
        self._probe_cache: tuple[float, dict[str, Any]] | None = None
        self._active_procs: dict[str, tuple[subprocess.Popen, Any]] = {}
        self._closed = False

    def _binary(self) -> Path | None:
        return discover_codex_binary(self._binary_override)

    def _run_probe_command(self, binary: Path, args: list[str], *, timeout: float) -> tuple[int, str]:
        cmd = [str(binary), *args]
        with tempfile.TemporaryDirectory(prefix="codex_probe_") as td:
            probe_dir = Path(td)
            proc, job = _spawn_contained(
                cmd,
                cwd=str(probe_dir),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                env=_scrubbed_env(workdir=probe_dir, codex_home=self._codex_home),
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            with proc:
                try:
                    output, _ = proc.communicate(timeout=timeout)
                    return int(proc.returncode), (output or "").strip()
                finally:
                    _kill_process_tree(proc, job)

    def probe(self, *, force: bool = False, ttl_s: float = 30.0) -> dict[str, Any]:
        """Probe local Codex CLI executable & login status (credential-free & host-path-free)."""
        now_m = float(self._clock())
        with self._lock:
            cached = self._probe_cache
            if not force and cached is not None and (now_m - cached[0]) <= max(0.0, float(ttl_s)):
                return dict(cached[1])

        binary = self._binary()
        if self._probe_fn is not None:
            raw = dict(self._probe_fn(binary) or {})
            installed = bool(raw.get("installed", binary is not None))
            logged_in = bool(raw.get("logged_in", False))
            available = bool(raw.get("available", installed and logged_in))
            version = str(raw.get("version") or "")[:64]
            auth_mode = str(raw.get("auth_mode") or "")[:24]
            bin_name = Path(str(raw.get("binary_name") or (binary.name if binary else ""))).name if (raw.get("binary_name") or binary) else ""
            status = {
                "installed": installed,
                "logged_in": logged_in,
                "available": available,
                "version": version if not contains_sensitive_content(version) else "",
                "auth_mode": auth_mode if auth_mode in ("chatgpt", "api_key", "unknown", "") else "unknown",
                "binary_name": bin_name,
                "checked_at": iso_now(),
                "status_label": (
                    "已就绪" if available else ("未登录" if installed else "未安装")
                ),
            }
        elif binary is None:
            status = {
                "installed": False,
                "logged_in": False,
                "available": False,
                "version": "",
                "auth_mode": "",
                "binary_name": "",
                "checked_at": iso_now(),
                "status_label": "未安装",
            }
        else:
            version = ""
            logged_in = False
            auth_mode = ""
            status_label = "未登录"
            try:
                rc_v, out_v = self._run_probe_command(binary, ["--version"], timeout=4.0)
                if rc_v == 0 and out_v:
                    m = _VERSION_RE.search(out_v)
                    version = f"codex-cli {m.group(1)}" if m else redact_local_paths(out_v.splitlines()[0])[:48]
                rc_l, out_l = self._run_probe_command(binary, ["login", "status"], timeout=5.0)
                low = out_l.lower()
                if rc_l == 0 and "logged in" in low and "not logged in" not in low:
                    logged_in = True
                    if "chatgpt" in low:
                        auth_mode = "chatgpt"
                    elif "api" in low:
                        auth_mode = "api_key"
                    else:
                        auth_mode = "unknown"
                    status_label = "已就绪"
                else:
                    logged_in = False
                    status_label = "未登录"
            except (OSError, subprocess.SubprocessError):
                logged_in = False
                status_label = "探测异常"

            if contains_sensitive_content(version):
                version = ""
            status = {
                "installed": True,
                "logged_in": logged_in,
                "available": bool(logged_in),
                "version": version,
                "auth_mode": auth_mode,
                "binary_name": binary.name,
                "checked_at": iso_now(),
                "status_label": status_label,
            }

        with self._lock:
            self._probe_cache = (float(self._clock()), dict(status))
        return status

    def is_available(self, *, force: bool = False) -> bool:
        if self._closed:
            return False
        return bool(self.probe(force=force).get("available"))

    def invalidate_probe_cache(self) -> None:
        with self._lock:
            self._probe_cache = None

    def close(self) -> None:
        """Terminate any active child processes cleanly during shutdown."""
        with self._lock:
            self._closed = True
            running = list(self._active_procs.items())
            self._active_procs.clear()
        for _, (proc, job_pair) in running:
            _kill_process_tree(proc, job_pair)

    @staticmethod
    def _enforce_gates(
        *,
        prompt: str,
        privacy: str,
        allow_cloud: bool,
        forbidden: tuple[str, ...],
    ) -> None:
        if not allow_cloud or is_private_label(privacy) or detect_privacy_text(prompt):
            raise APIError(403, "STUDIO_PRIVACY_CLOUD_BLOCKED")
        enforce_cloud_privacy_gate("codex", {"prompt": prompt}, privacy=privacy)
        if contains_sensitive_content(prompt, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")

    def _make_isolated_workdir(self, workspace_id: str, account_id: str, run_id: str) -> tuple[Path, bool]:
        """Create a strictly scoped ephemeral workdir isolated by (workspace_id, account_id, run_id)."""
        ns = sha256(f"{workspace_id}|{account_id}".encode("utf-8")).hexdigest()[:16]
        if self._scratch_root is not None:
            base = self._scratch_root / "codex_runs" / ns / run_id
            base.mkdir(parents=True, exist_ok=True)
            return base, True
        tmp_dir = Path(tempfile.mkdtemp(prefix=f"codex_{ns[:8]}_"))
        return tmp_dir, True

    @staticmethod
    def _format_chat_prompt(history: list[dict[str, Any]], instruction: str = "") -> str:
        parts = [
            "你是 JJH Studio 的 Codex CLI 助手。用中文简洁准确回答。仅输出纯文本或代码，不执行破坏性命令，不输出任何凭据、Token 或本机用户目录路径。"
        ]
        if instruction:
            parts.append(f"附加要求：\n{redact_local_paths(instruction)}")
        parts.append("对话上下文：")
        for msg in history:
            role_label = "用户" if msg.get("role") == "user" else "助手"
            parts.append(f"[{role_label}]\n{msg.get('content', '')}")
        parts.append("请直接给出针对最后一条用户消息的完整回答：")
        return "\n\n".join(parts)

    def _spawn_and_stream_events(
        self,
        *,
        prompt: str,
        model: str,
        workspace_id: str,
        account_id: str,
        codex_home: Path | str | None,
        forbidden: tuple[str, ...],
        cancel,
        deadline: float,
    ) -> Iterator[dict[str, Any]]:
        """Run isolated `codex exec --json` subprocess with strict Job containment, timeout, cancel & screening."""
        if self._closed:
            raise APIError(503, "STUDIO_CODEX_UNAVAILABLE")

        ws = validate_scope_id(workspace_id, "workspace_id")
        acct = validate_scope_id(account_id, "account_id")
        effective_codex_home = codex_home if (codex_home is not None and str(codex_home).strip()) else self._codex_home

        if self._runner_fn is not None:
            # Test / custom injectable runner path still obeys scope, concurrency, cancel, timeout & screening!
            if not self._slots.acquire(blocking=False):
                raise APIError(429, "STUDIO_MODELS_BUSY")
            try:
                runner_kwargs: dict[str, Any] = {
                    "prompt": prompt,
                    "model": model,
                    "workspace_id": ws,
                    "account_id": acct,
                    "codex_home": effective_codex_home,
                    "cancel": cancel,
                    "deadline": deadline,
                }
                for ev in self._runner_fn(**runner_kwargs):
                    if cancel is not None and cancel.is_set():
                        return
                    if self._clock() > deadline:
                        raise APIError(504, "AI_CHANNEL_TIMEOUT")
                    yield ev
            finally:
                self._slots.release()
            return

        binary = self._binary()
        if binary is None or not self.is_available():
            raise APIError(503, "STUDIO_CODEX_UNAVAILABLE")
        if not self._slots.acquire(blocking=False):
            raise APIError(429, "STUDIO_MODELS_BUSY")

        run_id = "cdx_" + uuid4().hex[:14]
        workdir, cleanup_dir = self._make_isolated_workdir(ws, acct, run_id)
        last_msg_file = workdir / "last_message.txt"
        cmd = [
            str(binary),
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
            "--color",
            "never",
            "--json",
            "-o",
            str(last_msg_file),
            "-c",
            'approval_policy="never"',
            "--cd",
            str(workdir),
        ]
        if model and model.strip().lower() not in _DEFAULT_MODEL_ALIASES:
            cmd.extend(["-m", model.strip()])
        cmd.append("-")

        proc: subprocess.Popen | None = None
        job_pair = None
        kill_cb = None
        stop_ev = Event()
        writer_t: Thread | None = None
        reader_t: Thread | None = None
        oversized_line = Event()
        try:
            popen_kwargs: dict[str, Any] = {
                "cwd": str(workdir),
                "env": _scrubbed_env(workdir=workdir, codex_home=effective_codex_home),
                "stdin": subprocess.PIPE,
                "stdout": subprocess.PIPE,
                "stderr": subprocess.PIPE,
            }
            proc, job_pair = _spawn_contained(cmd, **popen_kwargs)
            with self._lock:
                self._active_procs[run_id] = (proc, job_pair)

            def _kill_now():
                stop_ev.set()
                if proc is not None:
                    _kill_process_tree(proc, job_pair)

            if isinstance(cancel, CancelToken):
                kill_cb = _kill_now
                cancel.register(kill_cb)
            if cancel is not None and cancel.is_set():
                _kill_now()
                return

            assert proc.stdin is not None and proc.stdout is not None
            stdin_done = Event()
            prompt_bytes = prompt.encode("utf-8")

            def _stdin_writer():
                try:
                    proc.stdin.write(prompt_bytes)
                    proc.stdin.flush()
                except Exception:
                    pass
                finally:
                    with suppress(Exception):
                        proc.stdin.close()
                    stdin_done.set()

            writer_t = Thread(target=_stdin_writer, name=f"codex-in-{run_id[:8]}", daemon=True)
            writer_t.start()

            q: Queue[bytes | None] = Queue(maxsize=64)

            def _put_bounded(item: bytes | None) -> bool:
                while not stop_ev.is_set():
                    try:
                        q.put(item, timeout=0.05)
                        return True
                    except Full:
                        continue
                return False

            def _reader():
                try:
                    for _ in range(8192):
                        if stop_ev.is_set():
                            return
                        line = proc.stdout.readline(65537)
                        if not line:
                            _put_bounded(None)
                            return
                        if len(line) > 65536:
                            oversized_line.set()
                            _put_bounded(None)
                            return
                        if not _put_bounded(line):
                            return
                except Exception:
                    _put_bounded(None)
                finally:
                    with suppress(Exception):
                        proc.stdout.close()

            reader_t = Thread(target=_reader, name=f"codex-read-{run_id[:8]}", daemon=True)
            reader_t.start()

            # Enforce hard deadline / cancel while stdin is still writing AND while streaming stdout
            while True:
                if cancel is not None and cancel.is_set():
                    _kill_now()
                    return
                if oversized_line.is_set():
                    _kill_now()
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                rem = deadline - float(self._clock())
                if rem <= 0:
                    _kill_now()
                    raise APIError(504, "AI_CHANNEL_TIMEOUT")
                try:
                    raw_line = q.get(timeout=min(0.05, max(0.005, rem)))
                except Empty:
                    if proc.poll() is not None and q.empty() and stdin_done.is_set():
                        break
                    continue
                if raw_line is None:
                    if oversized_line.is_set():
                        _kill_now()
                        raise APIError(502, "STUDIO_SECRET_DETECTED")
                    break
                text_line = raw_line.decode("utf-8", errors="replace").strip()
                if not text_line:
                    continue
                try:
                    event = json.loads(text_line)
                except ValueError:
                    if contains_sensitive_content(text_line, forbidden=forbidden):
                        _kill_now()
                        raise APIError(502, "STUDIO_SECRET_DETECTED") from None
                    continue
                if isinstance(event, dict):
                    yield event

            if cancel is not None and cancel.is_set():
                return

            while not stdin_done.is_set():
                if cancel is not None and cancel.is_set():
                    _kill_now()
                    return
                if float(self._clock()) >= deadline:
                    _kill_now()
                    raise APIError(504, "AI_CHANNEL_TIMEOUT")
                stdin_done.wait(timeout=0.02)

            rc = proc.poll()
            if rc is None:
                rem = max(0.05, deadline - float(self._clock()))
                try:
                    rc = proc.wait(timeout=min(2.0, rem))
                except subprocess.TimeoutExpired:
                    _kill_now()
                    raise APIError(504, "AI_CHANNEL_TIMEOUT") from None

            stderr_text = ""
            if proc.stderr is not None:
                with suppress(Exception):
                    stderr_text = proc.stderr.read(8192).decode("utf-8", errors="replace")

            fallback_text = ""
            if last_msg_file.is_file():
                with suppress(OSError):
                    fallback_text = last_msg_file.read_text(encoding="utf-8", errors="replace")

            yield {
                "type": "_process_exit",
                "returncode": int(rc),
                "stderr": stderr_text,
                "last_message": fallback_text,
            }
        except APIError:
            raise
        except (OSError, subprocess.SubprocessError):
            raise APIError(503, "STUDIO_CODEX_UNAVAILABLE") from None
        finally:
            stop_ev.set()
            if isinstance(cancel, CancelToken) and kill_cb is not None:
                cancel.unregister(kill_cb)
            with self._lock:
                self._active_procs.pop(run_id, None)
            if proc is not None:
                _kill_process_tree(proc, job_pair)
                with suppress(Exception):
                    proc.wait(timeout=0.5)
            else:
                _close_windows_job(job_pair)
            if writer_t is not None:
                writer_t.join(timeout=0.15)
            if reader_t is not None:
                reader_t.join(timeout=0.15)
            self._slots.release()
            if cleanup_dir:
                shutil.rmtree(workdir, ignore_errors=True)

    @staticmethod
    def _extract_error_message(event: dict[str, Any]) -> str:
        if event.get("type") == "turn.failed":
            err = event.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or "")
            return str(err or "")
        if event.get("type") == "error":
            return str(event.get("message") or "")
        return ""

    @staticmethod
    def _classify_cli_error(message: str, returncode: int | None = None) -> APIError:
        msg = message or ""
        quota = parse_quota_output(msg, infer_missing=False)
        if quota.get("rate_limited") or _RATE_LIMIT_RE.search(msg):
            return APIError(429, "AI_CHANNEL_RATE_LIMITED")
        if _AUTH_ERROR_RE.search(msg):
            return APIError(401, "AI_CHANNEL_AUTH_FAILED")
        if returncode is not None and returncode != 0:
            return APIError(502, "AI_CHANNEL_UNAVAILABLE")
        return APIError(502, "AI_CHANNEL_BAD_RESPONSE")

    def stream_chat(
        self,
        history: list[dict[str, Any]],
        *,
        model: str = "codex-cli",
        instruction: str = "",
        forbidden: tuple[str, ...] = (),
        cancel=None,
        start: float | None = None,
        deadline: float | None = None,
        privacy: str = "standard",
        allow_cloud: bool = True,
        workspace_id: str = "default",
        account_id: str = "operator",
        codex_home: Path | str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream a Studio personal chat response from local Codex CLI with privacy/secret/Job/cancel gates."""
        t0 = float(self._clock()) if start is None else float(start)
        dl = (t0 + self.chat_timeout_s) if deadline is None else float(deadline)
        prompt = self._format_chat_prompt(history, instruction=instruction)
        self._enforce_gates(prompt=prompt, privacy=privacy, allow_cloud=allow_cloud, forbidden=forbidden)

        accumulated = ""
        sent = ""
        receipt_id = ""
        usage: dict[str, int] = {}
        reported_quota_cost_pct: float = 0.0
        first_seen = False
        turn_completed = False
        last_error = ""
        exit_rc: int | None = None
        fallback_last_msg = ""

        for event in self._spawn_and_stream_events(
            prompt=prompt,
            model=model,
            workspace_id=workspace_id,
            account_id=account_id,
            codex_home=codex_home,
            forbidden=forbidden,
            cancel=cancel,
            deadline=dl,
        ):
            if cancel is not None and cancel.is_set():
                return
            etype = str(event.get("type") or "")
            if etype == "_process_exit":
                exit_rc = int(event.get("returncode", 0))
                fallback_last_msg = str(event.get("last_message") or "")
                stderr_raw = str(event.get("stderr") or "")
                # Screen stderr and fallback output BEFORE any error classification!
                if stderr_raw and contains_sensitive_content(stderr_raw, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                if fallback_last_msg and contains_sensitive_content(fallback_last_msg, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                if not last_error and stderr_raw:
                    last_error = stderr_raw[:500]
                break

            if contains_sensitive_content(event, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")

            if etype == "thread.started" and event.get("thread_id"):
                receipt_id = str(event["thread_id"])[:128]
            elif etype in ("turn.failed", "error"):
                last_error = self._extract_error_message(event)
                if accumulated and contains_sensitive_content(accumulated, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                raise self._classify_cli_error(last_error)
            elif etype == "turn.completed":
                turn_completed = True
                raw_usage = event.get("usage")
                if isinstance(raw_usage, dict):
                    for k in ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens"):
                        if isinstance(raw_usage.get(k), (int, float)) and raw_usage[k] >= 0:
                            usage[k] = int(raw_usage[k])
                if isinstance(event.get("quota_cost_pct"), (int, float)) and event["quota_cost_pct"] >= 0:
                    reported_quota_cost_pct = float(event["quota_cost_pct"])
            elif etype in ("item.delta", "response.output_text.delta"):
                piece = str(event.get("delta") or event.get("text") or "")
                if piece:
                    if not first_seen:
                        first_seen = True
                        yield {"type": "_upstream_first_chunk"}
                    accumulated += piece
            elif etype in ("item.updated", "item.completed"):
                item = event.get("item") if isinstance(event.get("item"), dict) else {}
                item_type = str(item.get("type") or "")
                if item_type in ("agent_message", "message"):
                    if item.get("id") and not receipt_id:
                        receipt_id = str(item["id"])[:128]
                    text = str(item.get("text") or "")
                    if not text and isinstance(item.get("content"), list):
                        text = "".join(
                            str(part.get("text") or "")
                            for part in item["content"]
                            if isinstance(part, dict)
                        )
                    if text:
                        if not first_seen:
                            first_seen = True
                            yield {"type": "_upstream_first_chunk"}
                        if len(text) > len(accumulated):
                            accumulated = text

            if accumulated:
                if contains_sensitive_content(accumulated, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                lines = accumulated.splitlines(keepends=True)
                prefix = redact_local_paths(accumulated if turn_completed else "".join(lines[:-1]))
                if prefix and contains_sensitive_content(prefix, forbidden=forbidden):
                    raise APIError(502, "STUDIO_SECRET_DETECTED")
                if len(prefix) > len(sent):
                    yield {"type": "delta", "text": prefix[len(sent):]}
                    sent = prefix

        if cancel is not None and cancel.is_set():
            return

        if accumulated and contains_sensitive_content(accumulated, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")

        if not accumulated and fallback_last_msg:
            if contains_sensitive_content(fallback_last_msg, forbidden=forbidden):
                raise APIError(502, "STUDIO_SECRET_DETECTED")
            accumulated = fallback_last_msg

        if exit_rc is not None and exit_rc != 0 and not (turn_completed and accumulated.strip()):
            raise self._classify_cli_error(last_error, returncode=exit_rc)

        final_text = redact_local_paths(accumulated).strip("\r\n")
        if not final_text.strip():
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        if contains_sensitive_content(final_text, forbidden=forbidden):
            raise APIError(502, "STUDIO_SECRET_DETECTED")
        if len(final_text) > len(sent):
            yield {"type": "delta", "text": final_text[len(sent):]}
            sent = final_text

        yield {
            "type": "done",
            "model": model or "codex-cli",
            "provider": "codex",
            "elapsed_ms": round(max(0.0, (float(self._clock()) - t0) * 1000.0), 1),
            "receipt_id": receipt_id or ("cdx_" + sha256(final_text.encode("utf-8")).hexdigest()[:16]),
            "usage": usage,
            "quota_cost_pct": reported_quota_cost_pct,
        }

    def complete_chat(
        self,
        history: list[dict[str, Any]],
        *,
        model: str = "codex-cli",
        instruction: str = "",
        forbidden: tuple[str, ...] = (),
        cancel=None,
        privacy: str = "standard",
        allow_cloud: bool = True,
        workspace_id: str = "default",
        account_id: str = "operator",
        codex_home: Path | str | None = None,
    ) -> dict[str, Any]:
        """Non-streaming Codex CLI completion with full privacy, secret & field-whitelist enforcement."""
        t0 = float(self._clock())
        chunks: list[str] = []
        done_event: dict[str, Any] | None = None
        for event in self.stream_chat(
            history,
            model=model,
            instruction=instruction,
            forbidden=forbidden,
            cancel=cancel,
            start=t0,
            deadline=t0 + self.chat_timeout_s,
            privacy=privacy,
            allow_cloud=allow_cloud,
            workspace_id=workspace_id,
            account_id=account_id,
            codex_home=codex_home,
        ):
            if event.get("type") == "delta":
                chunks.append(str(event.get("text") or ""))
            elif event.get("type") == "done":
                done_event = event
        content = "".join(chunks).strip("\r\n")
        if not content.strip() or done_event is None:
            raise APIError(502, "AI_CHANNEL_BAD_RESPONSE")
        return screen_and_whitelist_dict(
            {
                "content": content,
                "model": str(done_event.get("model") or model or "codex-cli"),
                "provider": "codex",
                "receipt_id": str(done_event.get("receipt_id") or ""),
                "latency_ms": float(
                    done_event.get("elapsed_ms")
                    if done_event.get("elapsed_ms") is not None
                    else round(max(0.0, (float(self._clock()) - t0) * 1000.0), 1)
                ),
                "usage": dict(done_event.get("usage") or {}),
                "quota_cost_pct": float(done_event.get("quota_cost_pct") or 0.0),
            },
            allowed_fields=ALLOWED_CODEX_CHAT_FIELDS,
            forbidden=forbidden,
        )

    def execute_business_step(
        self,
        acct: dict[str, Any],
        step_idx: int,
        step_name: str,
        handoff: dict[str, Any],
    ):
        """Explicitly forbidden: third-party `codex.exe` cannot enforce kernel-level hard-proxy multi-account isolation."""
        raise APIError(503, "AUTONOMY_EXECUTOR_NOT_CONFIGURED")
