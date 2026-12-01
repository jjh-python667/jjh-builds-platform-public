import os
from pathlib import Path, PurePosixPath

import yaml
from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator


class DeploySettings(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    ssh_host: str = Field(min_length=1, repr=False)
    ssh_port: int = Field(default=22, ge=1, le=65535, repr=False)
    ssh_user: str = Field(min_length=1, repr=False)
    ssh_key: Path | None = Field(default=None, repr=False)
    known_hosts: Path | None = None
    remote_root: PurePosixPath
    verify_url: HttpUrl = Field(repr=False)
    verify_keyword: str = Field(default="<html", min_length=1)
    keep_releases: int = Field(default=10, ge=1)
    history_path: Path = Path("state/shipgate-releases.jsonl")

    @model_validator(mode="after")
    def check_root(self):
        root = self.remote_root
        if not root.is_absolute() or len(root.parts) < 2 or ".." in root.parts or root.anchor != "/":
            raise ValueError("REMOTE_ROOT must be an absolute non-root POSIX path")
        return self


def load_deploy(path: Path, *, env_dir=None, defaults=None):
    if defaults is None and (platform := Path.cwd() / "platform.yaml").is_file():
        platform_values = yaml.safe_load(platform.read_text(encoding="utf-8"))
        if isinstance(platform_values, dict) and "shipgate_deploy" in platform_values:
            defaults = platform_values["shipgate_deploy"]
            if not isinstance(defaults, dict):
                raise ValueError("shipgate_deploy in platform.yaml must be a YAML mapping")
            env_dir = platform.parent
    if defaults and not path.exists():
        values = {}
    else:
        values = yaml.safe_load(path.read_text(encoding="utf-8"))
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise ValueError("Deployment configuration must be a YAML mapping")
    file_fields = set(values)
    values = {**(defaults or {}), **values}
    env = {**dotenv_values(path.parent / ".env"),
           **(dotenv_values(env_dir / ".env") if env_dir and env_dir != path.parent else {}),
           **os.environ}
    private_fields = {"ssh_host", "ssh_port", "ssh_user", "ssh_key", "verify_url"}
    for field in DeploySettings.model_fields:
        if field in private_fields and field in values:
            raise ValueError(f"Configure {field.upper()} in .env")
        if env.get(field.upper()) is not None:
            values[field] = env[field.upper()]
    values.setdefault("history_path", DeploySettings.model_fields["history_path"].default)
    for field in ("ssh_key", "known_hosts", "history_path"):
        if values.get(field):
            base = env_dir if field.upper() in env or field not in file_fields else path.parent
            values[field] = (base or path.parent) / Path(values[field]).expanduser()
    return DeploySettings.model_validate(values)
