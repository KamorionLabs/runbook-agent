import asyncio
import html
import json
from collections.abc import Mapping
from dataclasses import dataclass

import pytest

from runbook_agent.contracts.ticketing import TicketObjectType, TicketReference
from runbook_agent.runtime.freshservice import (
    FreshserviceProvider,
    FreshserviceRuntimeError,
    HttpResponse,
    _is_canonical_result_note,
)


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    params: Mapping[str, str | int] | None
    json_body: Mapping[str, object] | None


class ScriptedTransport:
    def __init__(self, responses: list[HttpResponse]) -> None:
        self._responses = responses
        self.requests: list[RecordedRequest] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> HttpResponse:
        self.requests.append(RecordedRequest(method, path, params, json_body))
        return self._responses.pop(0)


def _ticket(*, tags: list[str] | None = None) -> dict[str, object]:
    return {
        "id": 123,
        "subject": "Estimate AWS cost",
        "status": 2,
        "tags": tags if tags is not None else ["Front-End", "FrontDevopsAuto"],
        "updated_at": "2026-08-06T20:00:00Z",
        "group_id": 156819,
    }


def _provider(transport: ScriptedTransport) -> FreshserviceProvider:
    return FreshserviceProvider(
        transport=transport,
        search_query=(
            "tag:'FrontDevopsAuto' AND (tag:'Front-End' OR tag:'Digital') "
            "AND (status:2 OR status:3 OR status:6 OR status:7 OR status:8)"
        ),
        trigger_tag="FrontDevopsAuto",
        running_tag="FrontDevopsAutoRunning",
        done_tag="FrontDevopsAutoDone",
        error_tag="FrontDevopsAutoError",
        max_pages=2,
        retry_delays=(0.0,),
    )


def test_list_candidates_searches_itsm_tickets_and_revalidates_exact_tag() -> None:
    transport = ScriptedTransport([HttpResponse(200, {}, {"total": 1, "results": [_ticket()]})])

    tickets = asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto"))

    assert len(tickets) == 1
    assert tickets[0].object_type is TicketObjectType.ITSM_TICKET
    assert tickets[0].object_id == "123"
    assert tickets[0].attributes == {"group_id": 156819, "status": 2}
    assert transport.requests[0].path == "/api/v2/search/tickets"
    assert transport.requests[0].params == {
        "query": (
            "\"(tag:'FrontDevopsAuto' OR tag:'FrontDevopsAutoRunning') AND "
            "(tag:'Front-End' OR tag:'Digital') "
            'AND (status:2 OR status:3 OR status:6 OR status:7 OR status:8)"'
        ),
        "page": 1,
    }


def test_list_candidates_rejects_malformed_envelope() -> None:
    transport = ScriptedTransport([HttpResponse(200, {}, {"results": "not-a-list"})])

    with pytest.raises(FreshserviceRuntimeError, match="response envelope"):
        asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto"))


def test_list_candidates_filters_near_match_trigger_tag() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {"total": 1, "results": [_ticket(tags=["FrontDevopsAuto "])]},
            )
        ]
    )

    assert asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto")) == ()


def test_list_candidates_reapplies_front_scope_locally() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {"total": 1, "results": [_ticket(tags=["FrontDevopsAuto"])]},
            )
        ]
    )

    assert asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto")) == ()


def test_list_candidates_recovers_running_ticket_with_persisted_run_id() -> None:
    run_id = "a" * 64
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {
                    "total": 1,
                    "results": [_ticket(tags=["Front-End", "FrontDevopsAutoRunning", run_id])],
                },
            )
        ]
    )

    tickets = asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto"))

    assert len(tickets) == 1
    assert "FrontDevopsAuto" in tickets[0].tags
    assert tickets[0].attributes["claimed_run_id"] == run_id


def test_claim_re_reads_then_replaces_trigger_with_running_tag() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(200, {}, {"ticket": _ticket()}),
            HttpResponse(
                200,
                {},
                {"ticket": _ticket(tags=["Front-End", "FrontDevopsAutoRunning", "a" * 64])},
            ),
        ]
    )
    provider = _provider(transport)
    claimed = asyncio.run(
        provider.claim(
            TicketReference(
                provider="freshservice",
                object_type=TicketObjectType.ITSM_TICKET,
                object_id="123",
                title="Estimate AWS cost",
                tags=("Front-End", "FrontDevopsAuto"),
                updated_at="2026-08-06T20:00:00Z",
                attributes={"group_id": 156819, "status": 2},
            ),
            "a" * 64,
        )
    )

    assert claimed is True
    assert transport.requests[1].json_body == {
        "tags": ["Front-End", "FrontDevopsAutoRunning", "a" * 64]
    }


def test_claim_rejects_ticket_changed_since_listing() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {
                    "ticket": {
                        **_ticket(),
                        "updated_at": "2026-08-06T20:01:00Z",
                    }
                },
            )
        ]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Front-End", "FrontDevopsAuto"),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2},
    )

    assert asyncio.run(_provider(transport).claim(reference, "a" * 64)) is False
    assert len(transport.requests) == 1


def test_publish_result_writes_private_note_then_done_tag() -> None:
    run_id = "a" * 64
    running = {"ticket": _ticket(tags=["Front-End", "FrontDevopsAutoRunning", run_id])}
    body = json.dumps(
        {
            "kind": "runbook-agent-result",
            "version": 1,
            "run_id": run_id,
            "runbook_commit_sha": "b" * 40,
            "output": {
                "summary": "safe",
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    transport = ScriptedTransport(
        [
            HttpResponse(200, {}, running),
            HttpResponse(201, {}, {}),
            HttpResponse(200, {}, running),
            HttpResponse(
                200,
                {},
                {"ticket": _ticket(tags=["Front-End", "FrontDevopsAutoDone"])},
            ),
        ]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Front-End", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    provider = _provider(transport)
    asyncio.run(provider.publish_result(reference, body))
    asyncio.run(provider.mark_done(reference))

    assert transport.requests[1].path == "/api/v2/tickets/123/notes"
    assert transport.requests[1].json_body == {
        "body": f"<pre>{html.escape(body)}</pre>",
        "private": True,
    }
    assert transport.requests[3].json_body == {"tags": ["Front-End", "FrontDevopsAutoDone"]}


def test_result_published_reconciles_private_note_by_run_id() -> None:
    run_id = "a" * 64
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {
                    "conversations": [
                        {
                            "private": True,
                            "body_text": json.dumps(
                                {
                                    "kind": "runbook-agent-result",
                                    "version": 1,
                                    "run_id": run_id,
                                    "runbook_commit_sha": "b" * 40,
                                    "output": {
                                        "summary": "done",
                                        "assumptions": [],
                                        "sources": [],
                                        "mutations": [],
                                    },
                                },
                                separators=(",", ":"),
                                sort_keys=True,
                            ),
                        }
                    ]
                },
            )
        ]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Front-End", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    provider = _provider(transport)
    assert asyncio.run(provider.result_published(reference, run_id)) is True
    assert transport.requests[0].params == {"page": 1, "per_page": 30}


def test_result_published_rejects_noncanonical_run_id_substring() -> None:
    run_id = "a" * 64
    transport = ScriptedTransport(
        [
            HttpResponse(
                200,
                {},
                {"conversations": [{"private": True, "body_text": f"log {run_id}"}]},
            )
        ]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Front-End", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    assert asyncio.run(_provider(transport).result_published(reference, run_id)) is False


def test_result_marker_rejects_pretty_json_and_nan() -> None:
    run_id = "a" * 64
    document = {
        "kind": "runbook-agent-result",
        "version": 1,
        "run_id": run_id,
        "runbook_commit_sha": "b" * 40,
        "output": {
            "summary": "done",
            "assumptions": [],
            "sources": [],
            "mutations": [],
        },
    }
    canonical = json.dumps(document, ensure_ascii=True, separators=(",", ":"), sort_keys=True)

    assert _is_canonical_result_note(canonical, run_id) is True
    assert _is_canonical_result_note(json.dumps(document, indent=2), run_id) is False
    assert _is_canonical_result_note(canonical.replace('"done"', "NaN"), run_id) is False


def test_result_published_fails_closed_when_pagination_bound_is_saturated() -> None:
    run_id = "a" * 64
    page = {
        "conversations": [
            {"private": True, "body_text": f"unrelated-{index}"} for index in range(30)
        ]
    }
    transport = ScriptedTransport([HttpResponse(200, {}, page) for _ in range(10)])
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="42",
        title="Ticket",
        tags=("Digital", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T18:00:00Z",
        attributes={"status": 2, "claimed_run_id": run_id},
    )

    with pytest.raises(FreshserviceRuntimeError, match="pagination limit"):
        asyncio.run(_provider(transport).result_published(reference, run_id))


def test_result_published_finds_canonical_note_on_second_page() -> None:
    run_id = "a" * 64
    filler = [{"private": True, "body_text": "unrelated"} for _ in range(30)]
    canonical = json.dumps(
        {
            "kind": "runbook-agent-result",
            "version": 1,
            "run_id": run_id,
            "runbook_commit_sha": "b" * 40,
            "output": {
                "summary": "done",
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    transport = ScriptedTransport(
        [
            HttpResponse(200, {}, {"conversations": filler}),
            HttpResponse(200, {}, {"conversations": [{"private": True, "body_text": canonical}]}),
        ]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Front-End", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    assert asyncio.run(_provider(transport).result_published(reference, run_id)) is True
    assert [request.params for request in transport.requests] == [
        {"page": 1, "per_page": 30},
        {"page": 2, "per_page": 30},
    ]


def test_retry_after_429_is_bounded() -> None:
    transport = ScriptedTransport(
        [
            HttpResponse(429, {"Retry-After": "0"}, {}),
            HttpResponse(200, {}, {"total": 0, "results": []}),
        ]
    )

    assert asyncio.run(_provider(transport).list_candidates("FrontDevopsAuto")) == ()
    assert len(transport.requests) == 2


def test_private_note_post_is_never_retried_after_ambiguous_5xx() -> None:
    run_id = "a" * 64
    body = json.dumps(
        {
            "kind": "runbook-agent-result",
            "version": 1,
            "run_id": run_id,
            "runbook_commit_sha": "b" * 40,
            "output": {
                "summary": "done",
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    running = {"ticket": _ticket(tags=["Digital", "FrontDevopsAutoRunning", run_id])}
    transport = ScriptedTransport(
        [HttpResponse(200, {}, running), HttpResponse(500, {}, {}), HttpResponse(201, {}, {})]
    )
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Digital", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    with pytest.raises(FreshserviceRuntimeError, match="request failed"):
        asyncio.run(_provider(transport).publish_result(reference, body))

    assert len(transport.requests) == 2


def test_publish_result_revalidates_current_ticket_scope_before_post() -> None:
    run_id = "a" * 64
    invalid = _ticket(tags=["FrontDevopsAutoRunning", run_id])
    invalid["status"] = 99
    transport = ScriptedTransport([HttpResponse(200, {}, {"ticket": invalid})])
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Digital", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )
    body = json.dumps(
        {
            "kind": "runbook-agent-result",
            "version": 1,
            "run_id": run_id,
            "runbook_commit_sha": "b" * 40,
            "output": {
                "summary": "done",
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )

    with pytest.raises(FreshserviceRuntimeError, match="publication state"):
        asyncio.run(_provider(transport).publish_result(reference, body))
    assert len(transport.requests) == 1


def test_mark_error_does_not_publish_note_for_terminal_ticket() -> None:
    terminal = {"ticket": _ticket(tags=["Digital", "FrontDevopsAutoDone"])}
    transport = ScriptedTransport([HttpResponse(200, {}, terminal)])
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Digital", "FrontDevopsAutoRunning", "a" * 64),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": "a" * 64},
    )

    with pytest.raises(FreshserviceRuntimeError, match="error transition"):
        asyncio.run(_provider(transport).mark_error(reference))
    assert len(transport.requests) == 1


def test_terminal_transition_rejects_mixed_terminal_response() -> None:
    run_id = "a" * 64
    running = {"ticket": _ticket(tags=["Digital", "FrontDevopsAutoRunning", run_id])}
    mixed = {"ticket": _ticket(tags=["Digital", "FrontDevopsAutoDone", "FrontDevopsAutoError"])}
    transport = ScriptedTransport([HttpResponse(200, {}, running), HttpResponse(200, {}, mixed)])
    reference = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="123",
        title="Estimate AWS cost",
        tags=("Digital", "FrontDevopsAutoRunning", run_id),
        updated_at="2026-08-06T20:00:00Z",
        attributes={"group_id": 156819, "status": 2, "claimed_run_id": run_id},
    )

    with pytest.raises(FreshserviceRuntimeError, match="not persisted"):
        asyncio.run(_provider(transport).mark_done(reference))
    assert len(transport.requests) == 2
