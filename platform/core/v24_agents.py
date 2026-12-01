"""Unified V2.4 agent protocol, gateway clients and executor adapters.

Labels used by this module (must stay honest):

* REAL  — the claim/renew/finish execution protocol, executor identity checks,
          the deterministic mock executor and the GrokBot message/signature layer.
* MOCK  — the execution backend itself (no real model call) and notification
          transport (no real QQ/Bilibili credentials).
* DESIGN— per-provider transports (Codex CLI, DeepSeek Harness, Claude Cage, Grok).
* BLOCKED — real provider credentials/authorization and real channel delivery.

Business core never imports a provider SDK: adapters receive only a
``GatewayCall`` object that implements the gateway operations.
"""
from dataclasses import dataclass
import ast
import hashlib
import hmac
import re


MESSAGE_CHANNELS = ("qq", "bilibili")


class BlockedAdapterError(RuntimeError):
    """Raised when a real provider transport is requested without approval."""


@dataclass(frozen=True)
class AgentSpec:
    subject_id: str
    agent_id: str
    kind: str
    provider: str
    model_id: str
    capabilities: tuple
    transport: str  # gateway | mock | blocked


AGENT_SPECS = {
    "grokbot": AgentSpec("grokbot", None, "gateway", "internal", None,
                         ("task.submit", "task.trigger", "task.notify"), "gateway"),
    "codex": AgentSpec("codex", "agent-codex", "executor", "openai-codex", "codex-cli",
                       ("python.write",), "blocked"),
    "deepseek": AgentSpec("deepseek", "agent-deepseek", "executor", "deepseek",
                          "deepseek-harness", ("python.write",), "blocked"),
    "claude-cage": AgentSpec("claude-cage", "agent-claude-cage", "executor", "anthropic",
                             "claude-cage", ("python.write",), "blocked"),
    "mock-agent": AgentSpec("mock-agent", "agent-mock", "executor", "internal",
                            "mock-deterministic", ("python.write",), "mock"),
    "chatgpt-review": AgentSpec("chatgpt-review", "agent-chatgpt-review", "reviewer",
                                "openai", "chatgpt-review", ("python.review",), "blocked"),
}


def spec_for(subject_id):
    try:
        return AGENT_SPECS[subject_id]
    except KeyError:
        raise KeyError("UNKNOWN_AGENT:" + str(subject_id)) from None


def capabilities_of(subject_id):
    return spec_for(subject_id).capabilities


class GatewayCall:
    """The only interface an adapter receives (HTTP or in-process implementation)."""

    def submit_task(self, envelope, idempotency_key):
        raise NotImplementedError

    def get_task_status(self, task_id):
        raise NotImplementedError

    def get_task_result(self, task_id):
        raise NotImplementedError

    def cancel_task(self, task_id, reason="TASK_CANCELLED"):
        raise NotImplementedError

    def claim_step(self, workspace=None):
        raise NotImplementedError

    def renew_step(self, attempt_id, generation, extend=None):
        raise NotImplementedError

    def finish_step(self, attempt_id, generation, output="", accepted=False, error=""):
        raise NotImplementedError

    def record_effect(self, attempt_id, generation, effect_key, kind,
                      idempotent=True, detail=""):
        raise NotImplementedError

    def notifications(self, limit=50):
        raise NotImplementedError

    def ack_notification(self, notification_id):
        raise NotImplementedError


class LocalGatewayCall(GatewayCall):
    """In-process client bound to one subject credential.

    Adapters only see this object, never the PlatformV24/database instance.
    """

    def __init__(self, token, client):
        if not isinstance(token, str) or not token:
            raise ValueError("GATEWAY_TOKEN_REQUIRED")
        self._token = token
        self._client = client

    def submit_task(self, envelope, idempotency_key):
        return self._client.submit_task(self._token, envelope, idempotency_key)

    def get_task_status(self, task_id):
        return self._client.get_task(self._token, task_id)

    def get_task_result(self, task_id):
        return self._client.get_result(self._token, task_id)

    def cancel_task(self, task_id, reason="TASK_CANCELLED"):
        return self._client.cancel_task(self._token, task_id, reason)

    def claim_step(self, workspace=None):
        return self._client.claim_step(self._token, workspace)

    def renew_step(self, attempt_id, generation, extend=None):
        return self._client.renew_step(self._token, attempt_id, generation, extend)

    def finish_step(self, attempt_id, generation, output="", accepted=False, error=""):
        return self._client.finish_step(self._token, attempt_id, generation,
                                        output=output, accepted=accepted, error=error)

    def record_effect(self, attempt_id, generation, effect_key, kind,
                      idempotent=True, detail=""):
        return self._client.record_effect(self._token, attempt_id, generation, effect_key,
                                          kind, idempotent=idempotent, detail=detail)

    def notifications(self, limit=50):
        return self._client.notifications(self._token, limit)

    def ack_notification(self, notification_id):
        return self._client.ack_notification(self._token, notification_id)


class ExecutorAdapter:
    def __init__(self, gateway):
        self.gateway = gateway

    def claim(self, workspace=None):
        return self.gateway.claim_step(workspace)

    def renew(self, attempt_id, generation, extend=None):
        return self.gateway.renew_step(attempt_id, generation, extend)

    def finish(self, attempt_id, generation, output="", accepted=False, error=""):
        return self.gateway.finish_step(attempt_id, generation, output=output,
                                        accepted=accepted, error=error)

    def record_effect(self, attempt_id, generation, effect_key, kind, **kwargs):
        return self.gateway.record_effect(attempt_id, generation, effect_key, kind, **kwargs)


class MockAgentExecutor(ExecutorAdapter):
    """Deterministic executor used to exercise the REAL execution protocol."""

    def execute_assignment(self, work):
        if work["phase"] == "write":
            operator = "-" if work["cycle"] == 1 else "+"
            return {"output": "def add(a, b):\n    return a %s b\n" % operator,
                    "accepted": False, "error": ""}
        try:
            tree = ast.parse(work.get("code") or "")
        except SyntaxError:
            return {"output": "Python syntax is invalid.", "accepted": False, "error": ""}
        if any(isinstance(node, ast.Sub) for node in ast.walk(tree)):
            return {"output": "add() subtracts its operands. Use addition.",
                    "accepted": False, "error": ""}
        if any(isinstance(node, ast.Add) for node in ast.walk(tree)):
            return {"output": "Static review passed.", "accepted": True, "error": ""}
        return {"output": "Expected an addition expression.", "accepted": False, "error": ""}

    def run_one(self, workspace=None):
        work = self.claim(workspace)
        if work is None:
            return None
        result = self.execute_assignment(work)
        return self.finish(work["attempt_id"], work["generation"], **result)

    def run_until_idle(self, workspace=None, max_steps=12):
        views = []
        for _ in range(max_steps):
            view = self.run_one(workspace)
            if view is None:
                break
            views.append(view)
        return views


class BlockedExecutorAdapter(ExecutorAdapter):
    """Placeholder for providers whose transport is not approved yet."""

    def __init__(self, spec):
        super().__init__(None)
        self.spec = spec

    def claim(self, workspace=None):
        raise BlockedAdapterError("REAL_TRANSPORT_BLOCKED:" + self.spec.provider)


def make_adapter(subject_id, gateway_call):
    spec = spec_for(subject_id)
    if spec.transport == "mock":
        return MockAgentExecutor(gateway_call)
    if spec.transport == "blocked":
        return BlockedExecutorAdapter(spec)
    raise ValueError("GATEWAY_SUBJECT_HAS_NO_EXECUTOR")


# --------------------------------------------------------------- GrokBot I/O
class GrokBotClient:
    """Message normalization + gateway calls for the GrokBot control entry.

    The transport is MOCK (no real QQ/Bilibili connection). Signature checking is
    REAL HMAC-SHA256 so the permission boundary can be tested now.
    """

    def __init__(self, gateway: GatewayCall, signing_secret=None):
        self.gateway = gateway
        self.signing_secret = signing_secret

    @staticmethod
    def normalize_message(channel, sender, text, request_id):
        if channel not in MESSAGE_CHANNELS and channel != "api":
            raise ValueError("UNSUPPORTED_CHANNEL")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= 500:
            raise ValueError("INVALID_MESSAGE")
        if not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{8,128}",
                                                              request_id):
            raise ValueError("INVALID_REQUEST_ID")
        body = text.strip()
        urgent = any(word in body for word in ("紧急", "urgent", "asap"))
        approval = any(word in body for word in ("审批", "approval", "approve"))
        title = body if len(body) <= 120 else body[:117] + "..."
        return {"project": "demo", "title": title, "task_type": "python",
                "approval_required": approval, "scenario": "standard",
                "priority": 10 if urgent else 50, "channel": channel,
                "goal": body, "sender": sender}

    @staticmethod
    def sign(secret, body):
        if not isinstance(secret, str) or not secret:
            raise ValueError("SIGNING_SECRET_REQUIRED")
        return hmac.new(secret.encode("utf-8"), body.encode("utf-8"),
                        hashlib.sha256).hexdigest()

    @classmethod
    def verify_signature(cls, secret, body, signature):
        expected = cls.sign(secret, body)
        return hmac.compare_digest(expected, signature or "")

    def submit_message(self, channel, sender, text, request_id):
        envelope = self.normalize_message(channel, sender, text, request_id)
        return self.gateway.submit_task(envelope, request_id)

    def status(self, task_id):
        return self.gateway.get_task_status(task_id)

    def result(self, task_id):
        return self.gateway.get_task_result(task_id)

    def cancel(self, task_id, reason="USER_CANCELLED"):
        return self.gateway.cancel_task(task_id, reason)

    def notifications(self, limit=50):
        return self.gateway.notifications(limit)

    def acknowledge(self, notification_id):
        return self.gateway.ack_notification(notification_id)