"""Authoritative three-machine configuration and lifecycle supervision."""

import ctypes
import json
import os
import re
from datetime import datetime, timedelta
from threading import RLock
from urllib.parse import unquote
from uuid import uuid4

from orchestrator.core.event_bus import PlatformEvent

from .failover import (
    AT_REST, PIPELINE_MEMORY_GIB, SERIAL_MEMORY_GIB, HandoffLease, WakeBlocked, available_gib,
    transition, wait_for,
)
from .files import FleetBus, atomic_json, checked, read_json
from .incidents import DETAILS, IncidentArchive, incident
from .models import LifecycleStage as Stage
from .models import SyncState, VMDesiredConfig, VMReportedStatus, VM_IDS, proxy_parts, utcnow

EDITABLE = {"vm_name", "priority", "node_label", "proxy_uri", "local_probe_port", "timezone",
            "warming_policy", "auto_failover_enabled"}
KNOWN_APPS = {"Clash Verge Rev", "Antigravity", "Fingerprint Browser", "Runtime"}
FAULTS = {"HEARTBEAT_STALE", "MOUNT_UNAVAILABLE", "RECONCILE_FAILED", "DISPATCH_FAILED",
          "AUTH_CHALLENGE", "VERIFY_FAILED"}


class FleetController:
    def __init__(self, root, secret_path, workspace, host, bus, *, proxy_probe, memory,
                 notify=lambda row, screenshot: None, clock=utcnow, heartbeat_timeout_s=30,
                 operation_timeout=60, cooldown_seconds=600):
        self.root = checked(root)
        self.secret_path = checked(secret_path)
        self.shares = FleetBus(self.root / "vm_bus")
        self.state_path = self.root / "state" / "fleet.json"
        self.host, self.bus = host, bus
        self.probe, self.memory, self.clock = proxy_probe, memory, clock
        self.started_at = clock()
        self.heartbeat_timeout_s, self.operation_timeout = heartbeat_timeout_s, operation_timeout
        self.cooldown_seconds = cooldown_seconds
        self.lease = HandoffLease(checked(workspace), clock=clock)
        self.lock = RLock()
        self.archive = IncidentArchive(self.root, self.shares, bus, notify)
        self.observations = {}
        self.alerts = set()
        self.state = read_json(self.state_path, {})

    def _slot(self, vm_id):
        if vm_id not in VM_IDS:
            raise ValueError("Invalid fleet slot")
        return self.state.setdefault(vm_id, {})

    def _save_state(self):
        atomic_json(self.state_path, self.state)

    def emit(self, vm_id, state, metadata=None):
        self.bus.emit(PlatformEvent("fleet", uuid4().hex, node_id=vm_id, worker="fleet",
                                    action=state.lower(), status=state, payload={"metadata": metadata or {}}))

    def _report_incident(self, vm_id, code):
        key = vm_id, code
        if key not in self.alerts:
            self.archive.record(incident(vm_id, code))
            self.alerts.add(key)

    def configs(self):
        saved = read_json(self.secret_path, {})
        if not isinstance(saved, dict) or set(saved) - set(VM_IDS):
            raise ValueError("Invalid fleet secret file")
        configs = {}
        for priority, vm_id in enumerate(VM_IDS, 1):
            config = VMDesiredConfig.model_validate(saved.get(vm_id, dict(
                vm_id=vm_id, vm_name=f"VM-{priority}", priority=priority,
                node_label=f"Node {priority}", proxy_uri="", issued_at=self.started_at)))
            if config.vm_id != vm_id:
                raise ValueError("Invalid fleet secret slot")
            configs[vm_id] = config
        return configs

    def _publish(self, config):
        self.shares.prepare(config.vm_id)
        atomic_json(self.shares.desired(config.vm_id), config.model_dump(mode="json"))

    def _save_config(self, configs, config):
        config = config.sealed()
        configs[config.vm_id] = config
        atomic_json(self.secret_path, {vm_id: item.model_dump(mode="json")
                                      for vm_id, item in configs.items()})
        self._publish(config)
        self.emit(config.vm_id, "CONFIG_PUBLISHED", {"config_version": config.config_version})
        return config

    def configure(self, vm_id, patch):
        with self.lock:
            self._slot(vm_id)
            if set(patch) - EDITABLE:
                raise ValueError("Unknown fleet configuration field")
            configs = self.configs()
            current = configs[vm_id]
            values = current.model_dump()
            changes = dict(patch)
            if changes.get("proxy_uri") == "":
                changes.pop("proxy_uri")
            for field in ("vm_name", "node_label"):
                if field in changes and isinstance(changes[field], str) and "://" in changes[field]:
                    raise ValueError("Invalid fleet display field")
            values.update(changes)
            values.update(config_version=current.config_version + 1, issued_at=self.clock())
            revised = VMDesiredConfig.model_validate(values)
            if not revised.proxy_uri or not self.probe(revised.proxy_uri):
                raise ValueError("Proxy probe failed")
            # Assigning a used priority swaps the two ranks in the same authoritative write.
            swapped = None
            if revised.priority != current.priority:
                swapped = next((item for item in configs.values()
                                if item.vm_id != vm_id and item.priority == revised.priority), None)
                if swapped:
                    swapped = swapped.model_copy(update={"priority": current.priority,
                        "config_version": swapped.config_version + int(bool(swapped.config_version)),
                        "issued_at": self.clock()}).sealed()
                    configs[swapped.vm_id] = swapped
            config = self._save_config(configs, revised)
            if swapped and swapped.config_version:
                self._publish(swapped)
                self.emit(swapped.vm_id, "CONFIG_PUBLISHED", {"config_version": swapped.config_version})
            return self._public(config, configs)

    def _command(self, vm_id, command, **extra):
        configs = self.configs()
        current = configs[vm_id]
        if not current.proxy_uri:
            raise ValueError("Configure the VM proxy first")
        config = current.model_copy(update={"command": command, "command_id": uuid4().hex,
                                            "issued_at": self.clock(), **extra})
        return self._save_config(configs, config)

    def _guest(self, vm_id, *, report_error=True):
        try:
            document = read_json(self.shares.reported(vm_id))
            return VMReportedStatus.model_validate(document) if document is not None else None
        except (OSError, ValueError):
            if report_error:
                self._report_incident(vm_id, "REPORT_INVALID")
            return None

    def _fresh(self, report):
        return bool(report and abs((self.clock() - report.heartbeat_at).total_seconds())
                    <= self.heartbeat_timeout_s)

    def _stale(self, power, config, report):
        if power != "running" or self._fresh(report):
            return False
        awaiting_boot = not report or (config.command in {"verify", "wake"}
                                      and report.command_id != config.command_id)
        return not awaiting_boot or (self.clock() - config.issued_at).total_seconds() > self.heartbeat_timeout_s

    def _ack(self, config, predicate, *, require_applied=True):
        def check():
            report = self._guest(config.vm_id)
            if (self._fresh(report) and report.command_id == config.command_id
                    and (not require_applied or report.applied_version == config.config_version)
                    and predicate(report)):
                return report
            return None

        return wait_for(check, self.operation_timeout)

    def _drain(self, vm_id):
        if not self._fresh(self._guest(vm_id)):
            return False
        config = self._command(vm_id, "drain")
        try:
            self._ack(config, lambda report: report.drained, require_applied=False)
        except TimeoutError:
            return False
        self.emit(vm_id, "DRAINED")
        return True

    def _power(self, *, allow_unknown=False):
        states = {}
        for vm_id in VM_IDS:
            try:
                states[vm_id] = self.host.state(vm_id)
            except (OSError, ValueError):
                if allow_unknown:
                    states[vm_id] = "unknown"
                    continue
                self._report_incident(vm_id, "POWER_STATE_UNKNOWN")
                raise
            if not allow_unknown:
                self.alerts.discard((vm_id, "POWER_STATE_UNKNOWN"))
        return states

    def _fail(self, vm_id):
        state = self._slot(vm_id)
        now = self.clock()
        last_failure = state.get("last_failure")
        recent = last_failure and now - datetime.fromisoformat(last_failure) < timedelta(seconds=self.cooldown_seconds)
        state["failures"] = (state.get("failures", 0) if recent else 0) + 1
        state["last_failure"] = now.isoformat()
        if state["failures"] >= 2:
            state["cooldown_until"] = (now + timedelta(seconds=self.cooldown_seconds)).isoformat()
        self._save_state()

    def _eligible(self, vm_id, config):
        saved = self._slot(vm_id)
        cooldown = saved.get("cooldown_until")
        report = self._guest(vm_id)
        return bool(config.auto_failover_enabled and config.proxy_uri and report and
                    config.command not in {"unquarantine", "verify"} and not saved.get("quarantined")
                    and (not cooldown or datetime.fromisoformat(cooldown) <= self.clock())
                    and (report.cooldown_until is None or report.cooldown_until <= self.clock())
                    and (report.lifecycle_stage == Stage.PRODUCTION or
                         (config.warming_policy.allow_failover and
                          (report.lifecycle_stage == Stage.WARMING or config.golden_verified
                           and report.lifecycle_stage == Stage.VERIFYING))))

    def failover(self):
        with self.lock:
            power = self._power()
            moving = [vm_id for vm_id, value in power.items() if value not in AT_REST]
            owner = self.lease.read()["owner_vm_id"]
            origin = (moving or [owner or VM_IDS[0]])[0]
            if len(moving) > 1 or any(power[vm_id] not in {"running", "paused"} for vm_id in moving):
                self._report_incident(origin, "FAILOVER_FAILED")
                raise ValueError("VM power state is unsafe for switching")
            memory = available_gib(self.memory)
            if memory is None or memory < SERIAL_MEMORY_GIB:
                self._report_incident(origin, "MEMORY_CIRCUIT_OPEN")
                return {"status": "BLOCKED", "reason": "MEMORY_CIRCUIT_OPEN"}
            self.alerts.discard((origin, "MEMORY_CIRCUIT_OPEN"))
            configs = self.configs()
            ordered = sorted(VM_IDS, key=lambda vm_id: configs[vm_id].priority)
            source = moving[0] if moving else owner
            if source in ordered:
                index = ordered.index(source)
                ordered = ordered[index + 1:] + ordered[:index]
            for target in ordered:
                if power[target] not in AT_REST or not self._eligible(target, configs[target]):
                    continue
                wake = self._command(target, "wake")
                stages = {Stage.PRODUCTION}
                if wake.warming_policy.allow_failover:
                    stages.add(Stage.WARMING)
                try:
                    grant = transition(self.host, self.lease, source, target, memory=self.memory,
                                       drain=self._drain, ready=lambda _: self._ack(
                                           wake, lambda report: report.sync_state == SyncState.SYNCED
                                           and report.readiness_ok and report.lifecycle_stage in stages
                                           and self.host.state(target) == "running"),
                                       emit=self.emit, timeout=self.operation_timeout)
                except WakeBlocked:
                    self._report_incident(origin, "MEMORY_CIRCUIT_OPEN")
                    return {"status": "BLOCKED", "reason": "MEMORY_CIRCUIT_OPEN"}
                except (ValueError, OSError):
                    self._fail(target)
                    self.lease.release(target)
                    self._report_incident(target, "FAILOVER_FAILED")
                    if self.host.state(target) in {"running", "paused"}:
                        self.emit(target, "SAVING")
                        self.host.save(target)
                        wait_for(lambda: self.host.state(target) in AT_REST, self.operation_timeout)
                        self.emit(target, "SAVED")
                    if any(state not in AT_REST for state in self._power().values()):
                        return {"status": "BLOCKED", "reason": "FAILOVER_FAILED"}
                    continue
                target_state = self._slot(target)
                if target_state.get("fault"):
                    target_state["fault"] = None
                    self._save_state()
                self.alerts.discard((target, "FAILOVER_FAILED"))
                self.alerts.discard((origin, "FLEET_UNAVAILABLE"))
                return {"status": "ACTIVE", **grant}
            self._report_incident(origin, "FLEET_UNAVAILABLE")
            return {"status": "BLOCKED", "reason": "FLEET_UNAVAILABLE"}

    def verify(self, vm_id):
        with self.lock:
            power = self._power()
            self._slot(vm_id)
            if self._slot(vm_id).get("quarantined"):
                raise ValueError("Explicit unquarantine required")
            if any(value not in AT_REST for slot, value in power.items() if slot != vm_id):
                raise ValueError("Another fleet VM is running")
            if power[vm_id] not in AT_REST | {"running"}:
                raise ValueError("VM power state is unsafe for verification")
            if power[vm_id] in AT_REST:
                memory = available_gib(self.memory)
                if memory is None or memory < SERIAL_MEMORY_GIB:
                    self._report_incident(vm_id, "MEMORY_CIRCUIT_OPEN")
                    raise ValueError("Wake blocked by available memory")
            self.lease.release(vm_id)
            self._command(vm_id, "verify", golden_verified=False)
            if power[vm_id] in AT_REST:
                self.host.start(vm_id)
            self.emit(vm_id, "VERIFYING")
            return {"status": "VERIFYING"}

    def _golden(self, config, report):
        vm_id = config.vm_id
        saved = self._slot(vm_id)
        if (not report.auth_saved_at or
                not config.issued_at - timedelta(seconds=30) <= report.auth_saved_at
                <= self.clock() + timedelta(seconds=30)):
            return
        if saved.get("accepted_command") != config.command_id:
            saved["accepted_command"] = config.command_id
            self._save_state()
            self.emit(vm_id, "VERIFY_PASS")
        self.lease.release(vm_id)
        if self.host.state(vm_id) == "running":
            self.emit(vm_id, "SAVING")
            self.host.save(vm_id)
        wait_for(lambda: self.host.state(vm_id) == "saved", self.operation_timeout)
        if saved.get("saved_command") != config.command_id:
            saved["saved_command"] = config.command_id
            self._save_state()
            self.emit(vm_id, "SAVED")
        if not saved.get("snapshot"):
            pending = saved.get("snapshot_pending")
            if not pending:
                pending = "Golden-Verified-" + self.clock().strftime("%Y%m%dT%H%M%S%fZ")
                saved["snapshot_pending"] = pending
                self._save_state()
            try:
                if not self.host.has_snapshot(vm_id, pending):
                    self.host.snapshot(vm_id, pending)
            except PermissionError:
                self.host.snapshot_script(vm_id, pending, self.root / "reports")
                self._report_incident(vm_id, "SNAPSHOT_PERMISSION")
                return
            saved["snapshot"] = saved.pop("snapshot_pending")
            self._save_state()
            self.emit(vm_id, "GOLDEN_SNAPSHOT", {"name": saved["snapshot"]})
        self._command(vm_id, "warming", golden_verified=True)
        self.emit(vm_id, "WARMING")

    def rollback(self, vm_id):
        with self.lock:
            name = self._slot(vm_id).get("snapshot")
            if not name or self.host.state(vm_id) not in AT_REST:
                raise ValueError("Rollback requires a golden snapshot and a stopped VM")
            self.lease.release(vm_id)
            self.host.restore(vm_id, name)
            slot = self._slot(vm_id)
            slot["quarantined"] = True
            self._save_state()
            self.emit(vm_id, "SNAPSHOT_RESTORED", {"name": name})
            return {"status": "QUARANTINED", "snapshot": name}

    def unquarantine(self, vm_id):
        with self.lock:
            slot = self._slot(vm_id)
            raw = self._guest(vm_id)
            if not (slot.get("quarantined") or raw and raw.lifecycle_stage == Stage.QUARANTINED):
                raise ValueError("VM is not quarantined")
            self.lease.release(vm_id)
            self._command(vm_id, "unquarantine", golden_verified=False, reset_id=uuid4().hex)
            slot.update(quarantined=False, failures=0, cooldown_until=None, fault=None, last_failure=None)
            self._save_state()
            self.emit(vm_id, "VERIFYING")
            return {"status": "VERIFYING"}

    def poll(self):
        with self.lock:
            configs = self.configs()
            power = self._power()
            faults = set()
            owner = self.lease.read()["owner_vm_id"]
            if owner and power[owner] in AT_REST:
                if (owner, "VM_STOPPED") not in self.alerts:
                    self._fail(owner)
                self._report_incident(owner, "VM_STOPPED")
                faults.add(owner)
            elif owner:
                self.alerts.discard((owner, "VM_STOPPED"))
            for row in self.archive.consume():
                if row.code in FAULTS:
                    slot = self._slot(row.vm_id)
                    slot["fault"] = row.code
                    if row.category == "AUTH":
                        slot["quarantined"] = True
                        self.lease.release(row.vm_id)
                    if row.vm_id not in faults:
                        self._fail(row.vm_id)
                    else:
                        self._save_state()
                    faults.add(row.vm_id)
            for vm_id, config in configs.items():
                try:
                    if config.config_version:
                        desired_path = self.shares.desired(vm_id)
                        try:
                            published = read_json(desired_path)
                        except json.JSONDecodeError:
                            published = None
                        if published != config.model_dump(mode="json"):
                            self._publish(config)
                except (OSError, ValueError):
                    self._report_incident(vm_id, "REPORT_INVALID")
                    continue
                raw = self._guest(vm_id)
                stale = self._stale(power[vm_id], config, raw)
                if stale:
                    key = vm_id, "HEARTBEAT_STALE"
                    if key not in self.alerts:
                        self._fail(vm_id)
                    self._report_incident(*key)
                    faults.add(vm_id)
                else:
                    self.alerts.discard((vm_id, "HEARTBEAT_STALE"))
                view = self._effective(vm_id, config, raw, stale)
                pair = view["sync_state"], view["lifecycle_stage"]
                if self.observations.get(vm_id) != pair:
                    self.observations[vm_id] = pair
                    self.emit(vm_id, "GUEST_STATE", {"sync_state": pair[0], "lifecycle_stage": pair[1]})
                if (config.command == "verify" and raw and raw.verify_pass
                        and raw.command_id == config.command_id and raw.applied_version == config.config_version
                        and not self._slot(vm_id).get("quarantined")):
                    try:
                        self._golden(config, raw)
                    except (ValueError, OSError):
                        self._report_incident(vm_id, "SNAPSHOT_FAILED")
                if self._slot(vm_id).get("fault"):
                    faults.add(vm_id)
                if (power[vm_id] == "running" and vm_id == owner and vm_id not in faults and view["readiness_ok"]
                        and all(value in AT_REST for slot, value in power.items() if slot != vm_id)
                        and view["lifecycle_stage"] in {Stage.PRODUCTION, Stage.WARMING}):
                    if self.lease.live(self.lease.read()):
                        self.lease.renew(vm_id)
                    else:
                        grant = self.lease.acquire(vm_id)
                        self.emit(vm_id, "ACTIVE", {"fencing_token": grant["fencing_token"]})
            if any((power[vm] == "running" or vm == owner)
                   and configs[vm].auto_failover_enabled for vm in faults):
                self.failover()

    def _effective(self, vm_id, config, raw, stale):
        report = raw or VMReportedStatus()
        data = report.model_dump(mode="json", exclude={"drained", "verify_pass", "command_id", "reset_id",
                                                       "attempted_version"})
        data["installed_apps"] = [name for name in report.installed_apps if name in KNOWN_APPS]
        data["exit_ip_masked"] = (report.exit_ip_masked if re.fullmatch(
            r"(?:[0-9]{1,3}\.[0-9]{1,3}\.\*\.\*|[0-9a-f]{4}:[0-9a-f]{4}:\*)",
            report.exit_ip_masked) else "")
        data["last_error"] = report.last_error if report.last_error in DETAILS else ""
        saved = self._slot(vm_id)
        data["cooldown_until"] = saved.get("cooldown_until") or data["cooldown_until"]
        if stale:
            data.update(sync_state=SyncState.STALE, readiness_ok=False)
        elif report.applied_version != config.config_version or report.command_id != config.command_id:
            failed_current = (report.attempted_version == config.config_version
                              and report.command_id == config.command_id
                              and report.sync_state in {SyncState.ERROR, SyncState.ROLLED_BACK})
            if not failed_current:
                data["sync_state"] = SyncState.SYNCING
            data["readiness_ok"] = False
        if saved.get("quarantined"):
            data.update(lifecycle_stage=Stage.QUARANTINED, readiness_ok=False)
        elif config.command == "unquarantine":
            data.update(lifecycle_stage=Stage.VERIFYING, readiness_ok=False)
        elif config.golden_verified and report.lifecycle_stage == Stage.VERIFYING:
            data["lifecycle_stage"] = Stage.WARMING
        if saved.get("fault"):
            data["readiness_ok"] = False
        return data

    @staticmethod
    def _public(config, configs):
        data = config.public()
        for field in ("node_label", "vm_name"):
            for item in configs.values():
                if item.proxy_uri:
                    parts = proxy_parts(item.proxy_uri)
                    for secret in {parts.username, parts.password, parts.hostname} - {None, ""}:
                        if secret in data[field] or unquote(secret) in data[field]:
                            data[field] = "[redacted]"
        return data

    @staticmethod
    def _total_memory_gib():
        try:
            if os.name == "nt":
                class MemoryStatus(ctypes.Structure):
                    _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
                        (name, ctypes.c_ulonglong) for name in
                        ("total", "available", "page_total", "page_available",
                         "virtual_total", "virtual_available", "extended")
                    ]

                data = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
                if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(data)):
                    return round(data.total / 2**30, 1)
        except OSError:
            return None
        return None

    def status(self):
        with self.lock:
            configs = self.configs()
            try:
                lease = self.lease.read()
                lease_live = self.lease.live(lease)
            except (OSError, ValueError):
                lease = self.lease.empty()
                lease_live = False
            powers = self._power(allow_unknown=True)
            latest, recent = self.archive.snapshot()
            rows = []
            for vm_id, power in powers.items():
                config, raw = configs[vm_id], self._guest(vm_id, report_error=False)
                data = self._effective(vm_id, config, raw, power == "unknown" or self._stale(power, config, raw))
                current = latest.get(vm_id)
                rows.append({"config": self._public(config, configs), "reported": data,
                             "power_state": power, "active": power == "running" and lease_live
                             and lease["owner_vm_id"] == vm_id and self._fresh(raw) and data["readiness_ok"]
                             and data["sync_state"] == SyncState.SYNCED
                             and data["lifecycle_stage"] in {Stage.WARMING, Stage.PRODUCTION}
                             and all(state in AT_REST for slot, state in powers.items() if slot != vm_id),
                             "snapshot": self._slot(vm_id).get("snapshot"),
                             "snapshot_pending": self._slot(vm_id).get("snapshot_pending"),
                             "incident": current.model_dump(mode="json") if current else None})
            mem_gib = available_gib(self.memory)
            mode = (
                "UNKNOWN" if mem_gib is None else
                "PIPELINE_READY" if mem_gib >= PIPELINE_MEMORY_GIB else
                "SERIAL_ONLY" if mem_gib >= SERIAL_MEMORY_GIB else
                "HARD_LOCK"
            )
            return {
                "items": rows,
                "telemetry": {
                    "memory_available_gib": round(mem_gib, 2) if mem_gib is not None else None,
                    "memory_total_gib": self._total_memory_gib(),
                    "thresholds_gib": {"pipeline": PIPELINE_MEMORY_GIB, "serial": SERIAL_MEMORY_GIB},
                    "memory_mode": mode,
                    "heartbeat_timeout_s": self.heartbeat_timeout_s,
                    "server_time": self.clock().isoformat(),
                    "lease": {
                        "owner_vm_id": lease["owner_vm_id"],
                        "fencing_token": lease["fencing_token"],
                        "live": lease_live,
                        "ttl_seconds": lease["ttl_seconds"],
                    },
                },
                "incidents": [row.model_dump(mode="json") for row in recent],
            }
