from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import SettingsConfigDict

from orchestrator.config import DevPulseOptions

SERVICE_ROOT = Path(__file__).resolve().parents[1]


class Settings(DevPulseOptions):
    model_config = SettingsConfigDict(
        env_file=SERVICE_ROOT / ".env", env_file_encoding="utf-8",
        env_ignore_empty=True, extra="ignore", populate_by_name=True,
    )

    api_key: SecretStr = Field(min_length=1, validation_alias=AliasChoices("API_KEY", "DEVPULSE_API_KEY"))
    ip_hash_salt: SecretStr = Field(min_length=1)
    data_dir: Path = Field(SERVICE_ROOT / "data", validation_alias=AliasChoices("DATA_DIR", "DEVPULSE_DATA"))
    memory_root: Path | None = None
