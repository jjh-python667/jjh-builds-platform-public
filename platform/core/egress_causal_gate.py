"""Separate link evidence from model evidence before updating a posterior."""

from dataclasses import dataclass
from enum import StrEnum
from urllib.error import HTTPError

from .flight_recorder import decision_span
from .service import APIError


class EgressState(StrEnum):
    HEALTHY = "healthy"
    UPSTREAM_FAULT = "upstream_fault"
    TRANSPORT_FAULT = "transport_fault"
    UNKNOWN = "unknown"


@dataclass
class EgressObservation:
    state: EgressState = EgressState.UNKNOWN
    route: str = "none"
    failover_ms: float = 0.

    @property
    def attributable(self):
        return self.state in (EgressState.HEALTHY, EgressState.UPSTREAM_FAULT)

    def transport_fault(self, duration_ms=0.):
        self.state = EgressState.TRANSPORT_FAULT
        self.failover_ms = duration_ms

    def reached_model(self, *, fault=False):
        if self.state != EgressState.TRANSPORT_FAULT:
            self.state = EgressState.UPSTREAM_FAULT if fault else EgressState.HEALTHY

    def record(self):
        with decision_span("egress.decision", egress=self.state, route=self.route,
                           failover_ms=self.failover_ms, status="ok" if self.attributable else "frozen"):
            pass


class TransportFault(APIError):
    def __init__(self, *, ambiguous=False):
        super().__init__(503, "AI_CHANNEL_TRANSPORT_FAULT")
        self.ambiguous = ambiguous


def classify_error(error, observation):
    if isinstance(error, HTTPError):
        observation.reached_model(fault=True)
    elif isinstance(error, (OSError, TransportFault)):
        observation.transport_fault(observation.failover_ms)
    return observation
