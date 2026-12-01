"""Fail-closed network readiness, reset and profile rollback."""

import hmac
from urllib.parse import unquote

import yaml

from orchestrator.fleet.files import atomic_bytes, checked
from orchestrator.fleet.models import mask_ip, proxy_parts


def clash_profile(config):
    parts = proxy_parts(config.proxy_uri)
    proxy = {"name": "fleet", "type": parts.scheme.replace("socks5h", "socks5").replace("https", "http"),
             "server": parts.hostname, "port": parts.port}
    if parts.scheme == "https":
        proxy["tls"] = True
    for key in ("username", "password"):
        value = getattr(parts, key)
        if value is not None:
            proxy[key] = unquote(value)
    return {"mode": "global", "mixed-port": config.local_probe_port, "bind-address": "127.0.0.1",
            "allow-lan": False, "tun": {"enable": True, "auto-route": True,
                                      "strict-route": True, "auto-detect-interface": True},
            "proxies": [proxy], "proxy-groups": [{"name": "GLOBAL", "type": "select",
                                                "proxies": ["fleet"]}], "rules": ["MATCH,fleet"]}


class ReconcileError(ValueError):
    def __init__(self, rolled_back):
        self.rolled_back = rolled_back
        super().__init__("Readiness probe failed")


class Reconciler:
    def __init__(self, local, adapter, report, *, mounts, clock_mount=None):
        self.profile = checked(local / "fleet_profile.yaml")
        self.last_good = checked(local / "last_good_profile.yaml")
        self.adapter, self.report, self.mounts = adapter, report, tuple(mounts)
        self.clock_mount = clock_mount

    def _mount(self, path):
        if not self.adapter.mounted(path):
            for _ in range(3):
                self.adapter.reconnect(path)
                if self.adapter.mounted(path):
                    return
            self.report("MOUNT_UNAVAILABLE")
            raise ValueError("Guest share unavailable")

    def preflight(self):
        self.adapter.fence()
        if self.clock_mount is not None:
            self._mount(self.clock_mount)
        if abs(self.adapter.clock_skew()) > 30:
            self.adapter.calibrate_clock()
            if abs(self.adapter.clock_skew()) > 30:
                raise ValueError("Guest clock remains out of tolerance")
            self.report("CLOCK_ADJUSTED")
        for path in self.mounts:
            self._mount(path)

    def _probe(self, config):
        try:
            result = self.adapter.probe(config)
        except (OSError, ValueError):
            return None
        if not result or not result["node_matches"] or not result["timezone_matches"]:
            return None
        return mask_ip(result["ip"]), result["latency_ms"]

    def apply(self, config):
        if not hmac.compare_digest(config.digest(), config.sha256):
            raise ValueError("Desired configuration integrity check failed")
        baseline = self.last_good.read_bytes() if self.last_good.is_file() else None
        try:
            atomic_bytes(self.profile, yaml.safe_dump(clash_profile(config), allow_unicode=True).encode("utf-8"))
            self.adapter.reload_profile(self.profile)
            self.adapter.set_timezone(config.timezone)
            result = self._probe(config)
            if result is None:
                self.adapter.restart_tun()
                self.adapter.reload_profile(self.profile)
                result = self._probe(config)
                if result is not None:
                    self.report("TUN_RECOVERED")
            if result is None:
                raise ValueError("Network probe failed")
            atomic_bytes(self.last_good, self.profile.read_bytes())
            return result
        except (OSError, ValueError, KeyError, TypeError):
            self.adapter.fence()
            if baseline is not None:
                atomic_bytes(self.profile, baseline)
                self.adapter.reload_profile(self.profile)
            else:
                self.profile.unlink(missing_ok=True)
            raise ReconcileError(baseline is not None) from None
