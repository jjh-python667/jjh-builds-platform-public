"""Wire contracts for the isolated fleet shares."""

import hashlib
import ipaddress
import json
import re
from datetime import datetime, timezone
from enum import StrEnum
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

VMId = Literal["vm_1", "vm_2", "vm_3"]
VM_IDS = ("vm_1", "vm_2", "vm_3")


def utcnow():
    return datetime.now(timezone.utc)


class LifecycleStage(StrEnum):
    PROVISIONING = "PROVISIONING"
    VERIFYING = "VERIFYING"
    WARMING = "WARMING"
    PRODUCTION = "PRODUCTION"
    QUARANTINED = "QUARANTINED"


class SyncState(StrEnum):
    SYNCED = "SYNCED"
    SYNCING = "SYNCING"
    ROLLED_BACK = "ROLLED_BACK"
    ERROR = "ERROR"
    STALE = "STALE"


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True, frozen=True)


class WarmingPolicy(Contract):
    enabled: bool = False
    allow_failover: bool = False
    daily_limit: int = Field(1, ge=1, le=3)
    start_hour: int = Field(9, ge=0, le=23)
    end_hour: int = Field(22, ge=1, le=24)

    @field_validator("end_hour")
    @classmethod
    def validate_window(cls, value, info):
        if value <= info.data.get("start_hour", 0):
            raise ValueError("Invalid warming window")
        return value


class VMPublicConfig(Contract):
    vm_id: VMId
    vm_name: str = Field(min_length=1, max_length=80, pattern=r"^[^\x00-\x1f\x7f]+$")
    priority: Literal[1, 2, 3]
    node_label: str = Field(min_length=1, max_length=100, pattern=r"^[^\x00-\x1f\x7f]+$")
    local_probe_port: int = Field(7897, ge=1024, le=65535)
    timezone: str = "America/Los_Angeles"
    warming_policy: WarmingPolicy = WarmingPolicy()
    auto_failover_enabled: bool = True
    config_version: int = Field(0, ge=0)
    proxy_uri_masked: str = ""

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value):
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError:
            raise ValueError("Invalid timezone") from None
        return value


def proxy_parts(value):
    try:
        parts = urlsplit(value)
        if (parts.scheme not in {"http", "https", "socks5", "socks5h"} or
                not re.fullmatch(r"[A-Za-z0-9.:-]+", parts.hostname or "") or
                not parts.port or parts.path not in {"", "/"} or parts.query or parts.fragment
                or any(char.isspace() or ord(char) < 32 for char in value)):
            raise ValueError
        return parts
    except ValueError:
        raise ValueError("Invalid proxy URI") from None


class VMDesiredConfig(VMPublicConfig):
    proxy_uri: str = Field(repr=False)
    sha256: str = Field("", pattern=r"^(?:[0-9a-f]{64})?$")
    command: Literal["idle", "verify", "drain", "wake", "warming", "unquarantine"] = "idle"
    command_id: str = Field("", pattern=r"^(?:[0-9a-f]{32})?$")
    reset_id: str = Field("", pattern=r"^(?:[0-9a-f]{32})?$")
    golden_verified: bool = False
    issued_at: AwareDatetime = Field(default_factory=utcnow)

    @field_validator("proxy_uri")
    @classmethod
    def validate_proxy(cls, value):
        if value:
            proxy_parts(value)
        return value

    def digest(self):
        data = self.model_dump(mode="json", exclude={"sha256", "proxy_uri_masked"})
        return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode("utf-8")).hexdigest()

    def sealed(self):
        return self.model_copy(update={"sha256": self.digest()})

    def public(self):
        masked = ""
        if self.proxy_uri:
            parts = proxy_parts(self.proxy_uri)
            masked = f"{parts.scheme}://***:***@***:{parts.port}"
        data = self.model_dump(exclude={"proxy_uri", "proxy_uri_masked", "sha256", "command",
                                       "command_id", "reset_id", "issued_at", "golden_verified"})
        return VMPublicConfig(**data, proxy_uri_masked=masked).model_dump(mode="json")


def mask_ip(value):
    address = ipaddress.ip_address(value)
    if address.version == 4:
        return ".".join(str(address).split(".")[:2]) + ".*.*"
    return ":".join(address.exploded.split(":")[:2]) + ":*"


class VMReportedStatus(Contract):
    applied_version: int = Field(0, ge=0)
    attempted_version: int | None = Field(None, ge=0)
    sync_state: SyncState = SyncState.SYNCING
    lifecycle_stage: LifecycleStage = LifecycleStage.PROVISIONING
    maturity_score: int = Field(0, ge=0, le=100)
    installed_apps: list[str] = Field(default_factory=list, max_length=32)
    exit_ip_masked: str = Field("", max_length=32)
    latency_ms: float | None = Field(None, ge=0, allow_inf_nan=False)
    auth_saved_at: AwareDatetime | None = None
    heartbeat_at: AwareDatetime = Field(default_factory=utcnow)
    last_error: str = Field("", max_length=80)
    cooldown_until: AwareDatetime | None = None
    readiness_ok: bool = False
    command_id: str = Field("", pattern=r"^(?:[0-9a-f]{32})?$")
    reset_id: str = Field("", pattern=r"^(?:[0-9a-f]{32})?$")
    verify_pass: bool = False
    drained: bool = False


class FleetIncident(Contract):
    incident_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    vm_id: VMId
    category: Literal["AUTH", "NETWORK", "VM_SYS", "AUTOMATION"]
    severity: Literal["WARN", "CRITICAL"]
    code: str = Field(pattern=r"^[A-Z][A-Z_0-9]{1,63}$")
    message: str = Field(max_length=200)
    auto_action_taken: str = Field("", max_length=100)
    screenshot_path: str | None = Field(None, pattern=r"^[0-9a-f]{32}\.png$")
    timestamp: AwareDatetime = Field(default_factory=utcnow)
