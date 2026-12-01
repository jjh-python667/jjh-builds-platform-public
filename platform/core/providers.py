"""Public, credential-free registry for the eight aggregation slots."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderSlot:
    slot_id: str
    group: str
    display_name: str
    configuration: str
    ttl: int = 45


SLOTS = {slot.slot_id: slot for slot in (
    ProviderSlot("vm_fleet", "protected", "VM 498 / 499 / 501", "只读 VMware 遥测", 60),
    ProviderSlot("codex_1", "cli", "Codex 1", "独立 Codex 登录与 5h 会话"),
    ProviderSlot("codex_2", "cli", "Codex 2", "独立 Codex 登录与 5h 会话"),
    ProviderSlot("grokbot", "bridge", "GrokBot", "GROKBOT_TOKEN 或 grokbot-token.dpapi"),
    ProviderSlot("grok_api", "cloud", "Grok API", "XAI_API_KEY · GROK_DEFAULT_MODEL", 120),
    ProviderSlot("cursor", "cli", "Cursor", "登录 Cursor 并接入 CURSOR_QUOTA_SNAPSHOT"),
    ProviderSlot("deepseek", "cloud", "DeepSeek", "DEEPSEEK_API_KEY", 120),
    ProviderSlot("bailian", "cloud", "阿里百炼", "DASHSCOPE_API_KEY · DASHSCOPE_WORKSPACE_ID", 120),
)}
EXECUTORS = tuple(slot for slot in SLOTS if slot not in {"vm_fleet", "grokbot"})
