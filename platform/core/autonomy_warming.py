"""HMM circadian state machine + Hawkes self-exciting process auto-warming engine.

Models realistic human-like account activity cycles across 4 latent behavioral states
(``SLEEP``, ``LIGHT_BROWSE``, ``DEEP_INTERACT``, ``COOLDOWN``) paired with a
subcritical Hawkes process (Ogata thinning) for natural burst-and-decay cadence.

Safety invariants:
  * Hard anti-burst bounds: minimum inter-event gap, sliding hourly cap, daily cap,
    and subcritical branching ratio (alpha / beta <= 0.65 < 1.0).
  * Strict sensitive-action avoidance: billing, password, OAuth, security-write, and
    account-deletion actions are unconditionally forbidden.
  * Local Ollama ``qwen2.5vl:7b`` (vision) and ``deepseek-r1:8b`` (reasoning) assist
    with page anomaly triage and safe degradation — never blind-clicking unknown UI.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
import json
import math
import random
import re
from typing import Any
from urllib.request import Request
from zoneinfo import ZoneInfo

from .ai_ecosystem import _open_verified


OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
LOCAL_VISION_MODEL = "qwen2.5vl:7b"
LOCAL_REASON_MODEL = "deepseek-r1:8b"


class WarmingState(str, Enum):
    SLEEP = "SLEEP"
    LIGHT_BROWSE = "LIGHT_BROWSE"
    DEEP_INTERACT = "DEEP_INTERACT"
    COOLDOWN = "COOLDOWN"


SAFE_ACTIONS: dict[WarmingState, tuple[str, ...]] = {
    WarmingState.SLEEP: ("idle_sleep",),
    WarmingState.LIGHT_BROWSE: (
        "scroll_feed",
        "read_docs",
        "view_changelog",
        "idle_dwell",
    ),
    WarmingState.DEEP_INTERACT: (
        "light_prompt",
        "open_workspace_doc",
        "summarize_public_page",
        "check_release_notes",
    ),
    WarmingState.COOLDOWN: ("passive_cooldown",),
}

SENSITIVE_ACTIONS = frozenset({
    "billing_change",
    "password_change",
    "delete_account",
    "security_settings_write",
    "payment_submit",
    "bulk_export",
    "oauth_revoke",
    "api_key_rotate",
    "mfa_disable",
    "profile_email_change",
    "mass_follow",
    "rapid_submit",
})

_HUMAN_CHALLENGE_RE = re.compile(
    r"(captcha|verify you are human|security check|two-factor|2fa|otp|sign in again|"
    r"session expired|unusual activity|confirm your identity|人机验证|安全验证|滑块|重新登录|账号验证)",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"(429|too many requests|rate limit|slow down|try again later|temporarily restricted|限流|请求过于频繁|稍后再试)",
    re.IGNORECASE,
)
_LAYOUT_DRIFT_RE = re.compile(
    r"(selector not found|unexpected dom|layout shift|element missing|blank page|modal overlay|"
    r"页面结构变化|元素缺失|弹窗遮挡|渲染异常)",
    re.IGNORECASE,
)


@dataclass
class HawkesConfig:
    """Subcritical Hawkes parameters (units in hours for rates, seconds for guardrails)."""

    mu_light_per_hour: float = 1.6
    mu_deep_per_hour: float = 2.4
    alpha_per_hour: float = 1.15
    beta_per_hour: float = 2.6  # branching ratio eta = alpha/beta ~= 0.442 < 1.0
    min_gap_s: float = 90.0
    max_gap_s: float = 5400.0
    max_events_per_hour: int = 6
    daily_limit: int = 24
    burst_cooldown_intensity: float = 5.2

    def __post_init__(self) -> None:
        if self.beta_per_hour <= 0:
            raise ValueError("Hawkes decay beta must be positive")
        if self.alpha_per_hour < 0:
            raise ValueError("Hawkes excitation alpha must be non-negative")
        # Enforce strict subcriticality (eta = alpha / beta <= 0.65) so bursts always decay.
        max_alpha = self.beta_per_hour * 0.65
        if self.alpha_per_hour > max_alpha:
            self.alpha_per_hour = max_alpha
        self.min_gap_s = max(15.0, float(self.min_gap_s))
        self.max_gap_s = max(self.min_gap_s + 60.0, float(self.max_gap_s))
        self.max_events_per_hour = max(1, int(self.max_events_per_hour))
        self.daily_limit = max(1, int(self.daily_limit))

    @property
    def branching_ratio(self) -> float:
        return self.alpha_per_hour / self.beta_per_hour


@dataclass(frozen=True)
class WarmingPlan:
    account_id: str
    prev_state: WarmingState
    next_state: WarmingState
    action: str
    dwell_seconds: float
    next_due_at: float
    hawkes_intensity: float
    hourly_count: int
    daily_count: int
    degraded: bool = False
    note: str = ""


@dataclass(frozen=True)
class AnomalyDecision:
    verdict: str  # "safe_continue" | "safe_degrade" | "cooldown" | "needs_human"
    safe_action: str
    requires_human: bool
    reason: str
    model_used: str


@dataclass
class AccountWarmingRecord:
    account_id: str
    state: WarmingState = WarmingState.SLEEP
    event_timestamps: list[float] = field(default_factory=list)
    day_key: str = ""
    daily_count: int = 0
    next_due_at: float = 0.0
    last_action: str = "idle_sleep"
    last_intensity: float = 0.0
    maturity_score: float = 20.0
    consecutive_clean_runs: int = 0
    state_belief: dict[str, float] = field(default_factory=dict)

    def normalized_belief(self) -> dict[WarmingState, float]:
        belief: dict[WarmingState, float] = {}
        for st in WarmingState:
            raw = self.state_belief.get(st.value)
            if isinstance(raw, (int, float)) and math.isfinite(raw) and raw >= 0.0:
                belief[st] = float(raw)
        total = sum(belief.values())
        if len(belief) == len(WarmingState) and total > 1e-9:
            return {st: val / total for st, val in belief.items()}
        # Cold-start prior centered on current discrete state
        return {
            st: (0.76 if st == self.state else 0.08)
            for st in WarmingState
        }

    def set_belief(self, belief: dict[WarmingState, float]) -> None:
        total = sum(max(0.0, float(v)) for v in belief.values()) or 1.0
        self.state_belief = {
            st.value: round(max(0.0, float(belief.get(st, 0.0))) / total, 6)
            for st in WarmingState
        }

    def to_dict(self) -> dict[str, Any]:
        norm = self.normalized_belief()
        return {
            "account_id": self.account_id,
            "state": self.state.value,
            "event_timestamps": [round(float(t), 3) for t in self.event_timestamps[-48:]],
            "day_key": self.day_key,
            "daily_count": int(self.daily_count),
            "next_due_at": round(float(self.next_due_at), 3),
            "last_action": self.last_action,
            "last_intensity": round(float(self.last_intensity), 4),
            "maturity_score": round(float(self.maturity_score), 2),
            "consecutive_clean_runs": int(self.consecutive_clean_runs),
            "state_belief": {st.value: round(val, 5) for st, val in norm.items()},
        }

    @classmethod
    def from_dict(cls, doc: dict[str, Any]) -> AccountWarmingRecord:
        raw_state = str(doc.get("state") or WarmingState.SLEEP.value)
        try:
            state = WarmingState(raw_state)
        except ValueError:
            state = WarmingState.SLEEP
        raw_belief = doc.get("state_belief")
        parsed_belief: dict[str, float] = {}
        if isinstance(raw_belief, dict):
            for st in WarmingState:
                val = raw_belief.get(st.value)
                if isinstance(val, (int, float)) and math.isfinite(val) and val >= 0.0:
                    parsed_belief[st.value] = float(val)
        return cls(
            account_id=str(doc.get("account_id") or ""),
            state=state,
            event_timestamps=[float(t) for t in (doc.get("event_timestamps") or ())[-48:]],
            day_key=str(doc.get("day_key") or ""),
            daily_count=max(0, int(doc.get("daily_count") or 0)),
            next_due_at=float(doc.get("next_due_at") or 0.0),
            last_action=str(doc.get("last_action") or "idle_sleep"),
            last_intensity=float(doc.get("last_intensity") or 0.0),
            maturity_score=max(0.0, min(100.0, float(doc.get("maturity_score", 20.0)))),
            consecutive_clean_runs=max(0, int(doc.get("consecutive_clean_runs") or 0)),
            state_belief=parsed_belief,
        )


def is_sensitive_action(action: str) -> bool:
    if not isinstance(action, str):
        return True
    cleaned = action.strip().lower()
    if cleaned in SENSITIVE_ACTIONS:
        return True
    return any(
        kw in cleaned
        for kw in ("billing", "payment", "password", "delete", "revoke", "security_write", "mfa", "bulk_export")
    )


def hmm_transition_matrix(local_hour: int, *, risk_pressure: float = 0.0) -> dict[WarmingState, dict[WarmingState, float]]:
    """Return circadian-modulated row-stochastic 4x4 HMM transition matrix."""
    hour = int(local_hour) % 24
    stress = max(0.0, min(1.0, float(risk_pressure)))

    if hour >= 23 or hour < 7:
        # Quiet night sleep window: strongly bias toward SLEEP / COOLDOWN
        matrix = {
            WarmingState.SLEEP: {
                WarmingState.SLEEP: 0.94,
                WarmingState.LIGHT_BROWSE: 0.05,
                WarmingState.DEEP_INTERACT: 0.00,
                WarmingState.COOLDOWN: 0.01,
            },
            WarmingState.LIGHT_BROWSE: {
                WarmingState.SLEEP: 0.72,
                WarmingState.LIGHT_BROWSE: 0.16,
                WarmingState.DEEP_INTERACT: 0.02,
                WarmingState.COOLDOWN: 0.10,
            },
            WarmingState.DEEP_INTERACT: {
                WarmingState.SLEEP: 0.50,
                WarmingState.LIGHT_BROWSE: 0.15,
                WarmingState.DEEP_INTERACT: 0.05,
                WarmingState.COOLDOWN: 0.30,
            },
            WarmingState.COOLDOWN: {
                WarmingState.SLEEP: 0.80,
                WarmingState.LIGHT_BROWSE: 0.08,
                WarmingState.DEEP_INTERACT: 0.00,
                WarmingState.COOLDOWN: 0.12,
            },
        }
    elif 9 <= hour <= 11 or 14 <= hour <= 17 or 20 <= hour <= 21:
        # Prime active daytime/evening hours
        matrix = {
            WarmingState.SLEEP: {
                WarmingState.SLEEP: 0.12,
                WarmingState.LIGHT_BROWSE: 0.76,
                WarmingState.DEEP_INTERACT: 0.08,
                WarmingState.COOLDOWN: 0.04,
            },
            WarmingState.LIGHT_BROWSE: {
                WarmingState.SLEEP: 0.05,
                WarmingState.LIGHT_BROWSE: 0.48,
                WarmingState.DEEP_INTERACT: 0.34,
                WarmingState.COOLDOWN: 0.13,
            },
            WarmingState.DEEP_INTERACT: {
                WarmingState.SLEEP: 0.04,
                WarmingState.LIGHT_BROWSE: 0.36,
                WarmingState.DEEP_INTERACT: 0.28,
                WarmingState.COOLDOWN: 0.32,
            },
            WarmingState.COOLDOWN: {
                WarmingState.SLEEP: 0.10,
                WarmingState.LIGHT_BROWSE: 0.58,
                WarmingState.DEEP_INTERACT: 0.07,
                WarmingState.COOLDOWN: 0.25,
            },
        }
    else:
        # Shoulder hours (early morning / lunch / late evening)
        matrix = {
            WarmingState.SLEEP: {
                WarmingState.SLEEP: 0.45,
                WarmingState.LIGHT_BROWSE: 0.48,
                WarmingState.DEEP_INTERACT: 0.04,
                WarmingState.COOLDOWN: 0.03,
            },
            WarmingState.LIGHT_BROWSE: {
                WarmingState.SLEEP: 0.18,
                WarmingState.LIGHT_BROWSE: 0.48,
                WarmingState.DEEP_INTERACT: 0.18,
                WarmingState.COOLDOWN: 0.16,
            },
            WarmingState.DEEP_INTERACT: {
                WarmingState.SLEEP: 0.12,
                WarmingState.LIGHT_BROWSE: 0.38,
                WarmingState.DEEP_INTERACT: 0.15,
                WarmingState.COOLDOWN: 0.35,
            },
            WarmingState.COOLDOWN: {
                WarmingState.SLEEP: 0.25,
                WarmingState.LIGHT_BROWSE: 0.45,
                WarmingState.DEEP_INTERACT: 0.05,
                WarmingState.COOLDOWN: 0.25,
            },
        }

    # Risk-pressure modulation: smoothly shift probability mass toward COOLDOWN & away from DEEP_INTERACT
    if stress > 0.05:
        modulated: dict[WarmingState, dict[WarmingState, float]] = {}
        for src, row in matrix.items():
            adj = dict(row)
            shift = adj[WarmingState.DEEP_INTERACT] * min(0.9, stress * 1.1)
            adj[WarmingState.DEEP_INTERACT] -= shift
            adj[WarmingState.COOLDOWN] += shift
            light_shift = adj[WarmingState.LIGHT_BROWSE] * min(0.6, stress * 0.5)
            adj[WarmingState.LIGHT_BROWSE] -= light_shift
            adj[WarmingState.COOLDOWN] += light_shift
            total = sum(adj.values()) or 1.0
            modulated[src] = {dst: val / total for dst, val in adj.items()}
        return modulated
    return matrix


class LocalAnomalyAdvisor:
    """Uses local Ollama ``qwen2.5vl:7b`` / ``deepseek-r1:8b`` to triage warming page anomalies safely."""

    def __init__(
        self,
        *,
        open_request=_open_verified,
        enable_local_llm: bool = True,
        timeout_s: float = 3.5,
    ):
        self._open = open_request
        self._enable_local_llm = enable_local_llm
        self._timeout_s = timeout_s

    def analyze(
        self,
        *,
        dom_summary: str = "",
        error_hint: str = "",
        screenshot_b64: str = "",
        page_url_path: str = "",
    ) -> AnomalyDecision:
        combined = " ".join(part for part in (dom_summary, error_hint, page_url_path) if part).strip()

        # Fast deterministic safety guardrails first (zero risk of blind click on human verification)
        if _HUMAN_CHALLENGE_RE.search(combined):
            return AnomalyDecision(
                verdict="needs_human",
                safe_action="pause_for_human",
                requires_human=True,
                reason="检测到登录校验或安全验证提示，已暂停自动操作等待人工确认。",
                model_used="local-guard",
            )
        if _RATE_LIMIT_RE.search(combined):
            return AnomalyDecision(
                verdict="cooldown",
                safe_action="passive_cooldown",
                requires_human=False,
                reason="页面提示访问频率受限，已自动进入冷却观察期。",
                model_used="local-guard",
            )

        # Call local Ollama qwen2.5vl:7b (if screenshot present) or deepseek-r1:8b (DOM/text anomaly)
        if self._enable_local_llm and (screenshot_b64 or combined):
            model = LOCAL_VISION_MODEL if screenshot_b64 else LOCAL_REASON_MODEL
            decision = self._consult_ollama(model, combined[:800], screenshot_b64=screenshot_b64)
            if decision is not None:
                return decision

        # Safe fallback: degrade on layout shift or unknown anomaly, never blind-click
        if _LAYOUT_DRIFT_RE.search(combined) or screenshot_b64 or combined:
            return AnomalyDecision(
                verdict="safe_degrade",
                safe_action="idle_dwell",
                requires_human=False,
                reason="页面结构出现变化，已安全降级为静默停留并延后交互。",
                model_used="local-fallback",
            )

        return AnomalyDecision(
            verdict="safe_continue",
            safe_action="read_docs",
            requires_human=False,
            reason="页面状态正常。",
            model_used="local-guard",
        )

    def _consult_ollama(self, model: str, text: str, *, screenshot_b64: str = "") -> AnomalyDecision | None:
        prompt = (
            "你是本地浏览器养号安全巡检器。仅返回严格 JSON 对象："
            '{"verdict":"safe_continue|safe_degrade|cooldown|needs_human","reason":"简短中文原因"}。'
            "如果页面出现登录过期、验证码、人机校验或安全确认，必须返回 needs_human；"
            "如果出现限流提示返回 cooldown；如果界面改版、弹窗遮挡或元素异常，返回 safe_degrade，禁止盲目点击。\n"
            f"页面摘要：{text or '仅提供页面截图'}"
        )
        message: dict[str, Any] = {"role": "user", "content": prompt}
        if screenshot_b64:
            message["images"] = [screenshot_b64]
        payload = {
            "model": model,
            "messages": [message],
            "stream": False,
            "format": "json",
            "options": {"num_predict": 160, "temperature": 0.1},
        }
        try:
            req = Request(
                OLLAMA_CHAT_URL,
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json"},
            )
            with self._open(req, timeout=self._timeout_s) as resp:
                raw = resp.read(64 * 1024)
            doc = json.loads(raw)
            content = str((doc.get("message") or {}).get("content") or "").strip()
            # Strip optional <think>...</think> tags from deepseek-r1 output before JSON parsing
            content = re.sub(r"<think>[\s\S]*?</think>", "", content).strip()
            start = content.find("{")
            end = content.rfind("}")
            if start == -1 or end == -1 or end <= start:
                return None
            parsed = json.loads(content[start : end + 1])
            verdict = str(parsed.get("verdict") or "safe_degrade")
            if verdict not in ("safe_continue", "safe_degrade", "cooldown", "needs_human"):
                verdict = "safe_degrade"
            reason = str(parsed.get("reason") or "已完成本地安全判断。")[:160]
            action_map = {
                "safe_continue": "read_docs",
                "safe_degrade": "idle_dwell",
                "cooldown": "passive_cooldown",
                "needs_human": "pause_for_human",
            }
            return AnomalyDecision(
                verdict=verdict,
                safe_action=action_map[verdict],
                requires_human=(verdict == "needs_human"),
                reason=reason,
                model_used=model,
            )
        except Exception:
            return None


def hmm_emission_likelihoods(observation: dict[str, Any] | None) -> dict[WarmingState, float]:
    """Compute HMM observation emission likelihoods P(o_t | s_t) for latent state inference."""
    if not isinstance(observation, dict) or not observation:
        return {st: 0.25 for st in WarmingState}

    scores = {
        WarmingState.SLEEP: 0.25,
        WarmingState.LIGHT_BROWSE: 0.25,
        WarmingState.DEEP_INTERACT: 0.25,
        WarmingState.COOLDOWN: 0.25,
    }
    rate_limited = bool(observation.get("rate_limited"))
    challenge = bool(observation.get("challenge"))
    layout_drift = bool(observation.get("layout_drift"))
    error = bool(observation.get("error"))
    clean = bool(observation.get("clean_response"))
    latency = observation.get("latency_ms")
    idle_s = observation.get("idle_duration_s")
    interaction_depth = float(observation.get("interaction_depth") or 0.0)

    if challenge or rate_limited:
        scores[WarmingState.COOLDOWN] *= 8.5
        scores[WarmingState.SLEEP] *= 1.4
        scores[WarmingState.LIGHT_BROWSE] *= 0.25
        scores[WarmingState.DEEP_INTERACT] *= 0.04
    elif layout_drift or error:
        scores[WarmingState.COOLDOWN] *= 4.2
        scores[WarmingState.LIGHT_BROWSE] *= 0.85
        scores[WarmingState.DEEP_INTERACT] *= 0.12
    elif clean:
        if interaction_depth >= 0.6:
            scores[WarmingState.DEEP_INTERACT] *= 3.4
            scores[WarmingState.LIGHT_BROWSE] *= 2.0
        else:
            scores[WarmingState.LIGHT_BROWSE] *= 3.0
            scores[WarmingState.DEEP_INTERACT] *= 1.8
        scores[WarmingState.COOLDOWN] *= 0.35

    if isinstance(latency, (int, float)) and math.isfinite(latency):
        lat = float(latency)
        if lat >= 2200.0:
            scores[WarmingState.COOLDOWN] *= 3.2
            scores[WarmingState.DEEP_INTERACT] *= 0.2
        elif lat >= 1200.0:
            scores[WarmingState.COOLDOWN] *= 1.6
            scores[WarmingState.LIGHT_BROWSE] *= 1.1
        elif lat > 0:
            scores[WarmingState.DEEP_INTERACT] *= 1.35
            scores[WarmingState.LIGHT_BROWSE] *= 1.25

    if isinstance(idle_s, (int, float)) and math.isfinite(idle_s):
        idle = float(idle_s)
        if idle >= 7200.0:
            scores[WarmingState.SLEEP] *= 4.8
            scores[WarmingState.DEEP_INTERACT] *= 0.15
        elif idle >= 1800.0:
            scores[WarmingState.SLEEP] *= 1.8
            scores[WarmingState.LIGHT_BROWSE] *= 1.2

    total = sum(scores.values()) or 1.0
    return {st: max(1e-6, val / total) for st, val in scores.items()}


class HMMHawkesWarmingEngine:
    """Coordinates HMM behavioral state transitions and Hawkes burst-bounded scheduling."""

    def __init__(
        self,
        *,
        config: HawkesConfig | None = None,
        advisor: LocalAnomalyAdvisor | None = None,
    ):
        self.config = config or HawkesConfig()
        self.advisor = advisor or LocalAnomalyAdvisor()

    def hawkes_intensity(
        self,
        t_seconds: float,
        history: list[float],
        state: WarmingState,
        local_hour: int,
    ) -> float:
        """Compute conditional Hawkes intensity lambda(t) in events/hour."""
        if state in (WarmingState.SLEEP, WarmingState.COOLDOWN):
            mu = 0.08
        elif state == WarmingState.DEEP_INTERACT:
            mu = self.config.mu_deep_per_hour
        else:
            mu = self.config.mu_light_per_hour

        # Circadian attenuation outside prime hours
        h = int(local_hour) % 24
        if h >= 23 or h < 7:
            mu *= 0.12
        elif h in (7, 8, 12, 13, 18, 19, 22):
            mu *= 0.65

        excitation = 0.0
        beta = self.config.beta_per_hour
        alpha = self.config.alpha_per_hour
        for ts in history:
            if ts <= t_seconds:
                dt_hours = (t_seconds - ts) / 3600.0
                if dt_hours < 8.0:
                    excitation += alpha * math.exp(-beta * dt_hours)
        return mu + excitation

    def _prune_history(self, history: list[float], now_ts: float) -> list[float]:
        cutoff = now_ts - 8 * 3600.0
        return [ts for ts in history if cutoff <= ts <= now_ts][-48:]

    def hourly_event_count(self, history: list[float], now_ts: float) -> int:
        cutoff = now_ts - 3600.0
        return sum(1 for ts in history if cutoff <= ts <= now_ts)

    def sample_next_delay_seconds(
        self,
        now_ts: float,
        history: list[float],
        state: WarmingState,
        local_hour: int,
        *,
        rng: random.Random | None = None,
        pid_interval_scale: float = 1.0,
    ) -> float:
        """Sample next event delay using Ogata's Thinning Algorithm with hard anti-burst bounds."""
        gen = rng or random.SystemRandom()
        scale = max(1.0, min(6.0, float(pid_interval_scale)))

        if state == WarmingState.SLEEP:
            return gen.uniform(1800.0, 4200.0) * min(2.0, scale)
        if state == WarmingState.COOLDOWN:
            return gen.uniform(900.0, 2400.0) * min(2.5, scale)

        # Sliding hourly burst ceiling check
        recent_1h = sorted(ts for ts in history if now_ts - 3600.0 <= ts <= now_ts)
        if len(recent_1h) >= self.config.max_events_per_hour:
            oldest_in_window = recent_1h[0]
            wait_for_window = max(self.config.min_gap_s, (oldest_in_window + 3600.0) - now_ts)
            return min(self.config.max_gap_s, wait_for_window + gen.uniform(60.0, 300.0))

        # Ogata thinning in hours
        t = now_ts
        horizon_s = self.config.max_gap_s
        for _ in range(40):
            lambda_bar = max(0.2, self.hawkes_intensity(t, history, state, local_hour))
            u = max(1e-9, gen.random())
            dt_hours = -math.log(u) / lambda_bar
            t_cand = t + dt_hours * 3600.0
            if t_cand - now_ts >= horizon_s:
                t = now_ts + horizon_s
                break
            lambda_cand = self.hawkes_intensity(t_cand, history, state, local_hour)
            d = gen.random()
            if d * lambda_bar <= lambda_cand:
                t = t_cand
                break
            t = t_cand

        raw_delay = (t - now_ts) * scale
        # Enforce hard anti-burst floor + natural micro-jitter to avoid mechanical cadence
        min_floor = self.config.min_gap_s * scale
        if raw_delay < min_floor:
            raw_delay = min_floor + gen.uniform(12.0, 75.0)
        return min(self.config.max_gap_s, max(min_floor, raw_delay))

    def infer_latent_state(
        self,
        record: AccountWarmingRecord,
        observation: dict[str, Any] | None,
        *,
        local_hour: int,
        risk_pressure: float = 0.0,
    ) -> tuple[WarmingState, dict[WarmingState, float]]:
        """Bayes forward filter: alpha_t(j) proportional to P(o_t | j) * sum_i alpha_{t-1}(i) * A_{i,j}."""
        prior = record.normalized_belief()
        trans = hmm_transition_matrix(local_hour, risk_pressure=risk_pressure)
        emit = hmm_emission_likelihoods(observation)

        posterior: dict[WarmingState, float] = {}
        for dst in WarmingState:
            predicted = sum(prior[src] * trans[src][dst] for src in WarmingState)
            posterior[dst] = max(1e-9, predicted * emit[dst])

        total = sum(posterior.values()) or 1.0
        posterior = {st: val / total for st, val in posterior.items()}
        record.set_belief(posterior)
        inferred = max(posterior.items(), key=lambda pair: pair[1])[0]
        return inferred, posterior

    def _sample_next_state(
        self,
        current: WarmingState,
        local_hour: int,
        *,
        risk_pressure: float,
        intensity: float,
        hourly_count: int,
        daily_count: int,
        rng: random.Random,
        posterior_belief: dict[WarmingState, float] | None = None,
    ) -> WarmingState:
        # Automatic burst saturation / cap guard forces COOLDOWN
        if daily_count >= self.config.daily_limit:
            return WarmingState.SLEEP if (local_hour >= 22 or local_hour < 7) else WarmingState.COOLDOWN
        if hourly_count >= self.config.max_events_per_hour or intensity >= self.config.burst_cooldown_intensity:
            return WarmingState.COOLDOWN
        if risk_pressure >= 0.72:
            return WarmingState.COOLDOWN

        row = dict(hmm_transition_matrix(local_hour, risk_pressure=risk_pressure)[current])
        if posterior_belief:
            # Blend observation-inferred posterior belief with transition dynamics
            blended = {
                st: 0.45 * row.get(st, 0.0) + 0.55 * float(posterior_belief.get(st, 0.0))
                for st in WarmingState
            }
            tot = sum(blended.values()) or 1.0
            row = {st: val / tot for st, val in blended.items()}
        r = rng.random()
        cumulative = 0.0
        for dst, prob in row.items():
            cumulative += prob
            if r <= cumulative:
                return dst
        return WarmingState.LIGHT_BROWSE

    def step(
        self,
        record: AccountWarmingRecord,
        *,
        now_ts: float,
        tz_name: str = "America/Los_Angeles",
        risk_pressure: float = 0.0,
        pid_interval_scale: float = 1.0,
        anomaly_signal: dict[str, Any] | None = None,
        observation: dict[str, Any] | None = None,
        rng: random.Random | None = None,
        force: bool = False,
    ) -> tuple[WarmingPlan | None, AnomalyDecision | None]:
        """Advance one warming step if due (or forced), returning ``(WarmingPlan, AnomalyDecision)``."""
        gen = rng or random.SystemRandom()
        try:
            tz = ZoneInfo(tz_name)
        except Exception:
            tz = timezone.utc
        local_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc).astimezone(tz)
        today_key = local_dt.date().isoformat()
        local_hour = local_dt.hour

        if record.day_key != today_key:
            record.day_key = today_key
            record.daily_count = 0

        record.event_timestamps = self._prune_history(record.event_timestamps, now_ts)
        if not force and record.next_due_at > now_ts:
            return None, None

        # Update HMM latent state belief from real observations when present
        posterior_belief: dict[WarmingState, float] | None = None
        if observation:
            inferred, posterior_belief = self.infer_latent_state(
                record, observation, local_hour=local_hour, risk_pressure=risk_pressure
            )
            if posterior_belief.get(WarmingState.COOLDOWN, 0.0) >= 0.62:
                record.state = WarmingState.COOLDOWN
            elif inferred == WarmingState.SLEEP and posterior_belief.get(WarmingState.SLEEP, 0.0) >= 0.72:
                record.state = WarmingState.SLEEP

        # Check anomaly signal first via local Vision/LLM advisor (qwen2.5vl:7b / deepseek-r1:8b)
        decision: AnomalyDecision | None = None
        if anomaly_signal:
            decision = self.advisor.analyze(
                dom_summary=str(anomaly_signal.get("dom_summary") or ""),
                error_hint=str(anomaly_signal.get("error_hint") or ""),
                screenshot_b64=str(anomaly_signal.get("screenshot_b64") or ""),
                page_url_path=str(anomaly_signal.get("page_url_path") or ""),
            )
            if decision.verdict in ("needs_human", "cooldown", "safe_degrade"):
                prev = record.state
                next_state = WarmingState.COOLDOWN
                record.state = next_state
                self.infer_latent_state(
                    record,
                    {
                        "challenge": decision.requires_human,
                        "rate_limited": decision.verdict == "cooldown",
                        "layout_drift": decision.verdict == "safe_degrade",
                    },
                    local_hour=local_hour,
                    risk_pressure=max(risk_pressure, 0.75),
                )
                record.last_action = decision.safe_action
                intensity = self.hawkes_intensity(now_ts, record.event_timestamps, next_state, local_hour)
                record.last_intensity = intensity
                delay = self.sample_next_delay_seconds(
                    now_ts,
                    record.event_timestamps,
                    next_state,
                    local_hour,
                    rng=gen,
                    pid_interval_scale=max(1.5, pid_interval_scale),
                )
                record.next_due_at = now_ts + delay
                plan = WarmingPlan(
                    account_id=record.account_id,
                    prev_state=prev,
                    next_state=next_state,
                    action=decision.safe_action,
                    dwell_seconds=round(gen.uniform(6.0, 18.0), 1),
                    next_due_at=record.next_due_at,
                    hawkes_intensity=round(intensity, 4),
                    hourly_count=self.hourly_event_count(record.event_timestamps, now_ts),
                    daily_count=record.daily_count,
                    degraded=True,
                    note=decision.reason,
                )
                return plan, decision

        prev_state = record.state
        hourly_cnt = self.hourly_event_count(record.event_timestamps, now_ts)
        pre_intensity = self.hawkes_intensity(now_ts, record.event_timestamps, prev_state, local_hour)

        next_state = self._sample_next_state(
            prev_state,
            local_hour,
            risk_pressure=risk_pressure,
            intensity=pre_intensity,
            hourly_count=hourly_cnt,
            daily_count=record.daily_count,
            rng=gen,
            posterior_belief=posterior_belief,
        )

        candidates = [act for act in SAFE_ACTIONS[next_state] if not is_sensitive_action(act)]
        action = gen.choice(candidates) if candidates else "idle_dwell"

        # Active browsing/interaction counts as a Hawkes event and updates maturity smoothly
        if next_state in (WarmingState.LIGHT_BROWSE, WarmingState.DEEP_INTERACT):
            # Final hard anti-burst check against last recorded event
            if record.event_timestamps and (now_ts - record.event_timestamps[-1]) < self.config.min_gap_s:
                next_state = WarmingState.COOLDOWN
                action = "passive_cooldown"
            else:
                record.event_timestamps.append(now_ts)
                record.daily_count += 1
                record.consecutive_clean_runs += 1
                gain = 3.5 if next_state == WarmingState.DEEP_INTERACT else 2.0
                record.maturity_score = min(100.0, record.maturity_score + gain)

        post_intensity = self.hawkes_intensity(now_ts, record.event_timestamps, next_state, local_hour)
        delay = self.sample_next_delay_seconds(
            now_ts,
            record.event_timestamps,
            next_state,
            local_hour,
            rng=gen,
            pid_interval_scale=pid_interval_scale,
        )
        if next_state == WarmingState.DEEP_INTERACT:
            dwell = gen.uniform(18.0, 52.0)
        elif next_state == WarmingState.LIGHT_BROWSE:
            dwell = gen.uniform(8.0, 26.0)
        else:
            dwell = gen.uniform(2.0, 6.0)

        record.state = next_state
        if not posterior_belief:
            record.set_belief({st: (0.72 if st == next_state else 0.0933) for st in WarmingState})
        record.last_action = action
        record.last_intensity = post_intensity
        record.next_due_at = now_ts + delay

        plan = WarmingPlan(
            account_id=record.account_id,
            prev_state=prev_state,
            next_state=next_state,
            action=action,
            dwell_seconds=round(dwell, 1),
            next_due_at=record.next_due_at,
            hawkes_intensity=round(post_intensity, 4),
            hourly_count=self.hourly_event_count(record.event_timestamps, now_ts),
            daily_count=record.daily_count,
            degraded=False,
            note="自然节律自动养号中",
        )
        return plan, decision
