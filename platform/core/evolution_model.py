"""Evidence schema and scoring for the seven-dimension evolutionary radar."""
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from urllib.parse import urlsplit

from .service import APIError
from .v40_conversation import sanitize_text

RUBRIC_VERSION = 2
DAY = 86400
AUDIT_URL = "/v24/#audit"
CHRONICLE_KINDS = {"milestone", "architecture", "fleet_baseline", "critical_fix", "batch_acceptance"}
EVENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]{7,119}")
RECEIPT_CHECKS = frozenset({"approval_gate", "console_flow", "rendering", "accessibility", "visual_review"})


@dataclass(frozen=True)
class Metric:
    label: str
    ttl: int


METRICS = {
    "sqlite_integrity": Metric("SQLite 完整性检查", 12 * 3600),
    "lease_health": Metric("执行租约没有超期", 12 * 3600),
    "restore_probe": Metric("SQLite 恢复演练", 7 * DAY),
    "fleet_baseline": Metric("三机电源和受保护快照链", 2 * DAY),
    "approval_gate": Metric("403 与独立复核验收", 30 * DAY),
    "loopback": Metric("HTTP 监听限于回环地址", 12 * 3600),
    "local_assets": Metric("控制台脚本与样式来自本机", 12 * 3600),
    "console_flow": Metric("控制台关键流程验收", 30 * DAY),
    "rendering": Metric("浏览器资源与控制台无错误验收", 30 * DAY),
    "accessibility": Metric("手机布局与可访问性验收", 30 * DAY),
    "visual_review": Metric("独立视觉复核", 30 * DAY),
    "aesthetic_audit": Metric("六项浏览器视觉审计", 7 * DAY),
    "test_pass_rate": Metric("最近验收测试通过率", 30 * DAY),
    "milestone_evidence": Metric("近期有效里程碑记录", 30 * DAY),
    "backup_archive": Metric("已审批的磁盘恢复备份验真", 7 * DAY),
    "chaos_ops": Metric("沙盒混沌与独立监护自证", 7 * DAY),
}


@dataclass(frozen=True)
class Dimension:
    id: str
    label: str
    weights: tuple


DIMENSIONS = (
    Dimension("resilience", "容错韧性", (("sqlite_integrity", 40), ("lease_health", 20), ("restore_probe", 40))),
    Dimension("safety", "安全确定", (("fleet_baseline", 40), ("approval_gate", 60))),
    Dimension("offline", "离线主权", (("loopback", 35), ("local_assets", 35), ("fleet_baseline", 30))),
    Dimension("interaction", "交互仪器", (("local_assets", 20), ("console_flow", 60), ("accessibility", 20))),
    Dimension("rendering", "渲染纪律", (("local_assets", 25), ("rendering", 75))),
    Dimension("design", "审美艺术", (("accessibility", 35), ("visual_review", 65))),
    Dimension("delivery", "交付运维", (("test_pass_rate", 40), ("milestone_evidence", 20), ("backup_archive", 40))),
)


@dataclass(frozen=True)
class Action:
    id: str
    title: str
    bot: str
    metric: str
    default_dimension: str
    writes_system: bool = False


ACTIONS = {action.id: action for action in (
    Action("rehearse_restore", "在隔离内存中复验 SQLite 恢复", "恢复巡检子机器人", "restore_probe", "resilience"),
    Action("verify_fleet", "只读核对三机电源与快照链", "Fleet 巡检子机器人", "fleet_baseline", "safety"),
    Action("verify_assets", "校验控制台本机资源引用", "控制台巡检子机器人", "local_assets", "interaction"),
    Action("archive_runtime", "写入并核验运行库恢复备份", "交付运维子机器人", "backup_archive", "delivery", True),
)}
SAFETY_REVIEW = Action("review_safety_block", "复核已拦截的受保护写入", "独立权限复核", "approval_gate", "safety", True)
ACTIONS_BY_METRIC = {action.metric: action for action in ACTIONS.values()}
ACTIONS[SAFETY_REVIEW.id] = SAFETY_REVIEW
ERA_ASCEND = Action("ascend_aggregation_era", "升维至 ERA-2 算力聚合", "独立纪元复核", "era_transition", "delivery", True)
ACTIONS[ERA_ASCEND.id] = ERA_ASCEND
WARMUP_REVIEW = Action("review_protected_warmup", "独立复核三机托管预检", "BoB 独立复核", "warmup_dryrun", "safety", True)
ACTIONS[WARMUP_REVIEW.id] = WARMUP_REVIEW
RECEIPT_NEXT_STEPS = {
    "sqlite_integrity": "核查 SQLite 完整性告警与最近可用备份。",
    "lease_health": "检查过期租约与未对账的执行。",
    "approval_gate": "提交包含 403、独立复核和越权拒绝的验收回执。",
    "loopback": "核对服务监听地址与私有访问路径。",
    "console_flow": "提交关键流程的真实浏览器验收回执。",
    "rendering": "提交控制台异常及资源 HTTP 状态的浏览器回执。",
    "accessibility": "提交手机视口、键盘操作与页面溢出检查回执。",
    "visual_review": "请独立复核人验收视觉层次、对比度和图表可读性，再提交回执。",
    "aesthetic_audit": "按浏览器审计建议修复视觉指标，再运行六项 DOM 和截图复验。",
    "test_pass_rate": "提交测试通过数、失败数及可回溯证据。",
    "milestone_evidence": "采录最近一次可核验的里程碑。",
    "chaos_ops": "复跑五条沙盒混沌路径和独立监护核验。",
}


def utc_iso(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="seconds")


def _text(value, name, limit):
    if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
            or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
        raise APIError(400, "EVOLUTION_EVENT_INVALID", name)
    return sanitize_text(value.strip())[0]


def _evidence(link):
    if not isinstance(link, dict) or set(link) != {"label", "href"}:
        raise APIError(400, "EVOLUTION_EVIDENCE_INVALID")
    label = _text(link["label"], "evidence.label", 100)
    href = link["href"]
    if (not isinstance(href, str) or len(href) > 320
            or not re.fullmatch(r"[^\s<>\\\x00-\x1f\x7f]+", href)):
        raise APIError(400, "EVOLUTION_EVIDENCE_INVALID")
    if href.startswith("/"):
        valid = re.fullmatch(r"/(?:v24/#[A-Za-z0-9._-]+|v2/admin/(?:evolution/evidence/[a-z0-9-]+|"
                             r"antigravity/evidence/[a-f0-9]{32}))", href)
    else:
        try:
            url = urlsplit(href)
            valid = (url.scheme == "https" and url.hostname and url.username is None and url.password is None
                     and not url.query and "|" not in href and sanitize_text(href)[1] == 0)
        except ValueError:
            valid = False
    if not valid:
        raise APIError(400, "EVOLUTION_EVIDENCE_INVALID")
    return {"label": label, "href": href}


def validate_event(data, now):
    fields = {"event_id", "kind", "occurred_at", "phase", "summary", "decision", "scope", "evidence",
              "outcome", "tests", "checks"}
    if set(data) - fields:
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "unknown field")
    event_id, kind = data.get("event_id"), data.get("kind")
    if not isinstance(event_id, str) or not EVENT_ID.fullmatch(event_id):
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "event_id")
    if not isinstance(kind, str) or kind not in CHRONICLE_KINDS | {"inspection", "routine"}:
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "kind")
    occurred = data.get("occurred_at")
    if occurred is not None:
        try:
            date = datetime.fromisoformat(occurred.replace("Z", "+00:00"))
            if date.tzinfo is None or not 0 <= date.timestamp() <= now + 300:
                raise ValueError("outside range")
            occurred = utc_iso(date.timestamp())
        except (AttributeError, ValueError, OverflowError, OSError) as exc:
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "occurred_at must be a dated ISO instant") from exc
    event = {"event_id": event_id, "kind": kind, "occurred_at": occurred,
             "summary": _text(data.get("summary"), "summary", 300)}
    if kind == "routine":
        if set(data) - {"event_id", "kind", "occurred_at", "summary"}:
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "routine event fields")
        return event
    event["phase"] = _text(data.get("phase"), "phase", 80)
    event["decision"] = _text(data.get("decision"), "decision", 500)
    scope, links = data.get("scope"), data.get("evidence")
    if not isinstance(scope, list) or not 1 <= len(scope) <= 8:
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "scope")
    if not isinstance(links, list) or not 1 <= len(links) <= 6:
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "evidence")
    event["scope"] = [_text(value, "scope", 80) for value in scope]
    event["evidence"] = [_evidence(link) for link in links]
    if kind not in {"batch_acceptance", "inspection"}:
        if set(data).intersection({"outcome", "checks", "tests"}):
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "receipts are limited to tests and inspections")
        return event
    checks = data.get("checks", {})
    if not isinstance(checks, dict) or any(key not in RECEIPT_CHECKS or type(result) is not bool
                                             for key, result in checks.items()):
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "checks")
    tests = data.get("tests")
    if tests is not None:
        if (not isinstance(tests, dict) or set(tests) != {"passed", "failed"}
                or any(type(value) is not int or not 0 <= value <= 1000000 for value in tests.values())
                or sum(tests.values()) == 0):
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "tests")
    if kind == "batch_acceptance":
        outcome = data.get("outcome")
        if (outcome not in ("passed", "failed") or (outcome == "passed" and not (tests or checks))
                or (outcome == "passed" and ((tests and tests["failed"]) or not all(checks.values())))):
            raise APIError(400, "EVOLUTION_EVENT_INVALID", "batch outcome must match acceptance evidence")
        event["outcome"] = outcome
    elif "outcome" in data:
        raise APIError(400, "EVOLUTION_EVENT_INVALID", "outcome")
    event.update(checks=checks, tests=tests)
    return event


def qualifies(event):
    return event["kind"] in CHRONICLE_KINDS and event.get("outcome") != "failed"


def score_radar(metrics, previous, now):
    from .intelligence.autonomous_evolver import half_life_credit

    prior = {axis["id"]: axis for axis in previous["axes"]} if previous else {}
    axes = []
    for dimension in DIMENSIONS:
        evidence = []
        weights = dimension.weights
        if dimension.id == "design" and "aesthetic_audit" in metrics:
            weights = (("aesthetic_audit", 100),)
        if dimension.id == "delivery" and "chaos_ops" in metrics:
            weights = (("test_pass_rate", 40), ("milestone_evidence", 20), ("chaos_ops", 40))
        for key, weight in weights:
            measurement = metrics.get(key)
            ttl = METRICS[key].ttl
            age = None if measurement is None else now - measurement["measured_at"]
            status = ("missing" if age is None else "future" if age < 0 else "stale" if age > ttl else "measured")
            freshness = half_life_credit(age, ttl) if status in {"measured", "stale"} else 0.0
            contribution = measurement["value"] * weight * freshness / 100 if measurement else 0.0
            evidence.append({"id": key, "label": METRICS[key].label, "weight": weight,
                             "status": status, "freshness": freshness, "contribution": contribution,
                             **(measurement or {"value": None, "measured_at": None})})
        score = round(sum(item["contribution"] for item in evidence), 1)
        coverage = sum(item["weight"] for item in evidence if item["status"] == "measured")
        old = prior.get(dimension.id)
        delta = round(score - old["score"], 1) if old else None
        changed_at = old["changed_at"] if old and delta == 0 else now
        lagging = bool(old and score < 90 and (delta < 0 or now - changed_at >= DAY))
        axes.append({"id": dimension.id, "label": dimension.label, "score": score, "delta": delta,
                     "coverage": coverage, "changed_at": changed_at, "lagging": lagging, "evidence": evidence})
    return axes


def recommendations(axes):
    ranked = sorted((axis for axis in axes if axis["score"] < 100),
                    key=lambda axis: (axis["score"] - 10 * axis["lagging"], axis["score"]))
    suggestions = []
    for axis in ranked:
        gaps = [metric for metric in axis["evidence"] if metric["status"] != "measured" or metric["value"] < 100]
        gaps.sort(key=lambda item: (-(100 - (item["value"] or 0) if item["status"] == "measured" else 100)
                                     * item["weight"], item["id"]))
        if not gaps:
            continue
        gap = gaps[0]
        action = ACTIONS_BY_METRIC.get(gap["id"])
        suggestions.append({"dimension": axis["id"], "label": axis["label"], "score": axis["score"],
                            "reason": "回落或滞后" if axis["lagging"] else "证据分存在缺口",
                            "metric": gap["id"], "evidence_status": gap["status"],
                            "measured_value": gap["value"] if gap["status"] == "measured" else None,
                            "measured_at": gap["measured_at"],
                            "action_id": action.id if action else None,
                            "assigned_to": action.bot if action else "验收负责人",
                            "risk": "system_write" if action and action.writes_system else "read_only" if action else "human",
                            "proposal": action.title if action else RECEIPT_NEXT_STEPS[gap["id"]]})
    return suggestions
