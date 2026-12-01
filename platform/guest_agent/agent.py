"""Synchronous input ownership, with an independent heartbeat."""

from dataclasses import dataclass
from pathlib import Path
from random import SystemRandom
from threading import RLock, Thread
from time import monotonic
from uuid import uuid4

from orchestrator.fleet.failover import HandoffLease
from orchestrator.fleet.files import atomic_bytes, atomic_json, checked, read_json
from orchestrator.fleet.incidents import incident, write_incident
from orchestrator.fleet.models import LifecycleStage as Stage
from orchestrator.fleet.models import SyncState, VMDesiredConfig, VMReportedStatus, utcnow

from .reconciler import ReconcileError, Reconciler
from .verifier import Verifier, focus
from .warmer import Warmer
from .watchdog import Watchdog


@dataclass(frozen=True)
class GuestPaths:
    incoming: Path
    outgoing: Path
    local: Path
    tools: Path
    workspace: Path
    lease_directory: Path | None = None


class GuestAgent:
    def __init__(self, vm_id, paths, adapter, provisioner, backups, *, clock=utcnow, timer=monotonic,
                 rng=None):
        self.vm_id, self.paths = vm_id, paths
        self.adapter, self.provisioner, self.backups = adapter, provisioner, backups
        self.clock, self.timer, self.rng = clock, timer, rng or SystemRandom()
        self.lock = RLock()
        self.local_status = checked(paths.local / "last_status.json")
        self.out_status = paths.outgoing / "reported_status.json"
        self.desired = paths.incoming / "desired_config.json"
        self.lease = HandoffLease(paths.lease_directory or paths.workspace, clock=clock)
        self.watchdog = Watchdog(adapter, self.report, self.quarantine, timer=timer)
        self.reconciler = Reconciler(paths.local, adapter, self.report, mounts=(
            paths.tools, paths.workspace, paths.incoming, paths.outgoing),
            clock_mount=paths.lease_directory)
        self.verifier = Verifier(adapter, backups, self.watchdog)
        self.warmer = Warmer(paths.local / "warming.json", rng=self.rng)
        self.dispatch_state = paths.local / "dispatch.json"
        saved = VMReportedStatus.model_validate(read_json(self.local_status, {}))
        self.status = saved.model_copy(update={"readiness_ok": False})
        self.last_power = None
        self.last_tick = None
        self.current = None
        self.reported_codes = set()
        self.last_disk_check = None

    def _heartbeat(self):
        with self.lock:
            row = self.status.model_copy(update={"heartbeat_at": self.clock()})
            atomic_json(self.out_status, row.model_dump(mode="json"))

    def _update(self, **fields):
        with self.lock:
            self.status = self.status.model_copy(update=fields)
            row = self.status.model_dump(mode="json")
            atomic_json(self.local_status, row)
            try:
                self._heartbeat()
            except OSError:
                return

    def report(self, code, *, screenshot=False):
        if code in self.reported_codes:
            return
        identity = uuid4().hex
        name = None
        if screenshot:
            try:
                data = self.adapter.screenshot()
                if data and data.startswith(b"\x89PNG\r\n\x1a\n"):
                    name = identity + ".png"
                    atomic_bytes(self.paths.outgoing / "screenshots" / name, data)
            except (OSError, ValueError):
                name = None
        write_incident(self.paths.outgoing, incident(self.vm_id, code, screenshot=name, incident_id=identity))
        self.reported_codes.add(code)

    def quarantine(self, code):
        self.adapter.fence()
        self._update(lifecycle_stage=Stage.QUARANTINED, readiness_ok=False,
                     last_error=code, verify_pass=False)
        self.report(code, screenshot=True)

    def _desired(self):
        raw = read_json(self.desired)
        config = VMDesiredConfig.model_validate(raw) if raw is not None else None
        if config and (config.vm_id != self.vm_id or config.digest() != config.sha256):
            raise ValueError("Desired configuration does not match this guest")
        return config

    def _apply(self, config):
        stage = self.status.lifecycle_stage
        reset = config.reset_id and self.status.reset_id != config.reset_id
        if config.command == "drain":
            self.adapter.fence()
            self.adapter.close_clients()
            if stage in {Stage.WARMING, Stage.PRODUCTION}:
                self._update(auth_saved_at=self.backups.save())
            if not self.adapter.archive_handoff(self.paths.workspace):
                raise ValueError("Could not archive handoff")
            self._update(command_id=config.command_id, drained=True, readiness_ok=False)
            return
        if stage == Stage.QUARANTINED and not reset:
            return
        if reset:
            self.watchdog.reset()
            self.warmer.reset()
            stage = Stage.VERIFYING
            self._update(lifecycle_stage=stage, maturity_score=0, auth_saved_at=None, cooldown_until=None,
                         reset_id=config.reset_id)
        self._update(sync_state=SyncState.SYNCING, readiness_ok=False, drained=False,
                     verify_pass=False, last_error="", command_id=config.command_id,
                     attempted_version=config.config_version)
        if stage == Stage.PROVISIONING:
            try:
                self.provisioner.run(lambda apps: self._update(installed_apps=apps))
            except (OSError, ValueError, KeyError, TypeError):
                self.report("PROVISION_FAILED")
                raise ValueError("Application setup failed") from None
            stage = Stage.VERIFYING
        ip, latency = self.reconciler.apply(config)
        if config.golden_verified and stage == Stage.VERIFYING:
            stage = Stage.WARMING
        if config.command == "verify":
            stage = Stage.VERIFYING
        self._update(applied_version=config.config_version, sync_state=SyncState.SYNCED,
                     lifecycle_stage=stage, exit_ip_masked=ip, latency_ms=latency,
                     readiness_ok=True, command_id=config.command_id)
        if config.command == "verify":
            try:
                saved = self.verifier.verify(config, ready=True)
            except (OSError, ValueError, KeyError, TypeError):
                if self.status.lifecycle_stage != Stage.QUARANTINED:
                    self.quarantine("VERIFY_FAILED")
            else:
                self.adapter.fence()
                self._update(auth_saved_at=saved, verify_pass=True, readiness_ok=False)

    def _active(self, token=None):
        if not self.status.readiness_ok or self.status.lifecycle_stage not in {Stage.WARMING, Stage.PRODUCTION}:
            return False
        if self.adapter.power_epoch() != self.last_power:
            return False
        live = self._desired()
        if live != self.current or live.command in {"drain", "verify", "unquarantine"}:
            return False
        lease = self.lease.read()
        return (lease["owner_vm_id"] == self.vm_id and self.lease.live(lease) and
                (token is None or lease["fencing_token"] == token) and self.watchdog.allow())

    def _open(self):
        self.adapter.launch_client()
        return self.watchdog.allow()

    def _action(self, instruction, read_delay, input_delay, *, token=None, before_submit=None):
        if not self._active(token) or not self._open():
            return None
        handle = focus(self.adapter)
        deadline = self.timer() + read_delay + input_delay
        while (remaining := deadline - self.timer()) > 0:
            if not self._active(token):
                return None
            self.adapter.wait(min(0.25, remaining))
        if not self._active(token):
            return None
        if not self.adapter.focused_english(handle):
            return False
        if before_submit is not None:
            before_submit()
        ok = self.adapter.submit(handle, instruction, allowed=lambda: self._active(token))
        permitted = self._active(token)
        return permitted and ok is True

    def _dispatch(self):
        if not self._active() or self.status.lifecycle_stage != Stage.PRODUCTION:
            return False
        token = read_json(self.paths.workspace / "_DISPATCH_TOKEN.json")
        if (not isinstance(token, dict) or token.get("owner_vm_id") != self.vm_id
                or type(token.get("fencing_token")) is not int or not self._active(token["fencing_token"])):
            return False
        identity = token.get("dispatch_id")
        text = token.get("instruction")
        if not isinstance(identity, str) or not identity.isascii() or not identity.isalnum() or len(identity) > 64:
            raise ValueError("Invalid dispatch ID")
        if not isinstance(text, str) or not 0 < len(text) <= 8192:
            raise ValueError("Invalid instruction")
        history = read_json(self.dispatch_state, {})
        prefix = f"{token['fencing_token']}:"
        history = {key: state for key, state in history.items() if key.startswith(prefix)}
        key = prefix + identity

        def begin():
            history[key] = "IN_FLIGHT"
            atomic_json(self.dispatch_state, history)

        state = history.get(key)
        complete = state in {"CONFIRMED", "UNCONFIRMED"}
        if not complete:
            ok = False
            if state is None:
                try:
                    handoff = self.adapter.read_handoff(self.paths.workspace)
                    ok = self._action(handoff + "\n\n" + text if handoff else text,
                                      self.rng.uniform(1, 4), self.rng.uniform(0.5, 2),
                                      token=token["fencing_token"], before_submit=begin)
                except (OSError, ValueError, KeyError, TypeError):
                    ok = False
                if ok is None:
                    return True
            state = history[key] = "CONFIRMED" if ok else "UNCONFIRMED"
            atomic_json(self.dispatch_state, history)
        ack_path = self.paths.outgoing / "dispatch_ack.json"
        expected_ack = {"dispatch_id": identity, "fencing_token": token["fencing_token"], "status": state}
        try:
            if read_json(ack_path) != expected_ack:
                atomic_json(ack_path, expected_ack)
        except OSError:
            if complete or state == "CONFIRMED":
                return True
        if not complete and state == "UNCONFIRMED" and self.status.lifecycle_stage != Stage.QUARANTINED:
            self.adapter.fence()
            self._update(readiness_ok=False, last_error="DISPATCH_FAILED")
            self.report("DISPATCH_FAILED", screenshot=True)
        return True

    def tick(self):
        config = None
        try:
            now = self.clock()
            power = self.adapter.power_epoch()
            resumed = (self.last_power != power or self.last_tick is None or
                       (now - self.last_tick).total_seconds() > 20 or
                       (now - self.last_tick).total_seconds() < 0)
            self.last_power, self.last_tick = power, now
            if resumed:
                self.reported_codes.clear()
                self._update(readiness_ok=False)
                self.reconciler.preflight()
            config = self._desired()
            if not config:
                self._heartbeat()
                return
            if resumed or config != self.current:
                if config != self.current:
                    self.reported_codes.clear()
                self.current = config
                if not resumed:
                    self.reconciler.preflight()
                self._apply(config)
            if self.last_disk_check is None or self.timer() - self.last_disk_check >= 60:
                self.watchdog.disk(self.paths.local, self.paths.outgoing, self.backups)
                self.last_disk_check = self.timer()
            if self.status.readiness_ok and self._active() and not self._dispatch():
                if self.status.lifecycle_stage == Stage.WARMING:
                    score = self.warmer.tick(config, now, allowed=self._active, run=self._action)
                    if score is not None:
                        self._update(maturity_score=score,
                                     lifecycle_stage=Stage.PRODUCTION if score == 100 else Stage.WARMING)
        except Exception as error:
            try:
                self.adapter.fence()
                attempt = {"attempted_version": config.config_version, "command_id": config.command_id} if config else {}
                self._update(sync_state=SyncState.ROLLED_BACK if isinstance(error, ReconcileError)
                             and error.rolled_back else SyncState.ERROR,
                             readiness_ok=False, last_error="RECONCILE_FAILED", **attempt)
                self.report("RECONCILE_FAILED")
            except (OSError, ValueError):
                return

    def restore_session(self, archive):
        config = self._desired()
        lease = self.lease.read()
        if (not config or config.command not in {"idle", "unquarantine"}
                or (self.status.lifecycle_stage != Stage.VERIFYING
                    and not (config.reset_id and config.reset_id != self.status.reset_id))
                or (lease["owner_vm_id"] == self.vm_id and self.lease.live(lease))):
            raise ValueError("Restore requires a ready guest in verification")
        try:
            self.reconciler.preflight()
            self._apply(config)
            stamp = self.verifier.restore(archive, config, ready=self.status.readiness_ok)
            self.adapter.fence()
            self._update(auth_saved_at=stamp, readiness_ok=False)
            return stamp
        except Exception:
            self.quarantine("VERIFY_FAILED")
            return None

    def run(self, stop):
        def heartbeats():
            while not stop.is_set():
                try:
                    self._heartbeat()
                except OSError:
                    stop.wait(2)
                else:
                    stop.wait(10)

        thread = Thread(target=heartbeats, name="fleet-heartbeat", daemon=True)
        thread.start()
        try:
            while not stop.is_set():
                self.tick()
                stop.wait(2)
        finally:
            stop.set()
            thread.join()
            self.adapter.fence()
