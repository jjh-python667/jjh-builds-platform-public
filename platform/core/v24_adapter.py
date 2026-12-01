"""Mock GrokBot adapter for the V2.4 unified task gateway.

MOCK ONLY: this adapter is synthetic test infrastructure.  It has **no**
network access, does not call the real Grok API, does not send QQ/Bilibili
messages and does not alter any production GrokBot/雨酱 configuration.  The
only object it can reach is :class:`core.v24_gateway.GatewayClient`, which
exposes exactly the six adapter operations:

``submit_task`` / ``get_task_status`` / ``get_task_result`` / ``cancel_task`` /
``receive_notification`` / ``acknowledge_handoff``.

The adapter therefore cannot reach the internal execution plane, the mock
backend, approvals, the audit store or the scheduler: those objects are not in
its object graph.  Credentials are resolved server-side by the gateway; the
adapter only forwards its own mock service credential.

Natural-language conversion is deterministic: :func:`parse_task_request` maps
a synthetic QQ/Bilibili message to a structured task request (title, intent,
task type, project, priority, approval flag).  A user can *request* approval
but can never grant it.
"""
import re

from .v24_gateway import GatewayClient
from .v24_identity import (
    CAPABILITY_PYTHON_BUILD,
    CAPABILITY_PYTHON_REVIEW,
    V24Error,
    mask_ref,
)


ENVELOPE_KEYS = frozenset({"channel", "channel_user_id", "event_id",
                           "occurred_at", "text"})
CHANNELS = frozenset({"qq", "bilibili"})
_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}\Z")
_EVENT_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}\Z")

#: Deterministic keyword tables for the synthetic parser (Chinese + English).
REVIEW_KEYWORDS = ("审查", "复核", "评审", "审核", "检查", "review", "audit")
HIGH_PRIORITY_KEYWORDS = ("紧急", "尽快", "马上", "立刻", "加急", "urgent",
                          "asap")
LOW_PRIORITY_KEYWORDS = ("不急", "有空", "慢慢", "不着急", "later",
                         "low priority")
RISK_KEYWORDS = ("上线", "部署", "删除", "生产", "权限", "发布", "审批",
                 "deploy", "delete", "prod", "approve", "permission")
GROK_PROJECT_KEYWORDS = ("b站", "bilibili", "雨酱", "grok", "动态",
                         "demo-grok")
_SENTENCE_SPLIT = re.compile(r"[。！？!?；;]")


def parse_task_request(text):
    """Deterministically convert a synthetic channel message to a task.

    Returns a dict with ``title``, ``intent``, ``task_type``, ``project_id``,
    ``priority`` and ``approval_required``.  It never marks a task approved:
    the flag only *requests* reviewer approval.
    """
    if not isinstance(text, str):
        raise V24Error(400, "INVALID_MESSAGE")
    normalized = " ".join(text.split())
    if not 2 <= len(normalized) <= 500:
        raise V24Error(400, "INVALID_MESSAGE")
    lowered = normalized.lower()
    task_type = (CAPABILITY_PYTHON_REVIEW
                 if any(word in lowered for word in REVIEW_KEYWORDS)
                 else CAPABILITY_PYTHON_BUILD)
    if any(word in lowered for word in HIGH_PRIORITY_KEYWORDS):
        priority = "high"
    elif any(word in lowered for word in LOW_PRIORITY_KEYWORDS):
        priority = "low"
    else:
        priority = "normal"
    approval_required = any(word in lowered for word in RISK_KEYWORDS)
    project_id = ("demo-grok"
                  if any(word in lowered for word in GROK_PROJECT_KEYWORDS)
                  else "demo")
    title = _SENTENCE_SPLIT.split(normalized, 1)[0].strip()
    title = title or normalized
    if len(title) > 120:
        title = title[:117].rstrip() + "..."
    verb = "review" if task_type == CAPABILITY_PYTHON_REVIEW else "build"
    intent = "channel request: %s python artifact - %s" % (verb, title)
    if len(intent) > 200:
        intent = intent[:197].rstrip() + "..."
    return {
        "title": title,
        "intent": intent,
        "task_type": task_type,
        "project_id": project_id,
        "priority": priority,
        "approval_required": approval_required,
    }


class GrokBotAdapter:
    """Mock ingress adapter: QQ/Bilibili envelope <-> unified gateway.

    The adapter deliberately has exactly six public methods (the adapter
    contract).  Everything else is private and never exposes the gateway,
    backend, scheduler, approval or audit objects.
    """

    ADAPTER_METHODS = ("submit_task", "get_task_status", "get_task_result",
                       "cancel_task", "receive_notification",
                       "acknowledge_handoff")

    def __init__(self, client, default_target=None, fail_deliveries=0):
        if not isinstance(client, GatewayClient):
            raise TypeError("GrokBotAdapter only accepts a GatewayClient")
        if default_target is not None:
            if (not isinstance(default_target, tuple) or len(default_target) != 2
                    or default_target[0] not in CHANNELS
                    or not isinstance(default_target[1], str)
                    or not 1 <= len(default_target[1]) <= 64):
                raise ValueError("invalid default delivery target")
        if type(fail_deliveries) is not int or fail_deliveries < 0:
            raise ValueError("fail_deliveries must be a non-negative int")
        self._client = client
        self._default_target = default_target
        self._targets = {}
        self._deliveries = []
        self._fail_deliveries = fail_deliveries

    # -- six adapter operations -------------------------------------------
    def submit_task(self, envelope):
        request = self._structured_request(envelope)
        result = self._client.submit_task(request)
        task_id = result["task"]["task_id"]
        self._targets[task_id] = (request["channel"],
                                  request["channel_user_id"])
        return result

    def get_task_status(self, task_id):
        return self._client.get_task_status(task_id)

    def get_task_result(self, task_id):
        return self._client.get_task_result(task_id)

    def cancel_task(self, task_id):
        return self._client.cancel_task(task_id)

    def receive_notification(self):
        return self._client.receive_notification()

    def acknowledge_handoff(self, notification_id):
        pending = self._client.receive_notification()["notifications"]
        match = next((item for item in pending
                      if item["notification_id"] == notification_id), None)
        if match is None:
            # Already acknowledged (idempotent) or not addressed to this
            # adapter.  The gateway is the authority on visibility.
            acked = self._client.acknowledge_handoff(notification_id)
            return {
                "notification_id": notification_id,
                "acked": True,
                "idempotent": True,
                "delivered": False,
                "notification": acked["notification"],
            }
        if self._fail_deliveries > 0:
            self._fail_deliveries -= 1
            raise V24Error(503, "MOCK_DELIVERY_FAILED")
        target = self._targets.get(match["task_id"], self._default_target)
        if target is None:
            raise V24Error(409, "NO_DELIVERY_TARGET")
        delivery = {
            "notification_id": notification_id,
            "task_id": match["task_id"],
            "kind": match["kind"],
            "channel": target[0],
            "user_ref": mask_ref(target[1]),
            "text": self._delivery_text(match),
            "simulated": True,
            "network": "none",
        }
        self._deliveries.append(delivery)
        acked = self._client.acknowledge_handoff(notification_id)
        return {
            "notification_id": notification_id,
            "acked": True,
            "idempotent": False,
            "delivered": True,
            "delivery": delivery,
            "notification": acked["notification"],
        }

    # -- internals ---------------------------------------------------------
    @staticmethod
    def _validate_envelope(envelope):
        if not isinstance(envelope, dict) or set(envelope) != ENVELOPE_KEYS:
            raise V24Error(400, "INVALID_ENVELOPE")
        channel = envelope.get("channel")
        channel_user_id = envelope.get("channel_user_id")
        event_id = envelope.get("event_id")
        occurred_at = envelope.get("occurred_at")
        text = envelope.get("text")
        if channel not in CHANNELS:
            raise V24Error(400, "INVALID_ENVELOPE")
        if (not isinstance(channel_user_id, str)
                or not _ID_RE.fullmatch(channel_user_id)):
            raise V24Error(400, "INVALID_ENVELOPE")
        if not isinstance(event_id, str) or not _EVENT_RE.fullmatch(event_id):
            raise V24Error(400, "INVALID_ENVELOPE")
        if (isinstance(occurred_at, bool)
                or not isinstance(occurred_at, (int, float))
                or occurred_at < 0):
            raise V24Error(400, "INVALID_ENVELOPE")
        if not isinstance(text, str) or not 2 <= len(" ".join(text.split())) <= 500:
            raise V24Error(400, "INVALID_ENVELOPE")
        return {
            "channel": channel,
            "channel_user_id": channel_user_id,
            "event_id": event_id,
            "occurred_at": float(occurred_at),
            "text": " ".join(text.split()),
        }

    def _structured_request(self, envelope):
        validated = self._validate_envelope(envelope)
        task = parse_task_request(validated["text"])
        return {
            "channel": validated["channel"],
            "channel_user_id": validated["channel_user_id"],
            "event_id": validated["event_id"],
            "occurred_at": validated["occurred_at"],
            "task": task,
        }

    @staticmethod
    def _delivery_text(notification):
        kind = notification.get("kind")
        payload = notification.get("payload") or {}
        if kind == "result":
            return "任务已完成，可凭授权查询结果。"
        if kind == "failure":
            return "任务未完成，错误码：%s。" % payload.get("error_code", "UNKNOWN")
        if kind == "handoff":
            return "任务待独立复核。"
        return "任务状态更新：%s。" % payload.get("state", "unknown")