"""V4.0 Stage 1: GrokBot & codex-grok-bridge contract adapter and D-drive sandbox verifier.

Interacts with the pre-existing ``${USER_PROFILE}\\.grokbot\\codex-grok-bridge``
directory ONLY via read-only status/protocol inspection. Automated round-trip
and PowerShell lock tests execute inside an isolated D-drive ``bridge_sandbox``
directory, never mutating live bridge queues or leaking ``ownerToken``/secrets.
"""

from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

from .d_runtime import validate_d_managed_path
from .v40_conversation import sanitize_payload, sanitize_text
from .v40_workspace import _is_reparse_or_symlink, _path_is_within


DEFAULT_BRIDGE_ROOT = Path(r"${USER_PROFILE}\.grokbot\codex-grok-bridge")
DEFAULT_GROK_OPS_PATH = Path(r"${WORK_CACHE_ROOT}\GrokBotOps\grok_ops.py")
DEFAULT_PWSH_PATH = Path(
    r"${USER_PROFILE}\.cache\codex-runtimes\codex-primary-runtime\dependencies\native\powershell\pwsh.exe"
)
LOWER_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class BridgeContractError(ValueError):
    """Raised when a codex-grok-tasks/1 envelope or bridge path violates v0.2."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def _find_pwsh() -> Optional[str]:
    found = shutil.which("pwsh")
    if found:
        return found
    if DEFAULT_PWSH_PATH.is_file():
        return str(DEFAULT_PWSH_PATH)
    return None


def inspect_host_bridge(bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    """Read-only inspection of local ``codex-grok-bridge`` availability & lock state."""
    root = Path(bridge_root or DEFAULT_BRIDGE_ROOT)
    protocol_file = root / "protocol-v0.2.md"
    lock_helper = root / "tools" / "bridge-lock.ps1"
    confirmed_file = root / "connection-confirmed.json"
    gates_file = root / "automation-gates-report.json"
    pwsh_exe = _find_pwsh()

    present = root.is_dir() and not _is_reparse_or_symlink(root)
    to_codex_count = 0
    to_grok_count = 0
    results_count = 0
    confirmed_status = None
    lock_status: Dict[str, Any] = {"codex": "unknown", "grok-bot": "unknown"}

    if present:
        with suppress(OSError):
            to_codex_count = sum(1 for p in (root / "tasks" / "to-codex").glob("*.json") if p.is_file())
            to_grok_count = sum(1 for p in (root / "tasks" / "to-grok").glob("*.json") if p.is_file())
            results_count = sum(1 for p in (root / "results").glob("*.json") if p.is_file())
        if confirmed_file.is_file():
            with suppress(OSError, ValueError):
                confirmed_status = json.loads(confirmed_file.read_text(encoding="utf-8-sig")).get("status")
        if pwsh_exe and lock_helper.is_file():
            for recip in ("codex", "grok-bot"):
                with suppress(OSError, ValueError, subprocess.SubprocessError):
                    proc = subprocess.run(
                        [
                            pwsh_exe,
                            "-NoProfile",
                            "-NonInteractive",
                            "-File",
                            str(lock_helper),
                            "-Action",
                            "Status",
                            "-Recipient",
                            recip,
                            "-BridgeRoot",
                            str(root),
                        ],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=8,
                        shell=False,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
                        lock_status[recip] = parsed.get("status", "unknown")

    return {
        "bridge_root": str(root),
        "present": present,
        "protocol_v02_present": protocol_file.is_file(),
        "lock_helper_present": lock_helper.is_file(),
        "gates_report_present": gates_file.is_file(),
        "grok_ops_helper_present": DEFAULT_GROK_OPS_PATH.is_file(),
        "pwsh_path": pwsh_exe,
        "confirmed_connection_status": confirmed_status,
        "inbox_counts": {
            "to_codex": to_codex_count,
            "to_grok": to_grok_count,
            "results": results_count,
        },
        "lock_status": lock_status,
        "live_client_verification": "真实 GrokBot 待验证 (未写入真实桥收件箱，无当轮真实客户端新回执)",
        "quota_status": "unknown (无自动远程额度接口，待用户/本地快照验证)",
    }


def evaluate_grok_quota_snapshot(snapshot: Dict[str, Any], now: Optional[datetime] = None) -> Dict[str, Any]:
    """Mirror ``GrokBotOps/grok_ops.py`` reserve-last-10% and freshness rules cleanly."""
    ref_now = now or datetime.now(timezone.utc)
    if not isinstance(snapshot, dict):
        return {"allowed": False, "mode": "unknown", "reason": "quota_invalid_or_missing"}
    try:
        used = snapshot["used_percent"]
        if isinstance(used, bool) or not isinstance(used, (float, int)) or not math.isfinite(used) or not 0 <= used <= 100:
            raise ValueError("invalid percentage")
        raw_ts = str(snapshot["checked_at"]).strip()
        if raw_ts.endswith("Z"):
            raw_ts = raw_ts[:-1] + "+00:00"
        stamp = datetime.fromisoformat(raw_ts)
        if stamp.utcoffset() is None:
            raise ValueError("timezone required")
        age = (ref_now - stamp).total_seconds()
        if age < 0 or age > 900:
            return {"allowed": False, "mode": "unknown", "reason": "quota_snapshot_stale_or_future"}
        if snapshot.get("pool") != "GrokBot Premium":
            raise ValueError("wrong pool")
        if not snapshot.get("source"):
            raise ValueError("source required")
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"allowed": False, "mode": "unknown", "reason": "quota_invalid_or_missing"}
    if used >= 90:
        return {"allowed": False, "mode": "reserve", "reason": "preserve_last_10_percent", "used_percent": used}
    return {
        "allowed": True,
        "mode": "economy" if used >= 70 else "normal",
        "used_percent": used,
        "reason": "ok",
    }


def _ensure_safe_bridge_path(raw_path: str, allowed_root: Path) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise BridgeContractError("INVALID_BRIDGE_PATH", repr(raw_path))
    p = Path(raw_path)
    if not p.is_absolute():
        raise BridgeContractError("ABSOLUTE_PATH_REQUIRED", raw_path)
    abs_root = Path(os.path.abspath(str(allowed_root)))
    abs_target = Path(os.path.abspath(str(p)))
    for node in [abs_target] + list(abs_target.parents):
        if str(node) == node.anchor:
            continue
        if _is_reparse_or_symlink(node):
            raise BridgeContractError("REPARSE_POINT_FORBIDDEN", str(node))
        if node == abs_root:
            break
    real_root = os.path.realpath(str(abs_root))
    real_target = os.path.realpath(str(abs_target))
    if not _path_is_within(real_target, real_root):
        raise BridgeContractError("OUTSIDE_BRIDGE_ROOT", real_target)
    return Path(real_target)


def validate_bridge_task_envelope(payload: Dict[str, Any], *, bridge_root: Optional[Path] = None) -> Dict[str, Any]:
    """Validate a ``codex-grok-tasks/1`` task packet per protocol v0.2."""
    if not isinstance(payload, dict):
        raise BridgeContractError("INVALID_JSON_OBJECT")
    if payload.get("protocol") != "codex-grok-tasks/1":
        raise BridgeContractError("INVALID_PROTOCOL", str(payload.get("protocol")))
    tid = payload.get("id")
    if not isinstance(tid, str) or not LOWER_UUID_RE.fullmatch(tid):
        raise BridgeContractError("INVALID_TASK_UUID", str(tid))
    sender, recip = payload.get("from"), payload.get("to")
    if sender not in ("grok-bot", "codex") or recip not in ("grok-bot", "codex") or sender == recip:
        raise BridgeContractError("INVALID_ROUTING", f"{sender}->{recip}")
    handoffs = payload.get("handoffs_remaining")
    if isinstance(handoffs, bool) or not isinstance(handoffs, int) or handoffs < 0:
        raise BridgeContractError("INVALID_HANDOFFS_REMAINING", str(handoffs))
    for list_field in ("instructions", "inputs", "acceptance", "allowed_write_files", "allowed_write_directories"):
        val = payload.get(list_field)
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise BridgeContractError("INVALID_LIST_FIELD", list_field)
    if not payload.get("title") or not isinstance(payload["title"], str):
        raise BridgeContractError("MISSING_TITLE")
    if bridge_root is not None:
        for p_item in payload["inputs"] + payload["allowed_write_files"] + payload["allowed_write_directories"]:
            _ensure_safe_bridge_path(p_item, bridge_root)
    return sanitize_payload(payload)[0]


def make_outbound_bridge_task(
    *,
    bridge_root: Path,
    title: str,
    instructions: List[str],
    acceptance: List[str],
    inputs: Optional[List[str]] = None,
    from_actor: str = "grok-bot",
    to_actor: str = "codex",
    parent_task_id: Optional[str] = None,
    handoffs_remaining: int = 0,
    task_uuid: Optional[str] = None,
) -> Tuple[Dict[str, Any], Path]:
    tid = (task_uuid or str(uuid4())).lower()
    if not LOWER_UUID_RE.fullmatch(tid):
        raise BridgeContractError("INVALID_TASK_UUID", tid)
    sub = "tasks/to-codex" if to_actor == "codex" else "tasks/to-grok"
    task_path = _ensure_safe_bridge_path(str(bridge_root / sub / f"{tid}.json"), bridge_root)
    result_file = _ensure_safe_bridge_path(str(bridge_root / "results" / f"{tid}.json"), bridge_root)
    artifact_file = _ensure_safe_bridge_path(str(bridge_root / "artifacts" / f"review-{tid}.json"), bridge_root)
    clean_title, _ = sanitize_text(title)
    clean_instr = [sanitize_text(x)[0] for x in instructions]
    clean_acc = [sanitize_text(x)[0] for x in acceptance]
    packet = {
        "protocol": "codex-grok-tasks/1",
        "id": tid,
        "from": from_actor,
        "to": to_actor,
        "parent_task_id": parent_task_id,
        "handoffs_remaining": int(handoffs_remaining),
        "title": clean_title,
        "instructions": clean_instr,
        "inputs": list(inputs or []),
        "acceptance": clean_acc,
        "allowed_write_files": [str(artifact_file), str(result_file)],
        "allowed_write_directories": [],
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    return packet, task_path


def write_no_overwrite(target: Path, content: str) -> Path:
    """Publish complete JSON without overwriting a concurrent publisher."""
    if target.exists():
        raise BridgeContractError("TARGET_ALREADY_EXISTS", str(target))
    target.parent.mkdir(parents=True, exist_ok=True)
    json.loads(content)
    handle = NamedTemporaryFile(dir=target.parent, prefix="j-", suffix=".tmp", delete=False)
    tmp = Path(handle.name)
    try:
        with handle:
            handle.write(content.encode("utf-8"))
        json.loads(tmp.read_text(encoding="utf-8"))
        if os.name == "nt":
            os.rename(tmp, target)  # Windows fails if the destination exists.
        else:
            os.link(tmp, target)
    except FileExistsError as exc:
        raise BridgeContractError("TARGET_ALREADY_EXISTS", str(target)) from exc
    finally:
        tmp.unlink(missing_ok=True)
    return target


def run_isolated_d_bridge_roundtrip(sandbox_bridge_root: Path) -> Dict[str, Any]:
    """Run a bounded v0.2 bridge contract & optional pwsh lock check strictly inside D: sandbox."""
    validated_root = validate_d_managed_path(sandbox_bridge_root, None, require_drive="D:")
    for sub in ("tasks/to-grok", "tasks/to-codex", "results", "artifacts", ".locks"):
        (validated_root / sub).mkdir(parents=True, exist_ok=True)

    pwsh_exe = _find_pwsh()
    host_lock_helper = DEFAULT_BRIDGE_ROOT / "tools" / "bridge-lock.ps1"
    lock_test = {"executed": False, "acquire_exit": None, "status_exit": None, "release_exit": None}
    task_uuid = str(uuid4()).lower()

    if pwsh_exe and host_lock_helper.is_file():
        acq = subprocess.run(
            [
                pwsh_exe,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(host_lock_helper),
                "-Action",
                "Acquire",
                "-Recipient",
                "codex",
                "-TaskId",
                task_uuid,
                "-BridgeRoot",
                str(validated_root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            shell=False,
        )
        lock_test["executed"] = True
        lock_test["acquire_exit"] = acq.returncode
        owner_token = None
        if acq.returncode == 0 and acq.stdout.strip():
            acq_json = json.loads(acq.stdout.strip().splitlines()[-1])
            owner_token = acq_json.get("ownerToken")
            lock_test["acquire_status"] = acq_json.get("status")
        st = subprocess.run(
            [
                pwsh_exe,
                "-NoProfile",
                "-NonInteractive",
                "-File",
                str(host_lock_helper),
                "-Action",
                "Status",
                "-Recipient",
                "codex",
                "-BridgeRoot",
                str(validated_root),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            shell=False,
        )
        lock_test["status_exit"] = st.returncode
        if st.returncode == 0 and st.stdout.strip():
            lock_test["held_status"] = json.loads(st.stdout.strip().splitlines()[-1]).get("status")
        if owner_token:
            rel = subprocess.run(
                [
                    pwsh_exe,
                    "-NoProfile",
                    "-NonInteractive",
                    "-File",
                    str(host_lock_helper),
                    "-Action",
                    "Release",
                    "-Recipient",
                    "codex",
                    "-TaskId",
                    task_uuid,
                    "-OwnerToken",
                    owner_token,
                    "-BridgeRoot",
                    str(validated_root),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                shell=False,
            )
            lock_test["release_exit"] = rel.returncode
            if rel.returncode == 0 and rel.stdout.strip():
                lock_test["release_status"] = json.loads(rel.stdout.strip().splitlines()[-1]).get("status")
        # Never expose ownerToken in return payload

    packet, task_path = make_outbound_bridge_task(
        bridge_root=validated_root,
        title="Stage1 D-Drive Bridge Contract Smoke",
        instructions=["Verify protocol-v0.2 envelope and non-overwrite result publication inside D: sandbox."],
        acceptance=["Result JSON written cleanly with SHA-256 artifact and sanitized summary."],
        task_uuid=task_uuid,
    )
    validate_bridge_task_envelope(packet, bridge_root=validated_root)
    write_no_overwrite(task_path, json.dumps(packet, ensure_ascii=False, indent=2) + "\n")

    art_path = Path(packet["allowed_write_files"][0])
    write_no_overwrite(
        art_path,
        json.dumps({"task_id": task_uuid, "verified_in_d_sandbox": True}, ensure_ascii=False, indent=2) + "\n",
    )
    art_sha = hashlib.sha256(art_path.read_bytes()).hexdigest()

    res_path = Path(packet["allowed_write_files"][1])
    res_obj = {
        "protocol": "codex-grok-tasks/1",
        "task_id": task_uuid,
        "from": "codex",
        "to": "grok-bot",
        "status": "completed",
        "summary": "Sandbox bridge contract & atomic write verified on D-drive.",
        "artifacts": [str(art_path)],
        "artifact_sha256": {str(art_path): art_sha},
        "follow_up_task_ids": [],
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    res_clean, _ = sanitize_payload(res_obj)
    write_no_overwrite(res_path, json.dumps(res_clean, ensure_ascii=False, indent=2) + "\n")

    return {
        "ok": True,
        "sandbox_bridge_root": str(validated_root),
        "task_uuid": task_uuid,
        "task_file": str(task_path),
        "result_file": str(res_path),
        "artifact_sha256": art_sha,
        "lock_test": lock_test,
    }
