"""V2.6 channel transport abstraction for the 24/7 assistant.

REAL: connection state machine, send/record interface, disconnect/reconnect hooks,
      deterministic failure injection used by tests, idempotency-key replay
      (same key -> same result, no second delivery in the mock).
MOCK: the QQ/Bilibili transports themselves (no account, no network, no protocol).
BLOCKED: real platform login, webhook verification, real message delivery.

The runtime/pipeline only ever calls this interface; swapping in a real transport
later does not change business code.

Send-attempt semantics used by the pipeline (V2.6.1 P1):
  - the caller passes an ``idempotency_key`` per attempt; the mock replays the
    stored result for a key it has already accepted, so a retried attempt with
    the same key cannot double-deliver;
  - ``fail_next(channel, uncertain=True)`` makes the next send raise
    ``TRANSPORT_UNCERTAIN``: the attempt happened, the acknowledgement was lost,
    and the pipeline must not auto-retry until a human resolves the outcome.
"""
from dataclasses import dataclass, field
from time import time


class TransportError(RuntimeError):
    def __init__(self, channel, code="TRANSPORT_DOWN"):
        super().__init__(code)
        self.channel = channel
        self.code = code


@dataclass
class SentMessage:
    channel: str
    target: str
    text: str
    transport_message_id: str
    sent_at: float
    transport: str = "MOCK"
    idempotency_key: str = None


class MockChannelTransport:
    """Deterministic in-memory transport with an explicit connection state."""

    def __init__(self, channels=("qq", "bilibili")):
        self.channels = tuple(channels)
        self.connected = {channel: True for channel in self.channels}
        self.sent = []
        self.failures = []
        self.uncertain_attempts = []
        self._by_key = {}
        self._next_failure = {}
        self._counter = 0

    # ------------------------------------------------------- connection
    def disconnect(self, channel, reason="NETWORK_DOWN"):
        self._require_channel(channel)
        self.connected[channel] = False
        self.failures.append({"channel": channel, "event": "disconnect",
                              "reason": reason, "at": time()})

    def connect(self, channel, reason="RECONNECTED"):
        self._require_channel(channel)
        self.connected[channel] = True
        self.failures.append({"channel": channel, "event": "connect",
                              "reason": reason, "at": time()})

    def reconnect_all(self, reason="RECONNECTED"):
        for channel in self.channels:
            self.connect(channel, reason)

    def status(self):
        return {"channels": {channel: ("connected" if self.connected[channel]
                                       else "disconnected")
                             for channel in self.channels},
                "transport": "MOCK", "real_delivery": "BLOCKED"}

    def health(self, channel):
        self._require_channel(channel)
        return self.connected[channel]

    # ------------------------------------------------------------- faults
    def fail_next(self, channel, uncertain=True):
        """Inject exactly one failure for the next send on ``channel``.

        uncertain=True  -> the send is attempted but the ack is lost; the caller
                           sees ``TRANSPORT_UNCERTAIN`` and must reconcile.
        uncertain=False -> the send is rejected before delivery; the caller may
                           retry the same attempt safely.
        """
        self._require_channel(channel)
        self._next_failure[channel] = ("TRANSPORT_UNCERTAIN" if uncertain
                                       else "TRANSPORT_DISCONNECTED")
        return self

    # ------------------------------------------------------------- send
    def send(self, channel, target, text, idempotency_key=None):
        self._require_channel(channel)
        if idempotency_key is not None:
            replay = self._by_key.get(idempotency_key)
            if replay is not None:
                return dict(replay, replayed=True)
        if not self.connected[channel]:
            raise TransportError(channel, "TRANSPORT_DISCONNECTED")
        if not isinstance(target, str) or not target:
            raise TransportError(channel, "INVALID_TARGET")
        if not isinstance(text, str) or not 1 <= len(text) <= 2000:
            raise TransportError(channel, "INVALID_MESSAGE")
        injected = self._next_failure.pop(channel, None)
        if injected is not None:
            # The attempt is recorded as "made, outcome unknown": the mock cannot
            # claim the platform delivered it, and the pipeline must not assume so.
            self.uncertain_attempts.append({"channel": channel, "target": target,
                                            "text": text, "code": injected,
                                            "idempotency_key": idempotency_key,
                                            "at": time()})
            raise TransportError(channel, injected)
        self._counter += 1
        record = SentMessage(channel=channel, target=target, text=text,
                             transport_message_id="mock-%s-%d" % (channel, self._counter),
                             sent_at=time(), idempotency_key=idempotency_key)
        self.sent.append(record)
        result = {"transport": record.transport,
                  "transport_message_id": record.transport_message_id,
                  "sent_at": record.sent_at, "idempotency_key": idempotency_key}
        if idempotency_key is not None:
            self._by_key[idempotency_key] = result
        return dict(result)

    def _require_channel(self, channel):
        if channel not in self.connected:
            raise TransportError(channel, "UNSUPPORTED_CHANNEL")
