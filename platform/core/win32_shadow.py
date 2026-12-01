"""Win32 AppContainer launches with no network capabilities and a fenced Job Object."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
import os
from pathlib import Path
import subprocess
from time import monotonic, sleep
from uuid import uuid4

from .v40_workspace import _JOBOBJECT_EXTENDED_LIMIT_INFORMATION


class _Startup(c.Structure):
    _fields_ = [
        ("cb", w.DWORD), ("reserved", w.LPWSTR), ("desktop", w.LPWSTR), ("title", w.LPWSTR),
        *[(name, w.DWORD) for name in ("x", "y", "width", "height", "columns", "rows", "fill", "flags")],
        ("show", w.WORD), ("reserved_size", w.WORD), ("reserved_bytes", c.c_void_p),
        ("stdin", w.HANDLE), ("stdout", w.HANDLE), ("stderr", w.HANDLE),
    ]


class _StartupEx(c.Structure):
    _fields_ = [("startup", _Startup), ("attributes", c.c_void_p)]


class _Process(c.Structure):
    _fields_ = [("process", w.HANDLE), ("thread", w.HANDLE), ("pid", w.DWORD), ("tid", w.DWORD)]


class _Capabilities(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("capabilities", c.c_void_p), ("count", w.DWORD), ("reserved", w.DWORD)]


class _Accounting(c.Structure):
    _fields_ = [(name, c.c_int64) for name in ("user", "kernel", "period_user", "period_kernel")] + [
        (name, w.DWORD) for name in ("page_faults", "total", "active", "terminated")
    ]


def _api(dll, name, returns, *args):
    call = getattr(dll, name)
    call.restype = returns
    call.argtypes = args
    return call


def acl(path, rule, *, low=False):
    system = Path(os.environ.get("SystemRoot", r"${WINDIR}")) / "System32"
    cmd = [str(system / "icacls.exe"), str(path), "/setintegritylevel" if low else "/grant", rule, "/Q"]
    subprocess.run(cmd, check=True, capture_output=True, timeout=12,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@contextmanager
def appcontainer():
    if os.name != "nt":
        raise OSError("Windows AppContainer is required")
    profiles = c.WinDLL("userenv", use_last_error=True)
    security = c.WinDLL("advapi32", use_last_error=True)
    kernel = c.WinDLL("kernel32", use_last_error=True)
    create = _api(profiles, "CreateAppContainerProfile", c.c_long, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR,
                  c.c_void_p, w.DWORD, c.POINTER(c.c_void_p))
    delete = _api(profiles, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
    convert = _api(security, "ConvertSidToStringSidW", w.BOOL, c.c_void_p, c.POINTER(w.LPWSTR))
    free = _api(security, "FreeSid", c.c_void_p, c.c_void_p)
    release = _api(kernel, "LocalFree", c.c_void_p, c.c_void_p)
    name = "JJH.Studio.Shadow." + uuid4().hex
    sid, string = c.c_void_p(), w.LPWSTR()
    result = create(name, name, "Studio isolated verification", None, 0, c.byref(sid))
    if result != 0:
        raise OSError(f"Cannot create AppContainer profile ({result:#x})")
    try:
        if not convert(sid, c.byref(string)):
            raise c.WinError(c.get_last_error())
        yield sid, string.value
    finally:
        if string:
            release(c.cast(string, c.c_void_p))
        free(sid)
        for attempt in range(5):
            if delete(name) == 0:
                break
            sleep(.02 * 2**attempt)
        else:
            raise OSError("Cannot remove AppContainer profile")


def drain_job(kernel, handle, *, timeout=6):
    """Kill remaining descendants and wait until every process object is signaled."""
    terminate = _api(kernel, "TerminateJobObject", w.BOOL, w.HANDLE, w.UINT)
    query = _api(kernel, "QueryInformationJobObject", w.BOOL, w.HANDLE, c.c_int,
                 c.c_void_p, w.DWORD, c.c_void_p)
    open_proc = _api(kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
    wait_proc = _api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    close = _api(kernel, "CloseHandle", w.BOOL, w.HANDLE)
    info = _Accounting()

    def active():
        if not query(handle, 1, c.byref(info), c.sizeof(info), None):
            raise c.WinError(c.get_last_error())
        return info.active

    def pids():
        capacity = 32
        while True:
            class _PidList(c.Structure):
                _fields_ = [("assigned", w.DWORD), ("count", w.DWORD), ("items", c.c_size_t * capacity)]

            listing = _PidList()
            if query(handle, 3, c.byref(listing), c.sizeof(listing), None):
                return [int(listing.items[i]) for i in range(listing.count)]
            if c.get_last_error() == 234:
                capacity *= 2
                continue
            return []

    watched = {}

    def capture():
        for pid in pids():
            if pid not in watched:
                proc = open_proc(0x00100000, False, pid)
                if proc:
                    watched[pid] = proc

    try:
        capture()
        if not terminate(handle, 1) and active():
            raise c.WinError(c.get_last_error())
        deadline = monotonic() + timeout
        while active():
            capture()
            if monotonic() >= deadline:
                raise TimeoutError("Shadow Job Object still has active processes")
            sleep(.004)
        for proc in watched.values():
            remaining = max(0, int((deadline - monotonic()) * 1000))
            if wait_proc(proc, remaining) != 0:
                raise TimeoutError("Shadow Job Object process handle did not signal")
    finally:
        for proc in watched.values():
            close(proc)


def run_contained(argv, cwd, env, sid, log, *, timeout=30, max_processes=1, cancel=None):
    """Attach suspended child to the job before resuming any interpreter code."""
    import msvcrt

    kernel = c.WinDLL("kernel32", use_last_error=True)
    init = _api(kernel, "InitializeProcThreadAttributeList", w.BOOL, c.c_void_p, w.DWORD,
                w.DWORD, c.POINTER(c.c_size_t))
    update = _api(kernel, "UpdateProcThreadAttribute", w.BOOL, c.c_void_p, w.DWORD, c.c_size_t,
                  c.c_void_p, c.c_size_t, c.c_void_p, c.c_void_p)
    dispose = _api(kernel, "DeleteProcThreadAttributeList", None, c.c_void_p)
    create = _api(kernel, "CreateProcessW", w.BOOL, w.LPCWSTR, w.LPWSTR, c.c_void_p, c.c_void_p,
                  w.BOOL, w.DWORD, c.c_void_p, w.LPCWSTR, c.POINTER(_StartupEx), c.POINTER(_Process))
    new_job = _api(kernel, "CreateJobObjectW", w.HANDLE, c.c_void_p, w.LPCWSTR)
    set_job = _api(kernel, "SetInformationJobObject", w.BOOL, w.HANDLE, c.c_int, c.c_void_p, w.DWORD)
    assign = _api(kernel, "AssignProcessToJobObject", w.BOOL, w.HANDLE, w.HANDLE)
    resume = _api(kernel, "ResumeThread", w.DWORD, w.HANDLE)
    wait = _api(kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD)
    exit_code = _api(kernel, "GetExitCodeProcess", w.BOOL, w.HANDLE, c.POINTER(w.DWORD))
    terminate = _api(kernel, "TerminateProcess", w.BOOL, w.HANDLE, w.UINT)
    close = _api(kernel, "CloseHandle", w.BOOL, w.HANDLE)

    def ok(result):
        if not result:
            raise c.WinError(c.get_last_error())

    size = c.c_size_t()
    attributes_count = 2 if sid is not None else 1
    init(None, attributes_count, 0, c.byref(size))
    attributes = c.create_string_buffer(size.value)
    ok(init(attributes, attributes_count, 0, c.byref(size)))
    proc, job, assigned = _Process(), None, False
    started = monotonic()
    timed_out = cancelled = False
    try:
        if sid is not None:
            caps = _Capabilities(sid, None, 0, 0)
            ok(update(attributes, 0, 0x00020009, c.byref(caps), c.sizeof(caps), None, None))
        job = new_job(None, None)
        ok(job)
        limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = 0x2000 | 0x8 | 0x200
        limits.BasicLimitInformation.ActiveProcessLimit = max_processes
        limits.JobMemoryLimit = 512 * 1024 * 1024
        ok(set_job(job, 9, c.byref(limits), c.sizeof(limits)))
        with open(log, "wb") as output, open(os.devnull, "rb") as input_file:
            handles = (w.HANDLE * 2)(msvcrt.get_osfhandle(input_file.fileno()), msvcrt.get_osfhandle(output.fileno()))
            for handle in handles:
                os.set_handle_inheritable(handle, True)
            try:
                ok(update(attributes, 0, 0x00020002, handles, c.sizeof(handles), None, None))
                startup = _StartupEx(_Startup(cb=c.sizeof(_StartupEx), flags=0x100, stdin=handles[0],
                                              stdout=handles[1], stderr=handles[1]), c.cast(attributes, c.c_void_p))
                environment = c.create_unicode_buffer(
                    "\0".join(f"{key}={value}" for key, value in sorted(env.items(), key=lambda item: item[0].upper())) + "\0\0"
                )
                command = c.create_unicode_buffer(subprocess.list2cmdline([str(arg) for arg in argv]))
                ok(create(str(argv[0]), command, None, None, True, 0x08080404, environment, str(cwd),
                          c.byref(startup), c.byref(proc)))
            finally:
                for handle in handles:
                    os.set_handle_inheritable(handle, False)
        ok(assign(job, proc.process))
        assigned = True
        if resume(proc.thread) == 0xFFFFFFFF:
            raise c.WinError(c.get_last_error())
        while True:
            result = wait(proc.process, 8)
            if result == 0:
                break
            if result != 258:
                raise c.WinError(c.get_last_error())
            cancelled = bool(cancel and cancel.is_set())
            timed_out = monotonic() - started >= timeout or Path(log).stat().st_size > 256 * 1024
            if cancelled or timed_out:
                break
        drain_job(kernel, job)
        code = w.DWORD()
        ok(exit_code(proc.process, c.byref(code)))
        return {"returncode": code.value, "pid": proc.pid, "duration_ms": (monotonic() - started) * 1000,
                "timed_out": timed_out, "cancelled": cancelled, "job_object_used": True,
                "job_tree_terminated": True}
    finally:
        if proc.process:
            try:
                if assigned:
                    drain_job(kernel, job)
                else:
                    terminate(proc.process, 1)
                    wait(proc.process, 6000)
            finally:
                close(proc.thread)
                close(proc.process)
        if job:
            close(job)
        dispose(attributes)
