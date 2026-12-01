"""V4.0 M2 & M3: JJH Browser profile/session manager, localhost QA inspector,
and ClaudeCage verification & backend adapter boundary.

Reuses the proven ``jjh-browser`` Chromium profile launcher architecture:
* Each profile gets a 32-char UUID hex folder, atomic ``profile.json``, and
  engine-specific ``<engine>/User Data`` directory.
* Launches Microsoft Edge or Google Chrome via ``subprocess.Popen`` with an
  argument list (``shell=False``) and ``--user-data-dir=<isolated_dir>``.
* Never touches the user's personal default browser profile.
* Templates store only non-sensitive metadata (no cookies, tokens, passwords,
  or localStorage).
* Real ClaudeCage execution remains ``BLOCKED`` until ``cage.exe`` and a
  verified guest VM are installed, while keeping the local Chromium backend
  active and independently verified.
"""
from contextlib import suppress
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlparse
from urllib.request import Request, urlopen
from uuid import UUID, uuid4

from .d_runtime import DRuntimePathError, validate_d_managed_path
from .service import APIError
from .v231_reliability import process_alive
from .v23_agents import json_text
from .v27_cage import (
    CAPABILITIES as V27_CAGE_CAPABILITIES,
    CagePolicyError,
    CageRequest,
    IsolationPolicy,
    LocalMockCage,
    validate_policy,
)
from .v40_conversation import sanitize_payload, sanitize_text
from .v40_workspace import _is_reparse_or_symlink


BROWSERS: Dict[str, Tuple[str, str, str]] = {
    "edge": ("Microsoft Edge", "Microsoft/Edge/Application/msedge.exe", "msedge.exe"),
    "chrome": ("Google Chrome", "Google/Chrome/Application/chrome.exe", "chrome.exe"),
}

_SAFE_URL_SCHEMES = frozenset({"http", "https", "about"})
_FORBIDDEN_TEMPLATE_KEYS = frozenset(
    {
        "cookie",
        "cookies",
        "set-cookie",
        "localstorage",
        "local_storage",
        "sessionstorage",
        "session_storage",
        "password",
        "passwords",
        "token",
        "tokens",
        "access_token",
        "refresh_token",
        "api_key",
        "secret",
        "user_data",
        "credentials",
    }
)
_AUTH_QUERY_KEYS = frozenset(
    {"token", "access_token", "refresh_token", "id_token", "api_key", "apikey", "key", "secret", "password", "passwd", "sig", "signature", "code", "auth"}
)


_PERSONAL_DIR_REL: Dict[str, Tuple[str, ...]] = {
    "edge": ("Microsoft", "Edge", "User Data"),
    "chrome": ("Google", "Chrome", "User Data"),
}


def _normalize_path_lexical(path: Path) -> Path:
    return Path(os.path.normcase(os.path.abspath(str(path))))


def _safe_resolve_path(path: Path) -> Tuple[Path, Optional[str]]:
    """Resolve ``path`` without raising on Windows PermissionError / OSError."""
    try:
        return Path(os.path.normcase(str(path.resolve()))), None
    except OSError as exc:
        return _normalize_path_lexical(path), f"{type(exc).__name__}:{exc}"


def _paths_overlap(path_a: Path, path_b: Path) -> bool:
    a = _normalize_path_lexical(path_a)
    b = _normalize_path_lexical(path_b)
    if a == b or a in b.parents or b in a.parents:
        return True
    ra, _ = _safe_resolve_path(path_a)
    rb, _ = _safe_resolve_path(path_b)
    return ra == rb or ra in rb.parents or rb in ra.parents


def _local_appdata_candidates(env: Dict[str, str], *, include_home_fallback: bool) -> List[Path]:
    raw_bases: List[Path] = []
    if env.get("LOCALAPPDATA"):
        raw_bases.append(Path(env["LOCALAPPDATA"]))
    if env.get("USERPROFILE"):
        raw_bases.append(Path(env["USERPROFILE"]) / "AppData" / "Local")
    if include_home_fallback:
        try:
            raw_bases.append(Path(os.path.expanduser("~")) / "AppData" / "Local")
        except (OSError, RuntimeError):
            pass
    out: List[Path] = []
    seen = set()
    for b in raw_bases:
        norm = _normalize_path_lexical(b)
        key = str(norm)
        if key not in seen:
            seen.add(key)
            out.append(norm)
    return out


def inspect_default_browser_dirs(
    env_override: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Safely inspect default personal browser directories even if Access Denied."""
    env = env_override if env_override is not None else os.environ
    bases = _local_appdata_candidates(env, include_home_fallback=(env_override is None))
    result: Dict[str, Dict[str, Any]] = {}
    for key, rel_parts in _PERSONAL_DIR_REL.items():
        entries: List[Dict[str, Any]] = []
        any_denied = False
        any_accessible = False
        primary_status = "not_configured" if not bases else "not_present"
        primary_error: Optional[str] = None
        for base in bases:
            cand = base.joinpath(*rel_parts)
            resolved, resolve_err = _safe_resolve_path(cand)
            exists = False
            accessible = False
            access_denied = False
            status = "not_present"
            err = resolve_err
            if isinstance(err, str) and (
                "PermissionError" in err or "WinError 5" in err or "Access is denied" in err
            ):
                access_denied = True
                status = "access_denied"
            else:
                try:
                    if cand.exists():
                        exists = True
                        os.listdir(str(cand))
                        accessible = True
                        status = "accessible"
                except PermissionError as exc:
                    exists = True
                    access_denied = True
                    status = "access_denied"
                    err = f"{type(exc).__name__}:{exc}"
                except OSError as exc:
                    status = "inaccessible"
                    err = f"{type(exc).__name__}:{exc}"
            any_denied = any_denied or access_denied
            any_accessible = any_accessible or accessible
            if primary_status == "not_present" and status != "not_present":
                primary_status = status
                primary_error = err
            elif primary_error is None and err:
                primary_error = err
            entries.append(
                {
                    "lexical_path": str(_normalize_path_lexical(cand)),
                    "resolved_path": str(resolved),
                    "exists": exists,
                    "accessible": accessible,
                    "access_denied": access_denied,
                    "status": status,
                    "error": err,
                }
            )
        if any_denied:
            primary_status = "access_denied"
        result[key] = {
            "primary_path": entries[0]["resolved_path"] if entries else None,
            "paths": entries,
            "status": primary_status,
            "accessible": any_accessible,
            "access_denied": any_denied,
            "error": primary_error,
        }
    return result


def detect_installed_browsers(
    env_override: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Detect Microsoft Edge and Google Chrome in standard Windows locations."""
    env = env_override if env_override is not None else os.environ
    roots = [env.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    default_dirs = inspect_default_browser_dirs(env_override=env_override)
    out: Dict[str, Dict[str, Any]] = {}
    for key, (label, rel_path, engine_folder) in BROWSERS.items():
        found_path: Optional[Path] = None
        for r in filter(None, roots):
            cand = Path(r) / rel_path
            try:
                if cand.is_file() and not cand.is_symlink() and not _is_reparse_or_symlink(cand):
                    resolved, _ = _safe_resolve_path(cand)
                    found_path = resolved
                    break
            except OSError:
                continue
        policy_override = _check_windows_policy_userdata_override(key)
        ddir = default_dirs.get(key) or {}
        out[key] = {
            "browser_type": key,
            "display_name": label,
            "engine_folder": engine_folder,
            "installed": found_path is not None,
            "executable_path": str(found_path) if found_path else None,
            "policy_override_detected": policy_override["overridden"],
            "policy_override_detail": policy_override["detail"],
            "policy_check_access_denied": policy_override.get("check_access_denied", False),
            "default_user_data_dir": ddir.get("primary_path"),
            "default_dir_status": ddir.get("status", "unknown"),
            "default_dir_accessible": bool(ddir.get("accessible", False)),
            "default_dir_access_denied": bool(ddir.get("access_denied", False)),
            "default_dir_error": ddir.get("error"),
        }
    return out


def _check_windows_policy_userdata_override(browser_type: str) -> Dict[str, Any]:
    """Check whether Windows registry Group Policy forces a custom UserDataDir."""
    if os.name != "nt":
        return {"overridden": False, "detail": None, "check_access_denied": False}
    try:
        import winreg
    except ImportError:
        return {"overridden": False, "detail": None, "check_access_denied": False}

    subkey = (
        r"SOFTWARE\Policies\Microsoft\Edge"
        if browser_type == "edge"
        else r"SOFTWARE\Policies\Google\Chrome"
    )
    check_denied = False
    for hive_name, hive in (("HKLM", winreg.HKEY_LOCAL_MACHINE), ("HKCU", winreg.HKEY_CURRENT_USER)):
        try:
            with winreg.OpenKey(hive, subkey) as key_handle:
                val, _ = winreg.QueryValueEx(key_handle, "UserDataDir")
                if val:
                    return {
                        "overridden": True,
                        "detail": f"{hive_name}\\{subkey}\\UserDataDir={val}",
                        "check_access_denied": check_denied,
                    }
        except FileNotFoundError:
            continue
        except PermissionError:
            check_denied = True
            continue
        except OSError:
            continue
    return {"overridden": False, "detail": None, "check_access_denied": check_denied}


def _default_personal_browser_dirs(
    env_override: Optional[Dict[str, str]] = None,
) -> List[Path]:
    """Return protected personal browser data dirs even if Access Denied prevents reading them."""
    env = env_override if env_override is not None else os.environ
    out: List[Path] = []
    seen = set()
    for base in _local_appdata_candidates(env, include_home_fallback=(env_override is None)):
        for rel_parts in _PERSONAL_DIR_REL.values():
            cand = base.joinpath(*rel_parts)
            resolved, _ = _safe_resolve_path(cand)
            for p in (_normalize_path_lexical(cand), resolved):
                k = str(p)
                if k not in seen:
                    seen.add(k)
                    out.append(p)
    return out


def _compile_path_flag_re(flag: str) -> re.Pattern:
    """Match Chromium path flags across all Windows quoting variants."""
    esc = re.escape(flag)
    return re.compile(
        rf'(?:^|\s)(?:"{esc}=([^"]+)"|{esc}=(?:"([^"]+)"|([^\s"]+)))',
        re.IGNORECASE,
    )


_USER_DATA_DIR_RE = _compile_path_flag_re("--user-data-dir")
_DATABASE_DIR_RE = _compile_path_flag_re("--database")


def _extract_path_flag_arg(cmd_line: str, pattern: re.Pattern) -> Optional[str]:
    if not cmd_line:
        return None
    m = pattern.search(cmd_line)
    if not m:
        return None
    raw = (m.group(1) or m.group(2) or m.group(3) or "").strip()
    if not raw:
        return None
    return str(_normalize_path_lexical(Path(raw)))


def _extract_user_data_dir_arg(cmd_line: str) -> Optional[str]:
    return _extract_path_flag_arg(cmd_line, _USER_DATA_DIR_RE)


def _query_windows_browser_processes(
    browser_types: Sequence[str] = ("edge", "chrome"),
) -> Optional[List[Dict[str, Any]]]:
    """Inspect active Chromium browser OS processes without touching user personal data."""
    if os.name != "nt":
        return []
    exe_names = []
    for bt in browser_types:
        if bt in BROWSERS:
            exe_names.append(f"Name='{BROWSERS[bt][2]}'")
    if not exe_names:
        return []
    flt = " OR ".join(exe_names)
    ps_cmd = (
        f"Get-CimInstance Win32_Process -Filter \"{flt}\" "
        "| Select-Object ProcessId,ParentProcessId,Name,CommandLine "
        "| ConvertTo-Json -Compress"
    )
    try:
        res = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            shell=False,
        )
        if res.returncode != 0:
            return None
        raw = (res.stdout or "").strip()
        if not raw:
            return []
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            parsed = [parsed]
        return parsed if isinstance(parsed, list) else []
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _extract_proxy_server_arg(cmdline: str) -> str:
    """Extract canonical --proxy-server value from a browser process command line."""
    if not cmdline:
        return ""
    m = re.search(r'--proxy-server=(?:"([^"]+)"|([^\s]+))', cmdline, re.IGNORECASE)
    if not m:
        return ""
    raw = (m.group(1) or m.group(2) or "").strip()
    if not raw:
        return ""
    try:
        from .dual_track import format_proxy_address, parse_proxy_address

        scheme, host, port = parse_proxy_address(raw)
        return format_proxy_address(scheme, host, port).lower()
    except Exception:
        return raw.lower()


def _verify_running_process_proxy(
    procs: Optional[Sequence[Dict[str, Any]]],
    matched_pids: Sequence[int],
    expected_proxy: str,
) -> Optional[bool]:
    """Verify live OS browser process cmdline carries exact --proxy-server and no --no-proxy-server.

    Returns True if verified on OS cmdline, False if explicitly mismatched/unproxied,
    or None if OS process command lines were unavailable.
    """
    if not procs or not matched_pids:
        return None
    want = expected_proxy.strip().lower()
    pid_set = {int(p) for p in matched_pids}
    checked_main = False
    for row in procs:
        if not isinstance(row, dict):
            continue
        try:
            pid = int(row.get("ProcessId"))
        except (TypeError, ValueError):
            continue
        if pid not in pid_set:
            continue
        cmd = str(row.get("CommandLine") or "")
        if not cmd or "--type=" in cmd:
            continue
        checked_main = True
        if "--no-proxy-server" in cmd.lower():
            return False
        actual = _extract_proxy_server_arg(cmd)
        if not actual or actual != want:
            return False
    return True if checked_main else None


def _match_profile_processes(
    procs: Optional[Sequence[Dict[str, Any]]],
    data_dir: str,
    browser_type: Optional[str] = None,
) -> Tuple[Optional[int], List[int]]:
    """Return ``(main_pid, all_matching_pids)`` for processes owning ``data_dir``."""
    if not procs:
        return None, []
    target_norm = str(_normalize_path_lexical(Path(data_dir)))
    target_prefix = target_norm.rstrip("\\/") + os.sep
    target_exe = BROWSERS[browser_type][2].lower() if browser_type in BROWSERS else None
    all_pids: List[int] = []
    seen_pids = set()
    main_candidates: List[int] = []
    eligible_rows: List[Tuple[int, int, str]] = []
    for row in procs:
        if not isinstance(row, dict):
            continue
        if target_exe and str(row.get("Name") or "").lower() != target_exe:
            continue
        try:
            pid = int(row.get("ProcessId"))
            ppid = int(row.get("ParentProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or not process_alive(pid):
            continue
        cmd = str(row.get("CommandLine") or "")
        eligible_rows.append((pid, ppid, cmd))
        ud = _extract_user_data_dir_arg(cmd)
        db_dir = _extract_path_flag_arg(cmd, _DATABASE_DIR_RE)
        db_inside = bool(db_dir and (db_dir == target_norm or db_dir.startswith(target_prefix)))
        if ud == target_norm or db_inside:
            seen_pids.add(pid)
            all_pids.append(pid)
            if ud == target_norm and "--type=" not in cmd:
                main_candidates.append(pid)
    # Also sweep direct child helpers (e.g. crashpad-handler) spawned by matched browser PIDs.
    changed = True
    while changed:
        changed = False
        for pid, ppid, _cmd in eligible_rows:
            if pid not in seen_pids and ppid in seen_pids:
                seen_pids.add(pid)
                all_pids.append(pid)
                changed = True
    main_pid = min(main_candidates) if main_candidates else (min(all_pids) if all_pids else None)
    return main_pid, all_pids


def _win32_visible_windows_for_pids(pids: Sequence[int]) -> List[int]:
    if os.name != "nt" or not pids:
        return []
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        pid_set = {int(p) for p in pids if p}
        hwnds: List[int] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd, _lp):
            if not user32.IsWindowVisible(hwnd):
                return True
            win_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            if int(win_pid.value) in pid_set:
                hwnds.append(int(hwnd))
            return True

        cb_ref = WNDENUMPROC(_cb)
        user32.EnumWindows(cb_ref, 0)
        return hwnds
    except OSError:
        return []


def _focus_windows_for_pids(pids: Sequence[int], *, wait_seconds: float = 0.0) -> Dict[str, Any]:
    if os.name != "nt" or not pids:
        return {"focused": False, "hwnd_count": 0}
    hwnds = _win32_visible_windows_for_pids(pids)
    if not hwnds and wait_seconds > 0:
        deadline = time.monotonic() + float(wait_seconds)
        while not hwnds and time.monotonic() < deadline and any(process_alive(int(p)) for p in pids if p):
            time.sleep(0.15)
            hwnds = _win32_visible_windows_for_pids(pids)
    if not hwnds:
        return {"focused": False, "hwnd_count": 0}
    try:
        import ctypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        SW_RESTORE = 9
        focused = False
        for hwnd in hwnds:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_RESTORE)
            user32.BringWindowToTop(hwnd)
            if user32.SetForegroundWindow(hwnd):
                focused = True
            else:
                # Attach foreground thread momentarily to satisfy Windows foreground lock
                fg_hwnd = user32.GetForegroundWindow()
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
                cur_tid = kernel32.GetCurrentThreadId()
                fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
                if fg_tid and fg_tid != cur_tid:
                    user32.AttachThreadInput(fg_tid, cur_tid, True)
                    focused = bool(user32.SetForegroundWindow(hwnd)) or focused
                    user32.AttachThreadInput(fg_tid, cur_tid, False)
        return {"focused": focused, "hwnd_count": len(hwnds)}
    except OSError:
        return {"focused": False, "hwnd_count": len(hwnds)}


def _close_windows_and_pids_for_profile(
    browser_type: str,
    data_dir: str,
    *,
    proc: Optional[subprocess.Popen] = None,
    fallback_pid: Optional[int] = None,
    timeout: float = 4.0,
) -> Dict[str, Any]:
    """Gracefully close a profile's browser windows/processes without touching other profiles."""
    procs_snap = _query_windows_browser_processes((browser_type,))
    _main, matched_pids = _match_profile_processes(procs_snap, data_dir, browser_type=browser_type)
    candidate_pids = list(matched_pids)
    if proc is not None and proc.poll() is None and proc.pid not in candidate_pids:
        candidate_pids.append(proc.pid)
    if (
        procs_snap is None
        and not candidate_pids
        and fallback_pid
        and process_alive(fallback_pid)
    ):
        candidate_pids.append(int(fallback_pid))

    hwnds = _win32_visible_windows_for_pids(candidate_pids)
    graceful_sent = False
    if os.name == "nt" and hwnds:
        with suppress(OSError):
            import ctypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            WM_CLOSE = 0x0010
            for hwnd in hwnds:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                graceful_sent = True

    if graceful_sent:
        deadline = time.monotonic() + max(0.5, float(timeout))
        while time.monotonic() < deadline:
            still_proc = proc is not None and proc.poll() is None
            still_os = any(process_alive(pid) for pid in candidate_pids)
            if not still_proc and not still_os:
                break
            time.sleep(0.15)

    # Terminate remaining matched processes belonging STRICTLY to this profile's data_dir
    if proc is not None and proc.poll() is None:
        with suppress(Exception):
            proc.terminate()
            proc.wait(timeout=3)
    procs_after = _query_windows_browser_processes((browser_type,))
    _m2, remaining = _match_profile_processes(procs_after, data_dir, browser_type=browser_type)
    if not remaining and procs_after is None:
        remaining = [pid for pid in candidate_pids if process_alive(pid)]
    if os.name == "nt":
        for pid in remaining:
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True, timeout=5, shell=False)
    elif proc is not None and proc.poll() is None:
        with suppress(Exception):
            proc.kill()

    exit_deadline = time.monotonic() + 2.0
    wait_pids = list(dict.fromkeys(list(candidate_pids) + list(remaining)))
    while time.monotonic() < exit_deadline and any(process_alive(pid) for pid in wait_pids):
        time.sleep(0.1)
    final_snap = _query_windows_browser_processes((browser_type,))
    _mf, still_alive = _match_profile_processes(final_snap, data_dir, browser_type=browser_type)
    return {
        "graceful_wm_close_sent": graceful_sent,
        "window_handles_closed": len(hwnds),
        "remaining_pids": still_alive,
        "all_exited": len(still_alive) == 0 and (proc is None or proc.poll() is not None),
    }


def _validate_profile_name(name: Any) -> str:
    if not isinstance(name, str):
        raise APIError(400, "INVALID_PROFILE_NAME")
    cleaned = name.strip()
    if not cleaned or len(cleaned) > 60 or any(not ch.isprintable() for ch in cleaned):
        raise APIError(400, "INVALID_PROFILE_NAME")
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in cleaned):
        raise APIError(400, "INVALID_PROFILE_NAME")
    return cleaned


def _validate_safe_url(url: Any, *, allow_empty: bool = False, forbid_auth_params: bool = False) -> str:
    if url is None or (isinstance(url, str) and not url.strip()):
        if allow_empty:
            return "about:blank"
        raise APIError(400, "INVALID_BROWSER_URL")
    if not isinstance(url, str):
        raise APIError(400, "INVALID_BROWSER_URL")
    u = url.strip()
    if len(u) > 500 or u.startswith("-") or any(ord(c) < 32 for c in u):
        raise APIError(400, "INVALID_BROWSER_URL")
    if u == "about:blank":
        return u
    parsed = urlparse(u)
    if parsed.scheme.lower() not in _SAFE_URL_SCHEMES or parsed.scheme.lower() == "about":
        raise APIError(400, "UNSAFE_URL_SCHEME")
    if not parsed.netloc:
        raise APIError(400, "INVALID_BROWSER_URL")
    if parsed.username or parsed.password:
        raise APIError(400, "SENSITIVE_URL_CREDENTIALS_FORBIDDEN")
    if forbid_auth_params and parsed.query:
        for k, _ in parse_qsl(parsed.query, keep_blank_values=True):
            if k.lower().strip() in _AUTH_QUERY_KEYS:
                raise APIError(400, "SENSITIVE_AUTH_URL_FORBIDDEN")
    return u


def _validate_bookmarks(bookmarks: Any, *, forbid_auth_params: bool = True) -> List[Dict[str, str]]:
    if bookmarks is None:
        return []
    if not isinstance(bookmarks, list) or len(bookmarks) > 100:
        raise APIError(400, "INVALID_BOOKMARKS")
    out: List[Dict[str, str]] = []
    for item in bookmarks:
        if not isinstance(item, dict):
            raise APIError(400, "INVALID_BOOKMARKS")
        title = str(item.get("title") or "").strip()
        url = _validate_safe_url(item.get("url"), forbid_auth_params=forbid_auth_params)
        folder = str(item.get("folder") or "默认收藏").strip()[:40] or "默认收藏"
        if not title or len(title) > 80:
            raise APIError(400, "INVALID_BOOKMARK_TITLE")
        out.append({"title": title, "url": url, "folder": folder})
    return out


def _validate_tags(tags: Any) -> List[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    if not isinstance(tags, list) or len(tags) > 20:
        raise APIError(400, "INVALID_TAGS")
    cleaned: List[str] = []
    for t in tags:
        if not isinstance(t, str) or not 1 <= len(t.strip()) <= 32:
            raise APIError(400, "INVALID_TAGS")
        val = t.strip()
        if val not in cleaned:
            cleaned.append(val)
    return cleaned


def _check_non_sensitive_template_dict(data: Dict[str, Any]) -> None:
    """Reject any template dictionary containing sensitive keys or auth URLs."""
    def _walk(obj: Any):
        if isinstance(obj, dict):
            for k, v in obj.items():
                k_low = str(k).lower().strip()
                if k_low in _FORBIDDEN_TEMPLATE_KEYS:
                    raise APIError(400, "SENSITIVE_DATA_FORBIDDEN_IN_TEMPLATE")
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)
        elif isinstance(obj, str):
            _, red_count = sanitize_text(obj)
            if red_count > 0:
                raise APIError(400, "SENSITIVE_DATA_FORBIDDEN_IN_TEMPLATE")

    _walk(data)


# ----------------------------------------- M3 ClaudeCage Provenance & Adapter
CAGE_SOURCE_INSPECTION_DEFAULT = Path(r"${WORKSPACE_ROOT}\2026-11-14\new-chat\outputs\Claude-Cage")
CAGE_DEFAULT_WINDOWS_BINARIES = (
    Path(r"${DEVTOOLS_ROOT}\Claude-Cage\app\resources\cage.exe"),
    Path(r"${CAGE_ROOT}\resources\cage.exe"),
    Path(os.environ.get("LOCALAPPDATA", r"${USER_PROFILE_DEFAULT}\AppData\Local")) / "Programs" / "Cage" / "resources" / "cage.exe",
)
CAGE_DEFAULT_BINARY_LICENSE = Path(r"${DEVTOOLS_ROOT}\Claude-Cage\app\resources\licenses\LICENSE")


class ClaudeCageAdapter:
    """M3: Verified ClaudeCage provenance, CLI detector, and workspace boundary."""

    def __init__(
        self,
        gw,
        *,
        source_dir: Optional[Path] = None,
        binary_candidates: Sequence[Path] = CAGE_DEFAULT_WINDOWS_BINARIES,
    ):
        self.gw = gw
        self.source_dir = Path(source_dir) if source_dir else CAGE_SOURCE_INSPECTION_DEFAULT
        self.binary_candidates = tuple(Path(p) for p in binary_candidates)
        self._mock_runners: Dict[str, LocalMockCage] = {}
        self._cached_host_probe: Optional[Dict[str, Any]] = None

    def _probe_cage_binary(self, installed_binary: Optional[Path]) -> Dict[str, Any]:
        if installed_binary is None:
            return {"probed": False}
        if self._cached_host_probe is not None and self._cached_host_probe.get("binary") == str(installed_binary):
            return self._cached_host_probe
        info: Dict[str, Any] = {"probed": True, "binary": str(installed_binary), "version": None, "guest_os": None, "account_status": None}
        import hashlib as _hl

        try:
            h = _hl.sha256()
            with open(installed_binary, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            info["binary_sha256"] = h.hexdigest()
        except OSError:
            info["binary_sha256"] = None
        for flag, key in ((["version"], "version"), (["guest-os", "--json"], "guest_os"), (["agent", "call", "status"], "account_status")):
            try:
                p = subprocess.run(
                    [str(installed_binary), *flag],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=5,
                    shell=False,
                )
                raw = (p.stdout or p.stderr or "").strip()
                if key == "version":
                    info[key] = raw
                elif raw:
                    try:
                        info[key] = json.loads(raw.splitlines()[-1])
                    except ValueError:
                        info[key] = {"raw": raw[:300]}
            except (OSError, subprocess.SubprocessError) as exc:
                info[key] = {"error": type(exc).__name__}
        self._cached_host_probe = info
        return info

    def detect(self) -> Dict[str, Any]:
        """Inspect local Claude-Cage source archive and host binary installation."""
        installed_binary: Optional[Path] = None
        for cand in self.binary_candidates:
            try:
                if cand.is_file() and not cand.is_symlink() and not _is_reparse_or_symlink(cand):
                    installed_binary, _ = _safe_resolve_path(cand)
                    break
            except OSError:
                continue

        probe = self._probe_cage_binary(installed_binary)
        source_exists = self.source_dir.is_dir()
        agent_cli_go = (self.source_dir / "internal" / "agentcli" / "cli.go").is_file()
        release_wf = (self.source_dir / ".github" / "workflows" / "release.yml").is_file()
        git_head = (self.source_dir / ".git" / "HEAD").is_file()
        root_license = (self.source_dir / "LICENSE").is_file() or CAGE_DEFAULT_BINARY_LICENSE.is_file()

        guest_os = probe.get("guest_os") if isinstance(probe.get("guest_os"), dict) else {}
        acct = probe.get("account_status") if isinstance(probe.get("account_status"), dict) else {}
        acct_err = acct.get("error") if isinstance(acct.get("error"), dict) else {}

        missing_for_real = []
        if installed_binary is None:
            missing_for_real.append("cage.exe 未安装（检查路径: ${DEVTOOLS_ROOT}\\Claude-Cage\\app\\resources\\cage.exe、${CAGE_ROOT}\\resources\\cage.exe）")
        if guest_os and guest_os.get("hostCheckPassed") is False:
            missing_for_real.append(f"宿主 Hyper-V 检查未通过: {guest_os.get('detail') or guest_os.get('workbenchSupport')}")
        if acct_err.get("code") in ("account_locked", "service_unavailable"):
            missing_for_real.append(f"Cage 本地服务/账户受阻 ({acct_err.get('code')}: {acct_err.get('message')})")
        if not git_head:
            missing_for_real.append("本地 Claude-Cage 源码快照 .git/HEAD 缺失，精确源码 commit SHA 未确认")
        if not (self.source_dir / "LICENSE").is_file():
            if CAGE_DEFAULT_BINARY_LICENSE.is_file():
                missing_for_real.append("已安装版 licenses/LICENSE 为 MIT，但本地源码副本根目录缺少 LICENSE")
            else:
                missing_for_real.append("本地缺少可核验的根 LICENSE 文件")
        if installed_binary is None or guest_os.get("hostCheckPassed") is False or acct_err.get("code") in ("account_locked", "service_unavailable"):
            if not any("Hyper-V" in m or "锁定" in m or "受阻" in m or "未安装" in m for m in missing_for_real):
                missing_for_real.append("Windows 宿主尚未完成 Cage 账户解锁、节点与 VM 独立验收")

        return {
            "backend_id": "claude_cage",
            "status": "BLOCKED" if missing_for_real else "READY",
            "real_execution": "BLOCKED",
            "mock_contract_runner": "AVAILABLE (core.v27_cage.LocalMockCage)",
            "fallback_browser_backend": "local_chromium (Microsoft Edge)",
            "provenance": {
                "repository_url": "https://github.com/Lee-xeo/Claude-Cage",
                "go_module": "github.com/sylvinus/agent-vm",
                "docs_url": "https://claude-cage.com/docs/agent/",
                "documented_version": "v0.1.8-rc (installed stable v0.1.7)" if probe.get("version") else "v0.1.8-rc (stable v0.1.7)",
                "installed_version": probe.get("version"),
                "binary_sha256": probe.get("binary_sha256"),
                "commit_sha": None,
                "commit_sha_status": "UNCONFIRMED (local .git/HEAD missing in extracted archive)",
                "license_status": "MIT_VERIFIED_IN_APP (${DEVTOOLS_ROOT}\\Claude-Cage\\app\\resources\\licenses\\LICENSE)" if CAGE_DEFAULT_BINARY_LICENSE.is_file() else "UNCONFIRMED_ROOT_LICENSE",
                "source_tree_present": source_exists,
                "agent_cli_source_verified": agent_cli_go,
                "release_workflow_verified": release_wf,
                "host_guest_os_check": guest_os or None,
                "account_status": acct or None,
            },
            "public_interface": {
                "cli_entrypoint": "cage.exe agent <command>",
                "protocol_version": 1,
                "commands": [
                    "capabilities",
                    "doctor",
                    "init",
                    "service.start",
                    "host.inspect",
                    "call <NAME> [--input FILE|-] [--wait DURATION]",
                    "request <METHOD> /api/<PATH>",
                    "socket /api/<PATH>",
                    "routes",
                    "job <ID> [--wait DURATION]",
                    "diagnostics --output <PATH>",
                ],
                "exit_codes": {
                    "0": "completed_or_accepted",
                    "1": "operation_failed",
                    "2": "invalid_input",
                    "3": "user_action_required_or_account_locked",
                    "4": "wait_timeout",
                },
            },
            "installed_binary": str(installed_binary) if installed_binary else None,
            "missing_requirements": missing_for_real,
        }

    def capabilities(self) -> Dict[str, Any]:
        det = self.detect()
        return {
            "detection": det,
            "v27_policy_capabilities": {k: list(v) for k, v in V27_CAGE_CAPABILITIES.items()},
            "supported_operations": [
                "detect",
                "capabilities",
                "create_workspace",
                "start_workspace",
                "get_workspace_status",
                "stop_workspace",
                "cleanup_workspace",
            ],
        }

    def create_workspace(self, token: str, project_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, project_id, write=True)
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_CAGE_WORKSPACE")
        name = _validate_profile_name(data.get("name", "Cage Workspace"))
        backend_mode = data.get("backend_mode", "mock_cage")
        if backend_mode not in ("mock_cage", "real_cage"):
            raise APIError(400, "INVALID_CAGE_BACKEND_MODE")

        cage_ws_id = "cws_" + uuid4().hex[:20]
        ws_root = data.get("workspace_root") or f"/cage/{project_id}/{cage_ws_id}"
        write_paths = tuple(data.get("allowed_write_paths") or ("output", "work"))
        env_allow = tuple(data.get("env_allowlist") or ("LANG", "TZ"))

        try:
            policy = IsolationPolicy(
                workspace_root=ws_root,
                allowed_write_paths=write_paths,
                env_allowlist=env_allow,
                network_policy="deny",
                cpu_seconds=float(data.get("cpu_seconds", 60.0)),
                memory_mb=int(data.get("memory_mb", 512)),
                wall_seconds=float(data.get("wall_seconds", 300.0)),
                cleanup=True,
            )
            norm = validate_policy(policy)
        except CagePolicyError as exc:
            raise APIError(400, f"CAGE_POLICY_{exc.code}") from exc

        det = self.detect()
        is_blocked = backend_mode == "real_cage" and det["real_execution"] == "BLOCKED"
        initial_status = "blocked" if is_blocked else "created"
        blocker = "; ".join(det["missing_requirements"]) if is_blocked else None
        now = self.gw.clock()

        if backend_mode == "mock_cage":
            self._mock_runners[cage_ws_id] = LocalMockCage(policy)

        with self.gw.transaction() as conn:
            conn.execute(
                """INSERT INTO v40_cage_workspaces(
                    cage_workspace_id, project_id, name, workspace_root, backend_mode,
                    status, policy_digest, policy_json, last_result_json, blocker_reason,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cage_ws_id,
                    project_id,
                    name,
                    norm["workspace_root"],
                    backend_mode,
                    initial_status,
                    norm["policy_digest"],
                    json_text(
                        {
                            "workspace_root": norm["workspace_root"],
                            "allowed_write_paths": list(norm["allowed_write_paths"]),
                            "env_allowlist": list(norm["env_allowlist"]),
                            "network_policy": norm["network_policy"],
                            "cpu_seconds": norm["cpu_seconds"],
                            "memory_mb": norm["memory_mb"],
                            "wall_seconds": norm["wall_seconds"],
                            "cleanup": norm["cleanup"],
                        }
                    ),
                    None,
                    blocker,
                    now,
                    now,
                ),
            )
            self.gw._event(
                conn,
                "v40.cage_workspace_created",
                project=project_id,
                subject_id=subject["subject_id"],
                payload={"cage_workspace_id": cage_ws_id, "backend_mode": backend_mode, "status": initial_status},
            )
            return self._row_to_dict(
                conn.execute("SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?", (cage_ws_id,)).fetchone()
            )

    def start_workspace(self, token: str, cage_workspace_id: str, *, simulate: str = "success") -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        blocked_exc = None
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?",
                (cage_workspace_id,),
            ).fetchone()
            if row is None:
                raise APIError(404, "CAGE_WORKSPACE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)

            if row["backend_mode"] == "real_cage":
                det = self.detect()
                reason = "; ".join(det["missing_requirements"])
                conn.execute(
                    "UPDATE v40_cage_workspaces SET status='blocked', blocker_reason=?, updated_at=? WHERE cage_workspace_id=?",
                    (reason, self.gw.clock(), cage_workspace_id),
                )
                self.gw._event(
                    conn,
                    "v40.cage_start_blocked",
                    project=row["project_id"],
                    subject_id=subject["subject_id"],
                    payload={"cage_workspace_id": cage_workspace_id, "reason": "CAGE_BACKEND_BLOCKED"},
                )
                blocked_exc = APIError(409, "CAGE_BACKEND_BLOCKED")
            else:
                p_data = json.loads(row["policy_json"])
                policy = IsolationPolicy(
                    workspace_root=p_data["workspace_root"],
                    allowed_write_paths=tuple(p_data["allowed_write_paths"]),
                    env_allowlist=tuple(p_data["env_allowlist"]),
                    network_policy=p_data["network_policy"],
                    cpu_seconds=float(p_data["cpu_seconds"]),
                    memory_mb=int(p_data["memory_mb"]),
                    wall_seconds=float(p_data["wall_seconds"]),
                    cleanup=bool(p_data["cleanup"]),
                )
                runner = self._mock_runners.get(cage_workspace_id) or LocalMockCage(policy)
                self._mock_runners[cage_workspace_id] = runner
                write_target = p_data["allowed_write_paths"][0] if p_data["allowed_write_paths"] else None
                req = CageRequest(
                    task_id=cage_workspace_id,
                    workspace_root=p_data["workspace_root"],
                    command=("mock-task", "--synthetic-task", "--no-network"),
                    write_paths=(write_target,) if isinstance(write_target, str) else (),
                    simulate=simulate if simulate in ("success", "timeout", "failure") else "success",
                )
                res = runner.run(req).to_dict()
                new_status = "running" if res["status"] in ("success", "succeeded") else "stopped"
                now = self.gw.clock()
                conn.execute(
                    "UPDATE v40_cage_workspaces SET status=?, last_result_json=?, updated_at=? WHERE cage_workspace_id=?",
                    (new_status, json_text(res), now, cage_workspace_id),
                )
                result_dict = self._row_to_dict(
                    conn.execute("SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?", (cage_workspace_id,)).fetchone()
                )
        if blocked_exc is not None:
            raise blocked_exc
        return result_dict

    def get_workspace_status(self, token: str, cage_workspace_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?",
                (cage_workspace_id,),
            ).fetchone()
            if row is None:
                raise APIError(404, "CAGE_WORKSPACE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=False)
            return self._row_to_dict(row)

    def list_workspaces(self, token: str, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            if project_id:
                self.gw._require_project_access(subject, project_id, write=False)
                rows = conn.execute(
                    "SELECT * FROM v40_cage_workspaces WHERE project_id=? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                grants = subject["project_grants"]
                if not grants:
                    return []
                ph = ",".join("?" for _ in grants)
                rows = conn.execute(
                    f"SELECT * FROM v40_cage_workspaces WHERE project_id IN ({ph}) ORDER BY created_at DESC",
                    tuple(grants),
                ).fetchall()
            return [self._row_to_dict(r) for r in rows]

    def stop_workspace(self, token: str, cage_workspace_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?",
                (cage_workspace_id,),
            ).fetchone()
            if row is None:
                raise APIError(404, "CAGE_WORKSPACE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)
            conn.execute(
                "UPDATE v40_cage_workspaces SET status='stopped', updated_at=? WHERE cage_workspace_id=?",
                (self.gw.clock(), cage_workspace_id),
            )
            return self._row_to_dict(
                conn.execute("SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?", (cage_workspace_id,)).fetchone()
            )

    def cleanup_workspace(self, token: str, cage_workspace_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?",
                (cage_workspace_id,),
            ).fetchone()
            if row is None:
                raise APIError(404, "CAGE_WORKSPACE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)
            self._mock_runners.pop(cage_workspace_id, None)
            conn.execute(
                "UPDATE v40_cage_workspaces SET status='cleaned', updated_at=? WHERE cage_workspace_id=?",
                (self.gw.clock(), cage_workspace_id),
            )
            return self._row_to_dict(
                conn.execute("SELECT * FROM v40_cage_workspaces WHERE cage_workspace_id=?", (cage_workspace_id,)).fetchone()
            )

    @staticmethod
    def _row_to_dict(row) -> Dict[str, Any]:
        return {
            "cage_workspace_id": row["cage_workspace_id"],
            "project_id": row["project_id"],
            "name": row["name"],
            "workspace_root": row["workspace_root"],
            "backend_mode": row["backend_mode"],
            "status": row["status"],
            "policy_digest": row["policy_digest"],
            "policy": json.loads(row["policy_json"]),
            "last_result": json.loads(row["last_result_json"]) if row["last_result_json"] else None,
            "blocker_reason": row["blocker_reason"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }


# ----------------------------------------- M2 JJH Browser Manager
class _QAHTMLInspector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.html_lang: Optional[str] = None
        self.in_title = False
        self.title_parts: List[str] = []
        self.has_viewport_meta = False
        self.viewport_content: Optional[str] = None
        self.images_total = 0
        self.images_missing_alt = 0
        self.buttons_total = 0
        self.inputs_total = 0
        self.h1_count = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        t = tag.lower()
        if t == "html" and "lang" in attr_map:
            self.html_lang = attr_map["lang"].strip()
        elif t == "title":
            self.in_title = True
        elif t == "meta" and attr_map.get("name", "").lower() == "viewport":
            self.has_viewport_meta = True
            self.viewport_content = attr_map.get("content", "")
        elif t == "img":
            self.images_total += 1
            if "alt" not in attr_map or not attr_map["alt"].strip():
                self.images_missing_alt += 1
        elif t == "button":
            self.buttons_total += 1
        elif t == "input":
            self.inputs_total += 1
        elif t == "h1":
            self.h1_count += 1

    def handle_endtag(self, tag: str):
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str):
        if self.in_title:
            self.title_parts.append(data)


class JJHBrowserManager:
    """M2: JJH Browser profile/template/session manager and localhost QA inspector."""

    def __init__(
        self,
        gw,
        *,
        profiles_root: Optional[Path] = None,
        cage_adapter: Optional[ClaudeCageAdapter] = None,
    ):
        self.gw = gw
        default_dir = (
            Path(os.environ["JJH_BROWSER_DATA_DIR"]) / "profiles"
            if (profiles_root is None and os.environ.get("JJH_BROWSER_DATA_DIR"))
            else (gw.store.root / "jjh-browser-profiles")
        )
        raw_root = Path(profiles_root or default_dir)
        runtime_root_env = os.environ.get("JJH_RUNTIME_ROOT")
        if profiles_root is None and runtime_root_env:
            try:
                validate_d_managed_path(raw_root, Path(runtime_root_env), require_drive="D:")
            except DRuntimePathError as exc:
                raise APIError(400, f"{exc.code}:{exc.path}") from exc
        raw_root.mkdir(parents=True, exist_ok=True)
        if _is_reparse_or_symlink(raw_root):
            raise APIError(400, "PROFILE_SYMLINK_OR_JUNCTION_FORBIDDEN")
        self.profiles_root, _ = _safe_resolve_path(raw_root)
        self.cage = cage_adapter or ClaudeCageAdapter(gw)
        self._processes: Dict[str, subprocess.Popen] = {}
        self._profile_proxies: Dict[str, str] = {}

    def _cache_dir_for_profile(self, profile_id: str, browser_type: str, folder: Path) -> Path:
        env_key = "JJH_EDGE_CACHE_DIR" if browser_type == "edge" else "JJH_CHROME_CACHE_DIR"
        env_cache = os.environ.get(env_key)
        runtime_root_env = os.environ.get("JJH_RUNTIME_ROOT")
        if env_cache and runtime_root_env:
            cand = Path(env_cache) / profile_id
            validate_d_managed_path(cand, Path(runtime_root_env), require_drive="D:")
            return cand
        return folder / BROWSERS[browser_type][2] / "Cache"

    def _ensure_safe_profile_dir(
        self,
        profile_id: str,
        browser_type: str,
        *,
        env_override: Optional[Dict[str, str]] = None,
    ) -> Tuple[Path, Path]:
        if UUID(profile_id).hex != profile_id:
            raise APIError(400, "INVALID_PROFILE_ID")
        if _is_reparse_or_symlink(self.profiles_root):
            raise APIError(400, "PROFILE_SYMLINK_OR_JUNCTION_FORBIDDEN")
        folder_raw = self.profiles_root / profile_id
        engine_folder = BROWSERS[browser_type][2]
        engine_dir_raw = folder_raw / engine_folder
        data_dir_raw = engine_dir_raw / "User Data"
        for cand in (folder_raw, engine_dir_raw, data_dir_raw):
            if _is_reparse_or_symlink(cand):
                raise APIError(400, "PROFILE_SYMLINK_OR_JUNCTION_FORBIDDEN")
        folder, _ = _safe_resolve_path(folder_raw)
        if self.profiles_root not in folder.parents:
            raise APIError(400, "PROFILE_PATH_ESCAPE")
        data_dir, _ = _safe_resolve_path(data_dir_raw)
        if folder not in data_dir.parents:
            raise APIError(400, "PROFILE_PATH_ESCAPE")
        for personal in _default_personal_browser_dirs(env_override=env_override):
            if _paths_overlap(data_dir, personal) or _paths_overlap(folder, personal):
                raise APIError(400, "DEFAULT_USER_BROWSER_DIR_FORBIDDEN")
        return folder, data_dir

    def _write_profile_json(self, folder: Path, payload: Dict[str, Any]) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        pending = folder / "profile.tmp"
        pending.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.replace(folder / "profile.json")

    def inspect_profile_health(self, profile_id: str) -> Dict[str, Any]:
        folder = self.profiles_root / profile_id
        pfile = folder / "profile.json"
        if _is_reparse_or_symlink(folder) or _is_reparse_or_symlink(pfile):
            return {"ok": False, "reason": "PROFILE_SYMLINK_OR_JUNCTION_FORBIDDEN"}
        if not folder.is_dir():
            return {"ok": False, "reason": "PROFILE_FOLDER_MISSING"}
        if not pfile.is_file():
            return {"ok": False, "reason": "PROFILE_JSON_MISSING"}
        try:
            data = json.loads(pfile.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("name"), str) or not data["name"].strip():
                return {"ok": False, "reason": "PROFILE_JSON_SCHEMA_INVALID"}
            return {"ok": True, "reason": "ok", "disk_metadata": data}
        except (OSError, ValueError) as exc:
            return {"ok": False, "reason": f"PROFILE_JSON_CORRUPTED:{type(exc).__name__}"}

    def create_profile(self, token: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_PROFILE")
        project_id = str(data.get("project_id") or "demo").strip()
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, project_id, write=True)

        name = _validate_profile_name(data.get("name"))
        purpose = str(data.get("purpose") or "").strip()[:200]
        group_name = str(data.get("group_name") or "default").strip()[:40] or "default"
        tags = _validate_tags(data.get("tags"))
        browser_type = str(data.get("browser_type") or "edge").lower().strip()
        if browser_type not in BROWSERS:
            raise APIError(400, "INVALID_BROWSER_TYPE")
        backend_mode = str(data.get("backend_mode") or "local_chromium").lower().strip()
        if backend_mode not in ("local_chromium", "claude_cage"):
            raise APIError(400, "INVALID_BACKEND_MODE")
        homepage_url = _validate_safe_url(data.get("homepage_url"), allow_empty=True)
        bookmarks = _validate_bookmarks(data.get("bookmarks"), forbid_auth_params=True)
        notes, _ = sanitize_text(str(data.get("notes") or "")[:500])

        profile_id = uuid4().hex
        folder, data_dir = self._ensure_safe_profile_dir(profile_id, browser_type)
        data_dir.mkdir(parents=True, exist_ok=True)
        self._write_profile_json(
            folder,
            {
                "name": name,
                "profile_id": profile_id,
                "project_id": project_id,
                "browser_type": browser_type,
                "backend_mode": backend_mode,
                "group_name": group_name,
                "tags": tags,
                "homepage_url": homepage_url,
                "bookmarks": bookmarks,
            },
        )

        browsers_info = detect_installed_browsers()
        pol_override = int(bool(browsers_info[browser_type]["policy_override_detected"]))
        cache_dir = self._cache_dir_for_profile(profile_id, browser_type, folder)
        cache_dir.mkdir(parents=True, exist_ok=True)
        now = self.gw.clock()

        with self.gw.transaction() as conn:
            conn.execute(
                """INSERT INTO v40_browser_profiles(
                    profile_id, project_id, name, purpose, group_name, tags_json,
                    browser_type, backend_mode, homepage_url, bookmarks_json, notes,
                    data_dir, cache_dir, effective_data_dir, effective_dir_verified,
                    archived, runtime_status, last_pid, last_error,
                    policy_override_detected, last_opened_at, last_closed_at,
                    created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    profile_id,
                    project_id,
                    name,
                    purpose,
                    group_name,
                    json_text(tags),
                    browser_type,
                    backend_mode,
                    homepage_url,
                    json_text(bookmarks),
                    notes,
                    str(data_dir),
                    str(cache_dir),
                    None,
                    0,
                    0,
                    "closed",
                    None,
                    None,
                    pol_override,
                    None,
                    None,
                    now,
                    now,
                ),
            )
            self.gw._event(
                conn,
                "v40.browser_profile_created",
                project=project_id,
                subject_id=subject["subject_id"],
                payload={"profile_id": profile_id, "name": name, "browser_type": browser_type, "backend_mode": backend_mode},
            )
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            return self._profile_view(conn, row)

    def update_profile(self, token: str, profile_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_PROFILE")
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)

            name = _validate_profile_name(data["name"]) if "name" in data else row["name"]
            purpose = str(data["purpose"]).strip()[:200] if "purpose" in data else row["purpose"]
            group_name = (str(data["group_name"]).strip()[:40] or "default") if "group_name" in data else row["group_name"]
            tags = _validate_tags(data["tags"]) if "tags" in data else json.loads(row["tags_json"])
            homepage_url = _validate_safe_url(data["homepage_url"], allow_empty=True) if "homepage_url" in data else row["homepage_url"]
            bookmarks = _validate_bookmarks(data["bookmarks"], forbid_auth_params=True) if "bookmarks" in data else json.loads(row["bookmarks_json"])
            notes = sanitize_text(str(data["notes"])[:500])[0] if "notes" in data else row["notes"]
            archived = int(bool(data["archived"])) if "archived" in data else row["archived"]
            backend_mode = str(data["backend_mode"]).lower().strip() if "backend_mode" in data else row["backend_mode"]
            if backend_mode not in ("local_chromium", "claude_cage"):
                raise APIError(400, "INVALID_BACKEND_MODE")

            folder, _ = self._ensure_safe_profile_dir(profile_id, row["browser_type"])
            self._write_profile_json(
                folder,
                {
                    "name": name,
                    "profile_id": profile_id,
                    "project_id": row["project_id"],
                    "browser_type": row["browser_type"],
                    "backend_mode": backend_mode,
                    "group_name": group_name,
                    "tags": tags,
                    "homepage_url": homepage_url,
                    "bookmarks": bookmarks,
                },
            )
            now = self.gw.clock()
            conn.execute(
                """UPDATE v40_browser_profiles SET
                    name=?, purpose=?, group_name=?, tags_json=?, backend_mode=?,
                    homepage_url=?, bookmarks_json=?, notes=?, archived=?, updated_at=?
                   WHERE profile_id=?""",
                (
                    name,
                    purpose,
                    group_name,
                    json_text(tags),
                    backend_mode,
                    homepage_url,
                    json_text(bookmarks),
                    notes,
                    archived,
                    now,
                    profile_id,
                ),
            )
            self.gw._event(
                conn,
                "v40.browser_profile_updated",
                project=row["project_id"],
                subject_id=subject["subject_id"],
                payload={"profile_id": profile_id, "archived": bool(archived)},
            )
            updated = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            return self._profile_view(conn, updated)

    def get_profile(self, token: str, profile_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=False)
            return self._profile_view(conn, row)

    def list_profiles(
        self,
        token: str,
        *,
        project_id: Optional[str] = None,
        group_name: Optional[str] = None,
        tag: Optional[str] = None,
        include_archived: bool = False,
        q: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            if project_id:
                self.gw._require_project_access(subject, project_id, write=False)
                projects = [project_id]
            else:
                projects = list(subject["project_grants"])
            if not projects:
                return []
            ph = ",".join("?" for _ in projects)
            sql = f"SELECT * FROM v40_browser_profiles WHERE project_id IN ({ph})"
            args: List[Any] = list(projects)
            if not include_archived:
                sql += " AND archived=0"
            if group_name:
                sql += " AND group_name=?"
                args.append(group_name)
            sql += " ORDER BY archived ASC, LOWER(name) ASC, profile_id ASC"
            rows = conn.execute(sql, args).fetchall()
            has_active = any(r["runtime_status"] in ("running", "starting") for r in rows)
            procs_snap = _query_windows_browser_processes() if has_active else None
            items = [self._profile_view(conn, r, procs_snapshot=procs_snap) for r in rows]
            if tag:
                items = [i for i in items if tag in i["tags"]]
            if q:
                needle = q.lower().strip()
                items = [
                    i
                    for i in items
                    if needle in i["name"].lower()
                    or needle in i["purpose"].lower()
                    or needle in i["group_name"].lower()
                    or needle in i["browser_type"].lower()
                    or any(needle in t.lower() for t in i["tags"])
                ]
            return items

    def launch_profile(
        self,
        token: str,
        profile_id: str,
        *,
        url: Optional[str] = None,
        headless: bool = False,
        executable_override: Optional[str] = None,
        enable_devtools: bool = False,
        allow_already_running_focus: bool = False,
        proxy_server: Optional[str] = None,
        require_proxy: bool = False,
        proxy_guard_fn: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Launch isolated browser process for ``profile_id`` using parameter arrays."""
        subject = self.gw.authenticate(token)
        canonical_proxy: Optional[str] = None
        if require_proxy or proxy_server is not None:
            from .dual_track import format_proxy_address, parse_proxy_address

            raw_proxy = str(proxy_server or "").strip()
            if not raw_proxy:
                raise APIError(403, "DIRECT_CONNECT_BLOCKED", detail="浏览器启动缺少独立代理绑定，已拒绝裸连直出。")
            try:
                p_scheme, p_host, p_port = parse_proxy_address(raw_proxy)
                canonical_proxy = format_proxy_address(p_scheme, p_host, p_port)
            except APIError:
                canonical_proxy = ""
            if not canonical_proxy:
                raise APIError(403, "DIRECT_CONNECT_BLOCKED", detail="代理地址格式无效，已拒绝裸连直出。")
            if proxy_guard_fn is not None:
                guard_ok, guard_code = proxy_guard_fn()
                if not guard_ok:
                    raise APIError(
                        403,
                        str(guard_code or "DIRECT_CONNECT_BLOCKED"),
                        detail="代理守卫检查未通过，已阻断浏览器启动。",
                    )

        deferred_error: Optional[APIError] = None
        result_view: Optional[Dict[str, Any]] = None
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)
            if row["archived"]:
                raise APIError(409, "PROFILE_ARCHIVED")

            # Refresh live process status using both tracked Popen and OS --user-data-dir scan
            procs_snap = _query_windows_browser_processes((row["browser_type"],))
            current_view = self._profile_view(conn, row, procs_snapshot=procs_snap)
            if current_view["runtime_status"] == "running":
                _mp, matched_pids = _match_profile_processes(
                    procs_snap, row["data_dir"], browser_type=row["browser_type"]
                )
                if not matched_pids and current_view.get("last_pid"):
                    matched_pids = [int(current_view["last_pid"])]
                if require_proxy or canonical_proxy:
                    bound_proxy = self._profile_proxies.get(profile_id, "")
                    os_proxy_ok = _verify_running_process_proxy(procs_snap, matched_pids, canonical_proxy or "")
                    # Strictly require live OS command-line confirmation — NEVER trust in-memory cache when OS cannot verify!
                    if os_proxy_ok is not True:
                        raise APIError(
                            409,
                            "DIRECT_CONNECT_BLOCKED",
                            detail="无法从操作系统进程命令行确认运行中浏览器的独立代理绑定，已 fail-closed 拒绝复用。",
                        )
                    if bound_proxy and bound_proxy.lower() != (canonical_proxy or "").lower():
                        raise APIError(
                            409,
                            "DIRECT_CONNECT_BLOCKED",
                            detail="运行中的浏览器实例绑定代理与当前账号不一致，拒绝复用以防串号。",
                        )
                    if proxy_guard_fn is not None:
                        guard_ok, guard_code = proxy_guard_fn()
                        if not guard_ok:
                            raise APIError(
                                403,
                                str(guard_code or "DIRECT_CONNECT_BLOCKED"),
                                detail="运行中实例的代理健康复核未通过，拒绝复用。",
                            )
                    if canonical_proxy:
                        self._profile_proxies[profile_id] = canonical_proxy
                focus_res = _focus_windows_for_pids(
                    matched_pids,
                    wait_seconds=3.5 if allow_already_running_focus else 0.0,
                )
                if allow_already_running_focus:
                    return {
                        **current_view,
                        "already_running": True,
                        "focused": focus_res["focused"],
                        "window_count": focus_res["hwnd_count"],
                        "proxy_bound": bool(canonical_proxy),
                    }
                focus_hint = (
                    "已前置对应桌面窗口"
                    if focus_res["focused"]
                    else ("已打开桌面窗口" if focus_res["hwnd_count"] else "后台/无头进程运行中")
                )
                raise APIError(
                    409,
                    "PROFILE_ALREADY_RUNNING",
                    detail=f"配置已在运行中 (PID={current_view.get('last_pid') or '-'} · {focus_hint})",
                )

            # Check disk profile.json health before launching
            health = self.inspect_profile_health(profile_id)
            if not health["ok"]:
                conn.execute(
                    "UPDATE v40_browser_profiles SET runtime_status='failed', last_error=?, updated_at=? WHERE profile_id=?",
                    (health["reason"], self.gw.clock(), profile_id),
                )
                deferred_error = APIError(409, health["reason"], detail=f"磁盘配置异常：{health['reason']}，修复后可重试打开。")
            elif row["backend_mode"] == "claude_cage":
                det = self.cage.detect()
                if det["real_execution"] == "BLOCKED":
                    err_msg = "CAGE_BACKEND_BLOCKED: " + "; ".join(det["missing_requirements"])
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='blocked', last_error=?, updated_at=? WHERE profile_id=?",
                        (err_msg[:300], self.gw.clock(), profile_id),
                    )
                    self.gw._event(
                        conn,
                        "v40.browser_launch_blocked_cage",
                        project=row["project_id"],
                        subject_id=subject["subject_id"],
                        payload={"profile_id": profile_id, "reason": "CAGE_BACKEND_BLOCKED"},
                    )
                    deferred_error = APIError(409, "CAGE_BACKEND_BLOCKED", detail=err_msg[:300])

            if deferred_error is None:
                browsers = detect_installed_browsers()
                b_info = browsers.get(row["browser_type"]) or {}
                exe_path = executable_override or b_info.get("executable_path")
                if not exe_path or not Path(exe_path).is_file():
                    err_txt = f"BROWSER_NOT_INSTALLED: {row['browser_type']} executable missing ({exe_path or 'not found'})"
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='failed', last_error=?, updated_at=? WHERE profile_id=?",
                        (err_txt[:300], self.gw.clock(), profile_id),
                    )
                    deferred_error = APIError(409, "BROWSER_NOT_INSTALLED", detail=err_txt[:300])
                elif b_info.get("policy_override_detected"):
                    pol_detail = "POLICY_USERDATADIR_OVERRIDE:" + str(b_info.get("policy_override_detail"))
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='blocked', policy_override_detected=1, last_error=?, updated_at=? WHERE profile_id=?",
                        (pol_detail, self.gw.clock(), profile_id),
                    )
                    deferred_error = APIError(409, "BROWSER_POLICY_OVERRIDE_DETECTED", detail=pol_detail[:300])

            if deferred_error is None:
                folder, data_dir = self._ensure_safe_profile_dir(profile_id, row["browser_type"])
                cache_dir = Path(row["cache_dir"]) if ("cache_dir" in row.keys() and row["cache_dir"]) else self._cache_dir_for_profile(profile_id, row["browser_type"], folder)
                runtime_root_env = os.environ.get("JJH_RUNTIME_ROOT")
                if runtime_root_env and str(data_dir).lower().startswith("d:"):
                    validate_d_managed_path(data_dir, Path(runtime_root_env), require_drive="D:")
                    validate_d_managed_path(cache_dir, Path(runtime_root_env), require_drive="D:")
                data_dir.mkdir(parents=True, exist_ok=True)
                cache_dir.mkdir(parents=True, exist_ok=True)
                target_url = _validate_safe_url(url or row["homepage_url"], allow_empty=True)

                cmd = [
                    str(exe_path),
                    f"--user-data-dir={data_dir}",
                    f"--disk-cache-dir={cache_dir}",
                    "--new-window",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-sync",
                    "--disable-default-apps",
                    "--disable-features=msEdgeFRE,msEdgeFreLaunch,msEdgeFirstRun",
                ]
                if canonical_proxy:
                    cmd.extend([
                        f"--proxy-server={canonical_proxy}",
                        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
                    ])
                if enable_devtools:
                    cmd.extend(["--remote-debugging-port=0"])
                if headless:
                    cmd.extend(["--headless=new", "--disable-gpu", "--disable-background-networking"])
                    if not canonical_proxy and not require_proxy:
                        cmd.append("--no-proxy-server")
                cmd.append(target_url)

                now = self.gw.clock()
                conn.execute(
                    "UPDATE v40_browser_profiles SET runtime_status='starting', last_error=NULL, updated_at=? WHERE profile_id=?",
                    (now, profile_id),
                )
                stderr_log = folder / "last_launch.stderr.log"
                if enable_devtools:
                    with suppress(OSError):
                        (data_dir / "DevToolsActivePort").unlink()
                err_fh = None
                try:
                    err_fh = stderr_log.open("wb")
                    proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=err_fh,
                        shell=False,
                    )
                    err_fh.close()
                    err_fh = None
                except OSError as exc:
                    if err_fh is not None:
                        with suppress(OSError):
                            err_fh.close()
                    err_detail = f"SPAWN_FAILED:{type(exc).__name__}"
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='failed', last_error=?, updated_at=? WHERE profile_id=?",
                        (err_detail, now, profile_id),
                    )
                    deferred_error = APIError(502, "BROWSER_SPAWN_FAILED", detail=err_detail)
                else:
                    time.sleep(0.25)
                    early_rc = proc.poll()
                    alive_pid: Optional[int] = proc.pid
                    if early_rc is not None:
                        # Handle Windows Singleton handoff ONLY if matching process is truly live AND proxy-verified!
                        procs_check = _query_windows_browser_processes((row["browser_type"],))
                        main_os_pid, matched = _match_profile_processes(
                            procs_check, str(data_dir), browser_type=row["browser_type"]
                        )
                        if matched and early_rc == 0:
                            if require_proxy or canonical_proxy:
                                os_ok = _verify_running_process_proxy(procs_check, matched, canonical_proxy or "")
                                guard_ok = True
                                guard_code = "DIRECT_CONNECT_BLOCKED"
                                if proxy_guard_fn is not None:
                                    guard_ok, guard_code = proxy_guard_fn()
                                if not guard_ok:
                                    deferred_error = APIError(
                                        403,
                                        str(guard_code or "DIRECT_CONNECT_BLOCKED"),
                                        detail="单实例交接前代理健康复核未通过，已阻断裸连。",
                                    )
                                elif os_ok is not True:
                                    deferred_error = APIError(
                                        409,
                                        "DIRECT_CONNECT_BLOCKED",
                                        detail="无法从操作系统进程命令行确认单实例交接目标的独立代理绑定，已 fail-closed 阻断裸连。",
                                    )
                                else:
                                    alive_pid = main_os_pid or matched[0]
                            else:
                                alive_pid = main_os_pid or matched[0]
                        else:
                            edge_tail = ""
                            with suppress(OSError):
                                edge_tail = stderr_log.read_text(encoding="utf-8", errors="replace")[-300:]
                            clean_err, _ = sanitize_text(
                                f"BROWSER_EXITED_IMMEDIATELY:exit={early_rc}; {edge_tail}".replace("\r", " ").replace("\n", " ")
                            )
                            clean_err = clean_err[:300]
                            conn.execute(
                                "UPDATE v40_browser_profiles SET runtime_status='failed', last_pid=NULL, last_error=?, updated_at=? WHERE profile_id=?",
                                (clean_err, now, profile_id),
                            )
                            deferred_error = APIError(502, "BROWSER_SPAWN_FAILED", detail=clean_err)

                    if deferred_error is None:
                        if early_rc is None:
                            self._processes[profile_id] = proc
                        if canonical_proxy:
                            self._profile_proxies[profile_id] = canonical_proxy
                        else:
                            self._profile_proxies.pop(profile_id, None)
                        conn.execute(
                            """UPDATE v40_browser_profiles SET
                                runtime_status='running', last_pid=?, last_error=NULL,
                                effective_data_dir=?, last_opened_at=?, updated_at=?
                               WHERE profile_id=?""",
                            (alive_pid, str(data_dir), now, now, profile_id),
                        )
                        self.gw._event(
                            conn,
                            "v40.browser_profile_launched",
                            project=row["project_id"],
                            subject_id=subject["subject_id"],
                            payload={
                                "profile_id": profile_id,
                                "browser_type": row["browser_type"],
                                "pid": alive_pid,
                                "headless": headless,
                                "devtools": bool(enable_devtools),
                                "proxy_bound": bool(canonical_proxy),
                            },
                        )
                        updated = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
                        result_view = self._profile_view(conn, updated)
        if deferred_error is not None:
            raise deferred_error
        return result_view

    def focus_profile(
        self,
        token: str,
        profile_id: str,
        *,
        proxy_server: Optional[str] = None,
        require_proxy: bool = False,
        proxy_guard_fn: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Focus the active desktop window for a running profile or return an honest 409/403 state."""
        subject = self.gw.authenticate(token)
        canonical_proxy: Optional[str] = None
        if require_proxy or proxy_server is not None:
            from .dual_track import format_proxy_address, parse_proxy_address

            raw_proxy = str(proxy_server or "").strip()
            if not raw_proxy:
                raise APIError(403, "DIRECT_CONNECT_BLOCKED", detail="浏览器焦点复用缺少独立代理绑定，已拒绝。")
            try:
                p_scheme, p_host, p_port = parse_proxy_address(raw_proxy)
                canonical_proxy = format_proxy_address(p_scheme, p_host, p_port)
            except APIError:
                canonical_proxy = ""
            if not canonical_proxy:
                raise APIError(403, "DIRECT_CONNECT_BLOCKED", detail="代理地址格式无效，已拒绝复用。")
            if proxy_guard_fn is not None:
                guard_ok, guard_code = proxy_guard_fn()
                if not guard_ok:
                    raise APIError(403, str(guard_code or "DIRECT_CONNECT_BLOCKED"), detail="代理守卫未通过，拒绝复用。")
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=False)
            procs_snap = _query_windows_browser_processes((row["browser_type"],))
            view = self._profile_view(conn, row, procs_snapshot=procs_snap)
            if view["runtime_status"] != "running":
                raise APIError(409, "PROFILE_NOT_RUNNING", detail="配置当前未在运行，请先打开配置。")
            _mp, matched_pids = _match_profile_processes(
                procs_snap, row["data_dir"], browser_type=row["browser_type"]
            )
            if not matched_pids and view.get("last_pid"):
                matched_pids = [int(view["last_pid"])]
            if require_proxy or canonical_proxy:
                os_ok = _verify_running_process_proxy(procs_snap, matched_pids, canonical_proxy or "")
                # Fail-closed whenever live OS cmdline cannot confirm exact --proxy-server binding!
                if os_ok is not True:
                    raise APIError(
                        409,
                        "DIRECT_CONNECT_BLOCKED",
                        detail="无法从操作系统进程命令行确认运行中浏览器的独立代理绑定，已 fail-closed 拒绝复用。",
                    )
            focus_res = _focus_windows_for_pids(matched_pids, wait_seconds=3.5)
            return {
                "ok": True,
                "already_running": True,
                "focused": focus_res["focused"],
                "window_count": focus_res["hwnd_count"],
                "profile": view,
                "message": (
                    f"配置「{view['name']}」已运行 (PID={view.get('last_pid') or '-'})，已尝试前置对应窗口。"
                    if focus_res["hwnd_count"]
                    else f"配置「{view['name']}」正在运行 (PID={view.get('last_pid') or '-'})，未检测到桌面可见窗口。"
                ),
            }

    def close_profile(self, token: str, profile_id: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            if row is None:
                raise APIError(404, "PROFILE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)

            proc = self._processes.pop(profile_id, None)
            self._profile_proxies.pop(profile_id, None)
            close_diag = _close_windows_and_pids_for_profile(
                row["browser_type"],
                row["data_dir"],
                proc=proc,
                fallback_pid=row["last_pid"],
            )
            now = self.gw.clock()
            conn.execute(
                """UPDATE v40_browser_profiles SET
                    runtime_status='closed', last_pid=NULL, last_closed_at=?, updated_at=?
                   WHERE profile_id=?""",
                (now, now, profile_id),
            )
            self.gw._event(
                conn,
                "v40.browser_profile_closed",
                project=row["project_id"],
                subject_id=subject["subject_id"],
                payload={"profile_id": profile_id, **close_diag},
            )
            updated = conn.execute("SELECT * FROM v40_browser_profiles WHERE profile_id=?", (profile_id,)).fetchone()
            return self._profile_view(conn, updated)

    def _reconcile_dead_profile_row(
        self,
        conn,
        row,
        *,
        proc: Optional[subprocess.Popen],
        now: float,
    ) -> Tuple[str, Optional[str], bool]:
        """Reconcile a dead profile process into ``failed`` (crash) or ``closed``."""
        prof_id = row["profile_id"]
        self._processes.pop(prof_id, None)
        self._profile_proxies.pop(prof_id, None)
        exit_rc = proc.poll() if proc is not None else None
        if exit_rc is not None and exit_rc != 0:
            err_msg, _ = sanitize_text(f"BROWSER_PROCESS_EXITED_ABNORMALLY:exit={exit_rc}")
            err_msg = err_msg[:300]
            conn.execute(
                """UPDATE v40_browser_profiles SET
                    runtime_status='failed', last_pid=NULL, last_error=?, last_closed_at=?, updated_at=?
                   WHERE profile_id=?""",
                (err_msg, now, now, prof_id),
            )
            self.gw._event(
                conn,
                "v40.browser_profile_exited_abnormally",
                project=row["project_id"],
                subject_id="system:recovery",
                payload={"profile_id": prof_id, "exit_code": exit_rc, "stale_pid": row["last_pid"]},
            )
            return "failed", err_msg, True
        conn.execute(
            "UPDATE v40_browser_profiles SET runtime_status='closed', last_pid=NULL, last_closed_at=?, updated_at=? WHERE profile_id=?",
            (now, now, prof_id),
        )
        return "closed", (row["last_error"] if "last_error" in row.keys() else None), False

    def _profile_view(
        self,
        conn,
        row,
        *,
        procs_snapshot: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        pid = row["last_pid"]
        status = row["runtime_status"]
        last_err = row["last_error"]
        proc = self._processes.get(row["profile_id"])
        data_dir_str = row["data_dir"]
        if status == "running" or procs_snapshot is not None:
            alive = False
            matched_main_pid: Optional[int] = None
            if proc is not None and proc.poll() is None:
                alive = True
                matched_main_pid = proc.pid
            if procs_snapshot is not None:
                m_pid, all_pids = _match_profile_processes(
                    procs_snapshot, data_dir_str, browser_type=row["browser_type"]
                )
                if all_pids:
                    alive = True
                    matched_main_pid = matched_main_pid or m_pid
            elif not alive and pid:
                if os.name == "nt":
                    snap = _query_windows_browser_processes((row["browser_type"],))
                    if snap is not None:
                        m_pid, all_pids = _match_profile_processes(
                            snap, data_dir_str, browser_type=row["browser_type"]
                        )
                        if all_pids:
                            alive = True
                            matched_main_pid = m_pid
                    else:
                        alive = process_alive(pid)
                else:
                    alive = process_alive(pid)
            if alive:
                status = "running"
                if matched_main_pid and matched_main_pid != pid:
                    pid = matched_main_pid
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='running', last_pid=?, updated_at=? WHERE profile_id=?",
                        (pid, self.gw.clock(), row["profile_id"]),
                    )
                elif row["runtime_status"] != "running":
                    conn.execute(
                        "UPDATE v40_browser_profiles SET runtime_status='running', last_pid=?, last_error=NULL, updated_at=? WHERE profile_id=?",
                        (pid, self.gw.clock(), row["profile_id"]),
                    )
                    last_err = None
            elif status in ("running", "starting"):
                now = self.gw.clock()
                status, last_err, _crashed = self._reconcile_dead_profile_row(
                    conn, row, proc=proc, now=now
                )
                pid = None
        health = self.inspect_profile_health(row["profile_id"])
        data_dir_path = Path(data_dir_str)
        eff_verified = (data_dir_path / "Local State").is_file() and (data_dir_path / "Default").is_dir()
        eff_dir = row["effective_data_dir"] if ("effective_data_dir" in row.keys() and row["effective_data_dir"]) else (str(data_dir_path) if eff_verified else None)
        cache_dir = row["cache_dir"] if ("cache_dir" in row.keys() and row["cache_dir"]) else None
        devtools_port_file = data_dir_path / "DevToolsActivePort"
        devtools_ready = devtools_port_file.is_file() and status == "running"
        return {
            "profile_id": row["profile_id"],
            "short_id": row["profile_id"][:8],
            "project_id": row["project_id"],
            "name": row["name"],
            "purpose": row["purpose"],
            "group_name": row["group_name"],
            "tags": json.loads(row["tags_json"]),
            "browser_type": row["browser_type"],
            "browser_display_name": BROWSERS[row["browser_type"]][0],
            "backend_mode": row["backend_mode"],
            "homepage_url": row["homepage_url"],
            "bookmarks": json.loads(row["bookmarks_json"]),
            "notes": row["notes"],
            "data_dir": data_dir_str,
            "cache_dir": cache_dir,
            "effective_data_dir": eff_dir,
            "effective_dir_verified": bool(eff_verified or (row["effective_dir_verified"] if "effective_dir_verified" in row.keys() else 0)),
            "devtools_ready": devtools_ready,
            "archived": bool(row["archived"]),
            "runtime_status": status,
            "last_pid": pid,
            "last_error": last_err,
            "policy_override_detected": bool(row["policy_override_detected"]),
            "config_health": health["reason"],
            "last_opened_at": row["last_opened_at"],
            "last_closed_at": row["last_closed_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ------------------------------------------------- Non-Sensitive Templates
    def create_template(self, token: str, data: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(data, dict):
            raise APIError(400, "INVALID_TEMPLATE")
        _check_non_sensitive_template_dict(data)
        project_id = str(data.get("project_id") or "demo").strip()
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, project_id, write=True)

        name = _validate_profile_name(data.get("name"))
        description = str(data.get("description") or "").strip()[:200]
        browser_type = str(data.get("browser_type") or "edge").lower().strip()
        if browser_type not in BROWSERS:
            raise APIError(400, "INVALID_BROWSER_TYPE")
        group_name = str(data.get("group_name") or "default").strip()[:40] or "default"
        tags = _validate_tags(data.get("tags"))
        homepage_url = _validate_safe_url(data.get("homepage_url"), allow_empty=True, forbid_auth_params=True)
        bookmarks = _validate_bookmarks(data.get("bookmarks"), forbid_auth_params=True)
        qa_viewports = data.get("qa_viewports") or [
            {"name": "desktop", "width": 1440, "height": 900},
            {"name": "mobile", "width": 390, "height": 844},
        ]

        template_id = "btpl_" + uuid4().hex[:20]
        now = self.gw.clock()
        with self.gw.transaction() as conn:
            conn.execute(
                """INSERT INTO v40_browser_templates(
                    template_id, project_id, name, description, browser_type,
                    group_name, tags_json, homepage_url, bookmarks_json,
                    qa_viewports_json, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    template_id,
                    project_id,
                    name,
                    description,
                    browser_type,
                    group_name,
                    json_text(tags),
                    homepage_url,
                    json_text(bookmarks),
                    json_text(qa_viewports),
                    now,
                ),
            )
            self.gw._event(
                conn,
                "v40.browser_template_created",
                project=project_id,
                subject_id=subject["subject_id"],
                payload={"template_id": template_id, "name": name},
            )
            row = conn.execute("SELECT * FROM v40_browser_templates WHERE template_id=?", (template_id,)).fetchone()
            return self._template_view(row)

    def list_templates(self, token: str, project_id: Optional[str] = None) -> List[Dict[str, Any]]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            if project_id:
                self.gw._require_project_access(subject, project_id, write=False)
                rows = conn.execute(
                    "SELECT * FROM v40_browser_templates WHERE project_id=? ORDER BY created_at DESC",
                    (project_id,),
                ).fetchall()
            else:
                grants = subject["project_grants"]
                if not grants:
                    return []
                ph = ",".join("?" for _ in grants)
                rows = conn.execute(
                    f"SELECT * FROM v40_browser_templates WHERE project_id IN ({ph}) ORDER BY created_at DESC",
                    tuple(grants),
                ).fetchall()
            return [self._template_view(r) for r in rows]

    def export_template_from_profile(self, token: str, profile_id: str) -> Dict[str, Any]:
        prof = self.get_profile(token, profile_id)
        clean_bookmarks = _validate_bookmarks(prof["bookmarks"], forbid_auth_params=True)
        clean_home = _validate_safe_url(prof["homepage_url"], allow_empty=True, forbid_auth_params=True)
        return {
            "schema": "jjh.browser.template.v1",
            "non_sensitive_only": True,
            "excluded_fields": ["cookies", "localStorage", "sessionStorage", "passwords", "tokens", "user_data_dir"],
            "template": {
                "project_id": prof["project_id"],
                "name": prof["name"] + " 模板",
                "description": prof["purpose"],
                "browser_type": prof["browser_type"],
                "group_name": prof["group_name"],
                "tags": prof["tags"],
                "homepage_url": clean_home,
                "bookmarks": clean_bookmarks,
                "qa_viewports": [
                    {"name": "desktop", "width": 1440, "height": 900},
                    {"name": "mobile", "width": 390, "height": 844},
                ],
            },
        }

    def create_profile_from_template(self, token: str, template_id: str, profile_name: str) -> Dict[str, Any]:
        subject = self.gw.authenticate(token)
        with self.gw.transaction() as conn:
            row = conn.execute("SELECT * FROM v40_browser_templates WHERE template_id=?", (template_id,)).fetchone()
            if row is None:
                raise APIError(404, "TEMPLATE_NOT_FOUND")
            self.gw._require_project_access(subject, row["project_id"], write=True)
            tpl = self._template_view(row)
        return self.create_profile(
            token,
            {
                "project_id": tpl["project_id"],
                "name": profile_name,
                "purpose": tpl["description"],
                "group_name": tpl["group_name"],
                "tags": tpl["tags"],
                "browser_type": tpl["browser_type"],
                "homepage_url": tpl["homepage_url"],
                "bookmarks": tpl["bookmarks"],
            },
        )

    @staticmethod
    def _template_view(row) -> Dict[str, Any]:
        return {
            "template_id": row["template_id"],
            "project_id": row["project_id"],
            "name": row["name"],
            "description": row["description"],
            "browser_type": row["browser_type"],
            "group_name": row["group_name"],
            "tags": json.loads(row["tags_json"]),
            "homepage_url": row["homepage_url"],
            "bookmarks": json.loads(row["bookmarks_json"]),
            "qa_viewports": json.loads(row["qa_viewports_json"]),
            "created_at": row["created_at"],
        }

    # --------------------------------- Authorized localhost / domain QA check
    def run_authorized_qa_check(
        self,
        token: str,
        *,
        project_id: str,
        url: str,
        allowed_domains: Sequence[str] = (),
        expected_lang: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Run a read-only responsive, locale, and accessibility QA check strictly on
        ``127.0.0.1``, ``localhost``, or explicitly authorized project domains.
        """
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, project_id, write=False)
        clean_url = _validate_safe_url(url, forbid_auth_params=True)
        parsed = urlparse(clean_url)
        host = (parsed.hostname or "").lower()
        authorized_hosts = {"127.0.0.1", "localhost"} | {d.lower().strip() for d in allowed_domains if d.strip()}
        if host not in authorized_hosts:
            raise APIError(403, "DOMAIN_NOT_AUTHORIZED_FOR_QA")

        req = Request(clean_url, headers={"Accept": "text/html,application/xhtml+xml", "User-Agent": "JJHBrowserQA/1.0"})
        try:
            with urlopen(req, timeout=5) as resp:
                status_code = resp.status
                content_type = resp.headers.get("Content-Type", "")
                csp = resp.headers.get("Content-Security-Policy", "")
                raw_html = resp.read(256 * 1024).decode("utf-8", errors="replace")
        except Exception as exc:
            raise APIError(502, f"QA_FETCH_FAILED:{type(exc).__name__}") from exc

        inspector = _QAHTMLInspector()
        inspector.feed(raw_html)
        title = "".join(inspector.title_parts).strip()
        lang_ok = True
        if expected_lang:
            lang_ok = (inspector.html_lang or "").lower().startswith(expected_lang.lower())

        checks = [
            {"name": "http_200", "ok": status_code == 200, "detail": status_code},
            {"name": "title_present", "ok": bool(title), "detail": title or "missing"},
            {"name": "viewport_meta", "ok": inspector.has_viewport_meta, "detail": inspector.viewport_content},
            {"name": "html_lang_attribute", "ok": bool(inspector.html_lang) and lang_ok, "detail": inspector.html_lang},
            {"name": "images_alt_text", "ok": inspector.images_missing_alt == 0, "detail": {"total": inspector.images_total, "missing_alt": inspector.images_missing_alt}},
            {"name": "heading_h1_present", "ok": inspector.h1_count >= 1, "detail": {"h1_count": inspector.h1_count}},
        ]
        return {
            "project_id": project_id,
            "url": clean_url,
            "host": host,
            "status_code": status_code,
            "content_type": content_type,
            "has_csp": bool(csp),
            "title": title,
            "html_lang": inspector.html_lang,
            "has_viewport_meta": inspector.has_viewport_meta,
            "accessibility": {
                "images_total": inspector.images_total,
                "images_missing_alt": inspector.images_missing_alt,
                "buttons_total": inspector.buttons_total,
                "inputs_total": inspector.inputs_total,
                "h1_count": inspector.h1_count,
            },
            "viewports_checked": [
                {"name": "desktop", "width": 1440, "height": 900, "responsive_meta": inspector.has_viewport_meta},
                {"name": "mobile", "width": 390, "height": 844, "responsive_meta": inspector.has_viewport_meta},
            ],
            "checks": checks,
            "all_passed": all(c["ok"] for c in checks),
        }

    # ------------------------- Session Isolation & Persistence Smoke Verifier
    @staticmethod
    def _verify_managed_runtime_artifacts(
        data_dir: Path,
        personal_dirs: Sequence[Path],
        *,
        require_storage_files: bool,
        desktop_mode: bool = False,
    ) -> Dict[str, Any]:
        """Confirm Chromium actually wrote state into the managed isolated ``data_dir``."""
        if _is_reparse_or_symlink(data_dir):
            raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:symlink_or_junction:{data_dir}")
        for personal in personal_dirs:
            if _paths_overlap(data_dir, personal):
                raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:personal_dir_overlap:{data_dir}")

        local_state = data_dir / "Local State"
        default_dir = data_dir / "Default"
        prefs = default_dir / "Preferences"
        for required_path, label in (
            (local_state, "Local State"),
            (default_dir, "Default"),
            (prefs, "Default/Preferences"),
        ):
            if _is_reparse_or_symlink(required_path):
                raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:reparse_{label}")

        if not local_state.is_file() or local_state.stat().st_size <= 0:
            raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:missing_local_state:{data_dir}")
        if not prefs.is_file() or prefs.stat().st_size <= 0:
            raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:missing_preferences:{data_dir}")
        try:
            ls_json = json.loads(local_state.read_text(encoding="utf-8"))
            pr_json = json.loads(prefs.read_text(encoding="utf-8"))
            if not isinstance(ls_json, dict) or not isinstance(pr_json, dict):
                raise ValueError("not JSON object")
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:invalid_state_json:{exc}") from exc

        cookie_candidates = [default_dir / "Network" / "Cookies", default_dir / "Cookies"]
        cookie_file = next((p for p in cookie_candidates if p.is_file() and not _is_reparse_or_symlink(p) and p.stat().st_size > 0), None)
        ls_cur = default_dir / "Local Storage" / "leveldb" / "CURRENT"
        ls_present = ls_cur.is_file() and not _is_reparse_or_symlink(ls_cur) and ls_cur.stat().st_size > 0
        if require_storage_files:
            if cookie_file is None:
                raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:missing_cookie_db:{data_dir}")
            if not ls_present:
                raise RuntimeError(f"BROWSER_ISOLATED_DIR_UNCONFIRMED:missing_local_storage_db:{data_dir}")

        resolved_dir, _ = _safe_resolve_path(data_dir)
        return {
            "effective_data_dir": str(resolved_dir),
            "local_state_bytes": local_state.stat().st_size,
            "preferences_bytes": prefs.stat().st_size,
            "cookie_store_present": cookie_file is not None,
            "cookie_store_relpath": str(cookie_file.relative_to(data_dir)) if cookie_file else None,
            "local_storage_store_present": ls_present,
            "devtools_active_port_mode": bool(desktop_mode),
            "confirmed_managed_isolated_dir": True,
        }

    def verify_session_isolation(
        self,
        token: str,
        *,
        project_id: str = "demo",
        browser_type: str = "edge",
        desktop_mode: bool = False,
        env_override: Optional[Dict[str, str]] = None,
        executable_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Re-verify with two disposable profiles on the same localhost origin that:
        1) Profile A writes Cookie + localStorage;
        2) Profile B reads empty Cookie + empty localStorage (session isolation);
        3) Profile A reopens after process exit and reads its persisted Cookie + localStorage.
        Only reports passed when runtime artifacts confirm the managed isolated directories
        were genuinely used (never personal directories or policy-redirected paths).
        """
        subject = self.gw.authenticate(token)
        self.gw._require_project_access(subject, project_id, write=True)

        browsers = detect_installed_browsers(env_override=env_override)
        b_info = browsers.get(browser_type) or {}
        if b_info.get("policy_override_detected"):
            raise APIError(409, "BROWSER_POLICY_OVERRIDE_DETECTED")
        executable = executable_override or b_info.get("executable_path")
        if not executable or not Path(executable).is_file():
            raise APIError(409, "BROWSER_NOT_INSTALLED")

        personal_dirs = _default_personal_browser_dirs(env_override=env_override)
        probe_token = secrets.token_hex(8)

        class _IsolationPage(BaseHTTPRequestHandler):
            def do_GET(self_req):
                if self_req.path not in ("/write", "/read"):
                    self_req.send_error(404)
                    return
                seeded = self_req.path == "/write"
                cookies = SimpleCookie(self_req.headers.get("Cookie", ""))
                c = cookies.get("jjh_probe")
                c_val = probe_token if (c and c.value == probe_token) else "empty"
                script = ""
                if seeded:
                    script = f'localStorage.setItem("jjh_probe", "{probe_token}");'
                script += 'document.getElementById("storage").textContent = localStorage.getItem("jjh_probe") || "empty";'
                html = f'<!doctype html><html lang="zh-CN"><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>JJH Browser Probe</title></head><body><h1>Probe</h1><p id="cookie">{c_val}</p><p id="storage"></p><script>{script}</script></body></html>'
                self_req.send_response(200)
                self_req.send_header("Content-Type", "text/html; charset=utf-8")
                self_req.send_header("Cache-Control", "no-store")
                if seeded:
                    self_req.send_header("Set-Cookie", f"jjh_probe={probe_token}; Path=/; Max-Age=3600; HttpOnly; SameSite=Strict")
                self_req.end_headers()
                self_req.wfile.write(html.encode("utf-8"))

            def log_message(self_req, *_args):
                pass

        steps_log: List[Dict[str, Any]] = []
        engine_folder = BROWSERS[browser_type][2]
        _local_helper = Path(__file__).resolve().parent.parent / "tools" / "jjh-browser-desktop-smoke.mjs"
        helper_mjs = _local_helper if _local_helper.is_file() else (Path(__file__).resolve().parent.parent.parent / "jjh-browser-desktop-smoke.mjs")

        with tempfile.TemporaryDirectory(prefix="jjh-browser-iso-") as tmp_dir:
            root = Path(tmp_dir)
            runtime_root_env = os.environ.get("JJH_RUNTIME_ROOT")
            if runtime_root_env:
                validate_d_managed_path(root, Path(runtime_root_env), require_drive="D:")
            prof_a = root / uuid4().hex
            prof_b = root / uuid4().hex
            data_dir_a = prof_a / engine_folder / "User Data"
            data_dir_b = prof_b / engine_folder / "User Data"
            cache_dir_a = prof_a / engine_folder / "Cache"
            cache_dir_b = prof_b / engine_folder / "Cache"
            if _paths_overlap(data_dir_a, data_dir_b):
                raise RuntimeError("BROWSER_ISOLATED_DIR_UNCONFIRMED:profiles_overlap")
            for p_dir, data_dir, cache_dir, p_name in (
                (prof_a, data_dir_a, cache_dir_a, "Smoke A"),
                (prof_b, data_dir_b, cache_dir_b, "Smoke B"),
            ):
                for personal in personal_dirs:
                    if _paths_overlap(data_dir, personal) or _paths_overlap(p_dir, personal):
                        raise APIError(400, "DEFAULT_USER_BROWSER_DIR_FORBIDDEN")
                data_dir.mkdir(parents=True, exist_ok=True)
                cache_dir.mkdir(parents=True, exist_ok=True)
                if runtime_root_env:
                    validate_d_managed_path(data_dir, Path(runtime_root_env), require_drive="D:")
                    validate_d_managed_path(cache_dir, Path(runtime_root_env), require_drive="D:")
                if (data_dir / "Local State").exists() or (data_dir / "Default").exists():
                    raise RuntimeError("BROWSER_ISOLATED_DIR_UNCONFIRMED:preexisting_state")
                self._write_profile_json(p_dir, {"name": p_name})

            with ThreadingHTTPServer(("127.0.0.1", 0), _IsolationPage) as srv:
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                base_url = f"http://127.0.0.1:{srv.server_port}"
                try:
                    plan = (
                        ("Smoke A (write)", prof_a, data_dir_a, cache_dir_a, "/write", "empty", probe_token, True),
                        ("Smoke B (isolated read)", prof_b, data_dir_b, cache_dir_b, "/read", "empty", "empty", False),
                        ("Smoke A (reopen persistence read)", prof_a, data_dir_a, cache_dir_a, "/read", probe_token, probe_token, True),
                    )
                    for step_idx, (step_label, p_dir, data_dir, cache_dir, path, exp_cookie, exp_storage, req_storage) in enumerate(plan):
                        target = base_url + path
                        if desktop_mode and helper_mjs.is_file():
                            port_file = data_dir / "DevToolsActivePort"
                            port_file.unlink(missing_ok=True)
                            stderr_log = cache_dir.parent / f"edge-desktop-{step_idx}.stderr.log"
                            with stderr_log.open("wb") as err_fh:
                                proc = subprocess.Popen(
                                    [
                                        str(executable),
                                        f"--user-data-dir={data_dir}",
                                        f"--disk-cache-dir={cache_dir}",
                                        "--new-window",
                                        "--no-first-run",
                                        "--no-default-browser-check",
                                        "--disable-sync",
                                        "--disable-default-apps",
                                        "--metrics-recording-only",
                                        "--disable-features=msEdgeFRE,msEdgeFreLaunch,msEdgeFirstRun",
                                        "--disable-background-networking",
                                        "--disable-gpu",
                                        "--no-proxy-server",
                                        "--remote-debugging-port=0",
                                        "about:blank",
                                    ],
                                    stdout=subprocess.DEVNULL,
                                    stderr=err_fh,
                                    shell=False,
                                )
                                try:
                                    deadline = time.monotonic() + 12.0
                                    port_ready = False
                                    while proc.poll() is None and time.monotonic() < deadline:
                                        if port_file.is_file():
                                            with suppress(OSError):
                                                lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
                                                if len(lines) >= 2 and lines[0].isdigit():
                                                    port_ready = True
                                                    break
                                        time.sleep(0.1)
                                    if not port_ready or _is_reparse_or_symlink(port_file):
                                        raise APIError(
                                            502,
                                            "BROWSER_ISOLATION_STEP_FAILED",
                                            detail=f"{step_label}: Desktop Edge DevToolsActivePort not ready (exit={proc.poll()})",
                                        )
                                    node_res = subprocess.run(
                                        ["node", str(helper_mjs), str(port_file), target, exp_cookie, exp_storage],
                                        timeout=35,
                                        check=True,
                                        capture_output=True,
                                        text=True,
                                        encoding="utf-8",
                                        errors="replace",
                                    )
                                    proc.wait(timeout=10)
                                except APIError:
                                    raise
                                except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError, RuntimeError, AssertionError) as exc:
                                    node_err = getattr(exc, "stderr", "") or ""
                                    node_out = getattr(exc, "stdout", "") or ""
                                    edge_tail = ""
                                    with suppress(OSError):
                                        edge_tail = stderr_log.read_text(encoding="utf-8", errors="replace")[-400:]
                                    raw_diag = f"{step_label} desktop failed: {type(exc).__name__}: {node_err[-350:] or exc} | node_out={node_out[-180:]} | edge_stderr={edge_tail}"
                                    clean_diag, _ = sanitize_text(raw_diag.replace("\r", " ").replace("\n", " "))
                                    clean_diag = clean_diag[:500]
                                    with self.gw.transaction() as err_conn:
                                        self.gw._event(
                                            err_conn,
                                            "v40.browser_isolation_failed",
                                            project=project_id,
                                            subject_id=subject["subject_id"],
                                            payload={"step": step_label, "mode": "desktop_devtools", "detail": clean_diag},
                                        )
                                    raise APIError(502, "BROWSER_ISOLATION_STEP_FAILED", detail=clean_diag) from exc
                                finally:
                                    if proc.poll() is None:
                                        proc.terminate()
                                        with suppress(subprocess.TimeoutExpired):
                                            proc.wait(timeout=8)
                        else:
                            cmd = [
                                str(executable),
                                f"--user-data-dir={data_dir}",
                                f"--disk-cache-dir={cache_dir}",
                                "--new-window",
                                "--headless=new",
                                "--disable-gpu",
                                "--no-first-run",
                                "--no-default-browser-check",
                                "--disable-background-networking",
                                "--disable-extensions",
                                "--no-proxy-server",
                                "--dump-dom",
                                target,
                            ]
                            try:
                                res = subprocess.run(
                                    cmd,
                                    capture_output=True,
                                    text=True,
                                    encoding="utf-8",
                                    errors="replace",
                                    timeout=30,
                                    shell=False,
                                )
                                if res.returncode != 0:
                                    raise RuntimeError(f"Browser exited {res.returncode}: {res.stderr[-500:]}")
                                for expected_fragment in (
                                    f'<p id="cookie">{exp_cookie}</p>',
                                    f'<p id="storage">{exp_storage}</p>',
                                ):
                                    if expected_fragment not in res.stdout:
                                        raise AssertionError(
                                            f"Step {step_label} expected {expected_fragment}, got {res.stdout[:300]}"
                                        )
                            except (subprocess.TimeoutExpired, OSError, RuntimeError, AssertionError) as exc:
                                clean_diag, _ = sanitize_text(f"{step_label} headless failed: {exc}".replace("\r", " ").replace("\n", " "))
                                clean_diag = clean_diag[:500]
                                with self.gw.transaction() as err_conn:
                                    self.gw._event(
                                        err_conn,
                                        "v40.browser_isolation_failed",
                                        project=project_id,
                                        subject_id=subject["subject_id"],
                                        payload={"step": step_label, "mode": "headless_dom", "detail": clean_diag},
                                    )
                                raise APIError(502, "BROWSER_ISOLATION_STEP_FAILED", detail=clean_diag) from exc
                        dir_proof = self._verify_managed_runtime_artifacts(
                            data_dir,
                            personal_dirs,
                            require_storage_files=req_storage,
                            desktop_mode=bool(desktop_mode and helper_mjs.is_file()),
                        )
                        steps_log.append(
                            {
                                "step": step_label,
                                "profile_dir": p_dir.name[:8],
                                "path": path,
                                "expected_cookie": "TOKEN_MATCH" if exp_cookie == probe_token else "empty",
                                "expected_localStorage": "TOKEN_MATCH" if exp_storage == probe_token else "empty",
                                "passed": True,
                                **dir_proof,
                            }
                        )
                finally:
                    srv.shutdown()
                    t.join()

            receipt = {
                "browser_type": browser_type,
                "executable_path": executable,
                "mode": "desktop_devtools" if (desktop_mode and helper_mjs.is_file()) else "headless_dom",
                "cookie_isolated": True,
                "localStorage_isolated": True,
                "reopen_persisted": True,
                "isolated_dir_confirmed": True,
                "personal_browser_dir_protected": True,
                "default_dir_status": b_info.get("default_dir_status"),
                "default_dir_access_denied": bool(b_info.get("default_dir_access_denied")),
                "policy_check_access_denied": bool(b_info.get("policy_check_access_denied")),
                "effective_data_dirs": {
                    "profile_a": str(_safe_resolve_path(data_dir_a)[0]),
                    "profile_b": str(_safe_resolve_path(data_dir_b)[0]),
                },
                "steps": steps_log,
                "verified_at": self.gw.clock(),
            }
        with self.gw.transaction() as conn:
            self.gw._event(
                conn,
                "v40.browser_isolation_verified",
                project=project_id,
                subject_id=subject["subject_id"],
                payload={
                    "browser_type": browser_type,
                    "mode": receipt["mode"],
                    "steps": len(steps_log),
                    "isolated_dir_confirmed": True,
                    "default_dir_access_denied": receipt["default_dir_access_denied"],
                },
            )
        return receipt

    def reconcile_runtime_statuses(self) -> Dict[str, Any]:
        """Verify live OS browser state across all profiles on restart or manual check."""
        reconciled_closed: List[str] = []
        active_profiles: List[str] = []
        reconciled_running: List[str] = []
        reconciled_failed: List[str] = []
        now = self.gw.clock()
        procs_snap = _query_windows_browser_processes()
        with self.gw.transaction() as conn:
            rows = conn.execute(
                "SELECT profile_id, project_id, browser_type, data_dir, runtime_status, last_pid, last_error, archived FROM v40_browser_profiles"
            ).fetchall()
            for row in rows:
                prof_id = row["profile_id"]
                pid = row["last_pid"]
                proc = self._processes.get(prof_id)
                alive = False
                matched_main: Optional[int] = None
                if proc is not None and proc.poll() is None:
                    alive = True
                    matched_main = proc.pid
                if procs_snap is not None:
                    m_pid, all_pids = _match_profile_processes(
                        procs_snap, row["data_dir"], browser_type=row["browser_type"]
                    )
                    if all_pids:
                        alive = True
                        matched_main = matched_main or m_pid
                elif not alive and pid and row["runtime_status"] == "running":
                    alive = process_alive(pid)
                    matched_main = pid if alive else None

                data_dir_path = Path(row["data_dir"])
                eff_ok = int((data_dir_path / "Local State").is_file() and (data_dir_path / "Default").is_dir())
                if alive:
                    active_profiles.append(prof_id)
                    if row["runtime_status"] != "running":
                        reconciled_running.append(prof_id)
                    if row["runtime_status"] != "running" or matched_main != pid or eff_ok:
                        conn.execute(
                            """UPDATE v40_browser_profiles SET
                                runtime_status='running', last_pid=?, effective_data_dir=?,
                                effective_dir_verified=?, last_error=NULL, updated_at=?
                               WHERE profile_id=?""",
                            (matched_main or pid, str(data_dir_path), eff_ok, now, prof_id),
                        )
                elif row["runtime_status"] in ("running", "starting"):
                    new_st, _new_err, crashed = self._reconcile_dead_profile_row(
                        conn, row, proc=proc, now=now
                    )
                    if crashed:
                        reconciled_failed.append(prof_id)
                    reconciled_closed.append(prof_id)
                    self.gw._event(
                        conn,
                        "v40.browser_runtime_reconciled",
                        project=row["project_id"],
                        subject_id="system:recovery",
                        payload={"profile_id": prof_id, "stale_pid": pid, "status": new_st},
                    )
        return {
            "reconciled_profiles": reconciled_closed,
            "reconciled_closed": reconciled_closed,
            "reconciled_failed": reconciled_failed,
            "reconciled_running": reconciled_running,
            "active_profiles": active_profiles,
            "count": len(reconciled_closed),
            "checked_at": now,
        }

    def overview_snapshot(self, token: str, project_id: Optional[str] = None) -> Dict[str, Any]:
        profiles = self.list_profiles(token, project_id=project_id, include_archived=True)
        templates = self.list_templates(token, project_id=project_id)
        browsers = detect_installed_browsers()
        cage_info = self.cage.detect()
        groups = sorted({p["group_name"] for p in profiles})
        tags = sorted({t for p in profiles for t in p["tags"]})
        policy_overrides = {
            "edge": _check_windows_policy_userdata_override("edge"),
            "chrome": _check_windows_policy_userdata_override("chrome"),
        }
        cache_root = os.environ.get("JJH_EDGE_CACHE_DIR") or str(self.profiles_root)
        return {
            "browsers": browsers,
            "policy_overrides": policy_overrides,
            "data_root": str(self.profiles_root),
            "cache_root": str(cache_root),
            "profiles": profiles,
            "templates": templates,
            "groups": groups,
            "tags": tags,
            "counts": {
                "total": len(profiles),
                "active": sum(1 for p in profiles if not p["archived"]),
                "archived": sum(1 for p in profiles if p["archived"]),
                "running": sum(1 for p in profiles if p["runtime_status"] == "running"),
                "templates": len(templates),
                "policy_overridden": sum(1 for p in profiles if p.get("policy_override_detected")),
            },
            "claude_cage": cage_info,
        }
