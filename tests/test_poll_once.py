import asyncio
import json
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from runbook_agent.adapters.llm.deterministic import DeterministicModelGateway
from runbook_agent.application.poll_once import PollOnceRunner
from runbook_agent.application.run_once import RunOnceProcessor
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookSnapshot
from runbook_agent.contracts.ticketing import TicketObjectType, TicketReference
from runbook_agent.runtime.storage import ClaimRecord, ClaimState


class Tickets:
    def __init__(self, item: TicketReference) -> None:
        self.item = item
        self.published = 0
        self.done = 0
        self.errors = 0
        self.already_published = False

    async def list_candidates(self, trigger_tag: str) -> Sequence[TicketReference]:
        return () if self.done else (self.item,)

    async def claim(self, ticket: TicketReference, run_id: str) -> bool:
        return True

    async def result_published(self, ticket: TicketReference, run_id: str) -> bool:
        return self.already_published

    async def publish_result(self, ticket: TicketReference, body: str) -> None:
        assert json.loads(body)["runbook_commit_sha"] == "a" * 40
        self.published += 1

    async def mark_done(self, ticket: TicketReference) -> None:
        self.done += 1

    async def mark_error(self, ticket: TicketReference) -> None:
        self.errors += 1


class Claims:
    def __init__(self) -> None:
        self.ids: set[str] = set()
        self.transitions: list[tuple[str, ClaimState]] = []
        self.states: dict[str, ClaimState] = {}
        self.metadata: dict[str, Mapping[str, object]] = {}

    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool:
        if run_id in self.ids:
            return False
        self.ids.add(run_id)
        self.states[run_id] = ClaimState.CLAIMED
        self.metadata[run_id] = metadata
        return True

    def transition(self, run_id: str, state: ClaimState, metadata: Mapping[str, object]) -> None:
        self.transitions.append((run_id, state))
        self.states[run_id] = state

    def load(self, run_id: str) -> ClaimRecord:
        return ClaimRecord(
            run_id=run_id,
            state=self.states.get(run_id, ClaimState.CLAIMED),
            metadata=self.metadata[run_id],
            etag='"test"',
        )


class Audits:
    def __init__(self) -> None:
        self.records: list[Mapping[str, object]] = []

    def write(
        self, run_id: str, record: Mapping[str, object], *, now: datetime | None = None
    ) -> str:
        self.records.append(record)
        return f"runs/{run_id}.json.gz"


def fixture() -> tuple[TicketReference, RunbookSnapshot]:
    ticket = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="42",
        title="Cost report",
        tags=("FrontDevopsAuto", "Front-End"),
        updated_at="2026-08-06T10:00:00Z",
        attributes={"status": 2},
    )
    runbook = RunbookDefinition(
        name="cost",
        version="1",
        capability="cloud.cost.estimate",
        trigger_tag="FrontDevopsAuto",
        object_types=(TicketObjectType.ITSM_TICKET,),
        allowed_tools=("aws.cost.read",),
        limits=RunbookLimits(max_cost_usd=2, timeout_seconds=5),
        instructions="Produce a bounded report.",
    )
    return ticket, RunbookSnapshot(
        repository="https://github.com/KamorionLabs/runbooks.git",
        commit_sha="a" * 40,
        runbooks=(runbook,),
    )


def test_poll_once_claims_source_then_storage_and_publishes_once() -> None:
    ticket, snapshot = fixture()
    tickets, claims, audits = Tickets(ticket), Claims(), Audits()
    runner = PollOnceRunner(
        ticketing=tickets,
        claims=claims,
        audits=audits,
        processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
        snapshot=snapshot,
        evidence_reader=lambda item: {"cost": {"amount": "12", "unit": "USD"}},
        deadline_seconds=30,
        clock=lambda: 1.0,
        now=lambda: datetime(2026, 8, 6, tzinfo=UTC),
    )

    first = asyncio.run(runner.run())
    second = asyncio.run(runner.run())

    assert first.succeeded == 1 and second.processed == 0
    assert tickets.published == 1 and tickets.done == 1
    assert len(audits.records) == 1
    assert audits.records[0]["status"] == "succeeded"


def test_poll_once_does_not_mark_error_after_publication() -> None:
    ticket, snapshot = fixture()

    class TerminalFailureTickets(Tickets):
        async def mark_done(self, ticket: TicketReference) -> None:
            raise RuntimeError("terminal update failed")

    tickets = TerminalFailureTickets(ticket)
    audits = Audits()
    summary = asyncio.run(
        PollOnceRunner(
            ticketing=tickets,
            claims=Claims(),
            audits=audits,
            processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
            snapshot=snapshot,
            evidence_reader=lambda item: {},
            deadline_seconds=30,
        ).run()
    )

    assert summary.failed == 1 and summary.succeeded == 0
    assert tickets.published == 1 and tickets.errors == 0
    assert audits.records[-1]["status"] == "published_not_terminal"


def test_poll_once_does_not_mark_error_after_ambiguous_publication() -> None:
    ticket, snapshot = fixture()

    class PublishFailureTickets(Tickets):
        async def publish_result(self, ticket: TicketReference, body: str) -> None:
            raise RuntimeError("ambiguous transport failure")

    tickets = PublishFailureTickets(ticket)
    audits = Audits()
    summary = asyncio.run(
        PollOnceRunner(
            ticketing=tickets,
            claims=Claims(),
            audits=audits,
            processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
            snapshot=snapshot,
            evidence_reader=lambda item: {},
            deadline_seconds=30,
        ).run()
    )

    assert summary.failed == 1
    assert tickets.errors == 0
    assert audits.records[-1]["status"] == "publication_ambiguous"


def test_poll_once_recovers_published_running_ticket_without_duplicate_note() -> None:
    ticket, snapshot = fixture()
    run_id = "b" * 64
    ticket = TicketReference(
        provider=ticket.provider,
        object_type=ticket.object_type,
        object_id=ticket.object_id,
        title=ticket.title,
        tags=("Front-End", "FrontDevopsAutoRunning", "FrontDevopsAuto", run_id),
        updated_at="2026-08-06T18:01:00Z",
        attributes={**ticket.attributes, "claimed_run_id": run_id},
    )
    tickets, claims, audits = Tickets(ticket), Claims(), Audits()
    tickets.already_published = True
    claims.ids.add(run_id)
    claims.states[run_id] = ClaimState.CLAIMED
    claims.metadata[run_id] = {
        "ticket_id": ticket.object_id,
        "runbook_commit_sha": snapshot.commit_sha,
    }

    summary = asyncio.run(
        PollOnceRunner(
            ticketing=tickets,
            claims=claims,
            audits=audits,
            processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
            snapshot=snapshot,
            evidence_reader=lambda item: (_ for _ in ()).throw(AssertionError("no replay")),
            deadline_seconds=30,
        ).run()
    )

    assert summary.succeeded == 1 and summary.failed == 0
    assert tickets.published == 0 and tickets.done == 1
    assert claims.transitions == [(run_id, ClaimState.SUCCEEDED)]


def test_poll_once_recovers_terminal_claim_without_duplicate_note() -> None:
    ticket, snapshot = fixture()
    run_id = "d" * 64
    running = TicketReference(
        provider=ticket.provider,
        object_type=ticket.object_type,
        object_id=ticket.object_id,
        title=ticket.title,
        tags=("Front-End", "FrontDevopsAutoRunning", "FrontDevopsAuto", run_id),
        updated_at="2026-08-06T18:01:00Z",
        attributes={**ticket.attributes, "claimed_run_id": run_id},
    )
    tickets, claims, audits = Tickets(running), Claims(), Audits()
    claims.ids.add(run_id)
    claims.states[run_id] = ClaimState.SUCCEEDED
    claims.metadata[run_id] = {
        "ticket_id": ticket.object_id,
        "runbook_commit_sha": snapshot.commit_sha,
    }

    summary = asyncio.run(
        PollOnceRunner(
            ticketing=tickets,
            claims=claims,
            audits=audits,
            processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
            snapshot=snapshot,
            evidence_reader=lambda item: (_ for _ in ()).throw(AssertionError("must not run")),
            deadline_seconds=30,
        ).run()
    )

    assert summary.succeeded == 1 and summary.failed == 0
    assert tickets.published == 0 and tickets.done == 1
    assert claims.transitions == []
    assert audits.records[-1]["status"] == "recovered_succeeded"


def test_poll_once_stops_at_global_deadline_without_starting_ticket() -> None:
    ticket, snapshot = fixture()
    times = iter((0.0, 31.0, 31.0))
    runner = PollOnceRunner(
        ticketing=Tickets(ticket),
        claims=Claims(),
        audits=Audits(),
        processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
        snapshot=snapshot,
        evidence_reader=lambda item: {},
        deadline_seconds=30,
        clock=lambda: next(times),
    )

    summary = asyncio.run(runner.run())

    assert summary.deadline_reached and summary.processed == 0


def test_uncooperative_sync_reader_does_not_extend_asyncio_run() -> None:
    ticket, snapshot = fixture()

    def blocked_reader(_ticket: TicketReference) -> Mapping[str, object]:
        time.sleep(2)
        return {}

    started = time.monotonic()
    summary = asyncio.run(
        PollOnceRunner(
            ticketing=Tickets(ticket),
            claims=Claims(),
            audits=Audits(),
            processor=RunOnceProcessor(model_gateway=DeterministicModelGateway()),
            snapshot=snapshot,
            evidence_reader=blocked_reader,
            deadline_seconds=1,
            deadline_at=time.monotonic() + 0.1,
        ).run()
    )

    assert summary.failed == 1 and summary.deadline_reached
    assert time.monotonic() - started < 0.5
