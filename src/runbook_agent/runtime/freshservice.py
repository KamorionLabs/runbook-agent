"""Freshservice ITSM adapter with source-owned claim and terminal tags."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from runbook_agent.application.run_once import (
    InvalidModelOutputError,
    _validated_model_output,
)
from runbook_agent.contracts.ticketing import TicketObjectType, TicketReference


@dataclass(frozen=True, slots=True)
class FreshResponse:
    status: int
    headers: Mapping[str, str]
    body: object


HttpResponse = FreshResponse


class FreshTransport(Protocol):
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> FreshResponse: ...


class FreshserviceRuntimeError(RuntimeError):
    """Controlled Freshservice adapter failure."""


FreshserviceError = FreshserviceRuntimeError


class FreshserviceProvider:
    """Poll and claim ITSM tickets selected by an exact Freshservice query."""

    def __init__(
        self,
        *,
        transport: FreshTransport,
        search_query: str,
        trigger_tag: str,
        running_tag: str,
        done_tag: str,
        error_tag: str,
        max_pages: int = 5,
        retry_delays: Sequence[float] = (0.5, 1.0, 2.0),
    ) -> None:
        if (
            not search_query.strip()
            or len(search_query) > 512
            or any(ord(character) < 32 for character in search_query)
        ):
            raise ValueError("Freshservice search query is invalid")
        tags = (trigger_tag, running_tag, done_tag, error_tag)
        if len(set(tags)) != 4 or any(not tag or len(tag) > 64 for tag in tags):
            raise ValueError("Freshservice state tags are invalid")
        if isinstance(max_pages, bool) or not 1 <= max_pages <= 20:
            raise ValueError("Freshservice max_pages is invalid")
        if not retry_delays or any(delay < 0 or delay > 5 for delay in retry_delays):
            raise ValueError("Freshservice retry delays are invalid")

        self._transport = transport
        self._search_query = search_query
        self._trigger_tag = trigger_tag
        self._running_tag = running_tag
        self._done_tag = done_tag
        self._error_tag = error_tag
        self._max_pages = max_pages
        self._retry_delays = tuple(retry_delays)
        trigger_clause = f"tag:'{trigger_tag}'"
        if search_query.count(trigger_clause) != 1:
            raise ValueError("Freshservice search query trigger is invalid")
        self._poll_query = search_query.replace(
            trigger_clause,
            f"({trigger_clause} OR tag:'{running_tag}')",
            1,
        )

    async def list_candidates(self, trigger_tag: str) -> tuple[TicketReference, ...]:
        if trigger_tag != self._trigger_tag:
            return ()

        tickets: list[TicketReference] = []
        raw_seen = 0
        for page in range(1, self._max_pages + 1):
            response = await self._request(
                "GET",
                "/api/v2/search/tickets",
                params={"query": f'"{self._poll_query}"', "page": page},
            )
            body = _response_mapping(response, {200})
            results = body.get("results")
            total = body.get("total")
            if (
                not isinstance(results, list)
                or isinstance(total, bool)
                or not isinstance(total, int)
                or total < 0
            ):
                raise FreshserviceRuntimeError("Freshservice response envelope is invalid")

            for raw_ticket in results:
                ticket = _ticket_reference(raw_ticket)
                if self._eligible(ticket):
                    if self._running_tag in ticket.tags and self._trigger_tag not in ticket.tags:
                        ticket = TicketReference(
                            provider=ticket.provider,
                            object_type=ticket.object_type,
                            object_id=ticket.object_id,
                            title=ticket.title,
                            tags=(*ticket.tags, self._trigger_tag),
                            updated_at=ticket.updated_at,
                            attributes=ticket.attributes,
                        )
                    tickets.append(ticket)
            raw_seen += len(results)
            if not results or raw_seen >= total:
                break
        return tuple(tickets)

    async def claim(self, ticket: TicketReference, run_id: str) -> bool:
        if re.fullmatch(r"[0-9a-f]{64}", run_id) is None:
            return False
        if not self._mutation_identity_valid(ticket) or any(
            tag in ticket.tags for tag in (self._done_tag, self._error_tag)
        ):
            return False
        if self._running_tag in ticket.tags:
            if ticket.attributes.get("claimed_run_id") != run_id:
                return False
        elif self._trigger_tag not in ticket.tags:
            return False
        current = await self._get_ticket(ticket.object_id)
        if current.object_id != ticket.object_id:
            return False
        if current.updated_at != ticket.updated_at:
            return False
        if (
            self._mutation_identity_valid(current)
            and self._running_tag in current.tags
            and current.attributes.get("claimed_run_id") == run_id
            and not any(tag in current.tags for tag in (self._done_tag, self._error_tag))
        ):
            return True
        if not self._eligible(current) or any(
            tag in current.tags for tag in (self._running_tag, self._done_tag, self._error_tag)
        ):
            return False

        tags = [tag for tag in current.tags if tag != self._trigger_tag]
        tags.append(self._running_tag)
        tags.append(run_id)
        response = await self._request(
            "PUT",
            f"/api/v2/tickets/{ticket.object_id}",
            json_body={"tags": _dedupe(tags)},
        )
        updated = _ticket_reference(_ticket_envelope(response, {200}))
        return (
            self._eligible(updated)
            and self._running_tag in updated.tags
            and self._trigger_tag not in updated.tags
            and updated.attributes.get("claimed_run_id") == run_id
        )

    def _eligible(self, ticket: TicketReference) -> bool:
        return (
            self._mutation_identity_valid(ticket)
            and not any(tag in ticket.tags for tag in (self._done_tag, self._error_tag))
            and (
                self._trigger_tag in ticket.tags
                or (
                    self._running_tag in ticket.tags
                    and isinstance(ticket.attributes.get("claimed_run_id"), str)
                )
            )
            and any(tag in {"Front-End", "Digital"} for tag in ticket.tags)
            and ticket.attributes.get("status") in {2, 3, 6, 7, 8}
        )

    @staticmethod
    def _mutation_identity_valid(ticket: TicketReference) -> bool:
        return (
            type(ticket) is TicketReference
            and ticket.provider == "freshservice"
            and ticket.object_type is TicketObjectType.ITSM_TICKET
            and ticket.object_id.isdigit()
            and any(tag in {"Front-End", "Digital"} for tag in ticket.tags)
            and ticket.attributes.get("status") in {2, 3, 6, 7, 8}
        )

    async def publish_result(self, ticket: TicketReference, body: str) -> None:
        if (
            not self._mutation_identity_valid(ticket)
            or not isinstance(body, str)
            or not body
            or len(body) > 15_000
        ):
            raise FreshserviceRuntimeError("Freshservice publication is invalid")
        try:
            run_id = json.loads(body)["run_id"]
        except (TypeError, ValueError, KeyError, json.JSONDecodeError) as exc:
            raise FreshserviceRuntimeError("Freshservice publication is invalid") from exc
        if not isinstance(run_id, str) or not _is_canonical_result_note(body, run_id):
            raise FreshserviceRuntimeError("Freshservice publication is invalid")
        current = await self._get_ticket(ticket.object_id)
        if (
            not self._mutation_identity_valid(current)
            or current.object_id != ticket.object_id
            or self._running_tag not in current.tags
            or current.attributes.get("claimed_run_id") != run_id
            or any(tag in current.tags for tag in (self._done_tag, self._error_tag))
        ):
            raise FreshserviceRuntimeError("Freshservice publication state is invalid")
        await self._private_note(
            ticket.object_id,
            f"<pre>{html.escape(body)}</pre>",
        )

    async def result_published(self, ticket: TicketReference, run_id: str) -> bool:
        if (
            not self._mutation_identity_valid(ticket)
            or any(tag in ticket.tags for tag in (self._done_tag, self._error_tag))
            or re.fullmatch(r"[0-9a-f]{64}", run_id) is None
        ):
            raise FreshserviceRuntimeError("run identifier is invalid")
        for page in range(1, 11):
            response = await self._request(
                "GET",
                f"/api/v2/tickets/{ticket.object_id}/conversations",
                params={"page": page, "per_page": 30},
            )
            body = _response_mapping(response, {200})
            conversations = body.get("conversations")
            if not isinstance(conversations, list) or len(conversations) > 30:
                raise FreshserviceRuntimeError("Freshservice conversations are invalid")
            for conversation in conversations:
                if not isinstance(conversation, Mapping):
                    raise FreshserviceRuntimeError("Freshservice conversation is invalid")
                text = conversation.get("body_text")
                private = conversation.get("private")
                if not isinstance(private, bool) or not isinstance(text, str) or len(text) > 20_000:
                    raise FreshserviceRuntimeError("Freshservice conversation is invalid")
                if private and _is_canonical_result_note(text, run_id):
                    return True
            if len(conversations) < 30:
                return False
        raise FreshserviceRuntimeError("Freshservice conversation pagination limit reached")

    async def mark_done(self, ticket: TicketReference) -> None:
        if not self._mutation_identity_valid(ticket):
            raise FreshserviceRuntimeError("Freshservice ticket identity is invalid")
        await self._set_terminal_tag(ticket.object_id, self._done_tag)

    async def mark_error(self, ticket: TicketReference) -> None:
        if not self._mutation_identity_valid(ticket):
            raise FreshserviceRuntimeError("Freshservice ticket identity is invalid")
        current = await self._get_ticket(ticket.object_id)
        if (
            not self._mutation_identity_valid(current)
            or current.object_id != ticket.object_id
            or self._running_tag not in current.tags
            or any(tag in current.tags for tag in (self._done_tag, self._error_tag))
        ):
            raise FreshserviceRuntimeError("Freshservice error transition is invalid")
        await self._private_note(
            ticket.object_id,
            "Runbook agent failed. See the redacted audit record for diagnostics.",
        )
        await self._set_terminal_tag(ticket.object_id, self._error_tag)

    async def _get_ticket(self, object_id: str) -> TicketReference:
        response = await self._request("GET", f"/api/v2/tickets/{object_id}")
        return _ticket_reference(_ticket_envelope(response, {200}))

    async def _private_note(self, object_id: str, body: str) -> None:
        if len(body) > 20_000:
            raise FreshserviceRuntimeError("Freshservice note is too large")
        response = await self._request(
            "POST",
            f"/api/v2/tickets/{object_id}/notes",
            json_body={"body": body, "private": True},
        )
        _response_mapping(response, {200, 201})

    async def _set_terminal_tag(self, object_id: str, terminal_tag: str) -> None:
        current = await self._get_ticket(object_id)
        other_terminal = self._error_tag if terminal_tag == self._done_tag else self._done_tag
        if terminal_tag in current.tags and other_terminal not in current.tags:
            return
        if (
            not self._mutation_identity_valid(current)
            or other_terminal in current.tags
            or self._running_tag not in current.tags
        ):
            raise FreshserviceRuntimeError("Freshservice terminal transition is invalid")
        state_tags = {
            self._trigger_tag,
            self._running_tag,
            self._done_tag,
            self._error_tag,
        }
        tags = [tag for tag in current.tags if tag not in state_tags]
        tags = [tag for tag in tags if re.fullmatch(r"[0-9a-f]{64}", tag) is None]
        tags.append(terminal_tag)
        response = await self._request(
            "PUT",
            f"/api/v2/tickets/{object_id}",
            json_body={"tags": _dedupe(tags)},
        )
        updated = _ticket_reference(_ticket_envelope(response, {200}))
        if (
            not self._mutation_identity_valid(updated)
            or updated.object_id != object_id
            or terminal_tag not in updated.tags
            or other_terminal in updated.tags
            or self._running_tag in updated.tags
            or self._trigger_tag in updated.tags
            or any(re.fullmatch(r"[0-9a-f]{64}", tag) for tag in updated.tags)
        ):
            raise FreshserviceRuntimeError("Freshservice terminal state was not persisted")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> FreshResponse:
        attempts = len(self._retry_delays) + 1
        for attempt in range(attempts):
            response = await self._transport.request(
                method,
                path,
                params=params,
                json_body=json_body,
            )
            if method != "GET" or response.status not in {429, 500, 502, 503, 504}:
                return response
            if attempt == attempts - 1:
                break
            delay = self._retry_delays[attempt]
            retry_after = response.headers.get("Retry-After")
            if retry_after is not None:
                with contextlib.suppress(ValueError):
                    delay = min(float(retry_after), 5.0)
            await asyncio.sleep(delay)
        raise FreshserviceRuntimeError("Freshservice request retry budget exhausted")


def _response_mapping(response: FreshResponse, expected_statuses: set[int]) -> Mapping[str, object]:
    if response.status not in expected_statuses:
        raise FreshserviceRuntimeError("Freshservice request failed")
    if not isinstance(response.body, Mapping):
        raise FreshserviceRuntimeError("Freshservice response envelope is invalid")
    return response.body


def _is_canonical_result_note(text: str, run_id: str) -> bool:
    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def reject_constant(value: str) -> object:
        raise ValueError(f"non-standard JSON constant: {value}")

    try:
        document = json.loads(
            text,
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (TypeError, ValueError):
        return False
    valid_envelope = (
        isinstance(document, dict)
        and set(document) == {"kind", "version", "run_id", "runbook_commit_sha", "output"}
        and document["kind"] == "runbook-agent-result"
        and type(document["version"]) is int
        and document["version"] == 1
        and document["run_id"] == run_id
        and isinstance(document["runbook_commit_sha"], str)
        and re.fullmatch(r"[0-9a-f]{40}", document["runbook_commit_sha"]) is not None
        and isinstance(document["output"], dict)
    )
    if not valid_envelope:
        return False
    try:
        _validated_model_output(document["output"])
    except InvalidModelOutputError:
        return False
    canonical = json.dumps(
        document,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return text == canonical


def _ticket_envelope(response: FreshResponse, expected_statuses: set[int]) -> Mapping[str, object]:
    body = _response_mapping(response, expected_statuses)
    ticket = body.get("ticket")
    if not isinstance(ticket, Mapping):
        raise FreshserviceRuntimeError("Freshservice ticket envelope is invalid")
    return ticket


def _ticket_reference(raw_ticket: object) -> TicketReference:
    if not isinstance(raw_ticket, Mapping):
        raise FreshserviceRuntimeError("Freshservice ticket is invalid")
    object_id = raw_ticket.get("id")
    subject = raw_ticket.get("subject")
    status = raw_ticket.get("status")
    tags = raw_ticket.get("tags")
    updated_at = raw_ticket.get("updated_at")
    group_id = raw_ticket.get("group_id")
    run_ids = (
        [tag for tag in tags if isinstance(tag, str) and re.fullmatch(r"[0-9a-f]{64}", tag)]
        if isinstance(tags, list)
        else []
    )
    if (
        isinstance(object_id, bool)
        or not isinstance(object_id, (int, str))
        or not str(object_id).isdigit()
        or not isinstance(subject, str)
        or not subject.strip()
        or len(subject) > 500
        or isinstance(status, bool)
        or not isinstance(status, int)
        or not isinstance(tags, list)
        or len(tags) > 100
        or not all(isinstance(tag, str) and 0 < len(tag) <= 64 for tag in tags)
        or not isinstance(updated_at, str)
        or not _valid_timestamp(updated_at)
        or len(run_ids) > 1
        or (group_id is not None and (isinstance(group_id, bool) or not isinstance(group_id, int)))
    ):
        raise FreshserviceRuntimeError("Freshservice ticket is invalid")

    return TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id=str(object_id),
        title=subject,
        tags=tuple(_dedupe(tags)),
        updated_at=updated_at,
        attributes={
            "group_id": group_id,
            "status": status,
            **({"claimed_run_id": run_ids[0]} if run_ids else {}),
        },
    )


def _valid_timestamp(value: str) -> bool:
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _dedupe(tags: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(tags))
