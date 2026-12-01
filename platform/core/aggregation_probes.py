"""Read-only probe adapters. Responses expose only typed, allowlisted fields."""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
import json
import os
from pathlib import Path
import re
from time import monotonic

import httpx

from .aggregation import Reading
from .ai_ecosystem import _dpapi
from .quota_probes import codex_session_windows, quota_sample, safe_pct, safe_timestamp
from .quota_router import CODEX_HOMES, checked_quota_path
from .service import APIError
from .notification_receipts import notifications_ready as local_notifications_ready
from .v40_bridges import evaluate_grok_quota_snapshot

MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")
SECRET = re.compile(r"[!-~]{8,1024}")
WORKSPACE = re.compile(r"[a-z0-9-]{1,63}")
CONFIG_KEYS = {
    "grokbot": ("GROKBOT_TOKEN",), "grok_api": ("XAI_API_KEY", "GROK_DEFAULT_MODEL"),
    "cursor": ("CURSOR_QUOTA_SNAPSHOT",), "deepseek": ("DEEPSEEK_API_KEY",),
    "bailian": ("DASHSCOPE_API_KEY", "DASHSCOPE_WORKSPACE_ID"),
}


def setting(name):
    if os.name == "nt":
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as source:
                value, kind = winreg.QueryValueEx(source, name)
            if isinstance(value, str) and kind in (winreg.REG_SZ, winreg.REG_EXPAND_SZ):
                return value.strip()
        except OSError:
            pass
    return os.environ.get(name, "").strip()


def read_object(path, limit=65536):
    path = checked_quota_path(path)
    with path.open("rb") as stream:
        blob = stream.read(limit + 1)
    if len(blob) > limit:
        raise ValueError("Oversized telemetry")
    data = json.loads(blob.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("Invalid telemetry")
    return data


@lru_cache(maxsize=4)
def _protected_token(path, version):
    with checked_quota_path(path).open("rb") as source:
        blob = source.read(8193)
    if len(blob) > 8192:
        raise ValueError("Oversized credential")
    return _dpapi(blob, encrypt=False).decode("ascii").strip()


def grokbot_token(directory, env=setting):
    token = env("GROKBOT_TOKEN")
    if token:
        return token if SECRET.fullmatch(token) else ""
    path = directory / "grokbot-token.dpapi"
    try:
        token = _protected_token(path, path.stat().st_mtime_ns)
    except (OSError, ValueError, APIError):
        return ""
    return token if SECRET.fullmatch(token) else ""


def cloud_endpoint(key, tail, env=setting):
    if key == "grok_api":
        return "https://api.x.ai/v1/" + tail
    if key != "bailian":
        raise ValueError("Unknown cloud endpoint")
    workspace = env("DASHSCOPE_WORKSPACE_ID")
    if workspace and not WORKSPACE.fullmatch(workspace):
        raise ValueError("Invalid DashScope workspace identifier")
    host = f"{workspace}.cn-beijing.maas.aliyuncs.com" if workspace else "dashscope.aliyuncs.com"
    return f"https://{host}/compatible-mode/v1/" + tail


def model_ids(document):
    items = document.get("data")
    return list(dict.fromkeys(x["id"] for x in items[:128] if isinstance(x, dict)
                              and isinstance(x.get("id"), str) and MODEL.fullmatch(x["id"])
                              and not x["id"].lower().startswith(("sk-", "xai-", "ntfy_")))) if isinstance(items, list) else []


def rate_headers(headers):
    for prefix in ("x-ratelimit-", "ratelimit-"):
        for suffix in ("-requests", ""):
            try:
                maximum = float(headers.get(prefix + "limit" + suffix, ""))
                remaining = float(headers.get(prefix + "remaining" + suffix, ""))
                if 0 < maximum < float("inf") and 0 <= remaining <= maximum:
                    return round(remaining / maximum * 100, 2)
            except ValueError:
                pass
    return None


class ProbeAdapters:
    def __init__(self, runtime, origin, safety, *, env=setting, transport=None, credentials=None, connectivity=None):
        self.runtime, self.origin, self.safety = Path(runtime), origin, safety
        self.env = env
        self.credentials, self.connectivity = credentials, connectivity
        self.client = httpx.Client(transport=transport, trust_env=False, follow_redirects=False,
                                   timeout=httpx.Timeout(1.75, connect=1.35))

    def close(self):
        self.client.close()

    def __call__(self, key):
        if key == "vm_fleet":
            return self.fleet()
        if key in CODEX_HOMES:
            return self.codex(key)
        if key == "cursor":
            return self.cursor()
        if key == "grokbot":
            return self.grokbot()
        return self.cloud(key)

    def fleet(self):
        state = self.safety.state()
        names = self.safety.view()["protected"]
        hosts = [{"name": name, "power": ("unknown" if state.off is None else "off" if name in state.off else "unverified"),
                  "snapshot_chain": None if state.intact is None else name in state.intact,
                  "ag_ready_snapshot": None if state.intact is None else name in state.intact,
                  "proxy_online": None} for name in names]
        status = "standby" if state.barrier is None else "active" if state.barrier == 1 else "degraded"
        return Reading(status, True, error_hint=None if state.barrier == 1 else "等待完整只读证据",
                       quota_text="三机保护锁" if state.barrier == 1 else "保护状态待复验",
                       details={"hosts": hosts, "cbf": state.barrier})

    @staticmethod
    def codex(key):
        home = Path(CODEX_HOMES[key])  # Same registry as quota routing and dispatch.
        has_auth = (home / "auth.json").is_file()
        windows = codex_session_windows(home / "sessions", datetime.now(timezone.utc))
        reading = windows.get("5h")
        if reading is None:
            if "weekly" in windows:
                hint, evidence = "仅周额度 · 无有效 5h 窗口", "weekly_only"
            elif not has_auth:
                hint, evidence = "未检测到 CLI 授权目录或授权文件", "missing_auth"
            else:
                hint, evidence = "等待有效 5h 会话额度样本", "waiting_5h"
            return Reading("degraded" if has_auth else "standby", has_auth, error_hint=hint,
                           details={"quota_evidence": evidence, "auth_present": has_auth})
        pct = reading.remaining_pct
        return Reading("cooldown" if reading.rate_limited or pct == 0 else "active", True, pct,
                       reading.observed_at.timestamp(), reading.reset_at.timestamp() if reading.reset_at else None,
                       quota_text=f"已获 5h 样本 · {pct:.1f}%" if pct is not None else "已获 5h 样本",
                       details={"models": ["codex-cli"], "quota_evidence": "fresh_5h", "auth_present": has_auth},
                       quota_window="codex:5h")

    def cursor(self):
        path = self.env("CURSOR_QUOTA_SNAPSHOT")
        if not path:
            return Reading(error_hint="登录 Cursor 并设置 CURSOR_QUOTA_SNAPSHOT")
        try:
            data = read_object(Path(path))
            now = datetime.now(timezone.utc)
            stamp = safe_timestamp(data.get("observed_at"))
            if data.get("session_active") is not True:
                return Reading(error_hint="Cursor 会话尚未就绪")
            if stamp is None or not 0 <= (now - stamp).total_seconds() <= 900:
                return Reading("degraded", True, error_hint="Cursor 额度样本待更新")
            fast, slow = safe_pct(data.get("fast_remaining_pct")), safe_pct(data.get("slow_remaining_pct"))
            limit = quota_sample({"remaining_pct": fast, "reset_at": data.get("reset_at")}, stamp, now)
            state = "cooldown" if fast == 0 and not slow else "active"
            return Reading(state, True, fast, stamp.timestamp(),
                           limit.reset_at.timestamp() if limit and limit.reset_at else None,
                           quota_text=f"Fast {fast:.1f}%" if fast is not None else None,
                           details={"fast_remaining_pct": fast, "slow_remaining_pct": slow},
                           quota_window="cursor:fast_reset" if limit and limit.reset_at else None)
        except (OSError, ValueError, APIError):
            return Reading(error_hint="Cursor 会话遥测文件不可用")

    def grokbot(self):
        try:
            config = read_object(self.runtime / "secrets" / "grokbot-client.json")
        except (OSError, ValueError, APIError):
            return Reading(error_hint="grokbot-client.json 配置待接入")
        origin = config.get("base_url", self.origin)
        if not isinstance(origin, str) or origin.rstrip("/") != self.origin:
            return Reading("degraded", error_hint="桥接地址与主线不一致")
        token = grokbot_token(self.runtime / "secrets", self.env)
        if not token:
            return Reading(error_hint="配置就绪 · 需要 GROKBOT_TOKEN 或 DPAPI", details={"bridge_config_ready": True})
        status, _, body, elapsed = self.request(self.origin + "/v2/me", token)
        if status != 200 or body.get("subject_id") not in ("grokbot", "agent:grokbot"):
            return Reading("degraded", True, error_hint="GrokBot 身份心跳未通过", latency_ms=elapsed,
                           details={"bridge_config_ready": True})
        quota_path = config.get("quota_snapshot_path")
        try:
            snapshot = read_object(Path(quota_path)) if isinstance(quota_path, str) else {}
        except (OSError, ValueError, APIError):
            snapshot = {}
        valid = evaluate_grok_quota_snapshot(snapshot)
        used = valid.get("used_percent")
        stamp = safe_timestamp(snapshot.get("checked_at")) if used is not None else None
        pct = 100 - used if used is not None else None
        return Reading("cooldown" if valid["mode"] == "reserve" else "active", True, pct,
                       stamp.timestamp() if stamp else None, quota_text=f"Premium · {pct:.1f}%" if pct is not None else None,
                       error_hint=None if pct is not None else "桥接在线 · 等待额度快照",
                       latency_ms=elapsed, details={"bridge_config_ready": True, "heartbeat": True})

    def request(self, url, token, *, method="GET", data=None, headers=None):
        start = monotonic()
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            with self.client.stream(method, url, headers=headers, content=data) as reply:
                status, fields = reply.status_code, reply.headers
                chunks = bytearray()
                if status == 200:
                    for chunk in reply.iter_bytes(chunk_size=8192):
                        chunks.extend(chunk)
                        if len(chunks) > 131072 or monotonic() - start > 2.5:
                            raise ValueError("Probe response exceeds budget")
                doc = json.loads(chunks) if chunks else {}
            return status, fields, doc if isinstance(doc, dict) else {}, round((monotonic() - start) * 1000, 2)
        except (httpx.HTTPError, ValueError, OSError):
            return 0, {}, {}, None

    def cloud(self, key):
        if key == "grok_api" and self.credentials is not None:
            return Reading("offline", error_hint="已停用")
        credential = self.credentials.get(key) if self.credentials else None
        token = credential.key if credential else (self.env(CONFIG_KEYS[key][0]) if self.credentials is None else "")
        if not SECRET.fullmatch(token):
            return Reading(error_hint=f"设置 {CONFIG_KEYS[key][0]}")
        if self.connectivity and not self.connectivity.allows(key):
            return Reading("offline", True, error_hint="离线 · 等待联网")
        try:
            url = "https://api.deepseek.com/user/balance" if key == "deepseek" else (
                credential.base + "/models" if credential else cloud_endpoint(key, "models", self.env))
        except ValueError:
            return Reading("degraded", True, error_hint="Workspace ID 格式无效")
        status, headers, body, elapsed = self.request(url, token)
        if self.connectivity:
            if not status:
                self.connectivity.failed(key)
                return Reading("offline", True, error_hint="连接不可达 · 静默退避")
            self.connectivity.succeeded(key)
        pct = rate_headers(headers)
        if status == 429:
            retry = headers.get("retry-after", "")
            seconds = min(3600, max(1, int(retry))) if retry.isdigit() and len(retry) <= 6 else 60
            return Reading("cooldown", True, pct, reset_at=datetime.now(timezone.utc).timestamp() + seconds,
                           error_hint="HTTP 429", latency_ms=elapsed)
        if status != 200:
            return Reading("degraded", True, error_hint=f"HTTP {status}" if status else "探针超时或连接失败",
                           latency_ms=elapsed)
        if key == "deepseek":
            return deepseek_balance(body, elapsed)
        models = model_ids(body)
        default = self.env("GROK_DEFAULT_MODEL") if key == "grok_api" else (credential.model if credential else "")
        if key == "grok_api" and default and default not in models:
            return Reading("degraded", True, pct, error_hint="默认模型不在该凭据的模型清单内", latency_ms=elapsed)
        return Reading("active" if models else "degraded", True, pct,
                       quota_text=f"请求余量 {pct:.1f}%" if pct is not None else "模型可见 · 额度待观测",
                       latency_ms=elapsed, details={"models": models, "default_model": default or None})

    def readiness(self, slots):
        public = {row["slot_id"]: row["config_ready"] for row in slots}
        return {"slots": public, "internet_online": self.connectivity.connected() if self.connectivity else None,
                "disabled_channels": ["openai", "grok_api"] if self.credentials else [],
                "credential_sources": {provider: (value.source if value else None) for provider in ("deepseek", "bailian")
                    if self.credentials for value in (self.credentials.get(provider),)}, "credentials": [
            {"channel": channel, "variable": name, "configured": bool(self.env(name)),
             "required": name in {"GROKBOT_TOKEN", "XAI_API_KEY", "CURSOR_QUOTA_SNAPSHOT", "DEEPSEEK_API_KEY",
                                  "DASHSCOPE_API_KEY"}}
            for channel, names in CONFIG_KEYS.items() for name in names],
            "notifications_ready": local_notifications_ready(), "notification_channel": "external_grokbot", "ntfy_state": "disabled"}

def deepseek_balance(document, elapsed):
    available = document.get("is_available")
    info = document.get("balance_infos")
    totals = []
    if isinstance(info, list):
        for item in info[:4]:
            if isinstance(item, dict) and item.get("currency") in ("USD", "CNY"):
                try:
                    number = Decimal(str(item.get("total_balance")))
                    if number.is_finite() and abs(number) < 1_000_000:
                        totals.append(f"{item['currency']} {number:.2f}")
                except InvalidOperation:
                    pass
    return Reading("active" if available is True else "degraded", True,
                   quota_text=" · ".join(totals) or None, latency_ms=elapsed,
                   error_hint=None if available is True else "余额未通过供应商可用性检查",
                   details={"balance_available": available is True, "models": []})

