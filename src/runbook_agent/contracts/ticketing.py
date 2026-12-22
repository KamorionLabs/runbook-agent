"""Ticketing provider contract."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class TicketObjectType(StrEnum):
    """Ticket-like objects understood by the core."""

    ITSM_TICKET = "itsm_ticket"
    PROJECT_TASK = "project_task"
    PULL_REQUEST = "pull_request"


@dataclass(frozen=True, slots=True)
class TicketReference:
    """Provider-neutral reference to a ticket or project task."""

    provider: str
    object_type: TicketObjectType
    object_id: str
    title: str
    tags: tuple[str, ...]
    updated_at: str
    attributes: Mapping[str, object]


def validate_exact_tag(tags: Sequence[str], trigger: str) -> bool:
    """Return whether *trigger* exists as an exact, case-sensitive tag."""

    return any(tag == trigger for tag in tags)


class TicketingProvider(Protocol):
    """Operations required from Freshservice, Jira, or another ticketing system."""

    async def list_candidates(self, trigger_tag: str) -> Sequence[TicketReference]: ...

    async def claim(self, ticket: TicketReference, run_id: str) -> bool: ...

    async def publish_result(self, ticket: TicketReference, body: str) -> None: ...
