"""Open the local control center once its own HTTP page is ready."""
import argparse
import ctypes
from contextlib import contextmanager
from http.client import HTTPConnection, HTTPException
import os
from pathlib import Path
import subprocess
import socket
import sys
import time
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
PORT = 18767
HOST_CONFIG = Path(r"${PRIVATE_ROOT}\fleet_host.json")
HOST_RUNTIME = HOST_CONFIG.parent / "runtime"


def probe(port):
    with socket.socket() as reservation:
        reservation.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            reservation.bind(("127.0.0.1", port))
        except OSError:
            pass
        else:
            return "free"
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.connect()
    except OSError:
        return "busy"
    try:
        for path in ("/legacy", "/v24/"):
            conn.request("GET", path)
            response = conn.getresponse()
            header = response.read(2048)
            if response.status == 200 and (
                    b"<title>JJH Builds " in header
                    or (b"<title>18767 " in header and b"JJH Builds" in header and b"/v24.js" in header)):
                return "ready"
            if response.status not in (401, 404):
                break
            conn.close()
        return "foreign"
    except (HTTPException, OSError):
        return "busy"
    finally:
        conn.close()


@contextmanager
def startup_lock(name=r"Local\ExamplePlatform-18767-start", timeout_ms=35000):
    from ctypes import wintypes
    api = ctypes.WinDLL("kernel32", use_last_error=True)
    create = api.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    wait = api.WaitForSingleObject
    wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    wait.restype = wintypes.DWORD
    release = api.ReleaseMutex
    release.argtypes = (wintypes.HANDLE,)
    close = api.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    handle = create(None, False, name)
    if not handle:
        raise OSError("无法取得总控台启动锁。")
    try:
        if wait(handle, timeout_ms) not in (0, 128):
            raise RuntimeError("已有启动请求仍在处理，请稍后再打开。")
        try:
            yield
        finally:
            release(handle)
    finally:
        close(handle)


def start_service():
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    command = [sys.executable, "-X", "utf8", "-B", str(ROOT / "tools/launch_d_platform.py"),
               "--serve", "--port", str(PORT)]
    env = os.environ.copy()
    if HOST_CONFIG.is_file():
        command += ["--runtime-root", str(HOST_RUNTIME), "--fleet-config", str(HOST_CONFIG)]
        env["JJH_FLEET_READ_ONLY"] = "1"
    return subprocess.Popen(command, cwd=ROOT, startupinfo=info, env=env,
                            creationflags=subprocess.CREATE_NEW_CONSOLE,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def ensure_ready(port=PORT, start=start_service, seconds=25):
    deadline = time.monotonic() + seconds
    child = None
    while True:
        status = probe(port)
        if status == "ready":
            return
        if status == "foreign":
            raise RuntimeError("18767 返回了其他页面，请核对端口占用。")
        if child is not None and child.poll() is not None:
            raise RuntimeError("总控台启动后退出，请检查运行目录权限和可用空间。")
        if status == "free" and child is None:
            child = start()
        if time.monotonic() >= deadline:
            raise RuntimeError("总控台未在等待时间内就绪。请稍后再打开，或检查 18767 的占用。")
        time.sleep(0.25)


def entry_url(port):
    origin = f"http://127.0.0.1:{port}"
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/legacy")
        if conn.getresponse().status in (401, 404):
            return origin + "/v24/"
        return origin + "/"
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args()
    try:
        with startup_lock():
            ensure_ready()
        if args.open:
            url = entry_url(PORT)
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as key:
                    executable = winreg.QueryValue(key, None).strip('"')
                subprocess.Popen([executable, "--app=" + url])
            except OSError:
                if not webbrowser.open(url):
                    raise RuntimeError("总控台已就绪，请用浏览器打开 " + url)
        return 0
    except (RuntimeError, OSError) as exc:
        if args.open:
            ctypes.windll.user32.MessageBoxW(None, str(exc), "JJH Builds", 48)
        return 1


if __name__ == "__main__":
    sys.exit(main())
