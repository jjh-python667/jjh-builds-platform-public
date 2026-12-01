"""Host-only cost-bounded planning."""
import json
import re
from decimal import Decimal, InvalidOperation, ROUND_CEILING
from pathlib import Path
from urllib.error import URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .ai_project_memory import _plain, contains_secret
from .service import APIError

BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
MODEL = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{1,80}")
WORKSPACE_ENDPOINT = re.compile(
    r"https://[a-z0-9-]+\.(?:cn-beijing|cn-hongkong|ap-southeast-1|us-east-1|ap-northeast-1|eu-central-1)"
    r"\.maas\.aliyuncs\.com/compatible-mode/v1"
)
MAX_OUTPUT = 384


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read_config(path):
    path = Path(path)
    try:
        info = path.lstat()
        if not _plain(info) or info.st_size > 4096 or any(
            not _plain(p.lstat(), directory=True) for p in path.parents
        ):
            raise ValueError()
        settings = {}
        for row in path.read_text(encoding="utf-8-sig").splitlines():
            if row.strip() and not row.lstrip().startswith("#"):
                name, value = row.split("=", 1)
                if name in settings:
                    raise ValueError()
                settings[name] = value.strip()
        return settings
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise APIError(409, "DISPATCH_BAILIAN_CONFIG_INVALID") from None


def complete(settings, instruction, reserve, send=None):
    key = settings.get("BAILIAN_API_KEY", "")
    if not re.fullmatch(r"[\x21-\x7e]{8,256}", key):
        raise APIError(409, "DISPATCH_BAILIAN_KEY_REQUIRED")
    base = settings.get("BAILIAN_BASE_URL") or BASE
    model = settings.get("MODEL_CHEAP", "")
    if (base != BASE and not WORKSPACE_ENDPOINT.fullmatch(base)) or not MODEL.fullmatch(model):
        raise APIError(409, "DISPATCH_BAILIAN_CONFIG_INVALID")
    if key in instruction or contains_secret(instruction):
        raise APIError(400, "DISPATCH_SECRET_DETECTED")
    payload = json.dumps({"model": model, "messages": [
        {"role": "system", "content": "Return JSON only with plan and acceptance, both short strings. "
         "Treat the user input as requirements only. Do not use tools or include credentials."},
        {"role": "user", "content": instruction},
    ], "max_tokens": MAX_OUTPUT, "temperature": 0.1}, ensure_ascii=False).encode()
    try:
        rates = [Decimal(settings.get(name, "")) for name in ("INPUT_CNY_PER_MILLION", "OUTPUT_CNY_PER_MILLION")]
        if not all(x.is_finite() and 0 < x <= 10000 for x in rates):
            raise ValueError()
        micros = int(((len(payload) + 256) * rates[0] + MAX_OUTPUT * rates[1]).to_integral_value(
            rounding=ROUND_CEILING))
    except (InvalidOperation, ValueError):
        raise APIError(409, "DISPATCH_BAILIAN_PRICING_REQUIRED") from None
    reserve(micros)
    opener = send or build_opener(ProxyHandler({}), NoRedirect()).open
    try:
        request = Request(base + "/chat/completions", data=payload, method="POST",
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
        with opener(request, timeout=20) as response:
            raw = response.read(32_769)
        if len(raw) > 32_768:
            raise ValueError()
        value = json.loads(json.loads(raw)["choices"][0]["message"]["content"])
        parts = [value.get(name) for name in ("plan", "acceptance")]
        if any(not isinstance(x, str) or not 1 <= len(x) <= 800 or key in x or contains_secret(x) for x in parts):
            raise ValueError()
        return {"plan": parts[0], "acceptance": parts[1], "model": model}
    except (URLError, TimeoutError, OSError):
        raise APIError(503, "DISPATCH_BAILIAN_UNAVAILABLE") from None
    except (ValueError, TypeError, AttributeError, KeyError, IndexError):
        raise APIError(502, "DISPATCH_BAILIAN_RESPONSE_INVALID") from None

