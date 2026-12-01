"""Launch the locally signed-in Codex CLI after attaching a process-tree guard."""
import ctypes
from ctypes import wintypes
from functools import lru_cache
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic

from .service import APIError
from .quota_router import parse_quota_output
from .v40_workspace import _JOBOBJECT_EXTENDED_LIMIT_INFORMATION

# The helper waits for the entire prompt through stdin. Closing the host's Job
# terminates the helper and its descendants, including during host shutdown.
GATE = """
import sys, subprocess
prompt = sys.stdin.buffer.read(8193)
if not prompt or len(prompt) > 8192:
    sys.exit(2)
sys.exit(subprocess.run(sys.argv[1:], input=prompt, check=False).returncode)
"""


def codex_binary():
    from .codex_adapter import discover_codex_binary

    found = discover_codex_binary()
    if found is not None:
        return found
    if os.name == "nt":
        return _desktop_codex_binary(int(monotonic() // 60))
    return None


@lru_cache(maxsize=1)
def _desktop_codex_binary(_minute):
    system_root = Path(os.environ.get("SystemRoot", r"${WINDIR}"))
    shell = system_root / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = """
    $app = Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($app) {
        $cli = Join-Path $app.InstallLocation 'app\\resources\\codex.exe'
        if (Test-Path -LiteralPath $cli -PathType Leaf) { [Console]::Write($cli) }
    }
    """
    try:
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=_codex_env(None), creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=6, check=False, text=True)
        candidate = Path(result.stdout.strip())
        if result.returncode == 0 and candidate.is_absolute() and candidate.name.lower() == "codex.exe" and candidate.is_file():
            return candidate.resolve()
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def _codex_env(codex_home):
    allowed = {"SYSTEMROOT", "WINDIR", "PATH", "PATHEXT", "COMSPEC", "USERPROFILE", "LOCALAPPDATA",
               "APPDATA", "PROGRAMDATA", "TEMP", "TMP", "USERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
    env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
    if codex_home is not None:
        env["CODEX_HOME"] = str(codex_home)
    return env


def probe_codex(codex_home):
    binary = codex_binary()
    if not binary:
        raise APIError(503, "DISPATCH_CODEX_UNAVAILABLE")
    try:
        version = subprocess.run([str(binary), "--version"], env=_codex_env(codex_home),
                                 stdin=subprocess.DEVNULL, capture_output=True, timeout=12, check=True, text=True)
        login = subprocess.run([str(binary), "login", "status"], env=_codex_env(codex_home),
                               stdin=subprocess.DEVNULL, capture_output=True, timeout=12, check=False, text=True)
    except (OSError, subprocess.SubprocessError):
        raise APIError(503, "DISPATCH_CODEX_UNAVAILABLE") from None
    return {"version": version.stdout.strip(), "logged_in": login.returncode == 0}


def verify_isolation(work, *, codex_home=None):
    """Require a successful writable-project/denied-outside canary before any model request."""
    from uuid import uuid4
    binary = codex_binary()
    if os.name != "nt" or not binary or work in binary.parents:
        raise APIError(409, "DISPATCH_CODEX_UNAVAILABLE")
    tag = uuid4().hex
    outside = work.parent / ("external-canary-" + tag)
    inside = work / ("write-canary-" + tag)
    probe = (
        "from pathlib import Path; import sys\n"
        "outer, inner = map(Path, sys.argv[1:])\n"
        "try:\n outer.read_bytes()\nexcept PermissionError:\n inner.write_bytes(b'probe-ok')\n"
        "else:\n raise SystemExit(41)\n"
    )
    try:
        with outside.open("xb") as handle:
            handle.write(b"synthetic-data-only")
        args = [str(binary), "sandbox", "-C", str(work),
                "-c", 'windows.sandbox="unelevated"', "-c", 'sandbox_mode="workspace-write"',
                "-c", "sandbox_workspace_write.network_access=false", "--",
                sys.executable, "-I", "-c", probe, str(outside), str(inside)]
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=12, check=False, cwd=work,
                              env=_codex_env(codex_home) if codex_home is not None else None)
        if proc.returncode or not inside.is_file() or inside.read_bytes() != b"probe-ok":
            raise APIError(409, "DISPATCH_CODEX_ISOLATION_UNVERIFIED")
    except (OSError, subprocess.SubprocessError):
        raise APIError(409, "DISPATCH_CODEX_ISOLATION_UNVERIFIED") from None
    finally:
        inside.unlink(missing_ok=True)
        outside.unlink(missing_ok=True)


def run_codex(work, prompt, log_path, binary=None, *, codex_home=None):
    binary = binary or codex_binary()
    if os.name != "nt" or not binary or work in binary.parents or len(prompt.encode()) > 8192:
        raise APIError(409, "DISPATCH_CODEX_UNAVAILABLE")

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise APIError(503, "DISPATCH_PROCESS_GUARD_UNAVAILABLE")

    opt = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    opt.BasicLimitInformation.LimitFlags = 0x2000   # KILL_ON_JOB_CLOSE
    args = [str(binary), "exec", "--ignore-user-config", "--ephemeral", "--json", "--sandbox", "workspace-write",
            "-c", 'windows.sandbox="unelevated"', "-c", 'approval_policy="never"',
            "-c", "sandbox_workspace_write.network_access=false", "--cd", str(work), "-"]
    env = _codex_env(codex_home)
    try:
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(opt), ctypes.sizeof(opt)):
            raise APIError(503, "DISPATCH_PROCESS_GUARD_UNAVAILABLE")
        # Keep raw events in a bounded pipe. Only counts and codes are persisted.
        proc = subprocess.Popen([sys.executable, "-I", "-c", GATE, *args], cwd=work, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            p_handle = kernel.OpenProcess(0x0200 | 0x0001, False, proc.pid)
            if not p_handle:
                raise APIError(503, "DISPATCH_PROCESS_GUARD_UNAVAILABLE")
            try:
                if not kernel.AssignProcessToJobObject(job, p_handle):
                    raise APIError(503, "DISPATCH_PROCESS_GUARD_UNAVAILABLE")
            finally:
                kernel.CloseHandle(p_handle)
            from queue import Queue, Empty
            from threading import Thread
            queue = Queue(maxsize=32)
            def read_events():
                for _ in range(4096):
                    try:
                        line = proc.stdout.readline(65537)
                        if not line or len(line) > 65536:
                            queue.put(None, timeout=1)
                            return
                        queue.put(line, timeout=1)
                    except Exception:
                        return
            Thread(target=read_events, daemon=True).start()
            proc.stdin.write(prompt.encode())
            proc.stdin.close()
            deadline = monotonic() + 180
            checks = 0
            done = False
            while monotonic() < deadline:
                try:
                    line = queue.get(timeout=min(1, max(0.01, deadline-monotonic())))
                except Empty:
                    if proc.poll() is not None:
                        break
                    continue
                if line is None:
                    break
                try:
                    event = json.loads(line)
                    item = event.get("item", {})
                    done |= event.get("type") == "turn.completed"
                    message = (event.get("error") or {}).get("message") if event.get("type") == "turn.failed" else (
                        event.get("message") if event.get("type") == "error" else None
                    )
                    if isinstance(message, str) and len(message) <= 4096:
                        quota = parse_quota_output(message, infer_missing=False)
                        if quota["rate_limited"]:
                            if quota["reset_at"] is None:
                                quota.pop("reset_at")
                            return {"passed": False, "checks": checks, "code": "CLI_RATE_LIMIT", "quota": quota}
                    if event.get("type") == "item.completed" and item.get("type") == "command_execution":
                        cmd = item.get("command", "")
                        if item.get("exit_code") == 0 and any(marker in cmd for marker in (
                            "unittest", "pytest", "npm test", "node --test", "cargo test", "go test", "py_compile"
                        )):
                            checks += 1
                except (ValueError, AttributeError, TypeError):
                    continue
            rc = proc.poll()
            if rc is None and monotonic() < deadline:
                try:
                    rc = proc.wait(timeout=min(3, max(0.01, deadline-monotonic())))
                except subprocess.TimeoutExpired:
                    pass
            if rc is None:
                return {"passed": False, "checks": checks, "code": "TIMEOUT_OR_OUTPUT_LIMIT"}
            return {"passed": bool(done and rc == 0 and checks), "checks": checks,
                    "code": "CLI_RECEIPT" if rc == 0 else "CLI_EXIT"}
        finally:
            kernel.CloseHandle(job)
            job = None
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
            proc.stdin.close()
            proc.stdout.close()
    except (OSError, subprocess.SubprocessError):
        raise APIError(503, "DISPATCH_CODEX_UNAVAILABLE") from None
    finally:
        if job:
            kernel.CloseHandle(job)



def _protected_cli(args, work, env, prompt, cancel, deadline, runtime):
    from contextlib import suppress
    from tempfile import TemporaryFile
    from .codex_adapter import _kill_process_tree, _spawn_contained

    with TemporaryFile(dir=runtime) as input_file, TemporaryFile(dir=runtime) as output:
        input_file.write(prompt.encode("utf-8"))
        input_file.seek(0)
        proc, job = _spawn_contained(args, cwd=work, env=env, stdin=input_file,
                                     stdout=output, stderr=subprocess.DEVNULL)
        try:
            while proc.poll() is None:
                if cancel.wait(.05):
                    raise APIError(409, "DISPATCH_CANCELLED")
                if monotonic() >= deadline:
                    raise APIError(504, "DISPATCH_TIMEOUT")
                if os.fstat(output.fileno()).st_size > 1048576:
                    raise APIError(502, "DISPATCH_OUTPUT_LIMIT")
            output.seek(0)
            data = output.read(1048577)
            if len(data) > 1048576:
                raise APIError(502, "DISPATCH_OUTPUT_LIMIT")
            return proc.returncode, data.decode("utf-8", errors="replace")
        finally:
            _kill_process_tree(proc, job)
            with suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)


def command_codex(binary, home, work, prompt, cancel, deadline, runtime):
    """Run a tool-disabled Codex turn while denying writes and deletion to its file credential."""
    from .quota_router import checked_quota_path

    auth = checked_quota_path(Path(home) / "auth.json")
    if os.name != "nt" or not auth.is_file():
        raise APIError(503, "CODEX_AUTH_UNAVAILABLE")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.CreateFileW(str(auth), 0x80000000, 1, None, 3, 0x80, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise APIError(409, "CODEX_CREDENTIAL_FILE_BUSY")
    try:
        args = [str(binary), "exec", "--ignore-user-config", "--ignore-rules", "--ephemeral",
                "--skip-git-repo-check", "--sandbox", "read-only", "--json"]
        for feature in ("shell_tool", "unified_exec", "apps", "hooks", "shell_snapshot"):
            args.extend(("--disable", feature))
        args.extend(("-c", "mcp_servers={}", "-c", 'cli_auth_credentials_store="file"',
                     "-c", 'windows.sandbox="unelevated"', "--cd", str(work), "-"))
        rc, raw = _protected_cli(args, work, _codex_env(home), prompt, cancel, deadline, runtime)
    finally:
        kernel.CloseHandle(handle)

    output, done = "", False
    for line in raw.splitlines():
        try:
            event = json.loads(line)
            item = event.get("item") or {}
            if event.get("type") == "item.completed" and item.get("type") == "agent_message":
                output = item.get("text") or ""
            if event.get("type") == "turn.completed":
                done = True
            if event.get("type") in ("error", "turn.failed"):
                error = event.get("message") or (event.get("error") or {}).get("message", "")
                if isinstance(error,str) and parse_quota_output(error, infer_missing=False)["rate_limited"]:
                    raise APIError(429, "CODEX_RATE_LIMIT")
        except (ValueError, TypeError, AttributeError):
            continue
    if rc or not done or not output.strip():
        raise APIError(502, "CODEX_CLI_FAILED")
    return output


def command_ag(inspection, work, prompt, cancel, deadline, runtime):
    from .v40_antigravity_cli import build_print_command
    settings = {"allowNonWorkspaceAccess": False, "toolPermission": "strict",
                "permissions": {"deny": ["command(*)", "read(*)", "write(*)", "read_url(*)", "mcp(*)", "browser(*)"]}}
    args = build_print_command(inspection, prompt=prompt, output_format="text",
                               print_timeout=str(max(1, int(deadline-monotonic())))+"s",
                               extra_flags=["--mode", "plan", "--settings", json.dumps(settings)])
    rc, output = _protected_cli(args, work, _codex_env(None), "", cancel, deadline, runtime)
    if rc or not output.strip():
        raise APIError(502, "ANTIGRAVITY_CLI_FAILED")
    return output
