"""Native request and response conversion for the text-only gateway."""

from dataclasses import dataclass, field
import re

from .ai_ecosystem import API_KEY


NATIVE = ("gemini", "anthropic")
MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


@dataclass(frozen=True)
class ProviderConfig:
    key: str = field(repr=False)
    model: str


def native_config(env, name):
    key, model = env(name.upper() + "_API_KEY"), env(name.upper() + "_MODEL")
    if isinstance(key, str) and API_KEY.fullmatch(key) and isinstance(model, str) and MODEL.fullmatch(model):
        return ProviderConfig(key, model)
    return None


def native_request(name, url, model, key, payload):
    systems = [row["content"] for row in payload["messages"] if row["role"] == "system"]
    messages = [row for row in payload["messages"] if row["role"] != "system"]
    if not messages:
        raise ValueError("Native text providers require a conversation turn")
    if name == "anthropic":
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        outgoing = {**payload, "model": model, "messages": messages, "temperature": min(payload["temperature"], 1)}
        if systems:
            outgoing["system"] = "\n".join(systems)
        return url, headers, outgoing
    method = "streamGenerateContent?alt=sse" if payload["stream"] else "generateContent"
    outgoing = {
        "contents": [{"role": "model" if row["role"] == "assistant" else "user",
                      "parts": [{"text": row["content"]}]} for row in messages],
        "generationConfig": {"maxOutputTokens": payload["max_tokens"], "temperature": payload["temperature"]},
    }
    if systems:
        outgoing["systemInstruction"] = {"parts": [{"text": text} for text in systems]}
    return f"{url}/models/{model}:{method}", {"x-goog-api-key": key}, outgoing


def reported_usage(name, frame, previous=None):
    if name == "gemini":
        fields = frame.get("usageMetadata")
        aliases = {"prompt_tokens": "promptTokenCount", "completion_tokens": "candidatesTokenCount",
                   "total_tokens": "totalTokenCount"}
    elif name == "anthropic":
        source = frame.get("message", {}) if frame.get("type") == "message_start" else frame
        fields = source.get("usage")
        aliases = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens"}
    else:
        fields = frame.get("usage")
        aliases = {"prompt_tokens": "prompt_tokens", "completion_tokens": "completion_tokens",
                   "total_tokens": "total_tokens"}
        if name == "bailian" and isinstance(fields, dict) and "input_tokens" in fields:
            aliases.update(prompt_tokens="input_tokens", completion_tokens="output_tokens")
    if not isinstance(fields, dict):
        return previous
    counts = dict(previous or {}) if name == "anthropic" else {}
    counts.update({label: fields[key] for label, key in aliases.items()
                   if type(fields.get(key)) is int and 0 <= fields[key] < 2**53})
    return counts or None


def native_output(name, frame, *, streaming):
    if name == "gemini":
        candidates = frame.get("candidates") or []
        candidate = candidates[0] if candidates else {}
        parts = candidate.get("content", {}).get("parts", [])
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        reason = candidate.get("finishReason")
        if not reason and frame.get("promptFeedback", {}).get("blockReason"):
            reason = "SAFETY"
        finish = {"STOP": "stop", "MAX_TOKENS": "length"}.get(reason, "content_filter") if reason else None
        return text, finish, False
    if not streaming:
        text = "".join(block.get("text", "") for block in frame.get("content", []) if block.get("type") == "text")
        finish = "length" if frame.get("stop_reason") == "max_tokens" else "stop"
        return text, finish, True
    kind = frame.get("type")
    delta = frame.get("delta", {})
    if kind == "content_block_delta" and delta.get("type") == "text_delta":
        return delta.get("text", ""), None, False
    if kind == "message_delta" and delta.get("stop_reason") is not None:
        return "", "length" if delta["stop_reason"] == "max_tokens" else "stop", False
    return "", None, kind == "message_stop"
