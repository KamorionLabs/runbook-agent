import asyncio
import dataclasses
from collections.abc import Mapping

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.executor import AgentExecutor, ExecutionRefusedError, Outcome
from runbook_agent.agent.guard import ToolRefusedError
from runbook_agent.agent.ports import ReviewVote
from runbook_agent.agent.prompt import build_instructions
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookMode
from runbook_agent.contracts.ticketing import TicketObjectType

STEPS = ("Read the ticket", "Post the proposed answer as a private note")
RUNBOOK = RunbookDefinition(
    name="handle-access-request",
    version="1",
    capability="ticket.handle",
    trigger_tag="AgentRunbook",
    object_types=(TicketObjectType.ITSM_TICKET,),
    allowed_tools=("knowledge.read", "ticket.note.private", "ticket.read"),
    limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
    instructions="Read the ticket, then answer it in a private note.",
    decision_records=("decisions/ADR-001 Access.md",),
    steps=STEPS,
)
EVENT = AgentEvent(
    source=EventSource.FRESHSERVICE,
    object_type=TicketObjectType.ITSM_TICKET,
    object_id="12345",
    trigger="AgentRunbook",
    occurred_at="2026-12-19T08:00:00Z",
)


class FakeTickets:
    def __init__(self) -> None:
        self.notes: list[tuple[str, str]] = []

    async def read(self, object_id: str) -> Mapping[str, object]:
        return {"id": object_id, "subject": "Access to the tooling cluster"}

    async def add_private_note(self, object_id: str, body: str) -> None:
        self.notes.append((object_id, body))

    async def set_status(self, object_id: str, status: str) -> None:
        raise AssertionError("not declared by the runbook")


class FakeKnowledge:
    async def read(self, path: str) -> str:
        return f"Content of {path}"


def report(steps: tuple[str, ...] = STEPS) -> dict[str, object]:
    return {
        "summary": "Answered.",
        "steps": [{"step": step, "status": "done", "evidence": "ok"} for step in steps],
    }


def scripted(*turns: list[ToolCallPart] | str) -> FunctionModel:
    """Each turn is a list of tool calls, or 'report' to end with the output tool."""

    remaining = list(turns)
    seen_tools: list[list[str]] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        seen_tools.append(sorted(tool.name for tool in info.function_tools))
        turn = remaining.pop(0)
        if turn == "report":
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report())])
        assert isinstance(turn, list)
        return ModelResponse(parts=turn)

    model = FunctionModel(respond)
    model.seen_tools = seen_tools  # type: ignore[attr-defined]
    return model


def executor(model: FunctionModel, tickets: FakeTickets) -> AgentExecutor:
    return AgentExecutor(
        model_for_alias=lambda alias: model, knowledge=FakeKnowledge(), tickets=tickets
    )


def test_proposal_mode_stops_on_writes_until_a_human_decides() -> None:
    tickets = FakeTickets()
    model = scripted(
        [ToolCallPart("ticket_read", {}, tool_call_id="c1")],
        [ToolCallPart("ticket_note_private", {"body": "Granted read-only."}, tool_call_id="c2")],
        "report",
    )
    agent = executor(model, tickets)

    first = asyncio.run(agent.run(runbook=RUNBOOK, event=EVENT))

    assert first.outcome is Outcome.AWAITING_APPROVAL
    assert [(write.call_id, write.tool) for write in first.pending_writes] == [
        ("c2", "ticket_note_private")
    ]
    assert tickets.notes == []
    assert [record.tool for record in first.tool_calls] == ["ticket.read"]
    assert model.seen_tools[0] == ["knowledge_read", "ticket_note_private", "ticket_read"]  # type: ignore[attr-defined]

    second = asyncio.run(
        agent.resume(runbook=RUNBOOK, event=EVENT, history=first.history, decisions={"c2": True})
    )

    assert second.outcome is Outcome.COMPLETED
    assert tickets.notes == [("12345", "Granted read-only.")]


def test_refused_write_is_never_executed() -> None:
    tickets = FakeTickets()
    model = scripted(
        [ToolCallPart("ticket_note_private", {"body": "Granted."}, tool_call_id="c1")],
        "report",
    )
    agent = executor(model, tickets)
    first = asyncio.run(agent.run(runbook=RUNBOOK, event=EVENT))

    second = asyncio.run(
        agent.resume(runbook=RUNBOOK, event=EVENT, history=first.history, decisions={"c1": False})
    )

    assert tickets.notes == []
    denied = [
        part
        for message in second_messages(second.history)
        for part in getattr(message, "parts", [])
        if isinstance(part, ToolReturnPart) and part.tool_call_id == "c1"
    ]
    assert denied and "refused" in str(denied[0].content)


def second_messages(history: bytes) -> list[ModelMessage]:
    from pydantic_ai.messages import ModelMessagesTypeAdapter

    return ModelMessagesTypeAdapter.validate_json(history)


def test_autonomous_mode_writes_directly_but_refuses_secret_like_content() -> None:
    runbook = dataclasses.replace(RUNBOOK, mode=RunbookMode.AUTONOMOUS)
    tickets = FakeTickets()
    secret = "AKIA" + "ABCDEFGHIJKLMNOP"
    model = scripted(
        [ToolCallPart("ticket_note_private", {"body": f"key {secret}"}, tool_call_id="c1")],
        "report",
    )

    with pytest.raises(ToolRefusedError):
        asyncio.run(executor(model, tickets).run(runbook=runbook, event=EVENT))
    assert tickets.notes == []


def test_report_must_list_every_step_in_order() -> None:
    tickets = FakeTickets()

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(
            parts=[ToolCallPart(info.output_tools[0].name, report(steps=STEPS[:1]))]
        )

    with pytest.raises(ExecutionRefusedError):
        asyncio.run(executor(FunctionModel(respond), tickets).run(runbook=RUNBOOK, event=EVENT))


def test_event_must_match_the_runbook() -> None:
    tickets = FakeTickets()
    pull_request = dataclasses.replace(
        EVENT,
        source=EventSource.AZURE_DEVOPS,
        object_type=TicketObjectType.PULL_REQUEST,
        object_id="a/b/1",
    )
    for event in (dataclasses.replace(EVENT, trigger="Other"), pull_request):
        with pytest.raises(ExecutionRefusedError):
            asyncio.run(executor(scripted("report"), tickets).run(runbook=RUNBOOK, event=event))


def test_single_call_capability_is_refused() -> None:
    runbook = dataclasses.replace(
        RUNBOOK, capability="cloud.cost.estimate", allowed_tools=("aws.cost.read",)
    )
    with pytest.raises(ExecutionRefusedError):
        asyncio.run(executor(scripted("report"), FakeTickets()).run(runbook=runbook, event=EVENT))


def test_instructions_do_not_depend_on_the_event() -> None:
    records = (("decisions/ADR-001 Access.md", "Content"),)
    first = build_instructions(RUNBOOK, records)

    assert first == build_instructions(RUNBOOK, records)
    assert "12345" not in first
    assert "1. Read the ticket" in first


def test_review_votes_are_provider_neutral() -> None:
    assert {vote.value for vote in ReviewVote} == {"approve", "wait_for_author", "no_vote"}
