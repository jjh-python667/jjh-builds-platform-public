"""Configuration for the managed runtime and its optional integrations."""

import os
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import AliasChoices, Field, HttpUrl, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict, SettingsError


class ConfigurationError(ValueError):
    """A configuration problem with an operator-facing repair hint."""


class DevPulseOptions(BaseSettings):
    model_config = SettingsConfigDict(
        env_file_encoding="utf-8", env_ignore_empty=True, extra="ignore",
        populate_by_name=True, hide_input_in_errors=True,
    )

    origins: Annotated[tuple[str, ...], NoDecode] = Field(
        (), validation_alias=AliasChoices("CORS_ORIGINS", "DEVPULSE_ORIGINS"),
    )
    trusted_proxies: Annotated[tuple[str, ...], NoDecode] = Field(
        (), validation_alias=AliasChoices("TRUSTED_PROXIES", "DEVPULSE_TRUSTED_PROXIES"),
    )
    monitor_url: HttpUrl | None = None
    webhook_url: HttpUrl | None = None
    monitor_interval_sec: int = Field(default=300, gt=0)
    heartbeat_timeout_sec: int = Field(default=180, gt=0)

    @field_validator("origins", "trusted_proxies", mode="before")
    @classmethod
    def parse_csv(cls, value):
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value


class PlatformSettings(DevPulseOptions):
    root: Path = Field(exclude=True)
    devpulse_enabled: bool = True
    shipgate_enabled: bool = True
    shipgate_isolated: bool = False
    shipgate_executable: Path | None = None
    shipgate_config: Path = Path("shipgate.yaml")
    shipgate_deploy: dict = Field(default_factory=dict)
    devpulse_host: str = Field(default="127.0.0.1", min_length=1)
    devpulse_port: int = Field(default=8000, ge=1, le=65535)
    devpulse_data: Path = Path("services/devpulse/data")
    devpulse_url: HttpUrl | None = None
    devpulse_api_key: SecretStr | None = Field(
        None, min_length=1, validation_alias=AliasChoices("DEVPULSE_API_KEY", "API_KEY"),
    )
    ip_hash_salt: SecretStr | None = Field(None, min_length=1)
    memory_db: Path = Field(Path("state/memory.db"), validation_alias="JJH_MEMORY_DB")
    visual_review_webhook: HttpUrl | None = Field(None, validation_alias="JJH_VISUAL_REVIEW_WEBHOOK_URL")
    memory_review_webhook: HttpUrl | None = Field(None, validation_alias="JJH_MEMORY_REVIEW_WEBHOOK_URL")
    heartbeat_interval_sec: float = Field(default=30, gt=0, allow_inf_nan=False)
    http_timeout_sec: float = Field(default=5, gt=0, le=60)
    upload_timeout_sec: float = Field(default=15, gt=0, le=120)
    shipgate_timeout_sec: float = Field(default=45, gt=0, le=300)
    startup_timeout_sec: float = Field(default=10, gt=0, le=60)
    shutdown_timeout_sec: float = Field(default=10, gt=0, le=60)
    browser_idle_timeout_sec: float = Field(default=60, gt=0, allow_inf_nan=False)
    browser_max_contexts: int = Field(default=5, ge=1, le=32)
    swarm_concurrency: int = Field(default=5, ge=1, le=5)
    keep_runs: int = Field(default=30, ge=1)
    drill_stale_hours: float = Field(default=24, gt=0, allow_inf_nan=False)
    report_stale_hours: float = Field(default=24, gt=0, allow_inf_nan=False)
    memory_warning_mb: int = Field(default=1024, ge=0)

    @field_validator("devpulse_host")
    @classmethod
    def validate_host(cls, value):
        import ipaddress

        if value != "localhost":
            ipaddress.ip_address(value)
        return value

    @field_validator("devpulse_api_key", "ip_hash_salt")
    @classmethod
    def validate_secret(cls, value):
        if value is not None and not value.get_secret_value().strip():
            raise ValueError("secret must contain a non-whitespace character")
        return value

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, env_settings,
                                   dotenv_settings, file_secret_settings):
        def platform_yaml():
            path = init_settings.init_kwargs["root"] / "platform.yaml"
            if not path.exists():
                return {}
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError):
                raise ConfigurationError("Repair platform.yaml (expected a UTF-8 YAML mapping)") from None
            if data is None:
                return {}
            if not isinstance(data, dict):
                raise ConfigurationError("Set platform.yaml to a YAML mapping")
            allowed = cls.model_fields.keys() - {
                "root", "devpulse_api_key", "ip_hash_salt", "visual_review_webhook",
                "memory_review_webhook", "monitor_url", "webhook_url", "devpulse_url",
            }
            if any(key not in allowed for key in data):
                raise ConfigurationError("Check platform.yaml keys against platform.yaml.example and move URLs and secrets to .env")
            if "shipgate_deploy" in data:
                deploy = data["shipgate_deploy"]
                if not isinstance(deploy, dict) or deploy.keys() - {
                    "known_hosts", "remote_root", "verify_keyword", "keep_releases", "history_path",
                }:
                    raise ConfigurationError("Check shipgate_deploy in platform.yaml.example and move SSH settings and VERIFY_URL to .env")
            # Custom sources must use the same alias keys as the environment sources.
            result = {}
            for key, value in data.items():
                alias = cls.model_fields[key].validation_alias
                if isinstance(alias, AliasChoices):
                    alias = alias.choices[0]
                result[alias or key] = value
            return result

        return init_settings, env_settings, dotenv_settings, platform_yaml

    def path(self, field):
        return Path(os.path.abspath(self.root / getattr(self, field).expanduser()))

    def require_devpulse(self):
        for field, name in (("devpulse_api_key", "DEVPULSE_API_KEY"), ("ip_hash_salt", "IP_HASH_SALT")):
            if getattr(self, field) is None:
                raise ConfigurationError(f"Set {name} in {self.root / '.env'} or run 18767 up --no-devpulse")

    @property
    def local_url(self):
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(self.devpulse_host, self.devpulse_host)
        return f"http://{f'[{host}]' if ':' in host else host}:{self.devpulse_port}"

    def service_settings(self):
        from services.devpulse.app.config import Settings

        self.require_devpulse()
        values = {key: getattr(self, key) for key in DevPulseOptions.model_fields}
        return Settings(
            _env_file=None, **values, api_key=self.devpulse_api_key, ip_hash_salt=self.ip_hash_salt,
            data_dir=self.path("devpulse_data"), memory_root=self.root,
        )

    def pulse(self, *, local=False, offline=False):
        from orchestrator.integrations.devpulse_client import DevPulseClient

        url = self.local_url if local else str(self.devpulse_url or "")
        key = self.devpulse_api_key.get_secret_value() if self.devpulse_api_key else ""
        return DevPulseClient(
            "" if offline or not self.devpulse_enabled else url, key, self.root,
            heartbeat_interval=self.heartbeat_interval_sec, http_timeout=self.http_timeout_sec,
            upload_timeout=self.upload_timeout_sec, memory_warning_mb=self.memory_warning_mb,
        )


def load_config(root, **overrides):
    root = Path(root).resolve()
    if not root.is_dir():
        raise ConfigurationError("Select an existing platform directory")
    try:
        return PlatformSettings(root=root, _env_file=root / ".env", **overrides)
    except ValidationError as exc:
        field = str(exc.errors(include_input=False, include_context=False)[0]["loc"][0])
        raise ConfigurationError(f"Correct {field} in platform.yaml, .env or the command options") from None
    except (OSError, UnicodeError, SettingsError):
        raise ConfigurationError("Check that platform.yaml and .env are readable UTF-8 with valid settings") from None
