"""End-side intent classification, Thompson Sampling meta-router, and bounded speculative pre-warming."""

from __future__ import annotations

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import random
import re
import socket
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from urllib.request import Request

from .ai_ecosystem import _open_verified
from .flight_recorder import decision_span, submit_traced
from .metacog_router import shrinkage
from .studio_metacognition import AdaptiveScheduler, ChangePoint, inquiry_plan
from .studio_security import evaluate_privacy, is_private_label
from .studio_storage import atomic_document, read_plain
from .vram_governor import inference_priority


OLLAMA_CHAT = "http://127.0.0.1:11434/api/chat"
OLLAMA_EMBED = "http://127.0.0.1:11434/api/embed"
PREFERRED_LOCAL_CODER = ("qwen2.5-coder:7b", "qwen2.5-coder", "deepseek-r1:8b")
PREFERRED_LOCAL_REASONER = ("deepseek-r1:8b", "qwen2.5-coder:7b")
PREFERRED_LOCAL_VISION = ("qwen2.5vl:7b", "qwen2.5vl")

_HEAVY_ARCH_RE = re.compile(
    r"(架构|系统设计|重构|分布式|高并发|性能优化|根因分析|安全审计|状态机|算法设计|完整实现|迁移方案|深度分析|"
    r"architecture|refactor|distributed|concurrency|benchmark|root\s*cause|migration|trade-?off)",
    re.IGNORECASE,
)
_LIGHT_POLISH_RE = re.compile(
    r"(润色|精简|改写|翻译|格式化|总结|摘要|标题|起名|排版|校对|错别字|解释一下|一句话|"
    r"polish|shorten|rewrite|translate|format|summarize|proofread|typo)",
    re.IGNORECASE,
)
_CODE_TOKEN_RE = re.compile(
    r"(```|\b(?:def|class|async|await|import|from|return|function|const|let|interface|type|SELECT|CREATE TABLE|"
    r"kubectl|docker|pytest|npm|git|curl)\b|=>|::|\.[a-z]{1,4}\b|[{}\[\]();]{3,})"
)
_VISION_RE = re.compile(r"(截图|图片|图像|视觉|OCR|看图|照片|image|screenshot|diagram)", re.IGNORECASE)


@dataclass(frozen=True)
class IntentProfile:
    category: str
    complexity: str  # "light" | "medium" | "heavy"
    code_density: float
    privacy_local: bool
    preferred_tier: str  # "local_coder" | "local_reasoner" | "local_vision" | "cloud"
    char_count: int


def classify_intent(
    messages,
    *,
    preset: str = "",
    has_images: bool = False,
    privacy: str = "standard",
) -> IntentProfile:
    """Millisecond local classifier evaluating full-history privacy, complexity, and code density."""
    latest = ""
    total_chars = 0
    for msg in messages or ():
        text = str(msg.get("content", ""))
        total_chars += len(text)
        if msg.get("role") == "user":
            latest = text

    # Full-history + explicit privacy evaluation (never inspect only the latest turn!)
    privacy_local = is_private_label(evaluate_privacy(messages=messages, explicit_label=privacy))

    code_hits = len(_CODE_TOKEN_RE.findall(latest))
    lines = max(1, latest.count("\n") + 1)
    has_fence = "```" in latest
    code_density = min(
        1.0,
        (code_hits * 0.16) + (0.35 if has_fence else 0.0) + (0.12 if lines >= 12 and code_hits >= 2 else 0.0),
    )

    heavy_hits = len(_HEAVY_ARCH_RE.findall(latest))
    light_hits = len(_LIGHT_POLISH_RE.findall(latest))
    vision_hit = has_images or bool(_VISION_RE.search(latest))

    score = 0.0
    if len(latest) > 700:
        score += 1.5
    elif len(latest) > 280:
        score += 0.7
    if total_chars > 3200:
        score += 1.0
    score += heavy_hits * 1.4
    score += code_density * 1.3
    if preset in ("planner", "reviewer"):
        score += 0.9
    elif preset == "developer":
        score += 0.5
    elif preset == "editor":
        score -= 0.7
    if light_hits and heavy_hits == 0 and len(latest) <= 500:
        score -= 1.2

    if score >= 2.2:
        complexity = "heavy"
    elif score >= 0.85:
        complexity = "medium"
    else:
        complexity = "light"

    if privacy_local:
        category = "privacy_draft"
        preferred_tier = "local_coder" if code_density >= 0.35 else "local_reasoner"
    elif vision_hit:
        category = "vision"
        preferred_tier = "local_vision"
    elif complexity == "light" and (light_hits or len(latest) <= 220):
        category = "code_quick" if code_density >= 0.35 else "polish_format"
        preferred_tier = "local_coder" if code_density >= 0.25 else "local_reasoner"
    elif complexity == "heavy":
        category = "architecture" if heavy_hits else "complex_code"
        preferred_tier = "cloud"
    elif code_density >= 0.45:
        category = "code_quick"
        preferred_tier = "local_coder"
    else:
        category = "general"
        preferred_tier = "cloud" if len(latest) > 360 else "local_reasoner"

    return IntentProfile(
        category=category,
        complexity=complexity,
        code_density=round(code_density, 3),
        privacy_local=privacy_local,
        preferred_tier=preferred_tier,
        char_count=total_chars,
    )


def _percentile(values, pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = (len(ordered) - 1) * pct
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(ordered[lo])
    return float(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo))


class _ArmStats:
    __slots__ = (
        "alpha", "beta", "ttft_ms", "upstream_ttft_ms", "visible_ttft_ms", "completion_ms",
        "throughput_cps", "outcomes", "rate_limits", "consecutive_failures", "cooldown_until", "total_calls", "regime", "change_probability",
    )

    def __init__(self, window: int = 40):
        self.alpha = 2.5
        self.beta = 1.0
        self.ttft_ms: deque[float] = deque(maxlen=window)           # Primary streaming TTFT (prefers upstream)
        self.upstream_ttft_ms: deque[float] = deque(maxlen=window)  # Upstream first-chunk arrival latency
        self.visible_ttft_ms: deque[float] = deque(maxlen=window)   # Post-safety-buffer visible first-chunk latency
        self.completion_ms: deque[float] = deque(maxlen=window)     # Non-streaming total latency ONLY
        self.throughput_cps: deque[float] = deque(maxlen=window)
        self.outcomes: deque[int] = deque(maxlen=window)
        self.rate_limits: deque[int] = deque(maxlen=window)
        self.consecutive_failures = 0
        self.cooldown_until = 0.0
        self.total_calls = 0
        self.regime = ChangePoint()
        self.change_probability = 0.

    def to_dict(self) -> dict:
        return {
            "alpha": round(self.alpha, 4),
            "beta": round(self.beta, 4),
            "ttft_ms": [round(v, 1) for v in self.ttft_ms],
            "upstream_ttft_ms": [round(v, 1) for v in self.upstream_ttft_ms],
            "visible_ttft_ms": [round(v, 1) for v in self.visible_ttft_ms],
            "completion_ms": [round(v, 1) for v in self.completion_ms],
            "throughput_cps": [round(v, 1) for v in self.throughput_cps],
            "outcomes": list(self.outcomes),
            "rate_limits": list(self.rate_limits),
            "consecutive_failures": self.consecutive_failures,
            "total_calls": self.total_calls,
        }

    @classmethod
    def from_dict(cls, doc: dict, window: int = 40) -> _ArmStats:
        stats = cls(window=window)
        stats.alpha = max(0.5, float(doc.get("alpha", 2.5)))
        stats.beta = max(0.5, float(doc.get("beta", 1.0)))
        for v in doc.get("ttft_ms", ())[-window:]:
            stats.ttft_ms.append(max(1.0, float(v)))
        for v in doc.get("upstream_ttft_ms", ())[-window:]:
            stats.upstream_ttft_ms.append(max(1.0, float(v)))
        for v in doc.get("visible_ttft_ms", ())[-window:]:
            stats.visible_ttft_ms.append(max(1.0, float(v)))
        for v in doc.get("completion_ms", ())[-window:]:
            stats.completion_ms.append(max(1.0, float(v)))
        for v in doc.get("throughput_cps", ())[-window:]:
            stats.throughput_cps.append(max(0.0, float(v)))
        for v in doc.get("outcomes", ())[-window:]:
            stats.outcomes.append(1 if v else 0)
            stats.regime.observe(bool(v))
        for v in doc.get("rate_limits", ())[-window:]:
            stats.rate_limits.append(1 if v else 0)
        stats.consecutive_failures = max(0, int(doc.get("consecutive_failures", 0)))
        stats.total_calls = max(0, int(doc.get("total_calls", 0)))
        return stats


class MetaRouter:
    """Bayesian Thompson Sampling meta-router separating streaming TTFT from non-streaming completion time."""

    def __init__(
        self,
        *,
        state_path: Path | None = None,
        window: int = 40,
        default_cloud_hedge_s: float = 4.5,
        default_local_hedge_s: float = 6.0,
        min_hedge_s: float = 0.35,
        max_hedge_s: float = 12.0,
        clock=monotonic,
    ):
        self._state_path = state_path
        self._window = max(8, window)
        self._default_cloud_hedge_s = default_cloud_hedge_s
        self._default_local_hedge_s = default_local_hedge_s
        self._min_hedge_s = min_hedge_s
        self._max_hedge_s = max_hedge_s
        self._clock = clock
        self._lock = Lock()
        self._arms: dict[str, _ArmStats] = {}
        self._dirty_count = 0
        self._adaptive = AdaptiveScheduler()
        self._inquiry = {}
        if self._state_path is not None:
            self._load()

    @staticmethod
    def arm_key(provider: str, model: str) -> str:
        return f"{provider}:{model}"

    def _load(self) -> None:
        try:
            raw = read_plain(self._state_path, 256 * 1024)
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("arms"), dict):
                for key, item in doc["arms"].items():
                    if isinstance(key, str) and isinstance(item, dict) and len(self._arms) < 64:
                        self._arms[key] = _ArmStats.from_dict(item, window=self._window)
        except (OSError, ValueError, TypeError):
            pass

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        try:
            atomic_document(
                self._state_path,
                {"schema": 2, "arms": {k: v.to_dict() for k, v in list(self._arms.items())[:64]}},
                limit=256 * 1024,
            )
        except Exception:
            pass

    def _arm_locked(self, provider: str, model: str) -> _ArmStats:
        key = self.arm_key(provider, model)
        arm = self._arms.get(key)
        if arm is None:
            arm = self._arms[key] = _ArmStats(window=self._window)
        return arm

    def record_success(
        self,
        provider: str,
        model: str,
        *,
        ttft_ms: float | None = None,
        upstream_ttft_ms: float | None = None,
        visible_ttft_ms: float | None = None,
        completion_ms: float | None = None,
        chars: int = 0,
        total_ms: float = 0.0,
        first_pass: bool = True,
        egress=None,
        feedback=None,
    ) -> None:
        """Record upstream first-chunk TTFT, post-buffer visible TTFT, and non-streaming completion separately."""
        if egress is not None and not egress.attributable:
            return
        with self._lock:
            arm = self._arm_locked(provider, model)
            if upstream_ttft_ms is not None:
                arm.upstream_ttft_ms.append(max(1.0, float(upstream_ttft_ms)))
            if visible_ttft_ms is not None:
                arm.visible_ttft_ms.append(max(1.0, float(visible_ttft_ms)))
            primary_ttft = upstream_ttft_ms if upstream_ttft_ms is not None else ttft_ms
            if primary_ttft is not None:
                arm.ttft_ms.append(max(1.0, float(primary_ttft)))
            if completion_ms is not None:
                arm.completion_ms.append(max(1.0, float(completion_ms)))
            effective_total = total_ms if total_ms > 0 else (completion_ms or visible_ttft_ms or primary_ttft or 0.0)
            cps = (chars / max(0.05, effective_total / 1000.0)) if chars > 0 and effective_total > 0 else 0.0
            if cps > 0:
                arm.throughput_cps.append(cps)
            latency = primary_ttft if primary_ttft is not None else completion_ms
            recent_latency = list(arm.ttft_ms if primary_ttft is not None else arm.completion_ms)
            prior_median = _percentile(recent_latency[:-1], .5)
            healthy = first_pass and (prior_median is None or latency is None or latency <= 3 * prior_median)
            self._observe_regime(arm, healthy)
            if feedback is not None:
                self._adaptive.feedback(feedback, self.arm_key(provider, model), healthy)
            arm.rate_limits.append(0)
            arm.consecutive_failures = 0
            arm.cooldown_until = 0.0
            arm.total_calls += 1

            # Shape speed reward using upstream TTFT (or legacy ttft_ms) for streaming or scaled completion for non-streaming
            latency_ref = (
                max(1.0, float(primary_ttft))
                if primary_ttft is not None
                else max(1.0, float(completion_ms or 800.0) * 0.35)
            )
            speed_factor = 1.0 / (1.0 + max(0.0, (latency_ref - 400.0) / 4000.0))
            reward = (0.55 + 0.45 * speed_factor) if first_pass else 0.35
            arm.alpha = arm.alpha * 0.94 + reward
            arm.beta = max(0.5, arm.beta * 0.94 + (1.0 - reward))

            self._dirty_count += 1
            if self._dirty_count >= 4:
                self._dirty_count = 0
                self._persist_locked()
        aggregation = getattr(self, "aggregation", None)
        slot = {"codex": "codex_1", "deepseek": "deepseek", "grok_api": "grok_api", "bailian": "bailian"}.get(provider)
        if aggregation is not None and slot and latency is not None:
            from .intelligence.contextual_router import Context

            aggregation.record_call(slot, Context(), elapsed=latency / 1000, failed=False,
                                    quality=1.0 if first_pass else 0.45)
        with decision_span("router.outcome", change_probability=arm.change_probability):
            pass
        if provider == "ollama":
            with decision_span("ollama.done", tokens=(max(0, chars)+3)//4):
                pass

    def record_failure(
        self,
        provider: str,
        model: str,
        *,
        rate_limited: bool = False,
        timeout: bool = False,
        cooldown_s: float | None = None,
        egress=None,
        feedback=None,
    ) -> None:
        if egress is not None and not egress.attributable:
            return
        now = self._clock()
        with self._lock:
            arm = self._arm_locked(provider, model)
            self._observe_regime(arm, False)
            if feedback is not None:
                self._adaptive.feedback(feedback, self.arm_key(provider, model), False)
            arm.rate_limits.append(1 if rate_limited else 0)
            arm.consecutive_failures += 1
            arm.total_calls += 1

            penalty = 2.8 if rate_limited else (2.2 if timeout else 1.8)
            arm.alpha = max(0.5, arm.alpha * 0.90)
            arm.beta = arm.beta * 0.95 + penalty

            if cooldown_s is None:
                base = 25.0 if rate_limited else (12.0 if timeout else 8.0)
                cooldown_s = min(180.0, base * (1.5 ** min(4, arm.consecutive_failures - 1)))
            arm.cooldown_until = max(arm.cooldown_until, now + max(0.0, cooldown_s))

            self._dirty_count += 1
            if self._dirty_count >= 2:
                self._dirty_count = 0
                self._persist_locked()
        with decision_span("router.outcome", change_probability=arm.change_probability):
            pass

    @staticmethod
    def _observe_regime(arm, healthy):
        changed, arm.change_probability = arm.regime.observe(healthy)
        if changed:
            arm.alpha, arm.beta = 2.5, 1.
            for samples in (arm.ttft_ms, arm.upstream_ttft_ms, arm.visible_ttft_ms, arm.completion_ms,
                            arm.throughput_cps, arm.outcomes, arm.rate_limits):
                samples.clear()
        arm.outcomes.append(int(healthy))

    def hedge_delay_seconds(self, provider: str, model: str) -> float:
        """Dynamic P95 upstream streaming TTFT hedge threshold (unpolluted by safety-buffer or completion latency)."""
        aggregation = getattr(self, "aggregation", None)
        slot = {"codex": "codex_1", "deepseek": "deepseek", "grok_api": "grok_api", "bailian": "bailian"}.get(provider)
        boundary = aggregation.tail.boundary(slot) if aggregation is not None and slot else None
        if boundary is not None:
            return max(self._min_hedge_s, min(self._max_hedge_s, boundary))
        with self._lock:
            arm = self._arms.get(self.arm_key(provider, model))
            if arm is None:
                return self._default_local_hedge_s if provider == "ollama" else self._default_cloud_hedge_s
            series = arm.upstream_ttft_ms if len(arm.upstream_ttft_ms) >= 3 else arm.ttft_ms
            if len(series) < 3:
                return self._default_local_hedge_s if provider == "ollama" else self._default_cloud_hedge_s
            p95_ms = _percentile(list(series), 0.95)
            assert p95_ms is not None
            target_s = (p95_ms / 1000.0) * 1.15
            return max(self._min_hedge_s, min(self._max_hedge_s, target_s))

    @staticmethod
    def _intent_affinity(candidate: dict, intent: IntentProfile) -> float:
        provider = candidate["provider"]
        model_l = candidate["model"].lower()
        is_local = provider == "ollama"

        if intent.privacy_local:
            return 0.90 if is_local else -10.0

        if intent.preferred_tier == "local_vision":
            if is_local and ("vl" in model_l or "vision" in model_l):
                return 0.85
            return 0.25 if is_local else 0.05

        if intent.preferred_tier == "local_coder":
            if is_local and "coder" in model_l:
                return 0.85
            if is_local:
                return 0.65
            return 0.05

        if intent.preferred_tier == "local_reasoner":
            if is_local and ("r1" in model_l or "deepseek" in model_l):
                return 0.85
            if is_local:
                return 0.65
            return 0.05

        if not is_local:
            if provider == "codex" and intent.category in ("code", "plan", "review", "complex"):
                return 0.88
            return 0.85
        if "coder" in model_l or "r1" in model_l:
            return 0.10
        return 0.0

    def _posterior_locked(self, provider, model):
        key = self.arm_key(provider, model)
        arm = self._arms.get(key)
        own = arm.outcomes if arm else ()
        group = [hit for name, other in self._arms.items() if name != key and name.startswith(provider + ":")
                 for hit in other.outcomes]
        population = [hit for name, other in self._arms.items() if not name.startswith(provider + ":")
                      for hit in other.outcomes]
        # Keep each arm's latency-shaped observations; replace the cold-start prior with pooled evidence.
        a, b = shrinkage((0, 0), (sum(group), len(group)), (sum(population), len(population)), mass=3.5)
        if not own:
            return a, b
        return max(.5, a + arm.alpha - 2.5), max(.5, b + arm.beta - 1.)

    def score_arm(
        self,
        candidate: dict,
        intent: IntentProfile,
        *,
        rng: random.Random | None = None,
        explore: bool = True,
    ) -> float:
        now = self._clock()
        with self._lock:
            arm = self._arms.get(self.arm_key(candidate["provider"], candidate["model"]))
            alpha, beta = self._posterior_locked(candidate["provider"], candidate["model"])
            if arm is None:
                p95_ms = None
                rl_rate = 0.0
                in_cooldown = False
                consecutive_failures = 0
            else:
                p95_ms = _percentile(list(arm.ttft_ms), 0.95)
                rl_rate = (sum(arm.rate_limits) / len(arm.rate_limits)) if arm.rate_limits else 0.0
                in_cooldown = now < arm.cooldown_until
                consecutive_failures = arm.consecutive_failures

        sampler = rng if rng is not None else random
        theta = sampler.betavariate(alpha, beta) if explore else (alpha / (alpha + beta))
        affinity = self._intent_affinity(candidate, intent)
        latency_bonus = 0.0
        if p95_ms is not None:
            latency_bonus = 0.18 * (1.0 / (1.0 + p95_ms / 2500.0))
        rl_penalty = rl_rate * 0.75
        cooldown_penalty = (1.15 + min(0.6, consecutive_failures * 0.18)) if in_cooldown else 0.0
        return theta + affinity + latency_bonus - rl_penalty - cooldown_penalty

    def rank_candidates(
        self,
        candidates: list[dict],
        intent: IntentProfile,
        *,
        rng: random.Random | None = None,
        explore: bool = True,
    ) -> list[dict]:
        """Rank eligible candidates; when privacy_local=True strictly strips ALL cloud arms."""
        if not candidates:
            return []
        pool = [c for c in candidates if c["provider"] == "ollama"] if intent.privacy_local else list(candidates)
        if not pool:
            return []
        scored = [
            (self.score_arm(cand, intent, rng=rng, explore=explore), idx, cand)
            for idx, cand in enumerate(pool)
        ]
        if explore and len(pool) > 1:
            with self._lock:
                names = [self.arm_key(c["provider"], c["model"]) for c in pool]
                arms = [self._arms.get(name) for name in names]
                posteriors = [self._posterior_locked(item["provider"], item["model"]) for item in pool]
                means = [a / (a + b) for a, b in posteriors]
                cloud = [mean for item, mean in zip(pool, means) if item["provider"] != "ollama"]
                clarity = 1. / (1. + intent.code_density + (intent.complexity == "heavy"))
                latencies = [list(arm.ttft_ms)[-1] for arm in arms if arm is not None and arm.ttft_ms]
                latency = min(1., (sum(latencies) / len(latencies) / 5000)) if latencies else .2
                inquiry = inquiry_plan(max(means), clarity=clarity, cloud_ready=max(cloud, default=0.),
                                       latency_cost=latency, allow_cloud=bool(cloud) and not intent.privacy_local)
                if not intent.privacy_local:
                    self._inquiry = inquiry
                priority = max(inquiry, key=lambda action: inquiry[action]["net"])
                base_scores = [score + (.05 if priority == "direct_cloud" and candidate["provider"] != "ollama" else 0.)
                               for score, _, candidate in scored]
                weights, feedback = self._adaptive.rank((intent.category, intent.complexity, intent.privacy_local, priority),
                                                        names, posteriors, base_scores, rng or random, feedback=True)
            scored = [(weight, index, {**candidate, "_route_feedback": feedback})
                      for weight, (_, index, candidate) in zip(weights, scored)]
        scored.sort(key=lambda item: (-item[0], item[1]))
        return [item[2] for item in scored]

    def diagnostics(self) -> dict:
        """Global ops routing snapshot (operator-level diagnostics only)."""
        now = self._clock()
        with self._lock:
            items = []
            for key, arm in sorted(self._arms.items()):
                provider, _, model = key.partition(":")
                p50 = _percentile(list(arm.ttft_ms), 0.50)
                p95 = _percentile(list(arm.ttft_ms), 0.95)
                p50_up = _percentile(list(arm.upstream_ttft_ms), 0.50)
                p95_up = _percentile(list(arm.upstream_ttft_ms), 0.95)
                p50_vis = _percentile(list(arm.visible_ttft_ms), 0.50)
                p95_vis = _percentile(list(arm.visible_ttft_ms), 0.95)
                p50_comp = _percentile(list(arm.completion_ms), 0.50)
                avg_cps = (sum(arm.throughput_cps) / len(arm.throughput_cps)) if arm.throughput_cps else None
                success_rate = (sum(arm.outcomes) / len(arm.outcomes)) if arm.outcomes else None
                rl_rate = (sum(arm.rate_limits) / len(arm.rate_limits)) if arm.rate_limits else 0.0
                items.append({
                    "provider": provider,
                    "model": model,
                    "posterior_mean": round(arm.alpha / (arm.alpha + arm.beta), 3),
                    "p50_ttft_ms": round(p50, 1) if p50 is not None else None,
                    "p95_ttft_ms": round(p95, 1) if p95 is not None else None,
                    "p50_upstream_ttft_ms": round(p50_up, 1) if p50_up is not None else None,
                    "p95_upstream_ttft_ms": round(p95_up, 1) if p95_up is not None else None,
                    "p50_visible_ttft_ms": round(p50_vis, 1) if p50_vis is not None else None,
                    "p95_visible_ttft_ms": round(p95_vis, 1) if p95_vis is not None else None,
                    "p50_completion_ms": round(p50_comp, 1) if p50_comp is not None else None,
                    "avg_throughput_cps": round(avg_cps, 1) if avg_cps is not None else None,
                    "success_rate": round(success_rate, 3) if success_rate is not None else None,
                    "rate_limit_rate": round(rl_rate, 3),
                    "cooling_down": now < arm.cooldown_until,
                    "total_calls": arm.total_calls,
                })
            return {"inquiry": self._inquiry, "arms": items}


def build_auto_candidates(
    saved_agents: list[dict],
    installed_ollama: list[str],
    configured_keys: dict[str, str],
    intent: IntentProfile,
    *,
    allow_cloud: bool = True,
    codex_available: bool = False,
) -> list[dict]:
    """Assemble deduplicated candidate pool strictly enforcing local-only privacy isolation."""
    seen: set[tuple[str, str]] = set()
    candidates: list[dict] = []

    def _add(provider: str, model: str, name: str, instructions: str = ""):
        pair = (provider, model)
        if pair in seen or not model:
            return
        if provider == "codex":
            if not codex_available or not allow_cloud or intent.privacy_local:
                return
        elif provider != "ollama" and (provider not in configured_keys or not allow_cloud or intent.privacy_local):
            return
        if provider == "ollama" and installed_ollama and model not in installed_ollama:
            return
        seen.add(pair)
        candidates.append({
            "id": f"auto-{provider}-{model}",
            "name": name,
            "provider": provider,
            "model": model,
            "instructions": instructions,
        })

    for row in saved_agents:
        _add(row["provider"], row["model"], row["name"], row.get("instructions", ""))

    preferred_order = (
        PREFERRED_LOCAL_VISION if intent.preferred_tier == "local_vision"
        else PREFERRED_LOCAL_CODER if intent.preferred_tier == "local_coder"
        else PREFERRED_LOCAL_REASONER
    )
    for name in (*preferred_order, *installed_ollama):
        if name.startswith("bge-m3"):
            continue
        if name in installed_ollama:
            _add("ollama", name, f"本地 {name}")

    if allow_cloud and not intent.privacy_local:
        if codex_available:
            _add("codex", "codex-cli", "Codex CLI")
        if "deepseek" in configured_keys:
            _add("deepseek", "deepseek-chat", "DeepSeek 云端")
        if "openai" in configured_keys:
            _add("openai", "gpt-4o-mini", "OpenAI 云端")

    return candidates


class Prewarmer:
    """Bounded-concurrency, bounded-queue, bounded-key speculative pre-warmer with honest receipts.

    Distinguishes:
      * ``skipped``   — targets without local pre-warm (e.g. ``codex``, ``antigravity``)
      * ``connected`` — cloud channel TCP/endpoint reachable (``deepseek``, ``openai``)
      * ``ready``     — local Ollama model loaded and ready (``ollama``, ``auto``)
    """

    def __init__(
        self,
        *,
        open_request=_open_verified,
        cooldown_s: float = 20.0,
        max_workers: int = 2,
        max_pending: int = 4,
        max_keys: int = 64,
        clock=monotonic,
    ):
        self._open = open_request
        self._cooldown_s = max(0.05, float(cooldown_s))
        self._max_workers = max(1, int(max_workers))
        self._max_pending = max(self._max_workers, int(max_pending))
        self._max_keys = max(1, int(max_keys))
        self._clock = clock
        self._lock = Lock()
        self._last_warmed: dict[str, float] = {}
        self._last_states: dict[str, str] = {}
        self._pending_count = 0
        self._executor = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="studio-prewarm")
        self._closed = False
        self._stats = {
            "requests": 0,
            "scheduled": 0,
            "succeeded": 0,
            "ready": 0,
            "connected": 0,
            "skipped": 0,
            "failed": 0,
            "debounced": 0,
            "saturated": 0,
        }

    def _evict_stale_locked(self, now: float) -> None:
        stale = [k for k, ts in self._last_warmed.items() if now - ts >= self._cooldown_s]
        for k in stale:
            del self._last_warmed[k]
            self._last_states.pop(k, None)
        while len(self._last_warmed) >= self._max_keys:
            oldest = min(self._last_warmed.items(), key=lambda pair: pair[1])[0]
            del self._last_warmed[oldest]
            self._last_states.pop(oldest, None)

    def last_state(self, target: str, *, model: str = "") -> str:
        """Return last honest channel state: 'ready' | 'connected' | 'skipped' | 'scheduled' | 'failed' | 'unknown'."""
        if target in ("codex", "antigravity"):
            return "skipped"
        key = f"{target}:{model}"
        with self._lock:
            return self._last_states.get(key, "unknown")

    def trigger(self, target: str, *, model: str = "", embed_model: str = "bge-m3") -> str:
        """Schedule bounded background pre-warm. Returns 'skipped' | 'scheduled' | 'debounced' | 'saturated'."""
        if target in ("codex", "antigravity") or (os.environ.get("JJH_PLATFORM_V2") == "1" and target == "openai"):
            with self._lock:
                self._stats["requests"] += 1
                self._stats["skipped"] += 1
            return "skipped"
        key = f"{target}:{model}"
        now = self._clock()
        with self._lock:
            self._stats["requests"] += 1
            if self._closed:
                self._stats["saturated"] += 1
                return "saturated"
            last = self._last_warmed.get(key)
            if last is not None and (now - last) < self._cooldown_s:
                self._stats["debounced"] += 1
                return "debounced"
            if self._pending_count >= self._max_pending:
                self._stats["saturated"] += 1
                return "saturated"
            self._evict_stale_locked(now)
            self._last_warmed[key] = now
            self._last_states[key] = "scheduled"
            self._pending_count += 1
            self._stats["scheduled"] += 1

        try:
            with inference_priority("prefetch"):
                submit_traced(self._executor, self._run_warm, key, target, model, embed_model)
        except RuntimeError:
            with self._lock:
                self._pending_count = max(0, self._pending_count - 1)
                self._last_states[key] = "failed"
                self._stats["saturated"] += 1
            return "saturated"
        return "scheduled"

    def _run_warm(self, key: str, target: str, model: str, embed_model: str) -> None:
        outcome = "failed"
        try:
            if target in ("ollama", "auto"):
                chosen = model or "qwen2.5-coder:7b"
                payload = json.dumps({"model": chosen, "messages": [], "keep_alive": "5m"}, ensure_ascii=False).encode()
                req = Request(OLLAMA_CHAT, data=payload, headers={"Content-Type": "application/json"})
                with self._open(req, timeout=4) as resp:
                    resp.read(512)
                outcome = "ready"
                if embed_model:
                    try:
                        epayload = json.dumps({"model": embed_model, "input": "warm", "keep_alive": "5m"}).encode()
                        ereq = Request(OLLAMA_EMBED, data=epayload, headers={"Content-Type": "application/json"})
                        with self._open(ereq, timeout=4) as resp:
                            resp.read(512)
                    except Exception:
                        pass
            elif target in ("deepseek", "openai"):
                host = "api.deepseek.com" if target == "deepseek" else "api.openai.com"
                parsed = urlsplit(f"https://{host}")
                if parsed.hostname == host:
                    with socket.create_connection((host, 443), timeout=2.5):
                        outcome = "connected"
            elif target in ("codex", "antigravity"):
                outcome = "skipped"
        except Exception:
            outcome = "failed"
        finally:
            with self._lock:
                self._pending_count = max(0, self._pending_count - 1)
                self._last_states[key] = outcome
                if outcome == "ready":
                    self._stats["succeeded"] += 1
                    self._stats["ready"] += 1
                elif outcome == "connected":
                    self._stats["succeeded"] += 1
                    self._stats["connected"] += 1
                elif outcome == "skipped":
                    self._stats["skipped"] += 1
                else:
                    self._stats["failed"] += 1

    def stats(self) -> dict:
        with self._lock:
            return {
                **self._stats,
                "executed": self._stats["scheduled"],
                "in_flight": self._pending_count,
                "tracked_keys": len(self._last_warmed),
                "channel_states": dict(self._last_states),
            }

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)
