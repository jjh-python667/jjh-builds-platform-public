"""Non-destructive prechecks for 18767 publish and cold-start recovery.

These helpers inspect health, optional bind addresses, shutdown capability,
and Studio fingerprint compatibility. They never POST /warmup, never start a
VM, and never activate or roll back a live release by themselves.
"""
from __future__ import annotations

import errno
import socket


OPTIONAL_PROBE_ADDRESS = "<REDACTED_IP>"
OPTIONAL_PROBE_PORT = 18999
HEALTH_STREAK = 3


def interpret_shutdown_probe(status_code, body=None):
    """Classify a non-destructive shutdown probe. Do not treat this as a drain."""
    payload = body if isinstance(body, dict) else {}
    if status_code == 200 and payload.get("enabled") is True:
        return {
            "drain_method": "authenticated_post",
            "shutdown_enabled": True,
            "draining": bool(payload.get("draining")),
            "code": None,
        }
    if status_code == 401:
        return {
            "drain_method": "supervisor_signal",
            "shutdown_enabled": False,
            "draining": False,
            "code": "AUTH_REQUIRED",
        }
    if status_code == 403:
        return {
            "drain_method": "abort",
            "shutdown_enabled": None,
            "draining": False,
            "code": "FORBIDDEN",
        }
    if status_code in {404, 405}:
        return {
            "drain_method": "supervisor_signal",
            "shutdown_enabled": False,
            "draining": False,
            "code": "SHUTDOWN_ROUTE_UNAVAILABLE",
        }
    return {
        "drain_method": "abort",
        "shutdown_enabled": None,
        "draining": False,
        "code": f"SHUTDOWN_PROBE_{status_code}",
    }


def probe_bind(address, port=0, *, opener=None):
    """Return whether an optional listen address is assigned, without starting a service."""
    binder = opener or socket.socket
    sock = binder(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((address, port))
        return {"assigned": True, "error": None}
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if exc.errno in {errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT} or winerror == 10049:
            return {"assigned": False, "error": "EADDRNOTAVAIL"}
        if exc.errno == errno.EADDRINUSE or winerror == 10048:
            return {"assigned": True, "error": None}
        raise
    finally:
        try:
            sock.close()
        except OSError:
            pass


def optional_listen_status(address=OPTIONAL_PROBE_ADDRESS, port=OPTIONAL_PROBE_PORT, *, assigned=None, error=None):
    return {
        "optional": "vm_chrome_probe",
        "address": address,
        "port": port,
        "assigned": assigned,
        "error": error,
        "degrade_ok": assigned is False,
        "blocks_cold_start": False if assigned is False else None,
    }


def fingerprint_match(status_doc, backend_api, backend_commit):
    """Compare a Studio status document with the running backend identity."""
    if not isinstance(status_doc, dict):
        return {"ok": False, "code": "STUDIO_STATUS_UNAVAILABLE", "current": None, "compatible": False}
    current = status_doc.get("release")
    items = {item.get("id"): item for item in status_doc.get("items") or [] if isinstance(item, dict)}
    current_item = items.get(current) if current else None
    compatible = bool(
        current
        and current_item is not None
        and current_item.get("compatible") is True
        and current_item.get("backend_api", status_doc.get("backend_api")) == backend_api
        and current_item.get("backend_commit", status_doc.get("backend_commit")) == backend_commit
    )
    if current and status_doc.get("backend_api") == backend_api and status_doc.get("backend_commit") == backend_commit:
        if current_item is None:
            compatible = False
    return {
        "ok": compatible,
        "code": None if compatible else "STUDIO_BACKEND_INCOMPATIBLE",
        "current": current,
        "compatible": compatible,
        "backend_api": backend_api,
        "backend_commit": backend_commit,
    }


def health_streak(samples, required=HEALTH_STREAK):
    """Count trailing consecutive healthy observations of a stable new PID."""
    streak = 0
    pid = None
    for sample in samples:
        current = sample.get("pid")
        ok = bool(sample.get("ok")) and sample.get("status") == 200
        if not ok or not current or current == sample.get("old_pid"):
            streak = 0
            pid = None
            continue
        if pid is not None and current != pid:
            streak = 1
            pid = current
            continue
        pid = current
        streak += 1
    return {
        "ready": streak >= required,
        "streak": streak,
        "required": required,
        "pid": pid if streak else None,
        "code": None if streak >= required else "NEW_PROCESS_NOT_READY",
    }


def decide_rollback(new_process_ready, fingerprint_ok, *, shutdown_ok=True):
    reasons = []
    if not shutdown_ok:
        reasons.append("SHUTDOWN_UNAVAILABLE")
    if not new_process_ready:
        reasons.append("NEW_PROCESS_NOT_READY")
    if not fingerprint_ok:
        reasons.append("STUDIO_BACKEND_INCOMPATIBLE")
    if "NEW_PROCESS_NOT_READY" in reasons:
        action = "rollback"
    elif "STUDIO_BACKEND_INCOMPATIBLE" in reasons:
        action = "hold"
    elif reasons:
        action = "hold"
    else:
        action = "proceed"
    return {"action": action, "reasons": reasons}


def summarize_precheck(*, health, shutdown, optional, fingerprint):
    problems = []
    if not health:
        problems.append("HEALTHZ_FAILED")
    if shutdown.get("drain_method") == "abort":
        problems.append(shutdown.get("code") or "SHUTDOWN_PROBE_FAILED")
    if shutdown.get("draining"):
        problems.append("SHUTDOWN_ALREADY_IN_PROGRESS")
    if fingerprint is not None and not fingerprint.get("ok"):
        problems.append(fingerprint.get("code") or "STUDIO_BACKEND_INCOMPATIBLE")
    report = {
        "healthz": bool(health),
        "shutdown": shutdown,
        "optional_services": optional,
        "fingerprint": fingerprint,
        "ok": not problems,
        "problems": problems,
    }
    return report
