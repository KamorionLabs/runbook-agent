import json

import pytest

from runbook_agent.contracts.events import (
    MAX_EVENT_BYTES,
    AgentEvent,
    EventSource,
    InvalidEventError,
    parse_event,
)
from runbook_agent.contracts.ticketing import TicketObjectType

PROJECT = "6ce954b1-ce1f-45d1-b94d-e6bf2464ba2c"
REPOSITORY = "1BDA4517-0D58-4ED2-877A-20DE7A72DC82"


def fresh_event(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "version": "1",
        "source": "freshservice",
        "object_type": "itsm_ticket",
        "object_id": "12345",
        "trigger": "AgentRunbook",
        "actor_id": "2000123456",
        "occurred_at": "2026-12-19T09:00:00+01:00",
    }
    event.update(overrides)
    return event


def ado_event(**overrides: object) -> dict[str, object]:
    event: dict[str, object] = {
        "version": "1",
        "source": "azure_devops",
        "object_type": "pull_request",
        "object_id": f"{PROJECT}/{REPOSITORY}/28251",
        "trigger": "reviewer-added",
        "occurred_at": "2026-12-19T08:00:00Z",
    }
    event.update(overrides)
    return event


def parse(payload: dict[str, object]) -> AgentEvent:
    return parse_event(json.dumps(payload))


def test_freshservice_event_is_parsed_and_timestamp_normalized_to_utc() -> None:
    event = parse(fresh_event())

    assert event == AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="12345",
        trigger="AgentRunbook",
        occurred_at="2026-12-19T08:00:00Z",
        actor_id="2000123456",
    )


def test_azure_devops_pull_request_event_is_parsed_with_lowercase_guids() -> None:
    event = parse_event(json.dumps(ado_event()).encode("utf-8"))

    assert event.source is EventSource.AZURE_DEVOPS
    assert event.object_type is TicketObjectType.PULL_REQUEST
    assert event.object_id == f"{PROJECT}/{REPOSITORY.lower()}/28251"
    assert event.actor_id is None


def test_dedupe_key_is_stable_and_ignores_the_actor() -> None:
    first = parse(fresh_event())
    same_instant_other_offset = parse(
        fresh_event(occurred_at="2026-12-19T08:00:00Z", actor_id="999")
    )
    other_ticket = parse(fresh_event(object_id="12346"))

    assert first.dedupe_key() == same_instant_other_offset.dedupe_key()
    assert len(first.dedupe_key()) == 64
    assert first.dedupe_key() != other_ticket.dedupe_key()


def test_events_caused_by_the_agent_itself_are_recognized() -> None:
    event = parse(fresh_event(actor_id="2000123456"))

    assert event.caused_by(frozenset({"2000123456"}))
    assert not event.caused_by(frozenset({"42"}))
    assert not parse(ado_event()).caused_by(frozenset({"42"}))


@pytest.mark.parametrize(
    "payload",
    [
        fresh_event(extra="x"),
        {key: value for key, value in fresh_event().items() if key != "trigger"},
        fresh_event(version="2"),
        fresh_event(source="jira"),
        fresh_event(object_type="pull_request"),
        ado_event(object_type="itsm_ticket"),
        fresh_event(object_id="0123"),
        fresh_event(object_id="12345 OR 1=1"),
        ado_event(object_id="my-project/my-repo/12"),
        ado_event(object_id=f"{PROJECT}/{REPOSITORY}/0"),
        fresh_event(trigger=""),
        fresh_event(trigger=" AgentRunbook"),
        fresh_event(trigger="Agent\nRunbook"),
        fresh_event(trigger="x" * 65),
        fresh_event(actor_id="not an id"),
        fresh_event(occurred_at="2026-12-19T08:00:00"),
        fresh_event(occurred_at="yesterday"),
        fresh_event(object_id=12345),
        fresh_event(actor_id=None),
    ],
)
def test_invalid_events_are_rejected(payload: dict[str, object]) -> None:
    with pytest.raises(InvalidEventError):
        parse(payload)


@pytest.mark.parametrize(
    "body",
    [
        "",
        "[]",
        "not json",
        '{"version": "1", "version": "1"}',
        '{"version": NaN}',
        b"\xff\xfe",
        " " * (MAX_EVENT_BYTES + 1),
    ],
)
def test_malformed_bodies_are_rejected(body: str | bytes) -> None:
    with pytest.raises(InvalidEventError):
        parse_event(body)


def test_secret_like_material_is_rejected_without_echoing_it() -> None:
    secret = "ghp_" + "a" * 30
    body = json.dumps(fresh_event(trigger=secret))

    with pytest.raises(InvalidEventError) as raised:
        parse_event(body)

    assert secret not in str(raised.value)
