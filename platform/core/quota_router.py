"""Unified Quota Router & Multi-Source Failover State Engine for 18767.

Tracks quota telemetry, lifecycle stages (READY / WARMING / COOLDOWN / OFFLINE),
and reset timestamps across:
  - 2 Host Codex slots (``codex_1``, ``codex_2``)
  - 1 Host Antigravity slot (``antigravity_host``)
  - 3 VM Antigravity slots (``vm_1``, ``vm_2``, ``vm_3``)

Safety invariants:
  - Runtime state file ``quota_state.json`` is persisted atomically outside any
    Git repository (defaults to ``${RUNTIME_ROOT}``, overridable via
    ``runtime_dir`` or ``JJH_QUOTA_RUNTIME_DIR``).
  - Never reads or references credentials, DPAPI blobs, or proxy URIs.
  - Rejects symlinks, NTFS junctions/reparse points, and parent traversal.
  - Consumes VM ``fleet_out\\quota.json`` strictly read-only without mutating
    ``FleetRuntime`` shares or locks.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import stat
from threading import RLock
from time import monotonic
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from uuid import uuid4

from orchestrator.state.event_store import _replace_file


REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_QUOTA_RUNTIME_DIR = Path(r"${RUNTIME_ROOT}")
QUOTA_STATE_FILENAME = "quota_state.json"
MAX_QUOTA_JSON_BYTES = 262_144
MAX_VM_QUOTA_BYTES = 65_536
MAX_HISTORY_ITEMS = 100
MUTEX_NAME = r"Local\ExamplePlatform.QuotaState"

CODEX_HOMES: Dict[str, str] = {
    "codex_1": r"${USER_PROFILE}\.codex",
    "codex_2": r"${USER_PROFILE}\.codex-2",
}


class QuotaStage(StrEnum):
    READY = "READY"
    WARMING = "WARMING"
    COOLDOWN = "COOLDOWN"
    OFFLINE = "OFFLINE"


SLOT_SPECS: Dict[str, Dict[str, Any]] = {
    "codex_1": {
        "slot_id": "codex_1",
        "slot_type": "codex",
        "group": "host_codex",
        "label": "宿主机 Codex #1",
        "label_en": "Host Codex #1",
        "codex_home": CODEX_HOMES["codex_1"],
        "priority": 1,
    },
    "codex_2": {
        "slot_id": "codex_2",
        "slot_type": "codex",
        "group": "host_codex",
        "label": "宿主机 Codex #2",
        "label_en": "Host Codex #2",
        "codex_home": CODEX_HOMES["codex_2"],
        "priority": 2,
    },
    "antigravity_host": {
        "slot_id": "antigravity_host",
        "slot_type": "antigravity",
        "group": "host_antigravity",
        "label": "宿主机反重力",
        "label_en": "Host Antigravity",
        "codex_home": None,
        "priority": 1,
    },
    "vm_1": {
        "slot_id": "vm_1",
        "slot_type": "antigravity",
        "group": "vm_antigravity",
        "label": "VM-1 反重力",
        "label_en": "VM-1 Antigravity",
        "codex_home": None,
        "priority": 2,
    },
    "vm_2": {
        "slot_id": "vm_2",
        "slot_type": "antigravity",
        "group": "vm_antigravity",
        "label": "VM-2 反重力",
        "label_en": "VM-2 Antigravity",
        "codex_home": None,
        "priority": 3,
    },
    "vm_3": {
        "slot_id": "vm_3",
        "slot_type": "antigravity",
        "group": "vm_antigravity",
        "label": "VM-3 反重力",
        "label_en": "VM-3 Antigravity",
        "codex_home": None,
        "priority": 4,
    },
}

ALL_SLOT_IDS: Tuple[str, ...] = tuple(SLOT_SPECS.keys())
VM_SLOT_IDS: Tuple[str, ...] = ("vm_1", "vm_2", "vm_3")

SLOT_ALIASES: Dict[str, str] = {
    "codex-1": "codex_1",
    "codex1": "codex_1",
    "codex-2": "codex_2",
    "codex2": "codex_2",
    "host_antigravity": "antigravity_host",
    "host-antigravity": "antigravity_host",
    "antigravity-host": "antigravity_host",
    "ag_host": "antigravity_host",
    "agy_host": "antigravity_host",
    "antigravity_1": "antigravity_host",
    "vm-1": "vm_1",
    "vm1": "vm_1",
    "vm-2": "vm_2",
    "vm2": "vm_2",
    "vm-3": "vm_3",
    "vm3": "vm_3",
}

SLOT_TYPE_POOLS: Dict[str, Tuple[str, ...]] = {
    "codex": ("codex_1", "codex_2"),
    "host_codex": ("codex_1", "codex_2"),
    "antigravity": ("antigravity_host", "vm_1", "vm_2", "vm_3"),
    "vm_antigravity": ("vm_1", "vm_2", "vm_3"),
    "vm": ("vm_1", "vm_2", "vm_3"),
    "host_antigravity": ("antigravity_host",),
    "all": ALL_SLOT_IDS,
}

_STAGE_FROM_LIFECYCLE: Dict[str, QuotaStage] = {
    "READY": QuotaStage.READY,
    "PRODUCTION": QuotaStage.READY,
    "WARMING": QuotaStage.WARMING,
    "COOLDOWN": QuotaStage.COOLDOWN,
    "OFFLINE": QuotaStage.OFFLINE,
    "QUARANTINED": QuotaStage.OFFLINE,
    "VERIFYING": QuotaStage.OFFLINE,
    "PROVISIONING": QuotaStage.OFFLINE,
}

_SECRET_PATTERN = re.compile(
    r"(?:"
    r"\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}"
    r"|\bsk-[A-Za-z0-9_-]{12,}"
    r"|\b[a-z][a-z0-9+.-]*://[^\s/?#<>\"']+@[^\s<>\"']+"
    r"|\b(?:password|passwd|secret|api[_-]?key|access[_-]?token|refresh[_-]?token|proxy_uri|dpapi)\s*[:=]\s*\S+"
    r")",
    re.IGNORECASE,
)

_UNSET = object()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def checked_quota_path(path: Path | str) -> Path:
    """Validate that ``path`` and its ancestors contain no ``..``, symlinks, or junctions."""
    raw = Path(path)
    if ".." in raw.parts:
        raise ValueError("Quota path traversal rejected")
    resolved = Path(os.path.abspath(str(raw)))
    for component in (*reversed(resolved.parents), resolved):
        try:
            info = component.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("Quota links and reparse points are forbidden")
    return resolved


def validate_runtime_dir(runtime_dir: Path | str) -> Path:
    """Ensure runtime directory is safe, link-free, and strictly outside any Git repository."""
    resolved = checked_quota_path(runtime_dir)
    if resolved == Path(resolved.anchor):
        raise ValueError("Quota runtime directory cannot be a drive root")
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise ValueError("Quota runtime directory cannot reside inside the Git repository")
    if {part.lower() for part in resolved.parts} & {"fleetruntime", "fleetbus", "vm_bus", "vm_shares", "fleet_out"}:
        raise ValueError("Quota runtime directory cannot reside inside a Fleet share")
    for candidate in (resolved, *resolved.parents):
        if str(candidate) == candidate.anchor:
            continue
        if (candidate / ".git").exists():
            raise ValueError("Quota runtime directory cannot reside inside a Git repository")
    return resolved


def sanitize_text(value: Any, *, max_len: int = 120) -> str:
    """Strip control characters and redact any accidental credential fragments."""
    if value is None:
        return ""
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value)).strip()
    cleaned = _SECRET_PATTERN.sub("[REDACTED]", cleaned)
    return cleaned[:max_len]


def normalize_slot_id(slot_id: Any) -> str:
    if not isinstance(slot_id, str):
        raise ValueError("Invalid slot_id")
    key = slot_id.strip().lower()
    canonical = SLOT_ALIASES.get(key, key)
    if canonical not in SLOT_SPECS:
        raise ValueError(f"Unknown quota slot: {slot_id}")
    return canonical


def normalize_slot_type(slot_type: Optional[str]) -> str:
    if slot_type is None or slot_type == "":
        return "all"
    if not isinstance(slot_type, str):
        raise ValueError("Invalid slot_type")
    key = slot_type.strip().lower().replace("-", "_")
    if key not in SLOT_TYPE_POOLS:
        raise ValueError(f"Unknown slot_type: {slot_type}")
    return key


def parse_timestamp(value: Any) -> Optional[datetime]:
    """Parse an ISO-8601 string or Unix epoch seconds into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if not isfinite(value) or value <= 0:
            return None
        dt = datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", raw):
            epoch = float(raw)
            if epoch <= 0:
                return None
            dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
        else:
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            dt = datetime.fromisoformat(raw)
    else:
        raise ValueError("Invalid timestamp format")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def coerce_pct(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("remaining_pct must be numeric")
    num = float(value)
    if not isfinite(num) or not 0.0 <= num <= 100.0:
        raise ValueError("remaining_pct must be between 0 and 100")
    return round(num, 2)


@contextmanager
def _interprocess_lock(fallback_rlock: RLock, timeout_ms: int = 5000):
    """Acquire process-local RLock plus a Windows named mutex when running on Windows."""
    with fallback_rlock:
        if os.name != "nt":
            yield
            return
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateMutexW
        create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        create.restype = wintypes.HANDLE
        wait = kernel.WaitForSingleObject
        wait.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        wait.restype = wintypes.DWORD
        release = kernel.ReleaseMutex
        release.argtypes = (wintypes.HANDLE,)
        close = kernel.CloseHandle
        close.argtypes = (wintypes.HANDLE,)

        handle = create(None, False, MUTEX_NAME)
        if not handle:
            yield
            return
        try:
            rc = wait(handle, timeout_ms)
            if rc not in (0, 0x80):
                raise TimeoutError("Quota state mutex acquisition timed out")
            try:
                yield
            finally:
                release(handle)
        finally:
            close(handle)


_RATE_LIMIT_RE = re.compile(
    r"(?:"
    r"you['\u2019]?ve\s+hit\s+your\s+usage\s+limit"
    r"|usage\s+limit\s+(?:reached|exceeded)"
    r"|quota\s+exceeded"
    r"|insufficient_quota"
    r"|rate[_\s-]limit(?:ed|s|\s+reached|\s+exceeded)?"
    r"|429\s+too\s+many\s+requests"
    r"|5[- ]hour\s+(?:usage\s+)?limit"
    r")",
    re.IGNORECASE,
)

_REL_DURATION_RE = re.compile(
    r"(?:try\s+again\s+in|resets?\s+in|retry\s+after|cooldown[:\s]+)\s*"
    r"(?:(\d+)\s*h(?:ours?|rs?)?)?\s*"
    r"(?:(\d+)\s*m(?:in(?:ute)?s?)?)?\s*"
    r"(?:(\d+)\s*s(?:ec(?:ond)?s?)?)?",
    re.IGNORECASE,
)

_ISO_RESET_RE = re.compile(
    r"(?:resets?(?:_at)?|try\s+again\s+at|until)[:\s=]+"
    r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2}))",
    re.IGNORECASE,
)

_CLOCK_RESET_RE = re.compile(
    r"(?:try\s+again\s+at|resets?\s+at)\s+"
    r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*(AM|PM)?",
    re.IGNORECASE,
)

_REMAINING_PCT_RE = re.compile(
    r"(?:remaining(?:\s+quota)?|quota\s+(?:remaining|left))[:\s=]+(\d{1,3}(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)


def parse_quota_output(
    text: str,
    *,
    now: Optional[datetime] = None,
    default_cooldown_s: int = 18000,
    infer_missing: bool = True,
) -> Dict[str, Any]:
    """Extract rate-limit status, reset timestamp, and remaining % hints from CLI output."""
    ref_now = (now or utcnow()).astimezone(timezone.utc)
    raw = str(text or "")
    rate_limited = bool(_RATE_LIMIT_RE.search(raw) or re.search(r"\bRESOURCE_EXHAUSTED\b", raw, re.I))
    reset_at: Optional[datetime] = None

    iso_match = _ISO_RESET_RE.search(raw)
    if iso_match:
        try:
            reset_at = parse_timestamp(iso_match.group(1))
        except ValueError:
            reset_at = None

    if reset_at is None:
        for dur_match in _REL_DURATION_RE.finditer(raw):
            h_s, m_s, s_s = dur_match.groups()
            if h_s or m_s or s_s:
                delta_s = int(h_s or 0) * 3600 + int(m_s or 0) * 60 + int(s_s or 0)
                if 0 < delta_s <= 604800 or (infer_missing and 0 < delta_s <= 31536000):
                    reset_at = ref_now + timedelta(seconds=delta_s)
                    break

    if reset_at is None and infer_missing:
        clk_match = _CLOCK_RESET_RE.search(raw)
        if clk_match:
            hour = int(clk_match.group(1))
            minute = int(clk_match.group(2))
            second = int(clk_match.group(3) or 0)
            meridiem = (clk_match.group(4) or "").upper()
            if meridiem == "PM" and 1 <= hour <= 11:
                hour += 12
            elif meridiem == "AM" and hour == 12:
                hour = 0
            if 0 <= hour <= 23 and 0 <= minute <= 59 and 0 <= second <= 59:
                local_now = ref_now.astimezone()
                candidate = local_now.replace(hour=hour, minute=minute, second=second, microsecond=0)
                if candidate <= local_now:
                    candidate += timedelta(days=1)
                reset_at = candidate.astimezone(timezone.utc)

    remaining_pct: Optional[float] = None
    pct_match = _REMAINING_PCT_RE.search(raw)
    if pct_match:
        val = float(pct_match.group(1))
        if 0.0 <= val <= 100.0:
            remaining_pct = round(val, 2)

    if rate_limited and reset_at is None and infer_missing:
        reset_at = ref_now + timedelta(seconds=max(1, int(default_cooldown_s)))
    if rate_limited and remaining_pct is None and infer_missing:
        remaining_pct = 0.0

    return {
        "rate_limited": rate_limited,
        "reset_at": reset_at.isoformat() if reset_at else None,
        "remaining_pct": remaining_pct,
    }


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    safe_path = checked_quota_path(path)
    safe_path.parent.mkdir(parents=True, exist_ok=True)
    checked_quota_path(safe_path.parent)
    encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False).encode("utf-8")
    _replace_file(safe_path, encoded, temp_suffix=".tmp")


def _read_bounded_json(path: Path, max_bytes: int) -> Optional[Tuple[Dict[str, Any], str]]:
    safe_path = checked_quota_path(path)
    try:
        if not stat.S_ISREG(safe_path.lstat().st_mode):
            return None
        with safe_path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        return None
    if len(raw) > max_bytes:
        raise ValueError("Quota JSON file exceeds size limit")
    digest = hashlib.sha256(raw).hexdigest()
    doc = json.loads(raw.decode("utf-8"))
    if not isinstance(doc, dict):
        raise ValueError("Quota JSON root must be an object")
    return doc, digest


class QuotaRouter:
    """Unified multi-slot quota state manager and automatic failover router."""

    def __init__(
        self,
        runtime_dir: Optional[Path | str] = None,
        *,
        vm_bus_root: Optional[Path | str] = None,
        vm_out_dirs: Optional[Mapping[str, Path | str]] = None,
        fleet_getter: Optional[Callable[[], Any]] = None,
        codex_session_dirs: Optional[Mapping[str, Path | str]] = None,
        antigravity_home: Optional[Path] = None,
        antigravity_appdata: Optional[Path] = None,
        probe_clock: Callable[[], float] = monotonic,
        clock: Callable[[], datetime] = utcnow,
        default_cooldown_seconds: int = 18000,
        expiring_window_seconds: int = 2700,
        min_expiring_pct: float = 15.0,
        base_backoff_seconds: int = 30,
        max_backoff_seconds: int = 1800,
    ):
        chosen_dir = (
            Path(runtime_dir)
            if runtime_dir is not None
            else Path(os.environ.get("JJH_QUOTA_RUNTIME_DIR") or DEFAULT_QUOTA_RUNTIME_DIR)
        )
        self.runtime_dir = validate_runtime_dir(chosen_dir)
        self.state_path = self.runtime_dir / QUOTA_STATE_FILENAME
        self.vm_bus_root = checked_quota_path(vm_bus_root) if vm_bus_root is not None else None
        self.vm_out_dirs: Dict[str, Path] = {}
        if vm_out_dirs:
            for vm_id, out_dir in vm_out_dirs.items():
                norm_vm = normalize_slot_id(vm_id)
                if norm_vm not in VM_SLOT_IDS:
                    raise ValueError(f"vm_out_dirs only supports VM slots, got {vm_id}")
                self.vm_out_dirs[norm_vm] = checked_quota_path(out_dir)
        for shared in (*self.vm_out_dirs.values(), self.vm_bus_root):
            if shared is not None and self.runtime_dir.is_relative_to(shared):
                raise ValueError("Quota runtime directory cannot reside inside a Fleet share")
        self.fleet_getter = fleet_getter
        self.codex_session_dirs = {
            sid: Path(path) for sid, path in (codex_session_dirs if codex_session_dirs is not None else {
                sid: Path(home) / "sessions" for sid, home in CODEX_HOMES.items()
            }).items() if sid in CODEX_HOMES
        }
        self.antigravity_home = antigravity_home or Path(CODEX_HOMES["codex_1"]).parent
        self.antigravity_appdata = antigravity_appdata or (
            Path(value) if antigravity_home is None and (value := os.environ.get("APPDATA")) else None
        )
        self.probe_clock = probe_clock
        self._next_probe = float("-inf")
        self.clock = clock
        self.default_cooldown_seconds = max(1, int(default_cooldown_seconds))
        self.expiring_window_seconds = max(0, int(expiring_window_seconds))
        self.min_expiring_pct = float(min_expiring_pct)
        self.base_backoff_seconds = max(1, int(base_backoff_seconds))
        self.max_backoff_seconds = max(self.base_backoff_seconds, int(max_backoff_seconds))
        self._lock = RLock()
        self._readonly_cache: Optional[Tuple[float, Optional[Tuple[int, int]], Dict[str, Any]]] = None

    # --------------------------------------------------------- internal state
    def _now(self) -> datetime:
        dt = self.clock()
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    def _default_slot_record(self, slot_id: str, now_iso: str) -> Dict[str, Any]:
        spec = SLOT_SPECS[slot_id]
        return {
            "slot_id": slot_id,
            "slot_type": spec["slot_type"],
            "group": spec["group"],
            "label": spec["label"],
            "label_en": spec["label_en"],
            "codex_home": spec["codex_home"],
            "priority": spec["priority"],
            "stage": (QuotaStage.WARMING if slot_id in VM_SLOT_IDS else QuotaStage.READY).value,
            "remaining_pct": 100.0,
            "quota_known": False,
            "quota_expires_at": None,
            "quota_windows": {},
            "vm_lifecycle_at": None,
            "reset_at": None,
            "consecutive_errors": 0,
            "backoff_seconds": 0,
            "window_exhausted": False,
            "manual_override": False,
            "source": "default",
            "last_reason": "initialized",
            "last_updated_at": now_iso,
            "last_vm_quota_sha256": None,
        }

    def _empty_document(self, now_iso: str) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "updated_at": now_iso,
            "active_slots": {
                "codex": "codex_1",
                "antigravity": "antigravity_host",
            },
            "slots": {sid: self._default_slot_record(sid, now_iso) for sid in ALL_SLOT_IDS},
            "history": [],
        }

    def _load_or_init_unlocked(self, now: datetime) -> Tuple[Dict[str, Any], bool]:
        from .quota_probes import safe_timestamp, safe_pct

        now_iso = now.isoformat()
        dirty = False
        loaded = None
        try:
            loaded = _read_bounded_json(self.state_path, MAX_QUOTA_JSON_BYTES)
        except (OSError, ValueError):
            loaded = None
            dirty = True

        if loaded is None:
            return self._empty_document(now_iso), True

        raw_doc, _ = loaded
        doc = self._empty_document(now_iso)
        doc["updated_at"] = str(raw_doc.get("updated_at") or now_iso)
        raw_active = raw_doc.get("active_slots")
        if isinstance(raw_active, dict):
            for pool_key in ("codex", "antigravity"):
                cand = raw_active.get(pool_key)
                if isinstance(cand, str) and cand in SLOT_TYPE_POOLS[pool_key]:
                    doc["active_slots"][pool_key] = cand

        raw_slots = raw_doc.get("slots")
        if isinstance(raw_slots, dict):
            for sid in ALL_SLOT_IDS:
                entry = raw_slots.get(sid)
                if not isinstance(entry, dict):
                    dirty = True
                    continue
                target = doc["slots"][sid]
                stage_raw = str(entry.get("stage") or target["stage"]).upper()
                target["stage"] = (
                    stage_raw if stage_raw in QuotaStage._value2member_map_ else target["stage"]
                )
                try:
                    target["remaining_pct"] = coerce_pct(entry.get("remaining_pct", 100.0))
                except (ValueError, OverflowError):
                    target["remaining_pct"] = 100.0
                    dirty = True
                parsed_reset = safe_timestamp(entry.get("reset_at"))
                target["reset_at"] = parsed_reset.isoformat() if parsed_reset else None
                errs = entry.get("consecutive_errors", 0)
                target["consecutive_errors"] = errs if isinstance(errs, int) and not isinstance(errs, bool) and errs >= 0 else 0
                boff = entry.get("backoff_seconds", 0)
                target["backoff_seconds"] = boff if isinstance(boff, int) and not isinstance(boff, bool) and boff >= 0 else 0
                target["window_exhausted"] = bool(entry.get("window_exhausted", False))
                target["manual_override"] = bool(entry.get("manual_override", False))
                target["source"] = sanitize_text(entry.get("source") or "host_state", max_len=40) or "host_state"
                target["last_reason"] = sanitize_text(entry.get("last_reason") or "", max_len=120)
                upd = safe_timestamp(entry.get("last_updated_at"))
                target["last_updated_at"] = upd.isoformat() if upd else now_iso
                marker = safe_timestamp(entry.get("vm_lifecycle_at"))
                target["vm_lifecycle_at"] = marker.isoformat() if marker else None
                target["quota_known"] = entry.get("quota_known") is True or (
                    "quota_known" not in entry and safe_pct(entry.get("remaining_pct")) is not None
                    and target["source"] != "default"
                    and target["last_reason"] not in {"cooldown_expired_auto_recovered", "window_reset_refreshed", "cli_run_ok", "immediate_recovery"}
                    and (target["remaining_pct"] != 100.0 or parsed_reset is not None)
                )
                expires = safe_timestamp(entry.get("quota_expires_at"))
                if "quota_expires_at" not in entry and stage_raw == QuotaStage.READY:
                    expires = parsed_reset
                target["quota_expires_at"] = expires.isoformat() if expires else None
                windows = entry.get("quota_windows")
                if sid in CODEX_HOMES and isinstance(windows, dict):
                    for name in ("5h", "weekly"):
                        window = windows.get(name)
                        if not isinstance(window, dict):
                            continue
                        observed = safe_timestamp(window.get("observed_at"))
                        if observed:
                            reset = safe_timestamp(window.get("resets_at"))
                            target["quota_windows"][name] = {
                                "remaining_pct": safe_pct(window.get("remaining_pct")),
                                "resets_at": reset.isoformat() if reset else None,
                                "observed_at": observed.isoformat(),
                            }
                sha = entry.get("last_vm_quota_sha256")
                target["last_vm_quota_sha256"] = sha if isinstance(sha, str) and len(sha) == 64 else None
        else:
            dirty = True

        raw_hist = raw_doc.get("history")
        if isinstance(raw_hist, list):
            sanitized_hist = []
            for item in raw_hist[-MAX_HISTORY_ITEMS:]:
                if isinstance(item, dict):
                    sanitized_hist.append({
                        "event_id": sanitize_text(item.get("event_id") or uuid4().hex[:16], max_len=32),
                        "timestamp": sanitize_text(item.get("timestamp") or now_iso, max_len=40),
                        "event_type": sanitize_text(item.get("event_type") or "UPDATE", max_len=40),
                        "slot_type": sanitize_text(item.get("slot_type") or "", max_len=32),
                        "slot_id": sanitize_text(item.get("slot_id") or "", max_len=32),
                        "from_slot": sanitize_text(item.get("from_slot") or "", max_len=32) or None,
                        "to_slot": sanitize_text(item.get("to_slot") or "", max_len=32) or None,
                        "stage": sanitize_text(item.get("stage") or "", max_len=24),
                        "remaining_pct": item.get("remaining_pct") if isinstance(item.get("remaining_pct"), (int, float)) else None,
                        "reset_at": sanitize_text(item.get("reset_at") or "", max_len=40) or None,
                        "reason": sanitize_text(item.get("reason") or "", max_len=120),
                    })
            doc["history"] = sanitized_hist
        return doc, dirty

    def _append_history(
        self,
        doc: Dict[str, Any],
        now: datetime,
        *,
        event_type: str,
        slot_id: str = "",
        slot_type: str = "",
        from_slot: Optional[str] = None,
        to_slot: Optional[str] = None,
        stage: str = "",
        remaining_pct: Optional[float] = None,
        reset_at: Optional[str] = None,
        reason: str = "",
    ) -> None:
        entry = {
            "event_id": uuid4().hex[:16],
            "timestamp": now.isoformat(),
            "event_type": sanitize_text(event_type, max_len=40),
            "slot_type": sanitize_text(slot_type, max_len=32),
            "slot_id": sanitize_text(slot_id, max_len=32),
            "from_slot": from_slot,
            "to_slot": to_slot,
            "stage": sanitize_text(stage, max_len=24),
            "remaining_pct": round(float(remaining_pct), 2) if remaining_pct is not None else None,
            "reset_at": reset_at,
            "reason": sanitize_text(reason, max_len=120),
        }
        hist = doc.setdefault("history", [])
        hist.append(entry)
        if len(hist) > MAX_HISTORY_ITEMS:
            del hist[:-MAX_HISTORY_ITEMS]

    def _save_unlocked(self, doc: Dict[str, Any], now: datetime) -> None:
        doc["updated_at"] = now.isoformat()
        _atomic_write_json(self.state_path, doc)
        self._readonly_cache = None

    # --------------------------------------------- VM read-only ingestion
    def _candidate_vm_quota_paths(self, vm_id: str) -> List[Path]:
        paths: List[Path] = []
        if vm_id in self.vm_out_dirs:
            paths.append(self.vm_out_dirs[vm_id] / "quota.json")
        bus_env = os.environ.get("JJH_FLEET_BUS_ROOT")
        bus_roots: List[Path] = []
        if self.vm_bus_root is not None:
            bus_roots.append(self.vm_bus_root)
        if bus_env:
            try:
                bus_roots.append(checked_quota_path(bus_env))
            except (OSError, ValueError):
                pass
        if self.fleet_getter is not None:
            try:
                fleet_obj = self.fleet_getter()
                shares = getattr(fleet_obj, "shares", None)
                if shares is not None and hasattr(shares, "area"):
                    paths.append(shares.area(vm_id, "out") / "quota.json")
            except (OSError, ValueError, RuntimeError):
                pass
        for root in bus_roots:
            paths.append(root / vm_id / "out" / "quota.json")
            paths.append(root / vm_id / "fleet_out" / "quota.json")
        paths.append(self.runtime_dir / "vm_shares" / vm_id / "fleet_out" / "quota.json")

        deduped: List[Path] = []
        seen = set()
        for item in paths:
            key = str(item).lower()
            if key not in seen:
                seen.add(key)
                deduped.append(item)
        return deduped

    @staticmethod
    def _accept_observation(slot, observed):
        return slot["source"] == "default" or observed > parse_timestamp(slot["last_updated_at"])

    def _apply_quota_sample(self, doc, slot, sample, source, now, *, stage=None):
        previous_stage = slot["stage"]
        previous_quota = (slot["quota_known"], slot["remaining_pct"], slot["reset_at"], slot["source"])
        locked = slot["manual_override"] and (
            previous_stage in {QuotaStage.WARMING, QuotaStage.OFFLINE}
            or previous_stage == QuotaStage.COOLDOWN and stage is None
        )
        if stage == QuotaStage.COOLDOWN and sample.reset_at is None:
            stage = None
        if not locked and stage is not None:
            slot["stage"] = stage.value
            slot["manual_override"] = False
        exhausted = sample.rate_limited or sample.remaining_pct == 0
        preserve_cooldown = (
            previous_stage == QuotaStage.COOLDOWN and stage is None
            and (slot["source"] != source or not exhausted)
        )
        if not locked and not preserve_cooldown:
            slot["reset_at"] = sample.reset_at.isoformat() if sample.reset_at else None
            if exhausted and sample.reset_at and slot["stage"] == QuotaStage.READY:
                slot["stage"] = QuotaStage.COOLDOWN.value
            slot["window_exhausted"] = slot["stage"] == QuotaStage.COOLDOWN and exhausted
        if sample.remaining_pct is not None or not preserve_cooldown and not locked:
            slot["quota_known"] = sample.remaining_pct is not None
            slot["remaining_pct"] = sample.remaining_pct if sample.remaining_pct is not None else 100.0
            slot["quota_expires_at"] = sample.reset_at.isoformat() if sample.reset_at else None
        slot["source"] = source
        slot["last_updated_at"] = sample.observed_at.isoformat()
        slot["last_reason"] = "quota_observed"
        if previous_stage == slot["stage"] and previous_quota == (
            slot["quota_known"], slot["remaining_pct"], slot["reset_at"], slot["source"]
        ):
            return
        self._append_history(
            doc, now, event_type="VM_QUOTA_SYNC" if slot["slot_id"] in VM_SLOT_IDS else "LOCAL_QUOTA_SYNC",
            slot_id=slot["slot_id"], slot_type=slot["slot_type"], stage=slot["stage"],
            remaining_pct=sample.remaining_pct, reset_at=slot["reset_at"], reason="quota_observed",
        )

    @staticmethod
    def _live_codex_windows(slot, now):
        windows = {}
        for name, window in slot["quota_windows"].items():
            reset, observed = parse_timestamp(window["resets_at"]), parse_timestamp(window["observed_at"])
            max_age = timedelta(hours=5) if name == "5h" else timedelta(days=7)
            if now - observed <= max_age and (reset is None or reset > now):
                windows[name] = window
        return windows

    @staticmethod
    def _codex_sample(windows, observed):
        from .quota_probes import QuotaSample

        values = [item["remaining_pct"] for item in windows.values() if item["remaining_pct"] is not None]
        resets = [parse_timestamp(item["resets_at"]) for item in windows.values() if item["resets_at"]]
        blocked_until = [
            parse_timestamp(item["resets_at"]) for item in windows.values()
            if item["remaining_pct"] == 0 and item["resets_at"]
        ]
        reset = max(blocked_until, default=None) if 0 in values else (
            parse_timestamp(windows["5h"]["resets_at"]) if windows.get("5h", {}).get("resets_at")
            else min(resets, default=None)
        )
        return QuotaSample(observed, min(values, default=None), reset)

    def sync_codex_local_sessions(self, doc, now) -> bool:
        from .quota_probes import codex_session_windows

        changed = False
        for sid, session_dir in self.codex_session_dirs.items():
            slot = doc["slots"][sid]
            readings = codex_session_windows(session_dir, now)
            previous = parse_timestamp(slot["last_updated_at"])
            source = "codex_sessions"
            fresh = {}
            for name, sample in readings.items():
                old = slot["quota_windows"].get(name)
                if old and sample.observed_at <= parse_timestamp(old["observed_at"]):
                    continue
                if not self._accept_observation(slot, sample.observed_at) and not (
                    slot["source"] == source and sample.observed_at == previous and old is None
                ):
                    continue
                fresh[name] = sample
            if not fresh:
                continue
            for name, sample in fresh.items():
                slot["quota_windows"][name] = {
                    "remaining_pct": sample.remaining_pct,
                    "resets_at": sample.reset_at.isoformat() if sample.reset_at else None,
                    "observed_at": sample.observed_at.isoformat(),
                }
            sample = self._codex_sample(self._live_codex_windows(slot, now),
                                        max(reading.observed_at for reading in fresh.values()))
            self._apply_quota_sample(doc, slot, sample, source, now)
            changed = True
        return changed

    @staticmethod
    def _read_vm_observation(path, vm_id, now):
        from .quota_probes import fresh_time

        try:
            loaded = _read_bounded_json(path, MAX_VM_QUOTA_BYTES)
            if loaded is None:
                return None
            raw, digest = loaded
            if any(raw.get(key) not in (None, vm_id) for key in ("slot_id", "vm_id")):
                return None
            stamp = next((raw[key] for key in ("updated_at", "reported_at", "timestamp", "heartbeat_at")
                          if key in raw), None)
            observed = fresh_time(stamp if stamp is not None else path.stat().st_mtime, now)
            return (raw, digest, observed) if observed is not None else None
        except (OSError, ValueError, RecursionError):
            return None

    def _sync_vm_quotas_unlocked(self, doc, now):
        from .quota_probes import QuotaSample, antigravity_fields, quota_sample

        changed = False
        for vm_id in VM_SLOT_IDS:
            slot = doc["slots"][vm_id]
            candidates = []
            quota_paths = self._candidate_vm_quota_paths(vm_id)
            for filename in ("quota.json", "reported_status.json"):
                for quota_path in quota_paths:
                    path = quota_path.with_name(filename)
                    reading = self._read_vm_observation(path, vm_id, now)
                    if reading is None:
                        continue
                    raw, digest, observed = reading
                    fields = antigravity_fields(raw)
                    stage = _STAGE_FROM_LIFECYCLE.get(str(raw.get("stage") or raw.get("lifecycle_stage") or "").upper())
                    sample = None
                    if filename == "quota.json" or fields is not raw or (
                        {"remaining_pct", "remaining_percent", "quota_pct", "reset_at", "resets_at", "rate_limited"} & raw.keys()
                    ):
                        sample = quota_sample(fields, observed, now)
                    # Lifecycle-only messages remain useful when quota is absent or expired.
                    if stage is not None or sample is not None:
                        candidates.append((filename, digest, observed, stage, sample))
            # Explicit quota.json lifecycle wins over a general heartbeat lifecycle.
            stage_rows = [item for item in candidates if item[3] is not None]
            lifecycle = max(stage_rows, key=lambda row: (row[0] == "quota.json", row[2]), default=None)
            quota_rows = [item for item in candidates if item[4] is not None]
            quota = max(quota_rows, key=lambda row: (row[2], row[0] == "quota.json"), default=None)
            lifecycle_marker = parse_timestamp(slot["vm_lifecycle_at"])
            stage = None
            if lifecycle and (lifecycle_marker is None or lifecycle[2] > lifecycle_marker):
                filename, _, observed, candidate_stage, lifecycle_sample = lifecycle
                slot["vm_lifecycle_at"] = observed.isoformat()
                changed = True
                if self._accept_observation(slot, observed) and (
                    not slot["manual_override"] or filename == "quota.json" and slot["stage"] == QuotaStage.COOLDOWN
                ):
                    if candidate_stage != QuotaStage.COOLDOWN or lifecycle_sample and lifecycle_sample.reset_at:
                        stage = candidate_stage
            if quota and quota[1] != slot["last_vm_quota_sha256"] and self._accept_observation(slot, quota[2]):
                filename, digest, _, _, sample = quota
                if stage == QuotaStage.COOLDOWN and lifecycle is not quota:
                    # Only a cooldown's own deadline may put that lifecycle into effect.
                    stage = None
                slot["last_vm_quota_sha256"] = digest
                self._apply_quota_sample(doc, slot, sample, "fleet_out/" + filename, now, stage=stage)
                changed = True
            elif stage is not None:
                if stage == QuotaStage.COOLDOWN:
                    self._apply_quota_sample(doc, slot, lifecycle[4], "fleet_out/" + lifecycle[0], now, stage=stage)
                    slot["last_vm_quota_sha256"] = lifecycle[1]
                else:
                    slot["stage"] = stage.value
                    slot["manual_override"] = False
                    slot["window_exhausted"] = False
                    if stage in {QuotaStage.OFFLINE, QuotaStage.WARMING}:
                        slot["reset_at"] = None
                changed = True
        return changed

    def sync_antigravity_quotas(self, doc, now) -> bool:
        from .quota_probes import antigravity_host_sample

        changed = self._sync_vm_quotas_unlocked(doc, now)
        reading = antigravity_host_sample(self.antigravity_home, self.antigravity_appdata, now, os.environ)
        if reading is None:
            return changed
        sample, source = reading
        slot = doc["slots"]["antigravity_host"]
        if not self._accept_observation(slot, sample.observed_at):
            return changed
        if source == "antigravity_env" and slot["source"] != "default":
            return changed
        self._apply_quota_sample(doc, slot, sample, source, now)
        return True

    # --------------------------------------------- auto recovery sweep
    def _sweep_recoveries_unlocked(self, doc: Dict[str, Any], now: datetime) -> bool:
        from .quota_probes import MAX_AGE

        changed = False
        now_iso = now.isoformat()
        for sid in ALL_SLOT_IDS:
            slot = doc["slots"][sid]
            reset_dt = parse_timestamp(slot.get("reset_at"))
            stage = slot["stage"]
            windows = self._live_codex_windows(slot, now)
            if windows != slot["quota_windows"]:
                slot["quota_windows"] = windows
                changed = True
                if slot["source"] == "codex_sessions" and not slot["manual_override"] and (
                    stage == QuotaStage.READY or (stage == QuotaStage.COOLDOWN and reset_dt and reset_dt <= now)
                ):
                    if stage == QuotaStage.READY and reset_dt is not None and reset_dt <= now:
                        self._append_history(doc, now, event_type="WINDOW_RESET", slot_id=sid,
                                             slot_type=slot["slot_type"], stage=stage, reason="window_reset_refreshed")
                    sample = self._codex_sample(windows, parse_timestamp(slot["last_updated_at"]))
                    if stage != QuotaStage.COOLDOWN or sample.remaining_pct != 0:
                        slot["quota_known"] = sample.remaining_pct is not None
                        slot["remaining_pct"] = sample.remaining_pct if slot["quota_known"] else 100.0
                        slot["quota_expires_at"] = sample.reset_at.isoformat() if sample.reset_at else None
                    if stage == QuotaStage.READY:
                        slot["reset_at"] = sample.reset_at.isoformat() if sample.reset_at else None
                        reset_dt = sample.reset_at
            quota_expires = parse_timestamp(slot["quota_expires_at"])
            if slot["quota_known"] and (quota_expires and quota_expires <= now
                                         or now - parse_timestamp(slot["last_updated_at"]) > MAX_AGE):
                slot["quota_known"] = False
                slot["quota_expires_at"] = None
                slot["remaining_pct"] = 100.0
                changed = True
            if stage == QuotaStage.COOLDOWN.value and reset_dt is not None and now >= reset_dt:
                was_manual = slot["manual_override"]
                exhausted = slot["window_exhausted"] or slot["remaining_pct"] <= 0.0
                restored_pct = (
                    100.0
                    if exhausted
                    else slot["remaining_pct"]
                )
                if slot["source"] == "codex_sessions" and windows and not was_manual:
                    sample = self._codex_sample(windows, parse_timestamp(slot["last_updated_at"]))
                    restored_pct = sample.remaining_pct if sample.remaining_pct is not None else 100.0
                    slot["quota_known"] = sample.remaining_pct is not None
                    recovered_reset = sample.reset_at.isoformat() if sample.reset_at else None
                else:
                    recovered_reset = None
                    slot["quota_known"] = slot["quota_known"] and not exhausted
                slot["stage"] = QuotaStage.READY.value
                slot["remaining_pct"] = restored_pct
                slot["reset_at"] = recovered_reset
                slot["consecutive_errors"] = 0
                slot["backoff_seconds"] = 0
                slot["window_exhausted"] = False
                slot["manual_override"] = False
                slot["last_reason"] = "cooldown_expired_auto_recovered"
                slot["last_updated_at"] = now_iso
                self._append_history(
                    doc,
                    now,
                    event_type="AUTO_RECOVERED",
                    slot_id=sid,
                    slot_type=slot["slot_type"],
                    to_slot=sid,
                    stage=QuotaStage.READY.value,
                    remaining_pct=restored_pct if slot["quota_known"] else None,
                    reason="cooldown_expired_auto_recovered",
                )
                changed = True
            elif reset_dt is not None and now >= reset_dt:
                slot["remaining_pct"] = 100.0
                slot["quota_known"] = False
                slot["quota_expires_at"] = None
                slot["reset_at"] = None
                slot["consecutive_errors"] = 0
                slot["backoff_seconds"] = 0
                slot["window_exhausted"] = False
                slot["last_reason"] = "window_reset_refreshed"
                slot["last_updated_at"] = now_iso
                self._append_history(
                    doc,
                    now,
                    event_type="WINDOW_RESET",
                    slot_id=sid,
                    slot_type=slot["slot_type"],
                    to_slot=sid,
                    stage=stage,
                    reason="window_reset_refreshed",
                )
                changed = True
        return changed

    def _refresh_unlocked(
        self,
        now: datetime,
        *,
        probe: bool = False,
        persist: bool = True,
    ) -> Dict[str, Any]:
        doc, init_dirty = self._load_or_init_unlocked(now)
        probed = False
        if probe and self.probe_clock() >= self._next_probe:
            codex_changed = self.sync_codex_local_sessions(doc, now)
            antigravity_changed = self.sync_antigravity_quotas(doc, now)
            probed = codex_changed or antigravity_changed
            if persist:
                self._next_probe = self.probe_clock() + 5
        rec_dirty = self._sweep_recoveries_unlocked(doc, now)
        if persist and (init_dirty or probed or rec_dirty or not self.state_path.exists()):
            self._save_unlocked(doc, now)
        return doc

    # --------------------------------------------- smart slot scoring
    @staticmethod
    def _lifecycle_known(slot):
        return slot["slot_id"] not in VM_SLOT_IDS or slot["source"] != "default" or slot["vm_lifecycle_at"] is not None

    def _available(self, slot):
        return self._lifecycle_known(slot) and slot["stage"] == QuotaStage.READY and slot["remaining_pct"] > 0

    def _score_candidate(
        self,
        slot: Mapping[str, Any],
        now: datetime,
        strategy: str,
    ) -> Tuple[float, str, Optional[int]]:
        pct = float(slot["remaining_pct"])
        errors = int(slot.get("consecutive_errors", 0))
        error_penalty = min(45.0, errors * 15.0)
        reset_dt = parse_timestamp(slot.get("reset_at"))
        seconds_to_reset: Optional[int] = None
        if reset_dt is not None and reset_dt > now:
            seconds_to_reset = max(0, int((reset_dt - now).total_seconds()))

        if strategy == "highest_remaining":
            return round(pct - error_penalty, 4), "HIGHEST_REMAINING", seconds_to_reset

        expiring_soon = (
            seconds_to_reset is not None
            and 0 < seconds_to_reset <= self.expiring_window_seconds
            and pct >= self.min_expiring_pct
            and errors == 0
        )
        if strategy == "expiring_window_first":
            if seconds_to_reset is not None and pct >= self.min_expiring_pct and errors == 0:
                urgency = max(0.0, (18000.0 - min(18000.0, float(seconds_to_reset))) / 180.0)
                return round(200.0 + urgency + pct * 0.25, 4), "EXPIRING_WINDOW_PRIORITY", seconds_to_reset
            return round(pct - error_penalty, 4), "HIGHEST_REMAINING", seconds_to_reset

        # Default "hybrid": harvest 5h windows about to reset within horizon before they expire,
        # otherwise choose highest remaining quota with consecutive-error health penalty.
        if expiring_soon and self.expiring_window_seconds > 0:
            urgency_ratio = 1.0 - (float(seconds_to_reset) / float(self.expiring_window_seconds))
            score = 150.0 + urgency_ratio * 30.0 + pct * 0.3 - error_penalty
            return round(score, 4), "EXPIRING_WINDOW_PRIORITY", seconds_to_reset

        return round(pct - error_penalty, 4), "HIGHEST_REMAINING", seconds_to_reset

    def _select_from_doc(
        self,
        doc: Mapping[str, Any],
        slot_type: str,
        now: datetime,
        *,
        strategy: str = "hybrid",
        exclude_slots: Iterable[str] = (),
    ) -> Optional[Dict[str, Any]]:
        norm_type = normalize_slot_type(slot_type)
        if strategy not in {"hybrid", "highest_remaining", "expiring_window_first"}:
            raise ValueError(f"Unknown routing strategy: {strategy}")
        excluded = {normalize_slot_id(s) for s in exclude_slots if s}
        pool_ids = SLOT_TYPE_POOLS[norm_type]
        ranked: List[Tuple[float, float, int, Dict[str, Any]]] = []
        for sid in pool_ids:
            if sid in excluded:
                continue
            slot = doc["slots"][sid]
            if not self._available(slot):
                continue
            score, reason, sec_to_reset = self._score_candidate(slot, now, strategy)
            enriched = self._public_slot_view(slot, now, is_recommended=True)
            enriched["effective_score"] = score
            enriched["selection_reason"] = reason
            enriched["seconds_to_reset"] = sec_to_reset
            # Sort by (effective_score DESC, remaining_pct DESC, priority ASC)
            ranked.append((score, float(slot["remaining_pct"]), -int(slot["priority"]), enriched))
        if not ranked:
            return None
        ranked.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return ranked[0][3]

    def _public_slot_view(
        self,
        slot: Mapping[str, Any],
        now: datetime,
        *,
        is_recommended: bool = False,
        is_active: bool = False,
    ) -> Dict[str, Any]:
        reset_dt = parse_timestamp(slot.get("reset_at"))
        reset_in_s: Optional[int] = None
        if reset_dt is not None:
            reset_in_s = max(0, int((reset_dt - now).total_seconds()))
        pct = float(slot["remaining_pct"])
        stage = slot["stage"]
        low_warning: Optional[str] = None
        if stage == QuotaStage.READY.value and slot["quota_known"]:
            if pct <= 10.0:
                low_warning = "CRITICAL"
            elif pct <= 25.0:
                low_warning = "WARN"
        expiring_priority = bool(
            stage == QuotaStage.READY.value
            and reset_in_s is not None
            and 0 < reset_in_s <= self.expiring_window_seconds
            and pct >= self.min_expiring_pct
            and int(slot.get("consecutive_errors", 0)) == 0
        )
        return {
            "slot_id": slot["slot_id"],
            "slot_type": slot["slot_type"],
            "group": slot["group"],
            "label": slot["label"],
            "label_en": slot["label_en"],
            "codex_home": slot["codex_home"],
            "priority": slot["priority"],
            "stage": stage,
            "remaining_pct": pct if slot["quota_known"] else None,
            "quota_windows": {
                name: {"remaining_pct": window["remaining_pct"], "resets_at": window["resets_at"]}
                for name, window in self._live_codex_windows(slot, now).items()
            },
            "available": self._available(slot),
            "lifecycle_known": self._lifecycle_known(slot),
            "reset_at": slot["reset_at"],
            "reset_epoch": int(reset_dt.timestamp()) if reset_dt is not None else None,
            "reset_in_seconds": reset_in_s,
            "consecutive_errors": int(slot.get("consecutive_errors", 0)),
            "backoff_seconds": int(slot.get("backoff_seconds", 0)),
            "low_quota_warning": low_warning,
            "expiring_window_priority": expiring_priority,
            "recommended": bool(is_recommended),
            "active": bool(is_active),
            "manual_override": bool(slot.get("manual_override", False)),
            "source": slot.get("source") or "host_state",
            "last_reason": slot.get("last_reason") or "",
            "last_updated_at": slot.get("last_updated_at"),
        }

    # --------------------------------------------------------- public API
    def select_best_slot(
        self,
        slot_type: str = "codex",
        *,
        strategy: str = "hybrid",
        exclude_slots: Iterable[str] = (),
        record_activation: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Return the highest-value READY slot for ``slot_type`` or ``None`` if exhausted."""
        with _interprocess_lock(self._lock):
            now = self._now()
            doc = self._refresh_unlocked(now, probe=True)
            chosen = self._select_from_doc(
                doc, slot_type, now, strategy=strategy, exclude_slots=exclude_slots
            )
            if chosen is not None and record_activation:
                pool_key = chosen["slot_type"]
                prev = doc["active_slots"].get(pool_key)
                doc["active_slots"][pool_key] = chosen["slot_id"]
                chosen["active"] = True
                if prev != chosen["slot_id"]:
                    self._append_history(
                        doc,
                        now,
                        event_type="ROUTE_SELECTED",
                        slot_id=chosen["slot_id"],
                        slot_type=pool_key,
                        from_slot=prev,
                        to_slot=chosen["slot_id"],
                        stage=chosen["stage"],
                        remaining_pct=chosen["remaining_pct"],
                        reset_at=chosen["reset_at"],
                        reason=chosen["selection_reason"],
                    )
                self._save_unlocked(doc, now)
            return chosen

    def failover(
        self,
        from_slot: Optional[str] = None,
        *,
        slot_type: Optional[str] = None,
        cooldown_seconds: Optional[int] = None,
        reset_at: Any = None,
        remaining_pct: Optional[float] = None,
        reason: str = "RATE_LIMITED",
        strategy: str = "hybrid",
        source: str = "router",
    ) -> Dict[str, Any]:
        """Put ``from_slot`` into COOLDOWN and immediately route to the next best READY slot."""
        with _interprocess_lock(self._lock):
            now = self._now()
            doc = self._refresh_unlocked(now)

            resolved_from: Optional[str] = None
            if from_slot:
                resolved_from = normalize_slot_id(from_slot)
                pool_type = SLOT_SPECS[resolved_from]["slot_type"]
            else:
                norm_req_type = normalize_slot_type(slot_type or "codex")
                pool_type = "codex" if norm_req_type in {"codex", "host_codex"} else "antigravity"
                resolved_from = doc["active_slots"].get(pool_type)

            target_pool = normalize_slot_type(slot_type) if slot_type else pool_type
            clean_reason = sanitize_text(reason or "RATE_LIMITED")
            clean_source = sanitize_text(source or "router", max_len=40)

            if resolved_from is not None:
                origin = doc["slots"][resolved_from]
                parsed_reset = parse_timestamp(reset_at) if reset_at is not None else None
                if parsed_reset is None:
                    cd_sec = max(1, int(cooldown_seconds if cooldown_seconds is not None else self.default_cooldown_seconds))
                    parsed_reset = now + timedelta(seconds=cd_sec)
                origin["stage"] = QuotaStage.COOLDOWN.value
                if remaining_pct is not None:
                    origin["remaining_pct"] = coerce_pct(remaining_pct)
                    origin["quota_known"] = True
                    origin["quota_expires_at"] = parsed_reset.isoformat() if origin["remaining_pct"] <= 0 else None
                elif cooldown_seconds is None and reset_at is None:
                    origin["remaining_pct"] = 0.0
                    origin["quota_known"] = False
                    origin["window_exhausted"] = True
                elif origin["remaining_pct"] <= 0.0:
                    origin["window_exhausted"] = True
                origin["reset_at"] = parsed_reset.isoformat()
                origin["last_reason"] = clean_reason
                origin["source"] = clean_source
                origin["last_updated_at"] = now.isoformat()

            exclude = (resolved_from,) if resolved_from else ()
            selected = self._select_from_doc(
                doc, target_pool, now, strategy=strategy, exclude_slots=exclude
            )
            new_slot_id = selected["slot_id"] if selected else None
            if selected is not None:
                doc["active_slots"][selected["slot_type"]] = selected["slot_id"]
                selected["active"] = True

            self._append_history(
                doc,
                now,
                event_type="FAILOVER" if selected else "FAILOVER_EXHAUSTED",
                slot_id=new_slot_id or (resolved_from or ""),
                slot_type=target_pool,
                from_slot=resolved_from,
                to_slot=new_slot_id,
                stage=selected["stage"] if selected else QuotaStage.COOLDOWN.value,
                remaining_pct=selected["remaining_pct"] if selected else None,
                reset_at=doc["slots"][resolved_from]["reset_at"] if resolved_from else None,
                reason=clean_reason,
            )
            self._save_unlocked(doc, now)
            return {
                "status": "SWITCHED" if selected else "EXHAUSTED",
                "from_slot": resolved_from,
                "selected_slot": selected,
                "reason": clean_reason,
                "server_time": now.isoformat(),
            }

    def report(
        self,
        slot_id: str,
        *,
        stage: Optional[str] = None,
        remaining_pct: Optional[float | int] = None,
        reset_at: Any = _UNSET,
        cooldown_seconds: Optional[int | float] = None,
        rate_limited: bool = False,
        error: bool = False,
        recover_now: bool = False,
        manual: bool = False,
        reason: str = "",
        source: str = "api",
    ) -> Dict[str, Any]:
        """Update a slot's quota/stage/cooldown state and optionally trigger instant failover."""
        canonical = normalize_slot_id(slot_id)
        with _interprocess_lock(self._lock):
            now = self._now()
            doc = self._refresh_unlocked(now)
            slot = doc["slots"][canonical]
            slot_type = slot["slot_type"]
            clean_reason = sanitize_text(reason)
            clean_source = sanitize_text(source or "api", max_len=40) or "api"
            failover_info: Optional[Dict[str, Any]] = None
            event_type = "QUOTA_REPORT"

            if recover_now:
                slot["stage"] = QuotaStage.READY.value
                slot["reset_at"] = None
                slot["consecutive_errors"] = 0
                slot["backoff_seconds"] = 0
                slot["window_exhausted"] = False
                slot["manual_override"] = bool(manual)
                if remaining_pct is not None:
                    slot["remaining_pct"] = coerce_pct(remaining_pct)
                    slot["quota_known"] = True
                    slot["quota_expires_at"] = None
                elif slot["remaining_pct"] <= 0.0:
                    slot["remaining_pct"] = 100.0
                    slot["quota_known"] = False
                    slot["quota_expires_at"] = None
                event_type = "MANUAL_RECOVER" if manual else "RECOVERED"
                clean_reason = clean_reason or "immediate_recovery"
            else:
                if remaining_pct is not None:
                    slot["remaining_pct"] = coerce_pct(remaining_pct)
                    slot["quota_known"] = True
                    slot["quota_expires_at"] = None

                target_stage: Optional[QuotaStage] = None
                if stage is not None:
                    stage_key = str(stage).strip().upper()
                    if stage_key not in QuotaStage._value2member_map_:
                        raise ValueError(f"Invalid quota stage: {stage}")
                    target_stage = QuotaStage(stage_key)

                if rate_limited:
                    target_stage = QuotaStage.COOLDOWN
                    if remaining_pct is None:
                        slot["remaining_pct"] = 0.0
                        slot["quota_known"] = False
                    slot["window_exhausted"] = slot["remaining_pct"] <= 0.0
                    slot["consecutive_errors"] = int(slot.get("consecutive_errors", 0)) + 1
                    event_type = "RATE_LIMIT_COOLDOWN"
                    clean_reason = clean_reason or "rate_limited"
                elif error:
                    errs = int(slot.get("consecutive_errors", 0)) + 1
                    slot["consecutive_errors"] = errs
                    if errs >= 2:
                        backoff = min(
                            self.max_backoff_seconds,
                            self.base_backoff_seconds * (2 ** (errs - 2)),
                        )
                        slot["backoff_seconds"] = int(backoff)
                        target_stage = QuotaStage.COOLDOWN
                        if cooldown_seconds is None and reset_at is _UNSET:
                            cooldown_seconds = backoff
                        event_type = "ERROR_BACKOFF_COOLDOWN"
                        clean_reason = clean_reason or f"consecutive_errors_{errs}_backoff_{backoff}s"
                    else:
                        event_type = "SLOT_ERROR"
                        clean_reason = clean_reason or "transient_error"
                else:
                    if target_stage == QuotaStage.READY:
                        slot["consecutive_errors"] = 0
                        slot["backoff_seconds"] = 0
                        slot["window_exhausted"] = False
                    if manual and target_stage is not None:
                        event_type = f"MANUAL_{target_stage.value}"

                if target_stage is not None:
                    slot["stage"] = target_stage.value

                if reset_at is not _UNSET:
                    parsed = parse_timestamp(reset_at)
                    slot["reset_at"] = parsed.isoformat() if parsed else None
                    slot["quota_expires_at"] = slot["reset_at"]
                elif cooldown_seconds is not None:
                    cd_val = float(cooldown_seconds)
                    if not isfinite(cd_val) or cd_val < 0:
                        raise ValueError("cooldown_seconds must be non-negative")
                    if cd_val == 0:
                        slot["reset_at"] = None
                    else:
                        if target_stage is None:
                            slot["stage"] = QuotaStage.COOLDOWN.value
                            if manual:
                                event_type = "MANUAL_COOLDOWN"
                        slot["reset_at"] = (now + timedelta(seconds=cd_val)).isoformat()
                elif slot["stage"] == QuotaStage.COOLDOWN.value and not slot.get("reset_at"):
                    slot["reset_at"] = (now + timedelta(seconds=self.default_cooldown_seconds)).isoformat()

                if slot["stage"] in {QuotaStage.WARMING.value, QuotaStage.OFFLINE.value} and reset_at is _UNSET and cooldown_seconds is None:
                    slot["reset_at"] = None

                if slot["stage"] == QuotaStage.COOLDOWN.value and slot["remaining_pct"] <= 0.0:
                    slot["window_exhausted"] = True

                slot["manual_override"] = bool(manual)

            slot["source"] = clean_source
            slot["last_reason"] = clean_reason or event_type.lower()
            slot["last_updated_at"] = now.isoformat()

            # Auto-failover if this slot is no longer READY
            replacement = None
            if slot["stage"] != QuotaStage.READY.value or slot["remaining_pct"] <= 0.0:
                if doc["active_slots"].get(slot_type) == canonical or rate_limited or error:
                    replacement = self._select_from_doc(
                        doc, slot_type, now, exclude_slots=(canonical,)
                    )
                    if replacement is not None:
                        doc["active_slots"][slot_type] = replacement["slot_id"]
                        replacement["active"] = True
                    failover_info = {
                        "triggered": True,
                        "from_slot": canonical,
                        "to_slot": replacement["slot_id"] if replacement else None,
                        "selected_slot": replacement,
                    }

            self._append_history(
                doc,
                now,
                event_type="FAILOVER" if (failover_info and replacement) else event_type,
                slot_id=canonical,
                slot_type=slot_type,
                from_slot=canonical if failover_info else None,
                to_slot=replacement["slot_id"] if replacement else (canonical if recover_now else None),
                stage=slot["stage"],
                remaining_pct=slot["remaining_pct"] if slot["quota_known"] else None,
                reset_at=slot["reset_at"],
                reason=slot["last_reason"],
            )
            self._save_unlocked(doc, now)

            best = self._select_from_doc(doc, slot_type, now)
            active_id = doc["active_slots"].get(slot_type)
            return {
                "slot": self._public_slot_view(
                    slot,
                    now,
                    is_recommended=bool(best and best["slot_id"] == canonical),
                    is_active=(active_id == canonical),
                ),
                "recommended_slot": best,
                "failover": failover_info,
                "server_time": now.isoformat(),
            }

    def ingest_cli_output(
        self,
        slot_id: str,
        output_text: str,
        *,
        exit_code: int = 0,
        source: str = "codex_auto",
    ) -> Dict[str, Any]:
        """Inspect CLI stdout/stderr for rate-limit/reset/quota hints and persist state."""
        now = self._now()
        parsed = parse_quota_output(
            output_text, now=now, infer_missing=False
        )
        if parsed["rate_limited"]:
            return self.report(
                slot_id,
                rate_limited=True,
                remaining_pct=parsed["remaining_pct"],
                reset_at=parsed["reset_at"] or _UNSET,
                reason="cli_rate_limit_detected",
                source=source,
            )
        if parsed["remaining_pct"] is not None or parsed["reset_at"] is not None:
            kwargs: Dict[str, Any] = {
                "remaining_pct": parsed["remaining_pct"],
                "reason": "cli_quota_telemetry",
                "source": source,
            }
            if parsed["reset_at"] is not None:
                kwargs["reset_at"] = parsed["reset_at"]
            if exit_code == 0:
                kwargs["stage"] = QuotaStage.READY.value
            return self.report(slot_id, **kwargs)
        if exit_code == 0:
            return self.report(
                slot_id,
                stage=QuotaStage.READY.value,
                reason="cli_run_ok",
                source=source,
            )
        return {"slot": self.status()["slots"][normalize_slot_id(slot_id)], "failover": None}

    def _state_stat_sig(self) -> Optional[Tuple[int, int]]:
        try:
            st = self.state_path.stat()
            return (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            return None

    def readonly_status(self, *, ttl_s: float = 5.0) -> Dict[str, Any]:
        """Return a strictly read-only, TTL-cached entitlement snapshot with ZERO disk write side effects."""
        ttl = max(0.0, float(ttl_s))
        with self._lock:
            now_mono = self.probe_clock()
            disk_sig = self._state_stat_sig()
            cached = self._readonly_cache
            if (
                cached is not None
                and ttl > 0.0
                and (now_mono - cached[0]) <= ttl
                and cached[1] == disk_sig
            ):
                return json.loads(json.dumps(cached[2]))
            snap = self._build_status_unlocked(self._now(), read_only=True)
            self._readonly_cache = (now_mono, disk_sig, snap)
            return json.loads(json.dumps(snap))

    def status(self, *, read_only: bool = False) -> Dict[str, Any]:
        """Return aggregated status, grouped cards, pool totals, recommendations, and history."""
        if read_only:
            with self._lock:
                return self._build_status_unlocked(self._now(), read_only=True)
        with _interprocess_lock(self._lock):
            return self._build_status_unlocked(self._now(), read_only=False)

    def _build_status_unlocked(self, now: datetime, *, read_only: bool) -> Dict[str, Any]:
            doc = self._refresh_unlocked(now, probe=True, persist=(not read_only))
            rec_codex = self._select_from_doc(doc, "codex", now)
            rec_agy = self._select_from_doc(doc, "antigravity", now)
            rec_vm = self._select_from_doc(doc, "vm_antigravity", now)
            rec_ids = {
                item["slot_id"]
                for item in (rec_codex, rec_agy)
                if item is not None
            }
            # Keep active_slots aligned with a currently READY recommended slot if active went non-READY
            dirty_active = False
            for pool_key, rec in (("codex", rec_codex), ("antigravity", rec_agy)):
                curr_active = doc["active_slots"].get(pool_key)
                curr_slot = doc["slots"].get(curr_active or "")
                if (not curr_slot or not self._available(curr_slot)) and rec is not None:
                    doc["active_slots"][pool_key] = rec["slot_id"]
                    dirty_active = True
            if dirty_active and not read_only:
                self._save_unlocked(doc, now)

            active_ids = set(doc["active_slots"].values())
            slots_out: Dict[str, Dict[str, Any]] = {}
            groups: Dict[str, List[Dict[str, Any]]] = {
                "host_codex": [],
                "host_antigravity": [],
                "vm_antigravity": [],
            }
            low_alerts: List[Dict[str, Any]] = []

            for sid in ALL_SLOT_IDS:
                raw_slot = doc["slots"][sid]
                view = self._public_slot_view(
                    raw_slot,
                    now,
                    is_recommended=(sid in rec_ids),
                    is_active=sid in active_ids and self._available(raw_slot),
                )
                slots_out[sid] = view
                groups[view["group"]].append(view)
                if view["low_quota_warning"]:
                    low_alerts.append({
                        "slot_id": sid,
                        "label": view["label"],
                        "severity": view["low_quota_warning"],
                        "remaining_pct": view["remaining_pct"],
                    })

            def summarize_pool(slot_ids: Tuple[str, ...], recommended: Optional[Dict[str, Any]], active_key: Optional[str]) -> Dict[str, Any]:
                views = [slots_out[i] for i in slot_ids]
                ready_views = [v for v in views if v["available"]]
                known_views = [v for v in ready_views if v["remaining_pct"] is not None]
                usable_sum = round(sum(v["remaining_pct"] for v in known_views), 2)
                max_capacity = round(100.0 * len(slot_ids), 2)
                return {
                    "total_slots": len(slot_ids),
                    "ready_count": sum(1 for v in views if v["stage"] == QuotaStage.READY.value),
                    "available_count": len(ready_views),
                    "reported_available_count": len(known_views),
                    "warming_count": sum(1 for v in views if v["stage"] == QuotaStage.WARMING.value),
                    "cooldown_count": sum(1 for v in views if v["stage"] == QuotaStage.COOLDOWN.value),
                    "offline_count": sum(1 for v in views if v["stage"] == QuotaStage.OFFLINE.value),
                    "usable_remaining_pct_sum": usable_sum,
                    "max_capacity_pct": max_capacity,
                    "usable_utilization_pct": round((usable_sum / max_capacity) * 100.0, 2) if max_capacity else 0.0,
                    "active_slot_id": doc["active_slots"].get(active_key) if active_key else None,
                    "recommended_slot_id": recommended["slot_id"] if recommended else None,
                }

            return {
                "schema_version": 1,
                "server_time": now.isoformat(),
                "server_epoch": int(now.timestamp()),
                "updated_at": doc["updated_at"],
                "slots": slots_out,
                "items": [slots_out[sid] for sid in ALL_SLOT_IDS],
                "groups": groups,
                "pools": {
                    "codex": summarize_pool(("codex_1", "codex_2"), rec_codex, "codex"),
                    "antigravity": summarize_pool(("antigravity_host", "vm_1", "vm_2", "vm_3"), rec_agy, "antigravity"),
                    "overall": summarize_pool(ALL_SLOT_IDS, None, None),
                },
                "active_slots": dict(doc["active_slots"]),
                "recommended_slots": {
                    "codex": rec_codex,
                    "antigravity": rec_agy,
                    "vm_antigravity": rec_vm,
                },
                "low_quota_alerts": low_alerts,
                "history": list(reversed(doc.get("history", [])[-50:])),
            }


def select_best_slot(
    slot_type: str = "codex",
    *,
    runtime_dir: Optional[Path | str] = None,
    strategy: str = "hybrid",
    exclude_slots: Iterable[str] = (),
    record_activation: bool = False,
) -> Optional[Dict[str, Any]]:
    """Convenience entrypoint to select the best READY slot for ``slot_type``."""
    router = QuotaRouter(runtime_dir=runtime_dir)
    return router.select_best_slot(
        slot_type,
        strategy=strategy,
        exclude_slots=exclude_slots,
        record_activation=record_activation,
    )
