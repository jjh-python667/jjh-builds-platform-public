"""Adapter contract for the deliberately side-effect-free prototype."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Work:
    task_id: str
    project_id: str
    attempt: int
    scenario: str


@dataclass(frozen=True)
class Outcome:
    message: str
    error_code: str = ""


class AgentAdapter(Protocol):
    agent_id: str
    capabilities: tuple

    def execute(self, work: Work) -> Outcome:
        """Return an outcome for one attempt. The scheduler owns persistence."""


class MockAgent:
    agent_id = "mock-local"
    capabilities = ("noop", "review", "fail")

    def execute(self, work: Work) -> Outcome:
        if work.scenario == "fail":
            return Outcome("Synthetic failure", "MOCK_FAILURE")
        return Outcome("Synthetic task completed")
