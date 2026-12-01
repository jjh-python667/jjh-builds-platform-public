"""Provision encrypted first-boot settings for newly cloned guests."""
import base64
import json
import re
import subprocess

from .dual_track import parse_proxy_address
from .service import APIError

ZONES = {"America/Los_Angeles": "Pacific Standard Time", "America/New_York": "Eastern Standard Time",
         "Asia/Tokyo": "Tokyo Standard Time", "Asia/Singapore": "Singapore Standard Time",
         "Asia/Shanghai": "China Standard Time", "UTC": "UTC", "Etc/UTC": "UTC"}


def guest_config(body, zone):
    if zone not in ZONES:
        raise APIError(400, "VM_GUEST_TIMEZONE_UNSUPPORTED")
    address = body.get("guest_proxy_address", "")
    username = body.get("guest_proxy_user", "")
    password = body.get("guest_proxy_password", "")
    if (not all(isinstance(v, str) and len(v) <= 320 for v in (address, username, password))
            or any(not c.isprintable() for c in username + password)
            or bool(username) != bool(password) or (username and not address)):
        raise APIError(400, "VM_GUEST_PROXY_INVALID")
    if not address:
        return {"zone": ZONES[zone], "config": ""}, ""
    scheme, host, port = parse_proxy_address(address)
    if scheme not in ("socks5", "http"):
        raise APIError(400, "VM_GUEST_PROXY_INVALID")
    node = dict(name="JJH", type=scheme, server=host, port=port)
    if username:
        node.update(username=username, password=password)
    config = {"mode": "global", "mixed-port": 17897, "allow-lan": False, "log-level": "silent",
              "tun": {"enable": True, "device": "JJH-TUN", "stack": "mixed", "auto-route": True,
                      "strict-route": True, "auto-detect-interface": True},
              "proxies": [node], "proxy-groups": [{"name": "GLOBAL", "type": "select", "proxies": ["JJH"]}]}
    return {"zone": ZONES[zone], "config": json.dumps(config, ensure_ascii=True)}, host


def prepare_guest(body, zone, tools_root, powershell):
    payload, host = guest_config(body, zone)
    try:
        release = json.loads((tools_root / "base-release.json").read_text(encoding="ascii"))
        snapshot, certificate = release["snapshot"], release["certificate"]
        if (not re.fullmatch(r"JJH-Ready-\d{8}-\d{6}", snapshot)
                or not re.fullmatch(r"[A-Za-z0-9+/=]{200,5000}", certificate)):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError):
        raise APIError(503, "VM_GUEST_BASE_NOT_READY") from None
    script = ("$ErrorActionPreference='Stop'; $v=[Console]::In.ReadToEnd()|ConvertFrom-Json; "
              "$c=[Security.Cryptography.X509Certificates.X509Certificate2]::new("
              "[Convert]::FromBase64String($v.certificate)); Protect-CmsMessage -To $c -Content $v.payload")
    try:
        result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", script],
                                input=json.dumps({"certificate": certificate, "payload": json.dumps(payload)}),
                                text=True, capture_output=True, check=True, timeout=12)
        value = result.stdout.strip()
        if not value.startswith("-----BEGIN CMS-----"):
            raise ValueError
        wire = base64.b64encode(value.encode("ascii")).decode("ascii")
        chunks = [wire[i:i + 700] for i in range(0, len(wire), 700)]
        if not 1 <= len(chunks) <= 16:
            raise ValueError
    except (ValueError, OSError, subprocess.SubprocessError):
        raise APIError(503, "VM_GUEST_ENCRYPT_FAILED") from None
    return snapshot, chunks, host


def send_guest_config(run, vbox, name, chunks):
    for index, value in enumerate(chunks):
        run([vbox, "guestproperty", "set", name, f"/JJH/Provision/{index}", value,
             "--flags", "TRANSIENT,RDONLYGUEST"], 8)
    run([vbox, "guestproperty", "set", name, "/JJH/ProvisionCount", str(len(chunks)),
         "--flags", "TRANSIENT,RDONLYGUEST"], 8)

