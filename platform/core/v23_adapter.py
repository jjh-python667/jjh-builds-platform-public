"""One leased execution. The adapter has no database, lease or approval authority.

V2.3.1 adds a fencing generation, an explicit ``attempt_id`` and a fenced
``lease`` handle. The handle only lets a live attempt renew its own lease and
declare external side effects; it can never submit a result or change state.
"""
import ast
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class Assignment:
    id: str
    task_id: str
    project: str
    agent_id: str
    phase: str
    cycle: int
    attempt: int
    deadline: float
    scenario: str
    code: str
    generation: int = 0
    lease: object = None

    @property
    def attempt_id(self):
        return self.id


@dataclass(frozen=True)
class Outcome:
    output: str = ""
    accepted: bool = False
    error: str = ""


class WorkflowAdapter(Protocol):
    def execute(self, work: Assignment) -> Outcome:
        """Return one bounded result. Never directly write task state."""


class MockAdapter:
    def execute(self, work: Assignment) -> Outcome:
        if work.phase == "write":
            if work.scenario == "failure_once" and work.cycle == work.attempt == 1:
                return Outcome(error="MOCK_FAILURE")
            operator = "-" if work.cycle == 1 else "+"
            return Outcome(output=f"def add(a, b):\n    return a {operator} b\n")
        try:
            tree = ast.parse(work.code)
        except SyntaxError:
            return Outcome(output="Python syntax is invalid.")
        if any(isinstance(node, ast.Sub) for node in ast.walk(tree)):
            return Outcome(output="add() subtracts its operands. Use addition.")
        if any(isinstance(node, ast.Add) for node in ast.walk(tree)):
            return Outcome(output="Static review passed: add() uses addition.", accepted=True)
        return Outcome(output="Expected an addition expression.")