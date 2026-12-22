"""Freshservice ITSM tickets behind the agent's TicketPort.

The agent sees a projection of the ticket: no email addresses beyond what the conversation
itself contains, secret-like text redacted, every field bounded. Writes are limited to a
private note and a status from the deployment's allowlist.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections.abc import Mapping, Sequence

from runbook_agent.runtime.freshservice import FreshResponse, FreshTransport
from runbook_agent.security import contains_sensitive_material

MAX_TEXT = 20_000
MAX_CONVERSATIONS = 50
MAX_NOTE = 20_000
_ID = re.compile(r"[1-9][0-9]{0,11}")
_STATUS_NAME = re.compile(r"[a-z][a-z_]{0,31}")
_TICKET_FIELDS = (
    "id",
    "subject",
    "description_text",
    "status",
    "priority",
    "type",
    "category",
    "sub_category",
    "item_category",
    "tags",
    "group_id",
    "responder_id",
    "requester_id",
    "created_at",
    "updated_at",
    "custom_fields",
)
_CONVERSATION_FIELDS = ("body_text", "private", "incoming", "user_id", "created_at")


class FreshTicketError(RuntimeError):
    """Controlled failure. Messages never include ticket content."""


class FreshTicketAdapter:
    def __init__(
        self,
        transport: FreshTransport,
        *,
        statuses: Mapping[str, int],
        retry_delays: Sequence[float] = (0.5, 1.0, 2.0),
    ) -> None:
        """*statuses* maps the names a runbook may use to Freshservice status ids."""

        if any(
            not _STATUS_NAME.fullmatch(name) or isinstance(value, bool) or not 2 <= value <= 99
            for name, value in statuses.items()
        ):
            raise ValueError("status allowlist is invalid")
        self._transport = transport
        self._statuses = dict(statuses)
        self._retry_delays = tuple(retry_delays)

    async def read(self, object_id: str) -> Mapping[str, object]:
        _check_id(object_id)
        ticket = _envelope(await self._get(f"/api/v2/tickets/{object_id}"), "ticket")
        if not isinstance(ticket, Mapping):
            raise FreshTicketError("ticket envelope is invalid")
        conversations = _envelope(
            await self._get(
                f"/api/v2/tickets/{object_id}/conversations",
                {"per_page": MAX_CONVERSATIONS},
            ),
            "conversations",
        )
        if not isinstance(conversations, list):
            raise FreshTicketError("conversation envelope is invalid")
        projected = {key: _bounded(ticket.get(key)) for key in _TICKET_FIELDS if key in ticket}
        projected["conversations"] = [
            {key: _bounded(item.get(key)) for key in _CONVERSATION_FIELDS if key in item}
            for item in conversations[:MAX_CONVERSATIONS]
            if isinstance(item, Mapping)
        ]
        return projected

    async def add_private_note(self, object_id: str, body: str) -> None:
        _check_id(object_id)
        if not body.strip() or len(body) > MAX_NOTE or contains_sensitive_material(body):
            raise FreshTicketError("note body is invalid")
        rendered = "<div>" + html.escape(body).replace("\n", "<br>") + "</div>"
        response = await self._transport.request(
            "POST",
            f"/api/v2/tickets/{object_id}/notes",
            json_body={"body": rendered, "private": True},
        )
        if response.status not in {200, 201}:
            raise FreshTicketError("note was not created")

    async def set_status(self, object_id: str, status: str) -> None:
        _check_id(object_id)
        if status not in self._statuses:
            raise FreshTicketError("status is not in the deployment allowlist")
        response = await self._transport.request(
            "PUT", f"/api/v2/tickets/{object_id}", json_body={"status": self._statuses[status]}
        )
        ticket = _envelope(response, "ticket")
        if not isinstance(ticket, Mapping) or ticket.get("status") != self._statuses[status]:
            raise FreshTicketError("status was not persisted")

    async def _get(self, path: str, params: Mapping[str, str | int] | None = None) -> FreshResponse:
        for delay in (*self._retry_delays, None):
            response = await self._transport.request("GET", path, params=params)
            if response.status not in {429, 500, 502, 503, 504} or delay is None:
                return response
            await asyncio.sleep(delay)
        raise FreshTicketError("retry budget exhausted")


def _check_id(object_id: str) -> None:
    if not _ID.fullmatch(object_id):
        raise FreshTicketError("ticket id is invalid")


def _envelope(response: FreshResponse, key: str) -> object:
    if response.status != 200 or not isinstance(response.body, Mapping):
        raise FreshTicketError("Freshservice request failed")
    return response.body.get(key)


def _bounded(value: object, depth: int = 0) -> object:
    if isinstance(value, str):
        return "[REDACTED]" if contains_sensitive_material(value) else value[:MAX_TEXT]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if depth < 2 and isinstance(value, Mapping):
        return {str(key): _bounded(item, depth + 1) for key, item in list(value.items())[:50]}
    if depth < 2 and isinstance(value, list):
        return [_bounded(item, depth + 1) for item in value[:50]]
    return None
