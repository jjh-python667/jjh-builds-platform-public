"""Unified T0 Autonomous Account Warming, Entitlement Profiling, PID Risk Control & Hot-Migration Engine.

Integrates five modular subsystems under the Studio E-drive data root
(``${STUDIO_ROOT}\\data\\studio-v3\\autonomy``):
  1. ``HMMHawkesWarmingEngine`` (HMM circadian states + subcritical Hawkes cadence + local qwen2.5vl/deepseek-r1 triage)
  2. ``EntitlementProfiler`` + ``ContextualBanditDispatcher`` (LinTS Pro business routing)
  3. ``PIDRiskController`` + ``CircuitBreaker`` + ``ProxyFailClosedGuard`` (PID throttling, isolation, zero naked connect)
  4. ``CheckpointTaskStore`` + ``execute_with_hot_migration`` (atomic step checkpoints + lossless cross-account migration)
  5. ``AccountMemoryStore`` (strict ``(workspace_id, account_id)`` isolation backed by Ollama ``bge-m3``)

Red lines strictly enforced:
  * Never mutates Fleet (strictly read-only against ``FleetRuntime`` / ``JJH_FLEET_READ_ONLY=1``).
  * Never stores passwords, cookies, bearer tokens, or proxy auth credentials.
  * Never permits direct/naked connections when an account requires proxy isolation.
  * Exposes only calm natural-language status to daily UI surfaces; technical telemetry
    lives exclusively in ``diagnostics_view()`` (Tier-3 drawer).
"""

from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import random
import re
import tempfile
from threading import Condition, Event, Lock, RLock, Thread
from time import monotonic, time
from typing import Any, Callable
from urllib.request import Request
from uuid import uuid4

from .ai_ecosystem import _open_verified
from .ai_project_memory import redact_local_paths, redact_secrets
from .autonomy_entitlement import (
    ContextualBanditDispatcher,
    EntitlementProfile,
    EntitlementProfiler,
    TaskContext,
    normalize_tier,
)
from .autonomy_memory import AccountMemoryStore
from .autonomy_migration import (
    AccountStepFault,
    CheckpointTaskStore,
    DEFAULT_PRO_STEPS,
    StepExecutionResult,
    StepReceiptEvidence,
    execute_with_hot_migration,
)
from .autonomy_risk import AccountRiskState, BreakerState, ProxyFailClosedGuard
from .autonomy_warming import (
    AccountWarmingRecord,
    HMMHawkesWarmingEngine,
    HawkesConfig,
    LocalAnomalyAdvisor,
    WarmingState,
)
from .quota_router import checked_quota_path
from .service import APIError
from .studio_memory import BgeM3Embedder
from .studio_security import contains_sensitive_content, validate_scope_id
from .studio_storage import atomic_document, now as iso_now, read_plain, studio_root


ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{2,48}$")
PROFILE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")
MAX_ACCOUNTS = 48
STATE_LIMIT = 512 * 1024
OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
LOCAL_CODER_MODEL = "qwen2.5-coder:7b"

POOL_LABELS: dict[str, str] = {
    "pro_business": "承接业务",
    "warming": "自动养号中",
    "cooling": "冷却观察中",
    "attention": "需人工确认",
    "paused": "已暂停托管",
}

TIER_LABELS: dict[str, str] = {
    "pro_max": "Pro Max",
    "pro": "Pro",
    "plus": "Plus",
    "standard": "标准",
    "free": "基础",
    "unknown": "待识别",
}

HUMAN_REASON_LABELS: dict[str, str] = {
    "first_login": "首次登录确认",
    "security_verification": "安全验证确认",
    "relogin_required": "会话需要重新登录",
    "captcha_challenge": "人机验证确认",
    "proxy_missing": "需要检查绑定代理",
    "manual_unlock": "等待人工解锁",
}


def _mask_endpoint(endpoint: str) -> str:
    ep = (endpoint or "").strip()
    if not ep:
        return "未绑定"
    # Extract host portion when passed a full scheme://host:port address
    parsed = ProxyFailClosedGuard.parse_structured(ep)
    host = parsed["host"] if parsed is not None else ep
    parts = host.split(".")
    if len(parts) == 4 and all(p.isdigit() for p in parts):
        return f"{parts[0]}.{parts[1]}.*.*"
    if len(host) > 10:
        return host[:4] + "***" + host[-4:]
    return "***"


def _safe_label(value: Any, max_len: int = 48, *, forbidden: tuple[str, ...] = ()) -> str:
    if not isinstance(value, str):
        raise APIError(400, "AUTONOMY_INVALID_FIELD")
    text = value.strip()
    if not text or len(text) > max_len or contains_sensitive_content(text, forbidden=forbidden):
        raise APIError(400, "AUTONOMY_INVALID_FIELD")
    if any(not ch.isprintable() for ch in text):
        raise APIError(400, "AUTONOMY_INVALID_FIELD")
    return redact_local_paths(redact_secrets(text))


class AutonomyEngine:
    """High-cohesion orchestrator for autonomous warming, Pro entitlement dispatch, and hot migration."""

    def __init__(
        self,
        root: Path,
        *,
        embedder: BgeM3Embedder | None = None,
        open_request=_open_verified,
        ping_fn=None,
        clock: Callable[[], float] = time,
        hawkes_config: HawkesConfig | None = None,
        enable_local_llm: bool | None = None,
        rng: random.Random | None = None,
        business_executor: Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult] | None = None,
        business_step_terminator: Callable[[str, int, str, int], bool] | None = None,
        receipt_verifier: Callable[[str, int, str, str], StepReceiptEvidence | None] | None = None,
        warming_executor: Callable[[dict[str, Any], Any], dict[str, Any]] | None = None,
        probe_executor: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        codex_adapter=None,
    ):
        self.root = studio_root(root)
        self.autonomy_dir = checked_quota_path(self.root / "autonomy")
        self.autonomy_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = checked_quota_path(self.autonomy_dir / "state.json")
        self._clock = clock
        self._open = open_request
        self._rng = rng
        self._lock = RLock()
        self._drain_cond = Condition(self._lock)

        use_local_llm = (open_request is _open_verified) if enable_local_llm is None else bool(enable_local_llm)
        self._use_local_llm = use_local_llm

        self._business_executor = business_executor
        self._business_step_terminator = business_step_terminator
        self._warming_executor = warming_executor
        self._probe_executor = probe_executor
        self._codex_adapter = codex_adapter

        self.memory = AccountMemoryStore(self.root, embedder=embedder, clock=clock)
        self.tasks = CheckpointTaskStore(self.root, clock=clock, receipt_verifier=receipt_verifier)
        self.advisor = LocalAnomalyAdvisor(open_request=open_request, enable_local_llm=use_local_llm)
        self.warming = HMMHawkesWarmingEngine(config=hawkes_config, advisor=self.advisor)
        self.profiler = EntitlementProfiler()
        self.bandit = ContextualBanditDispatcher()
        self.proxy_guard = ProxyFailClosedGuard(ping_fn=ping_fn)

        self._accounts: dict[str, dict[str, Any]] = {}
        self._warming_records: dict[str, AccountWarmingRecord] = {}
        self._risk_states: dict[str, AccountRiskState] = {}
        self._queued_observations: dict[str, list[dict[str, Any]]] = {}
        self._in_flight_by_account: dict[str, int] = {}
        self._last_dispatch_at: dict[str, float] = {}
        self._active_tasks: int = 0
        self._closing: bool = False
        self._last_tick_at: float = 0.0
        self._tick_count: int = 0
        self._stop_event = Event()
        self._bg_thread: Thread | None = None

        self._load_state()

    def _resolve_business_executor(
        self,
        step_executor: Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult] | None = None,
    ) -> Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult] | None:
        """Resolve native hard-proxy-bound business executor ONLY.

        Third-party user-space CLIs (such as `codex.exe`) cannot enforce kernel-level proxy exit
        isolation from Python and are strictly forbidden as multi-account Autonomy executors.
        """
        if not callable(self._business_step_terminator):
            return None
        if step_executor is not None:
            return step_executor
        if self._business_executor is not None:
            return self._business_executor
        return None

    @property
    def executor_configured(self) -> bool:
        return self._resolve_business_executor() is not None

    @property
    def executor_status_label(self) -> str:
        if self.executor_configured:
            return "真实执行器已就绪"
        return "待配置真实执行器"

    # ------------------------------------------------------------------
    # State Persistence
    # ------------------------------------------------------------------

    def _load_state(self) -> None:
        try:
            raw = read_plain(self.state_path, STATE_LIMIT)
            doc = json.loads(raw)
        except (FileNotFoundError, OSError, ValueError):
            return
        if not isinstance(doc, dict) or doc.get("schema") != 1:
            return
        accounts = doc.get("accounts")
        if isinstance(accounts, dict):
            for acct_id, item in list(accounts.items())[:MAX_ACCOUNTS]:
                if isinstance(acct_id, str) and isinstance(item, dict):
                    rec = dict(item)
                    rec.setdefault("owner_account_id", "default")
                    # Rehydrate structured proxy config if missing; fail-closed if unparseable
                    if not isinstance(rec.get("proxy_config"), dict):
                        parsed = self.proxy_guard.parse_structured(str(rec.get("proxy_endpoint") or ""))
                        if parsed is not None:
                            rec["proxy_config"] = parsed
                            rec["proxy_endpoint"] = parsed["address"]
                            rec["proxy_masked"] = _mask_endpoint(parsed["host"])
                        else:
                            rec["proxy_config"] = None
                            rec["proxy_masked"] = _mask_endpoint(str(rec.get("proxy_endpoint") or ""))
                    else:
                        addr = str(rec["proxy_config"].get("address") or "")
                        parsed = self.proxy_guard.parse_structured(addr)
                        rec["proxy_config"] = parsed
                        if parsed is not None:
                            rec["proxy_endpoint"] = parsed["address"]
                            rec["proxy_masked"] = _mask_endpoint(parsed["host"])
                    rec["proxy_required"] = True
                    self._accounts[acct_id] = rec
        warming = doc.get("warming")
        if isinstance(warming, dict):
            for acct_id, item in warming.items():
                if acct_id in self._accounts and isinstance(item, dict):
                    self._warming_records[acct_id] = AccountWarmingRecord.from_dict(item)
        risk = doc.get("risk")
        if isinstance(risk, dict):
            for acct_id, item in risk.items():
                if acct_id in self._accounts and isinstance(item, dict):
                    self._risk_states[acct_id] = AccountRiskState.from_dict(item)
        self.bandit.load_dict(doc.get("bandit"))

        # Ensure every loaded account has warming & risk states initialized
        for acct_id, acct in self._accounts.items():
            self._warming_records.setdefault(acct_id, AccountWarmingRecord(account_id=acct_id))
            risk_obj = self._risk_states.setdefault(
                acct_id, AccountRiskState(account_id=acct_id, proxy_id=str(acct.get("proxy_id") or acct_id))
            )
            if acct.get("proxy_config") is None:
                risk_obj.proxy_status = "disconnected"

    def _save_state_locked(self) -> None:
        now_ts = float(self._clock())
        payload = {
            "schema": 1,
            "updated_at": iso_now(),
            "accounts": self._accounts,
            "warming": {k: v.to_dict() for k, v in self._warming_records.items()},
            "risk": {k: v.to_dict(now_ts) for k, v in self._risk_states.items()},
            "bandit": self.bandit.to_dict(),
        }
        atomic_document(self.state_path, payload, limit=STATE_LIMIT)

    # ------------------------------------------------------------------
    # Background Scheduler Lifecycle
    # ------------------------------------------------------------------

    def start_background(self, interval_s: float = 15.0, *, server=None) -> None:
        with self._lock:
            if self._closing:
                return
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return
            self._stop_event.clear()
            wait_s = max(0.05, float(interval_s))

            def _loop():
                while not self._stop_event.wait(wait_s):
                    if self._closing or self._stop_event.is_set():
                        break
                    try:
                        self.tick(server=server)
                    except Exception:
                        pass

            self._bg_thread = Thread(target=_loop, name="autonomy-engine", daemon=True)
            self._bg_thread.start()

    def stop_background(self, *, timeout_s: float = 5.0) -> bool:
        """Signal the background scheduler thread to stop and wait until it has cleanly exited."""
        self._stop_event.set()
        thread = self._bg_thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=max(0.5, float(timeout_s)))
            return not thread.is_alive()
        return True

    def close(self, *, timeout_s: float = 5.0) -> bool:
        """Gracefully drain background worker + all in-flight tasks before closing SQLite stores."""
        deadline = monotonic() + max(0.5, float(timeout_s))
        with self._lock:
            self._closing = True
            self._stop_event.set()

        # 1. Wait for background thread exit
        rem = max(0.2, deadline - monotonic())
        bg_stopped = self.stop_background(timeout_s=rem)

        # 2. Wait for all in-flight business tasks to finish cleanly
        with self._lock:
            while self._active_tasks > 0:
                rem = deadline - monotonic()
                if rem <= 0:
                    break
                self._drain_cond.wait(timeout=rem)
            drained = self._active_tasks == 0
            try:
                self._save_state_locked()
            except Exception:
                pass

        # 3. Close SQLite stores and CLI adapters only after background thread and in-flight tasks have exited
        if self._codex_adapter is not None:
            try:
                self._codex_adapter.close()
            except Exception:
                pass
        self.tasks.close()
        self.memory.close()
        return bg_stopped and drained

    # ------------------------------------------------------------------
    # Account Registry & Strict Isolation Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _account_proxy_address(acct: dict[str, Any]) -> str:
        cfg = acct.get("proxy_config")
        if isinstance(cfg, dict) and cfg.get("address"):
            return str(cfg["address"])
        return str(acct.get("proxy_endpoint") or "")

    def _active_proxy_bindings_locked(self) -> dict[str, str]:
        return {
            acct_id: self._account_proxy_address(acct)
            for acct_id, acct in self._accounts.items()
            if self._account_proxy_address(acct)
        }

    def register_account(
        self,
        *,
        label: str,
        profile_id: str,
        proxy_endpoint_raw: str,
        account_id: str | None = None,
        workspace_id: str = "default",
        owner_account_id: str = "default",
        entitlement_tier: str = "pro",
        remaining_quota_pct: float = 100.0,
        proxy_required: bool = True,
        login_verified: bool = True,
        managed_locked: bool = True,
        timezone_name: str = "America/Los_Angeles",
        slot_ref: str = "",
        vm_id: str = "",
        maturity_score: float = 65.0,
    ) -> dict[str, Any]:
        """Enroll a strictly isolated managed account with bound profile, fingerprint, and structured proxy."""
        # Permanently prohibit proxy exemptions (零裸连)
        if not proxy_required:
            raise APIError(403, "DIRECT_CONNECT_BLOCKED")

        clean_label = _safe_label(label, 48)
        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        acct_id = (account_id or ("acct_" + uuid4().hex[:12])).strip()
        if not ACCOUNT_ID_RE.fullmatch(acct_id):
            raise APIError(400, "AUTONOMY_INVALID_ACCOUNT_ID")
        prof_id = str(profile_id or "").strip()
        if not PROFILE_ID_RE.fullmatch(prof_id):
            raise APIError(400, "AUTONOMY_INVALID_PROFILE")

        structured_proxy = self.proxy_guard.parse_structured(str(proxy_endpoint_raw or ""))
        if structured_proxy is None:
            raise APIError(400, "INVALID_PROXY_ADDRESS")
        canonical_addr = structured_proxy["address"]
        proxy_host = structured_proxy["host"]
        masked_proxy = _mask_endpoint(proxy_host)

        tier = normalize_tier(entitlement_tier)
        quota = max(0.0, min(100.0, float(remaining_quota_pct)))
        mat = max(0.0, min(100.0, float(maturity_score)))

        with self._lock:
            existing = self._accounts.get(acct_id)
            if existing is not None and (
                existing.get("workspace_id") != ws or existing.get("owner_account_id", "default") != owner
            ):
                raise APIError(403, "FORBIDDEN")
            if existing is None and len(self._accounts) >= MAX_ACCOUNTS:
                raise APIError(409, "AUTONOMY_ACCOUNT_LIMIT")
            # Zero cross-account profile / proxy collision check (canonical address + exit host)
            for other_id, other in self._accounts.items():
                if other_id == acct_id:
                    continue
                if other.get("profile_id") == prof_id:
                    raise APIError(409, "AUTONOMY_PROFILE_CONFLICT")
                other_addr = self._account_proxy_address(other)
                other_parsed = self.proxy_guard.parse_structured(other_addr)
                if other_parsed is not None and (
                    other_parsed["address"].lower() == canonical_addr.lower()
                    or other_parsed["host"].lower() == proxy_host.lower()
                ):
                    raise APIError(409, "AUTONOMY_PROXY_CONFLICT")

            fp_hash = sha256(f"{ws}|{owner}|{acct_id}|{prof_id}".encode("utf-8")).hexdigest()[:20]
            proxy_id = "pxy_" + sha256(f"{acct_id}|{canonical_addr}".encode("utf-8")).hexdigest()[:12]
            ts = iso_now()
            needs_human = not bool(login_verified)
            human_reason = "first_login" if needs_human else ""

            record = {
                "account_id": acct_id,
                "workspace_id": ws,
                "owner_account_id": owner,
                "label": clean_label,
                "profile_id": prof_id,
                "fingerprint_hash": fp_hash,
                "proxy_id": proxy_id,
                "proxy_config": structured_proxy,
                "proxy_endpoint": canonical_addr,
                "proxy_masked": masked_proxy,
                "proxy_required": True,
                "timezone": str(timezone_name or "America/Los_Angeles")[:48],
                "managed_locked": bool(managed_locked),
                "login_verified": bool(login_verified),
                "entitlement_tier": tier,
                "remaining_quota_pct": quota,
                "needs_human": needs_human,
                "human_reason": human_reason,
                "slot_ref": str(slot_ref or "")[:32],
                "vm_id": str(vm_id or "")[:32],
                "created_at": existing["created_at"] if existing else ts,
                "updated_at": ts,
            }
            self._accounts[acct_id] = record
            warm = self._warming_records.get(acct_id) or AccountWarmingRecord(account_id=acct_id)
            warm.maturity_score = max(warm.maturity_score, mat)
            if managed_locked and login_verified and warm.state == WarmingState.SLEEP:
                warm.state = WarmingState.LIGHT_BROWSE
            self._warming_records[acct_id] = warm

            risk = self._risk_states.get(acct_id) or AccountRiskState(account_id=acct_id, proxy_id=proxy_id)
            risk.proxy_id = proxy_id
            risk.proxy_status = "healthy"
            self._risk_states[acct_id] = risk

            self._save_state_locked()

        self.memory.record(
            ws,
            acct_id,
            "entitlement_history",
            f"账号「{clean_label}」已纳入独立隔离托管，识别权益：{TIER_LABELS.get(tier, tier)}（剩余额度 {round(quota)}%）。",
            owner_account_id=owner,
            tags=("enroll", tier),
            metadata={"tier": tier, "quota_pct": quota, "profile_id": prof_id},
        )
        return self.account_view(acct_id, workspace_id=ws, owner_account_id=owner)

    def _require_account_locked(
        self,
        account_id: str,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict[str, Any]:
        acct = self._accounts.get(account_id)
        if acct is None:
            raise APIError(404, "AUTONOMY_ACCOUNT_NOT_FOUND")
        if workspace_id is not None and acct.get("workspace_id") != workspace_id:
            raise APIError(403, "FORBIDDEN")
        if owner_account_id is not None and acct.get("owner_account_id", "default") != owner_account_id:
            raise APIError(403, "FORBIDDEN")
        return acct

    def toggle_managed(
        self,
        account_id: str,
        *,
        locked: bool,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict[str, Any]:
        """One-click toggle between '锁定托管' and '暂停托管'."""
        with self._lock:
            acct = self._require_account_locked(
                account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
            )
            acct["managed_locked"] = bool(locked)
            acct["updated_at"] = iso_now()
            warm = self._warming_records[account_id]
            if locked and acct["login_verified"] and not acct["needs_human"]:
                warm.next_due_at = 0.0
            self._save_state_locked()
            ws, owner, label = acct["workspace_id"], acct.get("owner_account_id", "default"), acct["label"]

        self.memory.record(
            ws,
            account_id,
            "dispatch_audit",
            f"账号「{label}」已切换为{'锁定自动托管' if locked else '暂停托管'}。",
            owner_account_id=owner,
            tags=("toggle", "locked" if locked else "paused"),
        )
        return self.account_view(account_id, workspace_id=ws, owner_account_id=owner)

    def confirm_human_resolved(
        self,
        account_id: str,
        *,
        entitlement_tier: str | None = None,
        remaining_quota_pct: float | None = None,
        restore_proxy: bool = True,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict[str, Any]:
        """Operator confirms login/security challenge completed in isolated environment."""
        with self._lock:
            acct = self._require_account_locked(
                account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
            )
            risk = self._risk_states[account_id]
            acct["login_verified"] = True
            acct["needs_human"] = False
            acct["human_reason"] = ""
            if entitlement_tier is not None:
                acct["entitlement_tier"] = normalize_tier(entitlement_tier)
            if remaining_quota_pct is not None:
                acct["remaining_quota_pct"] = max(0.0, min(100.0, float(remaining_quota_pct)))
            if restore_proxy and self.proxy_guard.parse_structured(self._account_proxy_address(acct)) is not None:
                risk.proxy_status = "healthy"
                risk.proxy_stability = max(0.85, risk.proxy_stability)
                risk.proxy_breaker.reset_after_human()
            risk.account_breaker.reset_after_human()
            self._queued_observations.pop(account_id, None)
            acct["updated_at"] = iso_now()
            self._save_state_locked()
            ws, owner, label = acct["workspace_id"], acct.get("owner_account_id", "default"), acct["label"]

        self.memory.record(
            ws,
            account_id,
            "dispatch_audit",
            f"账号「{label}」人工确认已完成，安全恢复自动托管与权益检测。",
            owner_account_id=owner,
            tags=("human_resolved",),
        )
        return self.account_view(account_id, workspace_id=ws, owner_account_id=owner)

    def find_account_by_profile(self, profile_id: str) -> dict[str, str] | None:
        """Return bound autonomy account + canonical structured proxy for a browser profile_id (if managed)."""
        pid = str(profile_id or "").strip()
        if not pid:
            return None
        with self._lock:
            for aid, acct in self._accounts.items():
                if str(acct.get("profile_id") or "") == pid:
                    return {
                        "account_id": aid,
                        "workspace_id": str(acct.get("workspace_id") or "default"),
                        "owner_account_id": str(acct.get("owner_account_id") or "default"),
                        "proxy_address": self._account_proxy_address(acct),
                    }
        return None

    def verify_account_proxy(self, account_id: str, *, allow_probe: bool = False) -> tuple[bool, str]:
        """Check ProxyFailClosedGuard binding & health for one account."""
        with self._lock:
            acct = self._accounts.get(account_id)
            if acct is None:
                return False, "ACCOUNT_NOT_FOUND"
            risk = self._risk_states[account_id]
            now_ts = float(self._clock())
            check = self.proxy_guard.validate(
                account_id=account_id,
                proxy_endpoint=self._account_proxy_address(acct),
                proxy_required=True,
                proxy_status=risk.proxy_status,
                proxy_breaker=risk.proxy_breaker,
                active_bindings=self._active_proxy_bindings_locked(),
                now_ts=now_ts,
                allow_probe=allow_probe,
            )
            return check.allowed, check.code

    def launch_isolated_environment(
        self,
        account_id: str,
        server=None,
        token: str = "",
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
    ) -> dict[str, Any]:
        """Open/focus the account's exact isolated browser environment — fail-closed if proxy is unhealthy/colliding."""
        with self._lock:
            acct = dict(
                self._require_account_locked(
                    account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
                )
            )
            risk = self._risk_states[account_id]
            now_ts = float(self._clock())
            proxy_addr = self._account_proxy_address(acct)
            proxy_check = self.proxy_guard.validate(
                account_id=account_id,
                proxy_endpoint=proxy_addr,
                proxy_required=True,
                proxy_status=risk.proxy_status,
                proxy_breaker=risk.proxy_breaker,
                active_bindings=self._active_proxy_bindings_locked(),
                now_ts=now_ts,
                allow_probe=True,
            )

        if not proxy_check.allowed:
            raise APIError(403, proxy_check.code)

        prof_id = str(acct["profile_id"])
        masked = str(acct.get("proxy_masked") or _mask_endpoint(proxy_addr))
        # If linked to a real 32-hex V4.0 browser profile, launch with mandatory proxy binding & guard callback
        if server is not None and token and re.fullmatch(r"[0-9a-f]{32}", prof_id):
            gw = getattr(server, "platform_v24", None)
            v40 = getattr(gw, "v40", None) if gw is not None else None
            if v40 is not None and getattr(v40, "browser", None) is not None:
                launched = v40.browser.launch_profile(
                    token,
                    prof_id,
                    allow_already_running_focus=True,
                    proxy_server=proxy_addr,
                    require_proxy=True,
                    proxy_guard_fn=lambda: self.verify_account_proxy(account_id, allow_probe=True),
                )
                return {
                    "launched": True,
                    "mode": "v40_browser",
                    "account_id": account_id,
                    "profile_id": prof_id,
                    "proxy_masked": masked,
                    "proxy_ready": True,
                    "entry_url": "/legacy?view=browser",
                    "detail": f"已唤起独立代理隔离环境（{prof_id[:8]}）",
                    "pid": launched.get("pid") if isinstance(launched, dict) else None,
                }

        return {
            "launched": False,
            "mode": "legacy_redirect",
            "account_id": account_id,
            "profile_id": prof_id,
            "proxy_masked": masked,
            "proxy_ready": True,
            "entry_url": "/legacy?view=browser",
            "detail": "请在新打开的隔离浏览器面板中完成该账号确认，完成后返回点「已完成确认」。",
        }

    # ------------------------------------------------------------------
    # Isolation & Entitlement Evaluation (Read-Only against Fleet & Quota)
    # ------------------------------------------------------------------

    def _read_external_snapshots(self, server=None) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        quota_slots: dict[str, dict[str, Any]] = {}
        fleet_nodes: dict[str, dict[str, Any]] = {}
        if server is None:
            return quota_slots, fleet_nodes

        qr = getattr(server, "quota_router", None)
        if qr is not None:
            try:
                if hasattr(qr, "readonly_status"):
                    st = qr.readonly_status(ttl_s=5.0)
                else:
                    st = qr.status(read_only=True)
                for row in st.get("items") or ():
                    if isinstance(row, dict) and row.get("slot_id"):
                        quota_slots[str(row["slot_id"])] = row
            except Exception:
                pass

        # Strictly READ-ONLY against Fleet (honors JJH_FLEET_READ_ONLY=1 unconditionally)
        fleet = getattr(server, "fleet", None)
        if fleet is not None:
            try:
                st = fleet.status()
                for row in st.get("items") or ():
                    cfg = row.get("config") or {}
                    vm_id = cfg.get("vm_id")
                    if vm_id:
                        fleet_nodes[str(vm_id)] = row
            except Exception:
                pass
        return quota_slots, fleet_nodes

    def _memory_risk_penalty_locked(
        self,
        workspace_id: str,
        owner_account_id: str,
        account_id: str,
        now_ts: float,
    ) -> float:
        """Query account-isolated risk memory strictly within (workspace_id, owner_account_id, account_id)."""
        try:
            lessons = self.memory.retrieve(
                workspace_id,
                account_id,
                "429 限流 熔断 代理 断开 验证 风险 fault rate limit proxy challenge",
                owner_account_id=owner_account_id,
                category="risk_lesson",
                top_k=5,
                min_score=0.05,
            )
        except Exception:
            return 0.0
        if not lessons:
            return 0.0
        penalty = 0.0
        for rec in lessons:
            age_hours = max(0.0, (now_ts - float(rec.updated_at)) / 3600.0)
            decay = 1.0 / (1.0 + age_hours / 12.0)
            sev_weight = 0.16 if rec.severity == "critical" else (0.09 if rec.severity == "warn" else 0.03)
            penalty += sev_weight * decay * max(0.5, min(1.5, rec.importance / 1.5))
        return round(max(0.0, min(0.45, penalty)), 4)

    def _evaluate_profile_locked(
        self,
        account_id: str,
        *,
        now_ts: float,
        quota_slots: dict[str, dict[str, Any]] | None = None,
        fleet_nodes: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[EntitlementProfile, Any]:
        acct = self._accounts[account_id]
        risk = self._risk_states[account_id]
        warm = self._warming_records[account_id]
        proxy_addr = self._account_proxy_address(acct)
        proxy_check = self.proxy_guard.validate(
            account_id=account_id,
            proxy_endpoint=proxy_addr,
            proxy_required=True,
            proxy_status=risk.proxy_status,
            proxy_breaker=risk.proxy_breaker,
            active_bindings=self._active_proxy_bindings_locked(),
            now_ts=now_ts,
        )
        slot_data = (quota_slots or {}).get(str(acct.get("slot_ref") or ""))
        vm_data = (fleet_nodes or {}).get(str(acct.get("vm_id") or ""))
        ws = str(acct["workspace_id"])
        owner = str(acct.get("owner_account_id") or "default")
        mem_penalty = self._memory_risk_penalty_locked(ws, owner, account_id, now_ts)
        profile = self.profiler.evaluate(
            account=acct,
            risk=risk,
            proxy_check=proxy_check,
            maturity_score=warm.maturity_score,
            now_ts=now_ts,
            quota_slot=slot_data,
            fleet_node=vm_data,
            in_flight=self._in_flight_by_account.get(account_id, 0),
            last_dispatch_at=self._last_dispatch_at.get(account_id, 0.0),
            memory_risk_penalty=mem_penalty,
        )
        return profile, proxy_check

    def verify_account_isolation(
        self,
        account_id: str,
        *,
        expected_workspace_id: str | None = None,
        expected_owner_account_id: str | None = None,
    ) -> tuple[bool, str]:
        """Strict pre-flight check guaranteeing zero cross-account contamination & zero naked connect."""
        with self._lock:
            acct = self._accounts.get(account_id)
            if acct is None:
                return False, "ACCOUNT_NOT_FOUND"
            if expected_workspace_id is not None and acct.get("workspace_id") != expected_workspace_id:
                return False, "WORKSPACE_ISOLATION_VIOLATION"
            if (
                expected_owner_account_id is not None
                and acct.get("owner_account_id", "default") != expected_owner_account_id
            ):
                return False, "OWNER_ISOLATION_VIOLATION"
            if acct.get("needs_human") or not acct.get("login_verified"):
                return False, "ACCOUNT_NEEDS_HUMAN"
            if not acct.get("managed_locked"):
                return False, "ACCOUNT_PAUSED"
            risk = self._risk_states[account_id]
            now_ts = float(self._clock())
            if not risk.account_breaker.can_dispatch(now_ts):
                return False, "ACCOUNT_CIRCUIT_OPEN"
            if risk.pid.snapshot.concurrency_limit <= 0:
                return False, "PID_CONCURRENCY_THROTTLED"

            proxy_check = self.proxy_guard.validate(
                account_id=account_id,
                proxy_endpoint=self._account_proxy_address(acct),
                proxy_required=True,
                proxy_status=risk.proxy_status,
                proxy_breaker=risk.proxy_breaker,
                active_bindings=self._active_proxy_bindings_locked(),
                now_ts=now_ts,
            )
            if not proxy_check.allowed:
                return False, proxy_check.code

            # Verify unique profile & fingerprint binding
            prof_id = acct.get("profile_id")
            fp_hash = acct.get("fingerprint_hash")
            for other_id, other in self._accounts.items():
                if other_id != account_id and (
                    other.get("profile_id") == prof_id or other.get("fingerprint_hash") == fp_hash
                ):
                    return False, "PROFILE_ISOLATION_VIOLATION"
            return True, "OK"

    def probe_account(
        self,
        account_id: str,
        *,
        entitlement_tier: str | None = None,
        remaining_quota_pct: float | None = None,
        proxy_reachable: bool | None = None,
        latency_ms: float | None = None,
        live_tcp_probe: bool = False,
        probe_receipt_id: str = "",
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        server=None,
    ) -> dict[str, Any]:
        """Refresh entitlement profile and proxy health from real observations (fail-closed on proxy failure)."""
        now_ts = float(self._clock())
        with self._lock:
            acct = self._require_account_locked(
                account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
            )
            risk = self._risk_states[account_id]
            prev_tier = acct["entitlement_tier"]
            if entitlement_tier is not None:
                acct["entitlement_tier"] = normalize_tier(entitlement_tier)
            if remaining_quota_pct is not None:
                acct["remaining_quota_pct"] = max(0.0, min(100.0, float(remaining_quota_pct)))

            proxy_addr = self._account_proxy_address(acct)
            if live_tcp_probe:
                res = self.proxy_guard.probe_tcp(proxy_addr)
                proxy_reachable = res.proxy_healthy
                if res.latency_ms is not None:
                    latency_ms = float(res.latency_ms)

            if proxy_reachable is False:
                risk.record_outcome(
                    now_ts=now_ts, success=False, proxy_error=True, latency_ms=latency_ms, reason="PROXY_PROBE_FAILED"
                )
            elif proxy_reachable is True:
                if self.proxy_guard.parse_structured(proxy_addr) is None:
                    risk.record_outcome(
                        now_ts=now_ts, success=False, proxy_error=True, reason="INVALID_PROXY_ADDRESS"
                    )
                else:
                    risk.proxy_status = "healthy"
                    risk.record_outcome(now_ts=now_ts, success=True, latency_ms=latency_ms)
                    if probe_receipt_id:
                        acct["last_probe_receipt_id"] = str(probe_receipt_id)[:128]

            acct["updated_at"] = iso_now()
            self._save_state_locked()
            ws, owner, label, new_tier, quota = (
                acct["workspace_id"],
                acct.get("owner_account_id", "default"),
                acct["label"],
                acct["entitlement_tier"],
                acct["remaining_quota_pct"],
            )

        if new_tier != prev_tier:
            self.memory.record(
                ws,
                account_id,
                "entitlement_history",
                f"账号「{label}」权益已更新：{TIER_LABELS.get(prev_tier, prev_tier)} → {TIER_LABELS.get(new_tier, new_tier)}（剩余 {round(quota)}%）。",
                owner_account_id=owner,
                tags=("entitlement_change", new_tier),
                metadata={"prev_tier": prev_tier, "new_tier": new_tier, "quota_pct": quota},
                importance=1.5,
            )
        if proxy_reachable is False:
            self.memory.record(
                ws,
                account_id,
                "risk_lesson",
                f"账号「{label}」绑定代理探测失败，已触发熔断隔离并严格阻断裸连。",
                owner_account_id=owner,
                severity="warn",
                tags=("proxy_drop", "no_direct_connect"),
                importance=1.8,
            )
        return self.account_view(account_id, workspace_id=ws, owner_account_id=owner, server=server)

    def ingest_anomaly_observation(
        self,
        account_id: str,
        observation: dict[str, Any],
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        server=None,
    ) -> dict[str, Any]:
        """Real observation & anomaly intake for background HMM inference and risk feedback."""
        if not isinstance(observation, dict):
            raise APIError(400, "AUTONOMY_INVALID_FIELD")
        if contains_sensitive_content(observation):
            raise APIError(400, "STUDIO_SECRET_DETECTED")
        now_ts = float(self._clock())
        with self._lock:
            acct = self._require_account_locked(
                account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
            )
            warm = self._warming_records[account_id]
            risk = self._risk_states[account_id]
            ws = acct["workspace_id"]
            owner = acct.get("owner_account_id", "default")

            # Immediate Bayes forward-filter latent state inference
            local_hour = int((now_ts // 3600) % 24)
            inferred, posterior = self.warming.infer_latent_state(
                warm,
                observation,
                local_hour=local_hour,
                risk_pressure=risk.pid.snapshot.risk_pressure,
            )
            # Queue structured signal so next background tick also runs anomaly triage if DOM/screenshot provided
            q = self._queued_observations.setdefault(account_id, [])
            q.append(dict(observation))
            if len(q) > 16:
                del q[:-16]

            # Update real risk telemetry when explicit failure signals are observed
            if observation.get("challenge"):
                acct["needs_human"] = True
                acct["human_reason"] = "security_verification"
                risk.record_outcome(
                    now_ts=now_ts,
                    success=False,
                    challenge=True,
                    latency_ms=observation.get("latency_ms"),
                    reason="OBSERVED_CHALLENGE",
                )
            elif observation.get("rate_limited"):
                risk.record_outcome(
                    now_ts=now_ts,
                    success=False,
                    rate_limited=True,
                    latency_ms=observation.get("latency_ms"),
                    reason="OBSERVED_RATE_LIMIT",
                )
            elif observation.get("proxy_error"):
                risk.record_outcome(
                    now_ts=now_ts,
                    success=False,
                    proxy_error=True,
                    latency_ms=observation.get("latency_ms"),
                    reason="OBSERVED_PROXY_ERROR",
                )
            elif observation.get("error"):
                risk.record_outcome(
                    now_ts=now_ts,
                    success=False,
                    latency_ms=observation.get("latency_ms"),
                    reason="OBSERVED_ERROR",
                )
            elif observation.get("clean_response") and observation.get("receipt_id"):
                risk.record_outcome(
                    now_ts=now_ts,
                    success=True,
                    latency_ms=observation.get("latency_ms"),
                )

            acct["updated_at"] = iso_now()
            self._save_state_locked()

        return {
            "account_id": account_id,
            "inferred_state": inferred.value,
            "state_belief": {st.value: round(val, 5) for st, val in posterior.items()},
            "account": self.account_view(account_id, workspace_id=ws, owner_account_id=owner, server=server),
        }

    # ------------------------------------------------------------------
    # Autonomous Tick: Real Probe Recovery + Observation-Driven Warming
    # ------------------------------------------------------------------

    def tick(
        self,
        *,
        server=None,
        force_warming: bool = False,
        anomaly_by_account: dict[str, dict[str, Any]] | None = None,
        observation_by_account: dict[str, dict[str, Any]] | None = None,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        rng: random.Random | None = None,
    ) -> dict[str, Any]:
        """Run one bounded autonomous control cycle using ONLY real observations and verified receipts."""
        now_ts = float(self._clock())
        gen = rng or self._rng or random.SystemRandom()
        quota_slots, fleet_nodes = self._read_external_snapshots(server)
        events: list[dict[str, Any]] = []
        memory_writes: list[tuple[str, str, str, str, str, str, tuple[str, ...]]] = []

        with self._lock:
            self._last_tick_at = now_ts
            self._tick_count += 1
            active_bindings = self._active_proxy_bindings_locked()

            for acct_id, acct in list(self._accounts.items()):
                if workspace_id is not None and acct.get("workspace_id") != workspace_id:
                    continue
                if owner_account_id is not None and acct.get("owner_account_id", "default") != owner_account_id:
                    continue
                risk = self._risk_states[acct_id]
                warm = self._warming_records[acct_id]
                ws = acct["workspace_id"]
                owner = acct.get("owner_account_id", "default")
                proxy_addr = self._account_proxy_address(acct)

                # 1. Check proxy fail-closed BEFORE any action (零裸连)
                proxy_check = self.proxy_guard.validate(
                    account_id=acct_id,
                    proxy_endpoint=proxy_addr,
                    proxy_required=True,
                    proxy_status=risk.proxy_status,
                    proxy_breaker=risk.proxy_breaker,
                    active_bindings=active_bindings,
                    now_ts=now_ts,
                    allow_probe=True,
                )
                if not acct.get("managed_locked") or not acct.get("login_verified") or acct.get("needs_human"):
                    continue

                if not proxy_check.allowed:
                    events.append({
                        "account_id": acct_id,
                        "kind": "proxy_blocked",
                        "code": proxy_check.code,
                    })
                    continue

                # 2. HALF_OPEN recovery ONLY via real probe adapter with verifiable receipt (ZERO fake 340ms success!)
                if risk.account_breaker.refresh(now_ts) == BreakerState.HALF_OPEN:
                    if self._probe_executor is None:
                        events.append({"account_id": acct_id, "kind": "probe_pending_executor"})
                        continue
                    if risk.account_breaker.begin_probe(now_ts):
                        try:
                            probe_res = self._probe_executor(dict(acct)) or {}
                        except Exception as exc:
                            probe_res = {"ok": False, "reason": str(exc)[:120]}
                        receipt_id = str(probe_res.get("receipt_id") or "").strip()
                        real_latency = probe_res.get("latency_ms")
                        if probe_res.get("ok") and receipt_id:
                            risk.record_outcome(
                                now_ts=now_ts,
                                success=True,
                                latency_ms=float(real_latency) if real_latency is not None else None,
                            )
                            acct["last_probe_receipt_id"] = receipt_id[:128]
                            events.append({
                                "account_id": acct_id,
                                "kind": "circuit_recovered",
                                "receipt_id": receipt_id[:64],
                            })
                            memory_writes.append((
                                ws,
                                owner,
                                acct_id,
                                "dispatch_audit",
                                f"账号「{acct['label']}」冷却观察期结束，真实探测回执（{receipt_id[:16]}）通过并恢复健康池。",
                                "info",
                                ("circuit_recovery",),
                            ))
                        else:
                            risk.record_outcome(
                                now_ts=now_ts,
                                success=False,
                                rate_limited=bool(probe_res.get("rate_limited")),
                                challenge=bool(probe_res.get("challenge")),
                                proxy_error=bool(probe_res.get("proxy_error")),
                                latency_ms=float(real_latency) if real_latency is not None else None,
                                reason=str(probe_res.get("reason") or "HALF_OPEN_PROBE_FAILED"),
                            )
                            events.append({"account_id": acct_id, "kind": "probe_failed"})
                        continue

                if risk.account_breaker.state == BreakerState.OPEN:
                    continue

                # Drain any real observations/anomalies queued for this account
                queued = self._queued_observations.pop(acct_id, [])
                merged_obs: dict[str, Any] = {}
                for item in queued:
                    merged_obs.update(item)
                if observation_by_account and acct_id in observation_by_account:
                    merged_obs.update(observation_by_account[acct_id])

                anomaly = (anomaly_by_account or {}).get(acct_id)
                if anomaly is None and any(
                    merged_obs.get(k) for k in ("dom_summary", "error_hint", "screenshot_b64", "page_url_path")
                ):
                    anomaly = {
                        k: merged_obs.get(k, "")
                        for k in ("dom_summary", "error_hint", "screenshot_b64", "page_url_path")
                    }

                # 3. Advance HMM + Hawkes warming cycle modulated by PID risk pressure + account memory risk lessons
                pid_snap = risk.pid.snapshot
                mem_penalty = self._memory_risk_penalty_locked(ws, owner, acct_id, now_ts)
                combined_risk_pressure = min(1.0, pid_snap.risk_pressure + mem_penalty * 0.85)
                interval_scale = max(1.0, pid_snap.min_interval_s / max(1.0, risk.pid.base_interval_s))
                plan, decision = self.warming.step(
                    warm,
                    now_ts=now_ts,
                    tz_name=str(acct.get("timezone") or "America/Los_Angeles"),
                    risk_pressure=combined_risk_pressure,
                    pid_interval_scale=interval_scale,
                    anomaly_signal=anomaly,
                    observation=merged_obs or None,
                    rng=gen,
                    force=force_warming,
                )
                if plan is None:
                    continue

                if decision is not None and decision.requires_human:
                    acct["needs_human"] = True
                    acct["human_reason"] = "security_verification"
                    acct["updated_at"] = iso_now()
                    risk.record_outcome(
                        now_ts=now_ts, success=False, challenge=True, reason="WARMING_HUMAN_CHALLENGE"
                    )
                    memory_writes.append((
                        ws,
                        owner,
                        acct_id,
                        "risk_lesson",
                        f"养号巡检（{decision.model_used}）发现安全验证提示，已暂停自动操作等待人工确认：{decision.reason}",
                        "warn",
                        ("needs_human", decision.model_used),
                    ))
                elif decision is not None and decision.verdict in ("safe_degrade", "cooldown"):
                    if decision.verdict == "cooldown":
                        risk.record_outcome(
                            now_ts=now_ts, success=False, rate_limited=True, reason="WARMING_RATE_LIMIT"
                        )
                    memory_writes.append((
                        ws,
                        owner,
                        acct_id,
                        "warming_lesson",
                        f"养号巡检（{decision.model_used}）识别异常并安全降级为 {plan.action}：{decision.reason}",
                        "info",
                        ("safe_degrade", decision.model_used),
                    ))
                elif self._warming_executor is not None:
                    # Execute warming step via real adapter and record ONLY real observed outcomes
                    try:
                        w_res = self._warming_executor(dict(acct), plan) or {}
                    except Exception as exc:
                        w_res = {"ok": False, "reason": str(exc)[:120]}
                    w_receipt = str(w_res.get("receipt_id") or "").strip()
                    w_lat = w_res.get("latency_ms")
                    if w_res.get("ok") and w_receipt:
                        risk.record_outcome(
                            now_ts=now_ts,
                            success=True,
                            latency_ms=float(w_lat) if w_lat is not None else None,
                        )
                        memory_writes.append((
                            ws,
                            owner,
                            acct_id,
                            "warming_lesson",
                            f"完成自然节律养号动作 {plan.action}（停留 {plan.dwell_seconds}s，成熟度 {round(warm.maturity_score)}，回执 {w_receipt[:12]}）。",
                            "info",
                            ("warming_ok", plan.next_state.value),
                        ))
                    else:
                        risk.record_outcome(
                            now_ts=now_ts,
                            success=False,
                            rate_limited=bool(w_res.get("rate_limited")),
                            challenge=bool(w_res.get("challenge")),
                            proxy_error=bool(w_res.get("proxy_error")),
                            latency_ms=float(w_lat) if w_lat is not None else None,
                            reason=str(w_res.get("reason") or "WARMING_EXEC_FAILED"),
                        )
                else:
                    # No real warming executor configured -> NEVER forge 320ms success feedback!
                    events.append({
                        "account_id": acct_id,
                        "kind": "warming_planned_no_executor",
                        "state": plan.next_state.value,
                        "action": plan.action,
                        "degraded": plan.degraded,
                        "requires_human": False,
                    })
                    continue

                events.append({
                    "account_id": acct_id,
                    "kind": "warming_step",
                    "state": plan.next_state.value,
                    "action": plan.action,
                    "degraded": plan.degraded,
                    "requires_human": bool(decision and decision.requires_human),
                })

            self._save_state_locked()

        for ws, owner, acct_id, cat, content, sev, tags in memory_writes:
            self.memory.record(ws, acct_id, cat, content, owner_account_id=owner, severity=sev, tags=tags)

        return {
            "tick": self._tick_count,
            "events": events,
            "summary": self.summary_view(
                workspace_id=workspace_id, owner_account_id=owner_account_id, server=server
            ),
        }

    # ------------------------------------------------------------------
    # Isolated Sandbox Drill (ZERO Mutation to Production State / SQLite)
    # ------------------------------------------------------------------

    def run_isolated_drill(
        self,
        *,
        fault_type: str = "rate_limit_429",
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Run failover/hot-migration verification inside a completely isolated temp sandbox.

        Production accounts, circuit breakers, Bandit arms, and SQLite stores are NEVER touched.
        """
        valid_faults = {
            "rate_limit_429",
            "circuit_break",
            "proxy_drop",
            "quota_exhausted",
            "needs_human",
        }
        if fault_type not in valid_faults:
            raise APIError(400, "AUTONOMY_INVALID_FAULT_TYPE")
        ws = validate_scope_id(workspace_id, "workspace_id")
        fault_code = (
            "proxy_disconnected" if fault_type == "proxy_drop"
            else "circuit_open" if fault_type == "circuit_break"
            else "challenge_required" if fault_type == "needs_human"
            else fault_type
        )
        fired = {"done": False}

        drill_gate = Lock()
        drill_stopped = Event()

        def _stop_drill_step(*_):
            with drill_gate:
                drill_stopped.set()
            return True

        def _drill_step(acct, step_idx, step_name, handoff):
            with drill_gate:
                if drill_stopped.is_set() or handoff["_cancel_token"].is_set():
                    raise APIError(409, "AUTONOMY_STEP_LEASE_LOST")
                return _simulate_step(acct, step_idx, step_name, handoff)

        def _simulate_step(acct: dict[str, Any], step_idx: int, step_name: str, handoff: dict[str, Any]) -> StepExecutionResult:
            if not fired["done"] and step_idx == 1:
                fired["done"] = True
                raise AccountStepFault(fault_code, detail="沙箱演练触发故障切换验证", latency_ms=1800.0)
            return StepExecutionResult(
                output_snapshot=f"[DRILL] {acct['label']} 完成 {step_name}（前序检查点 {len(handoff['completed_steps'])}）",
                latency_ms=180.0,
                quota_cost_pct=2.0,
                upstream_receipt_id=f"drill_rcpt_{step_idx}_{acct['account_id']}",
            )

        with tempfile.TemporaryDirectory(prefix="autonomy_drill_") as tmp:
            sandbox = AutonomyEngine(
                Path(tmp) / "sandbox_studio",
                embedder=self.memory.embedder,
                enable_local_llm=False,
                clock=self._clock,
                rng=random.Random(20261127),
                business_executor=_drill_step,
                business_step_terminator=_stop_drill_step,
            )
            try:
                sandbox.register_account(
                    account_id="drill_primary",
                    label="演练主号 A",
                    profile_id="drill_prof_a",
                    proxy_endpoint_raw="socks5://198.51.100.201:1080",
                    workspace_id=ws,
                    owner_account_id="drill_sandbox",
                    entitlement_tier="pro_max",
                    remaining_quota_pct=95.0,
                    maturity_score=90.0,
                )
                sandbox.register_account(
                    account_id="drill_backup",
                    label="演练备号 B",
                    profile_id="drill_prof_b",
                    proxy_endpoint_raw="socks5://198.51.100.202:1080",
                    workspace_id=ws,
                    owner_account_id="drill_sandbox",
                    entitlement_tier="pro",
                    remaining_quota_pct=90.0,
                    maturity_score=85.0,
                )
                task = sandbox.submit_and_run_business_task(
                    title="隔离沙箱故障切换演练",
                    input_context="验证检查点无损迁移与断路器隔离（不污染生产状态）",
                    workspace_id=ws,
                    owner_account_id="drill_sandbox",
                )
            finally:
                sandbox.close()
        return {
            "sandbox": True,
            "production_mutated": False,
            "fault_type": fault_type,
            "task": task,
        }

    # ------------------------------------------------------------------
    # Pro Real-Business Dispatch & Checkpointed Hot Migration
    # ------------------------------------------------------------------

    def _local_assist_step(self, step_name: str, title: str, context: str) -> tuple[str, str]:
        """Use local Ollama qwen2.5-coder:7b / deepseek-r1:8b for lightweight prep/verification when online."""
        if not self._use_local_llm:
            return "", ""
        model = LOCAL_CODER_MODEL if step_name == "quality_verify" else "deepseek-r1:8b"
        prompt = (
            f"请用不超过 80 个中文字符为任务「{title}」生成「{step_name}」阶段简明核验摘要。"
            f"输入背景：{context[:280]}"
        )
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "options": {"num_predict": 110, "temperature": 0.2},
        }
        try:
            req = Request(
                OLLAMA_CHAT_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            with self._open(req, timeout=2.5) as resp:
                doc = json.loads(resp.read(32 * 1024))
            text = str((doc.get("message") or {}).get("content") or "").strip()
            text = re.sub(r"<think>[\s\S]*?</think>", "", text).strip()
            if text and not contains_sensitive_content(text):
                return redact_local_paths(redact_secrets(text))[:200], model
        except Exception:
            pass
        return "", ""

    def submit_and_run_business_task(
        self,
        *,
        title: str,
        input_context: str,
        workspace_id: str = "default",
        owner_account_id: str = "default",
        task_type: str = "pro_coding",
        pro_required: bool = True,
        estimated_minutes: float = 6.0,
        steps: list[str] | tuple[str, ...] | None = None,
        step_executor: Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult] | None = None,
        server=None,
        rng: random.Random | None = None,
        forbidden: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Create, route via Contextual Bandit, execute with checkpoints, and hot-migrate on fault."""
        with self._lock:
            if self._closing:
                raise APIError(503, "AUTONOMY_SHUTTING_DOWN")
        executor = self._resolve_business_executor(step_executor)
        if executor is None:
            raise APIError(503, "AUTONOMY_EXECUTOR_NOT_CONFIGURED")

        ws = validate_scope_id(workspace_id, "workspace_id")
        owner = validate_scope_id(owner_account_id, "owner_account_id")
        clean_title = _safe_label(title, 80, forbidden=forbidden)
        if not isinstance(input_context, str) or not input_context.strip() or len(input_context) > 2400:
            raise APIError(400, "AUTONOMY_INVALID_TASK")
        if contains_sensitive_content(input_context, forbidden=forbidden):
            raise APIError(400, "STUDIO_SECRET_DETECTED")

        task = self.tasks.create_task(
            workspace_id=ws,
            owner_account_id=owner,
            title=clean_title,
            input_context=input_context,
            task_type=task_type,
            pro_required=pro_required,
            estimated_minutes=estimated_minutes,
            steps=steps or DEFAULT_PRO_STEPS,
            forbidden=forbidden,
        )
        return self.run_task(
            task["task_id"],
            workspace_id=ws,
            owner_account_id=owner,
            step_executor=executor,
            server=server,
            rng=rng,
        )

    def run_task(
        self,
        task_id: str,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        step_executor: Callable[[dict[str, Any], int, str, dict[str, Any]], StepExecutionResult] | None = None,
        server=None,
        rng: random.Random | None = None,
    ) -> dict[str, Any]:
        """Execute or resume a checkpointed Pro business task strictly within its authorized tenant scope."""
        executor = self._resolve_business_executor(step_executor)
        if executor is None:
            raise APIError(503, "AUTONOMY_EXECUTOR_NOT_CONFIGURED")

        with self._lock:
            if self._closing:
                raise APIError(503, "AUTONOMY_SHUTTING_DOWN")
            self._active_tasks += 1

        held_permit_account: dict[str, str | None] = {"id": None}

        def _release_permit() -> None:
            prev_id = held_permit_account["id"]
            if prev_id:
                with self._lock:
                    cur = self._in_flight_by_account.get(prev_id, 0)
                    if cur <= 1:
                        self._in_flight_by_account.pop(prev_id, None)
                    else:
                        self._in_flight_by_account[prev_id] = cur - 1
                    self._last_dispatch_at[prev_id] = float(self._clock())
                held_permit_account["id"] = None

        try:
            if workspace_id is not None and owner_account_id is not None:
                task = self.tasks.require_task_for_scope(
                    task_id, workspace_id=workspace_id, owner_account_id=owner_account_id
                )
            else:
                task = self.tasks.get_task(task_id)
                if task is None:
                    raise APIError(404, "AUTONOMY_TASK_NOT_FOUND")
                if workspace_id is not None and task["workspace_id"] != workspace_id:
                    raise APIError(403, "FORBIDDEN")
                if owner_account_id is not None and task.get("owner_account_id", "default") != owner_account_id:
                    raise APIError(403, "FORBIDDEN")

            task_ws = task["workspace_id"]
            task_owner = task.get("owner_account_id", "default")
            gen = rng or self._rng or random.SystemRandom()
            quota_slots, fleet_nodes = self._read_external_snapshots(server)
            task_ctx = TaskContext(
                task_type=task["task_type"],
                estimated_minutes=task["estimated_minutes"],
                pro_required=task["pro_required"],
            )
            chosen_contexts: dict[str, list[float]] = {}

            def _select(cur_task: dict[str, Any], excluded: set[str]) -> dict[str, Any] | None:
                _release_permit()
                now_ts = float(self._clock())
                with self._lock:
                    # Strictly enforce same (workspace_id, owner_account_id) for BOTH initial dispatch & migration!
                    scoped_ids = [
                        aid
                        for aid, a in self._accounts.items()
                        if a.get("workspace_id") == task_ws
                        and a.get("owner_account_id", "default") == task_owner
                    ]
                    profiles = [
                        self._evaluate_profile_locked(
                            aid, now_ts=now_ts, quota_slots=quota_slots, fleet_nodes=fleet_nodes
                        )[0]
                        for aid in scoped_ids
                    ]
                    pick = self.bandit.select(
                        profiles, task_ctx, exclude_accounts=excluded, rng=gen, explore=True, now_ts=now_ts
                    )
                    if pick is None:
                        return None
                    # Reserve real PID concurrency permit immediately under lock
                    self._in_flight_by_account[pick.account_id] = (
                        self._in_flight_by_account.get(pick.account_id, 0) + 1
                    )
                    held_permit_account["id"] = pick.account_id
                    chosen_contexts[pick.account_id] = pick.context
                    acct = dict(self._accounts[pick.account_id])
                    acct["bandit_score"] = pick.score
                    acct["entitlement_profile"] = next(p.to_dict() for p in profiles if p.account_id == pick.account_id)
                    acct["_proxy_address"] = self._account_proxy_address(acct)
                    acct["_proxy_guard_fn"] = lambda aid=pick.account_id: self.verify_account_proxy(aid)
                    return acct

            def _verify_scoped(aid: str) -> tuple[bool, str]:
                return self.verify_account_isolation(
                    aid, expected_workspace_id=task_ws, expected_owner_account_id=task_owner
                )

            def _on_success(acct: dict[str, Any], result: StepExecutionResult) -> None:
                aid = acct["account_id"]
                now_ts = float(self._clock())
                with self._lock:
                    live_acct = self._accounts[aid]
                    risk = self._risk_states[aid]
                    live_acct["remaining_quota_pct"] = max(
                        0.0, float(live_acct.get("remaining_quota_pct", 100.0)) - result.quota_cost_pct
                    )
                    live_acct["updated_at"] = iso_now()
                    risk.record_outcome(now_ts=now_ts, success=True, latency_ms=result.latency_ms)
                    ctx_vec = chosen_contexts.get(aid)
                    if ctx_vec:
                        self.bandit.record_feedback(aid, ctx_vec, success=True, latency_ms=result.latency_ms)
                    self._save_state_locked()

            def _on_fault(acct: dict[str, Any], fault: AccountStepFault, step_idx: int) -> None:
                aid = acct["account_id"]
                now_ts = float(self._clock())
                with self._lock:
                    live_acct = self._accounts[aid]
                    risk = self._risk_states[aid]
                    code = fault.fault_code
                    if code == "quota_exhausted":
                        live_acct["remaining_quota_pct"] = 0.0
                        risk.account_breaker.trip(now_ts, reason="QUOTA_EXHAUSTED")
                    elif code == "proxy_disconnected":
                        risk.record_outcome(now_ts=now_ts, success=False, proxy_error=True, latency_ms=fault.latency_ms, reason=code)
                    elif code == "challenge_required":
                        live_acct["needs_human"] = True
                        live_acct["human_reason"] = "security_verification"
                        risk.record_outcome(now_ts=now_ts, success=False, challenge=True, latency_ms=fault.latency_ms, reason=code)
                    elif code == "rate_limit_429":
                        risk.record_outcome(now_ts=now_ts, success=False, rate_limited=True, latency_ms=fault.latency_ms or 2200.0, reason=code)
                        risk.account_breaker.trip(now_ts, reason="RATE_LIMIT_429_ISOLATED")
                    else:
                        risk.record_outcome(now_ts=now_ts, success=False, latency_ms=fault.latency_ms, reason=code)
                        risk.account_breaker.trip(now_ts, reason=code.upper())

                    live_acct["updated_at"] = iso_now()
                    ctx_vec = chosen_contexts.get(aid)
                    if ctx_vec:
                        self.bandit.record_feedback(
                            aid,
                            ctx_vec,
                            success=False,
                            rate_limited=(code == "rate_limit_429"),
                            migrated_away=True,
                        )
                    self._save_state_locked()
                    ws, owner = live_acct["workspace_id"], live_acct.get("owner_account_id", "default")

                self.memory.record(
                    ws,
                    aid,
                    "risk_lesson",
                    f"执行 Pro 业务第 {step_idx + 1} 步时发生 {code}，已自动隔离并触发任务检查点热迁移。",
                    owner_account_id=owner,
                    severity="warn",
                    tags=("task_fault", code),
                    importance=1.9,
                )

            final_task = execute_with_hot_migration(
                self.tasks,
                task_id,
                select_account=_select,
                verify_isolation_and_proxy=_verify_scoped,
                run_step=executor,
                on_step_success=_on_success,
                on_account_fault=_on_fault,
                on_lease_lost=self._business_step_terminator,
            )

            winner_id = final_task.get("current_account_id")
            if winner_id and winner_id in self._accounts and final_task["state"] == "succeeded":
                ws = self._accounts[winner_id]["workspace_id"]
                owner = self._accounts[winner_id].get("owner_account_id", "default")
                self.memory.record(
                    ws,
                    winner_id,
                    "dispatch_audit",
                    f"高质量承接并完成 Pro 业务「{final_task['title']}」（换号次数：{final_task['migration_count']}）。",
                    owner_account_id=owner,
                    tags=("pro_delivered",),
                    metadata={"task_id": task_id, "migrations": final_task["migration_count"]},
                )
            return final_task
        finally:
            _release_permit()
            with self._lock:
                self._active_tasks = max(0, self._active_tasks - 1)
                if self._active_tasks == 0:
                    self._drain_cond.notify_all()

    # ------------------------------------------------------------------
    # Minimalist Natural-Language Views & Tier-3 Diagnostics
    # ------------------------------------------------------------------

    def account_view(
        self,
        account_id: str,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        server=None,
    ) -> dict[str, Any]:
        """Calm, jargon-free account card payload for daily UI surfaces."""
        now_ts = float(self._clock())
        quota_slots, fleet_nodes = self._read_external_snapshots(server)
        with self._lock:
            acct = self._require_account_locked(
                account_id, workspace_id=workspace_id, owner_account_id=owner_account_id
            )
            profile, proxy_check = self._evaluate_profile_locked(
                account_id, now_ts=now_ts, quota_slots=quota_slots, fleet_nodes=fleet_nodes
            )
            human_reason = str(acct.get("human_reason") or "")
            if not proxy_check.allowed and profile.pool == "attention" and not human_reason:
                human_reason = "proxy_missing"
            return {
                "account_id": acct["account_id"],
                "workspace_id": acct["workspace_id"],
                "label": acct["label"],
                "profile_id": acct["profile_id"],
                "proxy_masked": str(acct.get("proxy_masked") or _mask_endpoint(self._account_proxy_address(acct))),
                "proxy_ready": proxy_check.allowed,
                "managed_locked": bool(acct.get("managed_locked")),
                "login_verified": bool(acct.get("login_verified")),
                "needs_human": profile.pool == "attention",
                "human_reason": HUMAN_REASON_LABELS.get(human_reason, "需要人工确认") if profile.pool == "attention" else "",
                "tier": profile.tier,
                "tier_label": TIER_LABELS.get(profile.tier, "标准"),
                "pro_capable": profile.pro_capable,
                "remaining_quota_pct": round(profile.remaining_quota_pct),
                "pool": profile.pool,
                "status_label": POOL_LABELS.get(profile.pool, "等待中"),
                "health_pct": round(profile.health_score * 100),
                "updated_at": acct["updated_at"],
            }

    def accounts_view(
        self,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        server=None,
    ) -> list[dict[str, Any]]:
        with self._lock:
            ids = [
                aid
                for aid, acct in self._accounts.items()
                if (workspace_id is None or acct.get("workspace_id") == workspace_id)
                and (owner_account_id is None or acct.get("owner_account_id", "default") == owner_account_id)
            ]
        items = [
            self.account_view(aid, workspace_id=workspace_id, owner_account_id=owner_account_id, server=server)
            for aid in ids
        ]
        order = {"attention": 0, "pro_business": 1, "warming": 2, "cooling": 3, "paused": 4}
        items.sort(key=lambda row: (order.get(row["pool"], 9), row["label"]))
        return items

    def summary_view(
        self,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        server=None,
    ) -> dict[str, Any]:
        """Natural-language status summary for topbar status capsule (strictly ZERO algorithm jargon)."""
        items = self.accounts_view(workspace_id=workspace_id, owner_account_id=owner_account_id, server=server)
        counts = {"pro_business": 0, "warming": 0, "cooling": 0, "attention": 0, "paused": 0}
        for row in items:
            counts[row["pool"]] = counts.get(row["pool"], 0) + 1
        total = len(items)
        managed = sum(1 for row in items if row["managed_locked"])

        capsule_text = ""
        capsule_tone = "idle"
        if total > 0:
            parts: list[str] = []
            if counts["pro_business"]:
                parts.append(f"{counts['pro_business']} 个账号承接业务")
            if counts["warming"]:
                parts.append(f"{counts['warming']} 个账号养号中")
            if counts["cooling"]:
                parts.append(f"{counts['cooling']} 个账号冷却中")
            if counts["attention"]:
                parts.append(f"{counts['attention']} 个需人工确认")
            if not parts:
                parts.append(f"{counts['paused']} 个已暂停托管")
            prefix = "自动托管中" if managed > 0 else "托管已暂停"
            capsule_text = f"{prefix} · " + " · ".join(parts[:3])
            if counts["attention"] > 0:
                capsule_tone = "attention"
            elif counts["pro_business"] > 0 or counts["warming"] > 0:
                capsule_tone = "active"
            elif counts["cooling"] > 0:
                capsule_tone = "cooling"

        recent_tasks = self.tasks.list_tasks(
            workspace_id=workspace_id, owner_account_id=owner_account_id, limit=12
        )
        recent_migrations = sum(int(t.get("migration_count") or 0) for t in recent_tasks)
        return {
            "total_accounts": total,
            "managed_count": managed,
            "business_count": counts["pro_business"],
            "warming_count": counts["warming"],
            "cooling_count": counts["cooling"],
            "attention_count": counts["attention"],
            "paused_count": counts["paused"],
            "capsule_text": capsule_text,
            "capsule_tone": capsule_tone,
            "recent_task_count": len(recent_tasks),
            "recent_migrations": recent_migrations,
            "executor_configured": self.executor_configured,
            "executor_status_label": self.executor_status_label,
        }

    def diagnostics_view(
        self,
        *,
        workspace_id: str | None = None,
        owner_account_id: str | None = None,
        include_global: bool = False,
        server=None,
    ) -> dict[str, Any]:
        """Tier-3 read-only technical diagnostics strictly partitioned by tenant unless include_global=True."""
        now_ts = float(self._clock())
        quota_slots, fleet_nodes = self._read_external_snapshots(server)
        with self._lock:
            scoped_ids = [
                aid
                for aid, acct in self._accounts.items()
                if (workspace_id is None or acct.get("workspace_id") == workspace_id)
                and (owner_account_id is None or acct.get("owner_account_id", "default") == owner_account_id)
            ]
            accounts_diag = []
            for aid in scoped_ids:
                acct = self._accounts[aid]
                profile, proxy_check = self._evaluate_profile_locked(
                    aid, now_ts=now_ts, quota_slots=quota_slots, fleet_nodes=fleet_nodes
                )
                warm = self._warming_records[aid]
                risk = self._risk_states[aid]
                ws = acct["workspace_id"]
                owner = acct.get("owner_account_id", "default")
                accounts_diag.append({
                    "account_id": aid,
                    "workspace_id": ws,
                    "label": acct["label"],
                    "profile_id": acct["profile_id"],
                    "fingerprint_hash": acct["fingerprint_hash"],
                    "proxy_masked": str(acct.get("proxy_masked") or _mask_endpoint(self._account_proxy_address(acct))),
                    "proxy_check": {
                        "allowed": proxy_check.allowed,
                        "code": proxy_check.code,
                        "healthy": proxy_check.proxy_healthy,
                    },
                    "entitlement": profile.to_dict(),
                    "warming": {
                        "hmm_state": warm.state.value,
                        "state_belief": {st.value: round(v, 4) for st, v in warm.normalized_belief().items()},
                        "last_action": warm.last_action,
                        "hawkes_intensity": round(warm.last_intensity, 4),
                        "branching_ratio": round(self.warming.config.branching_ratio, 4),
                        "hourly_count": self.warming.hourly_event_count(warm.event_timestamps, now_ts),
                        "daily_count": warm.daily_count,
                        "daily_limit": self.warming.config.daily_limit,
                        "maturity_score": round(warm.maturity_score, 1),
                    },
                    "risk": risk.to_dict(now_ts),
                    "memory_counts": self.memory.account_counts(ws, aid, owner_account_id=owner),
                })

            all_bandit = self.bandit.diagnostics()
            scoped_bandit = {
                "exploration_v": all_bandit["exploration_v"],
                "arms": {aid: arm for aid, arm in all_bandit["arms"].items() if aid in scoped_ids},
            }
            if workspace_id is not None and owner_account_id is not None:
                mem_view = self.memory.tenant_stats(workspace_id, owner_account_id)
            elif include_global:
                mem_view = self.memory.stats()
            else:
                mem_view = self.memory.tenant_stats(workspace_id or "default", owner_account_id or "default")

            result: dict[str, Any] = {
                "read_only": True,
                "executor_configured": self.executor_configured,
                "executor_status_label": self.executor_status_label,
                "summary": self.summary_view(
                    workspace_id=workspace_id, owner_account_id=owner_account_id, server=server
                ),
                "accounts": accounts_diag,
                "bandit": scoped_bandit,
                "memory": mem_view,
                "recent_tasks": self.tasks.list_tasks(
                    workspace_id=workspace_id, owner_account_id=owner_account_id, limit=10
                ),
            }
            if include_global:
                result["global_ops"] = {
                    "tick_count": self._tick_count,
                    "total_accounts": len(self._accounts),
                    "active_tasks": self._active_tasks,
                    "bandit": all_bandit,
                    "memory": self.memory.stats(),
                }
            return result
