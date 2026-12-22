"""Queue message that starts one agent run.

The message is untrusted: it comes from a webhook. It carries identifiers only; the
engine re-reads the object from its source API before doing anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.security import contains_sensitive_material

EVENT_VERSION = "1"
MAX_EVENT_BYTES = 4_096

_REQUIRED_KEYS = frozenset(
    {"version", "source", "object_type", "object_id", "trigger", "occurred_at"}
)
_OPTIONAL_KEYS = frozenset({"actor_id"})

_GUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_FRESHSERVICE_ID = re.compile(r"[1-9][0-9]{0,11}")
_AZURE_DEVOPS_PR_ID = re.compile(rf"{_GUID}/{_GUID}/[1-9][0-9]{{0,9}}")
_TRIGGER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._:-]{0,62}[A-Za-z0-9])?")
_ACTOR_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


class InvalidEventError(ValueError):
    """The message is not a valid event. The reason never echoes the message content."""


class EventSource(StrEnum):
    """Systems allowed to start a run."""

    FRESHSERVICE = "freshservice"
    AZURE_DEVOPS = "azure_devops"


_OBJECT_TYPES_BY_SOURCE: Mapping[EventSource, frozenset[TicketObjectType]] = {
    EventSource.FRESHSERVICE: frozenset(
        {TicketObjectType.ITSM_TICKET, TicketObjectType.PROJECT_TASK}
    ),
    EventSource.AZURE_DEVOPS: frozenset({TicketObjectType.PULL_REQUEST}),
}


@dataclass(frozen=True, slots=True)
class AgentEvent:
    """A validated request to evaluate one object against the runbooks."""

    source: EventSource
    object_type: TicketObjectType
    object_id: str
    trigger: str
    occurred_at: str
    actor_id: str | None = None

    def dedupe_key(self) -> str:
        """Stable key of the event, independent of the actor that caused it."""

        canonical = json.dumps(
            {
                "version": EVENT_VERSION,
                "source": self.source.value,
                "object_type": self.object_type.value,
                "object_id": self.object_id,
                "trigger": self.trigger,
                "occurred_at": self.occurred_at,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def caused_by(self, actor_ids: frozenset[str]) -> bool:
        """Whether one of *actor_ids* (the agent's own identities) caused the event."""

        return self.actor_id is not None and self.actor_id in actor_ids


def parse_event(body: str | bytes) -> AgentEvent:
    """Parse and validate one queue message, failing closed."""

    raw = body.encode("utf-8") if isinstance(body, str) else body
    if not raw or len(raw) > MAX_EVENT_BYTES:
        raise InvalidEventError("event size is out of bounds")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InvalidEventError("event is not UTF-8") from error
    if contains_sensitive_material(text):
        raise InvalidEventError("event contains secret-like material")
    try:
        payload = json.loads(
            text,
            object_pairs_hook=_reject_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, InvalidEventError) as error:
        raise InvalidEventError("event is not valid JSON") from error
    if not isinstance(payload, dict):
        raise InvalidEventError("event must be a JSON object")

    keys = frozenset(payload)
    if not keys >= _REQUIRED_KEYS or not keys <= _REQUIRED_KEYS | _OPTIONAL_KEYS:
        raise InvalidEventError("event keys do not match the contract")
    if not all(isinstance(value, str) for value in payload.values()):
        raise InvalidEventError("event values must be strings")

    if payload["version"] != EVENT_VERSION:
        raise InvalidEventError("unsupported event version")
    try:
        source = EventSource(payload["source"])
        object_type = TicketObjectType(payload["object_type"])
    except ValueError as error:
        raise InvalidEventError("unknown source or object type") from error
    if object_type not in _OBJECT_TYPES_BY_SOURCE[source]:
        raise InvalidEventError("object type is not allowed for this source")

    object_id = payload["object_id"]
    id_pattern = _FRESHSERVICE_ID if source is EventSource.FRESHSERVICE else _AZURE_DEVOPS_PR_ID
    if not id_pattern.fullmatch(object_id):
        raise InvalidEventError("object identifier does not match its source")
    if source is EventSource.AZURE_DEVOPS:
        object_id = object_id.lower()

    trigger = payload["trigger"]
    if not _TRIGGER.fullmatch(trigger):
        raise InvalidEventError("trigger is invalid")

    actor_id = payload.get("actor_id")
    if actor_id is not None:
        if not _ACTOR_ID.fullmatch(actor_id):
            raise InvalidEventError("actor identifier is invalid")
        actor_id = actor_id.lower()

    return AgentEvent(
        source=source,
        object_type=object_type,
        object_id=object_id,
        trigger=trigger,
        occurred_at=_normalize_timestamp(payload["occurred_at"]),
        actor_id=actor_id,
    )


def _normalize_timestamp(value: str) -> str:
    if len(value) > 40:
        raise InvalidEventError("timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise InvalidEventError("timestamp is invalid") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidEventError("timestamp must carry a time zone")
    return parsed.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise InvalidEventError("duplicate key")
        result[key] = value
    return result


def _reject_constant(_: str) -> object:
    raise InvalidEventError("non-standard number")
