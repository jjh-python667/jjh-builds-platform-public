"""Strict D-drive runtime path governance, containment checks, and child env builder.

Ensures all test databases, WAL/temp files, logs, screenshots, downloads,
dependency/tool caches, build artifacts, delivery bundles, sandboxes, and
Chromium test user data resolve under a dedicated D-drive project directory.
Rejects C-drive fallbacks or NTFS symlink/junction escapes before starting
any subprocess, without modifying global Windows environment variables or
deleting user files.
"""

from dataclasses import dataclass
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .v40_workspace import _is_reparse_or_symlink, _path_is_within


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_D_RUNTIME_ROOT = REPO_ROOT.parent / "jjh-runtime-d"

KNOWN_C_DRIVE_DISCLOSURES: Dict[str, Any] = {
    "allowed_readonly_system_binaries_and_baselines": [
        r"${PROGRAM_FILES_X86}\Microsoft\Edge\Application\msedge.exe (installed Windows Edge binary, read-only)",
        r"${USER_PROFILE}\.cache\codex-runtimes\...\pwsh.exe (PowerShell 7 binary if used for bridge lock probe)",
        r"${USER_PROFILE}\.gemini\antigravity\scratch\jjh-builds-v40-antigravity-integration (read-only G5 baseline)",
    ],
    "external_host_state_paths_readonly_or_explicit": [
        r"${USER_PROFILE}\.grokbot\codex-grok-bridge (pre-existing shared bridge directory; automated tests mirror into D-drive bridge_sandbox instead of mutating live bridge)",
        r"${USER_PROFILE}\.dsh\sessions (pre-existing DeepSeek Harness desktop app session archive; read-only inspection only)",
        r"${USER_PROFILE}\.claude-cage\config.json (pre-existing Cage desktop config; read-only status probe only; runtime tests override CLAUDE_CAGE_CONFIG into D-drive)",
    ],
    "unconfigurable_third_party_tool_notes": [
        "Electron/Chromium OS binaries loaded from ${PROGRAM_FILES}* may open Windows system NLS/font/Win32 DLLs and query HKLM/HKCU Group Policy keys read-only.",
        "If an external desktop GUI app (DeepSeek Harness GUI or Grok Bot GUI) is launched outside this platform launcher, Electron writes to its own user profile under ${USER_PROFILE}\\AppData unless overridden; platform-launched Edge/Python/Node/SQLite subprocesses bind TEMP/TMP/cache/user-data-dir strictly to ${DATA_DRIVE}\\.",
    ],
}


class DRuntimePathError(RuntimeError):
    """Raised when a runtime, temp, cache, or browser path leaves D: or escapes root."""

    def __init__(self, code: str, path: str, detail: str = ""):
        msg = f"{code}: {path}" + (f" ({detail})" if detail else "")
        super().__init__(msg)
        self.code = code
        self.path = path
        self.detail = detail


@dataclass(frozen=True)
class DRuntimeLayout:
    root: Path
    state: Path
    wal_tmp: Path
    temp: Path
    logs: Path
    screenshots: Path
    downloads: Path
    cache_root: Path
    cache_pip: Path
    cache_npm: Path
    cache_pycache: Path
    cache_pytest: Path
    cache_edge: Path
    cache_chrome: Path
    build: Path
    deliverables: Path
    browser_userdata: Path
    sandboxes: Path
    bridge_sandbox: Path
    cage_config: Path

    def as_dict(self) -> Dict[str, str]:
        return {
            "root": str(self.root),
            "state": str(self.state),
            "wal_tmp": str(self.wal_tmp),
            "temp": str(self.temp),
            "logs": str(self.logs),
            "screenshots": str(self.screenshots),
            "downloads": str(self.downloads),
            "cache_root": str(self.cache_root),
            "cache_pip": str(self.cache_pip),
            "cache_npm": str(self.cache_npm),
            "cache_pycache": str(self.cache_pycache),
            "cache_pytest": str(self.cache_pytest),
            "cache_edge": str(self.cache_edge),
            "cache_chrome": str(self.cache_chrome),
            "build": str(self.build),
            "deliverables": str(self.deliverables),
            "browser_userdata": str(self.browser_userdata),
            "sandboxes": str(self.sandboxes),
            "bridge_sandbox": str(self.bridge_sandbox),
            "cage_config": str(self.cage_config),
        }


def _check_no_reparse_ancestors(path: Path) -> None:
    """Walk existing components from drive root down to ``path`` checking for junctions/symlinks."""
    abs_path = Path(os.path.abspath(str(path)))
    chain = [abs_path] + list(abs_path.parents)
    for node in reversed(chain):
        # Stop before checking pure drive anchor like '${DATA_DRIVE}\\' as non-reparse unless symlinked
        if str(node) == node.anchor:
            continue
        if _is_reparse_or_symlink(node):
            raise DRuntimePathError(
                "MANAGED_ROOT_REPARSE_ESCAPE",
                str(node),
                f"reparse point or symlink detected on path component of {abs_path}",
            )


def validate_d_managed_path(
    candidate: Path,
    managed_root: Optional[Path] = None,
    *,
    require_drive: str = "D:",
) -> Path:
    """Resolve ``candidate`` cleanly and forbid C-drive fallbacks or symlink/junction escapes."""
    raw = Path(candidate)
    _check_no_reparse_ancestors(raw)
    real_path = Path(os.path.realpath(str(raw)))
    if real_path.drive.upper() != require_drive.upper():
        code = "C_DRIVE_PATH_FORBIDDEN" if real_path.drive.upper() == "C:" else "D_DRIVE_PATH_REQUIRED"
        raise DRuntimePathError(
            code,
            str(real_path),
            f"expected resolved path on {require_drive}, got {real_path.drive or '<relative>'}",
        )
    if managed_root is not None:
        _check_no_reparse_ancestors(managed_root)
        real_root = Path(os.path.realpath(str(managed_root)))
        if real_root.drive.upper() != require_drive.upper():
            raise DRuntimePathError(
                "C_DRIVE_PATH_FORBIDDEN" if real_root.drive.upper() == "C:" else "D_DRIVE_PATH_REQUIRED",
                str(real_root),
                f"managed_root must reside on {require_drive}",
            )
        if not _path_is_within(str(real_path), str(real_root)):
            raise DRuntimePathError(
                "MANAGED_ROOT_ESCAPE",
                str(real_path),
                f"resolved path escapes managed D-drive directory {real_root}",
            )
    return real_path


def ensure_d_runtime_layout(
    runtime_root: Optional[Path] = None,
    *,
    require_drive: str = "D:",
) -> DRuntimeLayout:
    """Validate and materialize all D-drive runtime subdirectories."""
    env_root = os.environ.get("JJH_RUNTIME_ROOT")
    chosen = Path(runtime_root or env_root or DEFAULT_D_RUNTIME_ROOT)
    real_root = validate_d_managed_path(chosen, None, require_drive=require_drive)
    real_root.mkdir(parents=True, exist_ok=True)
    real_root = validate_d_managed_path(real_root, real_root, require_drive=require_drive)

    rel_map = {
        "state": real_root / "state",
        "wal_tmp": real_root / "wal_tmp",
        "temp": real_root / "temp",
        "logs": real_root / "logs",
        "screenshots": real_root / "screenshots",
        "downloads": real_root / "downloads",
        "cache_root": real_root / "cache",
        "cache_pip": real_root / "cache" / "pip",
        "cache_npm": real_root / "cache" / "npm",
        "cache_pycache": real_root / "cache" / "pycache",
        "cache_pytest": real_root / "cache" / "pytest",
        "cache_edge": real_root / "cache" / "edge",
        "cache_chrome": real_root / "cache" / "chrome",
        "build": real_root / "build",
        "deliverables": real_root / "deliverables",
        "browser_userdata": real_root / "browser_userdata",
        "sandboxes": real_root / "sandboxes",
        "bridge_sandbox": real_root / "bridge_sandbox",
        "cage_config": real_root / "cage_config",
    }
    validated: Dict[str, Path] = {"root": real_root}
    for key, target in rel_map.items():
        # Verify before mkdir so a pre-planted junction cannot redirect mkdir outside D:
        validate_d_managed_path(target, real_root, require_drive=require_drive)
        target.mkdir(parents=True, exist_ok=True)
        validated[key] = validate_d_managed_path(target, real_root, require_drive=require_drive)
    return DRuntimeLayout(**validated)


def audit_d_runtime_paths(
    layout: DRuntimeLayout,
    extra_paths: Optional[Mapping[str, Path]] = None,
    *,
    require_drive: str = "D:",
) -> Dict[str, Any]:
    """Verify every managed path resolves cleanly to D: and inside ``layout.root``."""
    checked: Dict[str, str] = {}
    violations: List[Dict[str, str]] = []
    candidates: Dict[str, Path] = {k: Path(v) for k, v in layout.as_dict().items()}
    if extra_paths:
        for k, v in extra_paths.items():
            candidates[str(k)] = Path(v)

    for label, path in candidates.items():
        try:
            resolved = validate_d_managed_path(path, layout.root, require_drive=require_drive)
            checked[label] = str(resolved)
        except DRuntimePathError as exc:
            violations.append(
                {
                    "label": label,
                    "code": exc.code,
                    "path": exc.path,
                    "detail": exc.detail,
                }
            )
    return {
        "ok": len(violations) == 0,
        "runtime_root": str(layout.root),
        "checked_count": len(checked),
        "checked_paths": checked,
        "violations": violations,
        "known_c_drive_disclosures": KNOWN_C_DRIVE_DISCLOSURES,
    }


def build_child_env(
    layout: DRuntimeLayout,
    base_env: Optional[Mapping[str, str]] = None,
    *,
    extra_paths: Optional[Mapping[str, Path]] = None,
    require_drive: str = "D:",
) -> Dict[str, str]:
    """Build isolated subprocess environment binding temp/cache/browser paths to D:."""
    audit = audit_d_runtime_paths(layout, extra_paths=extra_paths, require_drive=require_drive)
    if not audit["ok"]:
        first = audit["violations"][0]
        raise DRuntimePathError(first["code"], first["path"], first["detail"])

    env = dict(base_env if base_env is not None else os.environ)
    env["TEMP"] = str(layout.temp)
    env["TMP"] = str(layout.temp)
    env["TMPDIR"] = str(layout.temp)
    env["SQLITE_TMPDIR"] = str(layout.wal_tmp)
    env["PYTHONPYCACHEPREFIX"] = str(layout.cache_pycache)
    env["PIP_CACHE_DIR"] = str(layout.cache_pip)
    env["NPM_CONFIG_CACHE"] = str(layout.cache_npm)
    env["npm_config_cache"] = str(layout.cache_npm)
    env["PYTEST_CACHE_DIR"] = str(layout.cache_pytest)
    env["JJH_RUNTIME_ROOT"] = str(layout.root)
    env["JJH_STATE_DIR"] = str(layout.state)
    env["JJH_LOGS_DIR"] = str(layout.logs)
    env["JJH_SCREENSHOTS_DIR"] = str(layout.screenshots)
    env["JJH_DOWNLOADS_DIR"] = str(layout.downloads)
    env["JJH_BUILD_DIR"] = str(layout.build)
    env["JJH_DELIVERABLES_DIR"] = str(layout.deliverables)
    env["JJH_BROWSER_DATA_DIR"] = str(layout.browser_userdata)
    env["JJH_EDGE_CACHE_DIR"] = str(layout.cache_edge)
    env["JJH_CHROME_CACHE_DIR"] = str(layout.cache_chrome)
    env["JJH_SANDBOX_BASE"] = str(layout.sandboxes)
    env["JJH_BRIDGE_SANDBOX_DIR"] = str(layout.bridge_sandbox)
    env["CLAUDE_CAGE_CONFIG"] = str(layout.cage_config / "config.json")
    return env


def summarize_env_paths(env: Mapping[str, str], managed_root: Optional[Path] = None) -> Dict[str, Any]:
    """Verify key env vars inside a running process actually point to D: / managed_root."""
    keys = (
        "TEMP",
        "TMP",
        "TMPDIR",
        "SQLITE_TMPDIR",
        "PYTHONPYCACHEPREFIX",
        "PIP_CACHE_DIR",
        "NPM_CONFIG_CACHE",
        "JJH_STATE_DIR",
        "JJH_BROWSER_DATA_DIR",
        "JJH_DOWNLOADS_DIR",
        "JJH_SCREENSHOTS_DIR",
        "JJH_LOGS_DIR",
    )
    resolved_map: Dict[str, str] = {}
    violations: List[Dict[str, str]] = []
    for k in keys:
        val = env.get(k)
        if not val:
            violations.append({"key": k, "code": "ENV_UNSET", "path": ""})
            continue
        try:
            r = validate_d_managed_path(Path(val), managed_root, require_drive="D:")
            resolved_map[k] = str(r)
        except DRuntimePathError as exc:
            violations.append({"key": k, "code": exc.code, "path": exc.path})
    return {
        "ok": len(violations) == 0,
        "resolved": resolved_map,
        "violations": violations,
    }
