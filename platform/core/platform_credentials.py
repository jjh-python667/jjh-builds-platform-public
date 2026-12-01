"""Resolve the two approved cloud channels without exporting secrets to the process."""
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

from .ai_ecosystem import API_KEY, AIProviders, DEFAULTS, _valid_endpoint
from .service import APIError

CHANNELS = {"deepseek": ("backup", "DEEPSEEK_API_KEY"), "bailian": ("primary", "DASHSCOPE_API_KEY")}


@dataclass(frozen=True)
class Credential:
    key: str = field(repr=False)
    base: str
    model: str
    source: str


class PlatformCredentials:
    def __init__(self, runtime, env, *, vault=None):
        self.path = Path(runtime) / "secrets" / ".ai_secrets.local.json"
        self.vault = vault or AIProviders(self.path)
        self.env = env
        self.lock = RLock()
        self.generation = None
        self.cached = {}

    def _vault(self):
        with self.lock:
            try:
                info = self.path.stat()
                version = (info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size)
            except OSError:
                self.generation, self.cached = None, {}
                return {}
            if self.generation == version:
                return self.cached
            resolved = {}
            with self.vault._lock:
                try:
                    records = self.vault._read()
                except APIError:
                    return {}
                for provider, (channel, _) in CHANNELS.items():
                    try:
                        key = self.vault._keys({channel: records[channel]})[channel]
                    except APIError:
                        continue
                    if key:
                        record = records[channel]
                        resolved[provider] = Credential(key, record["base_url"], record["model"], "dpapi")
            self.generation, self.cached = version, resolved
            return self.cached

    def get(self, provider):
        channel, variable = CHANNELS[provider]
        key = self.env(variable)
        if not key:
            return self._vault().get(provider)
        defaults = DEFAULTS[channel]
        base = self.env("DEEPSEEK_BASE_URL") if provider == "deepseek" else ""
        workspace = self.env("DASHSCOPE_WORKSPACE_ID") if provider == "bailian" else ""
        if workspace:
            base = f"https://{workspace}.cn-beijing.maas.aliyuncs.com/compatible-mode/v1"
        try:
            base = _valid_endpoint(channel, base or defaults["base_url"])
        except APIError:
            return None
        if not API_KEY.fullmatch(key):
            return None
        return Credential(key, base, defaults["model"], "environment")
