"""Contract for optional implementation-worker adapters.

The task registry has no dependency on this module. The orchestrator owns
authorization, workspace isolation, and review. Adapters report execution
evidence and never update the task registry.
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


@dataclass(frozen=True)
class WorkRequest:
    task_id: str
    brief: str
    workspace: Path


@dataclass(frozen=True)
class WorkResult:
    session_id: str
    provider: str
    model: str
    succeeded: bool


class Worker(Protocol):
    """Run one approved task in an isolated workspace."""

    def run(self, request: WorkRequest) -> WorkResult: ...
