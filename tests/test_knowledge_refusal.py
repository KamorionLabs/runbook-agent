import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.executor import AgentExecutor
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookMode
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.runtime.knowledge import LocalKnowledge


def test_a_refused_knowledge_read_is_returned_to_the_model(tmp_path: Path) -> None:
    runbook = RunbookDefinition(
        name="diagnose",
        version="1",
        capability="ticket.handle",
        trigger_tag="AgentRunbook",
        object_types=(TicketObjectType.ITSM_TICKET,),
        allowed_tools=("knowledge.read", "ticket.read"),
        limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
        instructions="Diagnose.",
        decision_records=(),
        steps=("Diagnose",),
        mode=RunbookMode.AUTONOMOUS,
    )
    event = AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="1",
        trigger="AgentRunbook",
        occurred_at="2026-12-24T08:00:00Z",
    )
    seen: dict[str, Any] = {}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not seen:
            seen["called"] = True
            return ModelResponse(
                parts=[ToolCallPart("knowledge_read", {"path": "decisions/missing.md"})]
            )
        seen["return"] = messages[-1].parts[0].content  # type: ignore[union-attr]
        report = {
            "summary": "s",
            "steps": [{"step": "Diagnose", "status": "done", "evidence": "e"}],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])

    class Tickets:
        async def read(self, object_id: str) -> Mapping[str, object]:
            return {"id": object_id}

    asyncio.run(
        AgentExecutor(
            model_for_alias=lambda alias: FunctionModel(respond),
            knowledge=LocalKnowledge(tmp_path),
            tickets=Tickets(),  # type: ignore[arg-type]
        ).run(runbook=runbook, event=event)
    )

    assert seen["return"] == "Refused: knowledge file does not exist"


def test_an_adapter_failure_keeps_its_safe_message_in_the_reason(tmp_path: Path) -> None:
    import pytest

    from runbook_agent.agent.executor import AgentRunFailedError
    from runbook_agent.runtime.azure_devops import AzureDevOpsError

    runbook = RunbookDefinition(
        name="diagnose",
        version="1",
        capability="ticket.handle",
        trigger_tag="AgentRunbook",
        object_types=(TicketObjectType.ITSM_TICKET,),
        allowed_tools=("knowledge.read", "ticket.read"),
        limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
        instructions="Diagnose.",
        decision_records=(),
        steps=("Diagnose",),
        mode=RunbookMode.AUTONOMOUS,
    )
    event = AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="1",
        trigger="AgentRunbook",
        occurred_at="2026-12-24T08:00:00Z",
    )

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        return ModelResponse(parts=[ToolCallPart("ticket_read", {})])

    calls = {"n": 0}

    class Tickets:
        async def read(self, object_id: str) -> Mapping[str, object]:
            calls["n"] += 1
            if calls["n"] > 1:
                raise AzureDevOpsError("comment was not created (HTTP 403)")
            return {"id": object_id}

    with pytest.raises(AgentRunFailedError) as failure:
        asyncio.run(
            AgentExecutor(
                model_for_alias=lambda alias: FunctionModel(respond),
                knowledge=LocalKnowledge(tmp_path),
                tickets=Tickets(),  # type: ignore[arg-type]
            ).run(runbook=runbook, event=event)
        )

    assert str(failure.value) == (
        "agent run failed: AzureDevOpsError: comment was not created (HTTP 403)"
    )
