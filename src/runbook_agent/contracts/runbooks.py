"""Runbook repository contract."""

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from runbook_agent.contracts.ticketing import TicketObjectType


@dataclass(frozen=True, slots=True)
class RunbookLimits:
    """Strict resource bounds applied to one model request."""

    max_cost_usd: float
    timeout_seconds: int


class RunbookMode(StrEnum):
    """Whether write capabilities run directly or wait for a human approval."""

    PROPOSAL = "proposal"
    AUTONOMOUS = "autonomous"


@dataclass(frozen=True, slots=True)
class RunbookDefinition:
    """Validated, provider-neutral runbook metadata."""

    name: str
    version: str
    capability: str
    trigger_tag: str
    object_types: tuple[TicketObjectType, ...]
    allowed_tools: tuple[str, ...]
    limits: RunbookLimits
    instructions: str
    model: str | None = None
    decision_records: tuple[str, ...] = ()
    steps: tuple[str, ...] = ()
    mode: RunbookMode = RunbookMode.PROPOSAL


@dataclass(frozen=True, slots=True)
class RunbookSnapshot:
    """Immutable set of runbooks read at one Git commit."""

    repository: str
    commit_sha: str
    runbooks: Sequence[RunbookDefinition]


class RunbookRepository(Protocol):
    """Reads and validates runbooks from a versioned repository."""

    async def snapshot(self) -> RunbookSnapshot: ...
