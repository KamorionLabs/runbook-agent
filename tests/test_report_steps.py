import asyncio
from collections.abc import Mapping
from pathlib import Path

from pydantic_ai.messages import (
    ModelMessage,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
)
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.executor import AgentExecutor
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookMode
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.runtime.knowledge import LocalKnowledge

STEPS = ("Read the ticket", "Diagnose")


def test_a_report_with_other_step_texts_is_sent_back_once_to_the_model(tmp_path: Path) -> None:
    runbook = RunbookDefinition(
        name="diagnose",
        version="1",
        capability="ticket.handle",
        trigger_tag="AgentRunbook",
        object_types=(TicketObjectType.ITSM_TICKET,),
        allowed_tools=("ticket.read",),
        limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
        instructions="Diagnose.",
        decision_records=(),
        steps=STEPS,
        mode=RunbookMode.AUTONOMOUS,
    )
    event = AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="1",
        trigger="AgentRunbook",
        occurred_at="2026-12-24T08:00:00Z",
    )
    retries: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        retry = [
            part
            for part in messages[-1].parts
            if isinstance(part, (RetryPromptPart, ToolReturnPart))
        ]
        if retry:
            retries.append(str(retry[0].content))
            steps = list(STEPS)
        else:
            steps = ["1. Read the ticket", "2. Diagnose the issue"]
        report = {
            "summary": "s",
            "steps": [{"step": step, "status": "done", "evidence": "e"} for step in steps],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])

    class Tickets:
        async def read(self, object_id: str) -> Mapping[str, object]:
            return {"id": object_id}

    result = asyncio.run(
        AgentExecutor(
            model_for_alias=lambda alias: FunctionModel(respond),
            knowledge=LocalKnowledge(tmp_path),
            tickets=Tickets(),  # type: ignore[arg-type]
        ).run(runbook=runbook, event=event)
    )

    assert len(retries) == 1
    assert '["Read the ticket", "Diagnose"]' in retries[0]
    assert [step.step for step in result.report.steps] == list(STEPS)  # type: ignore[union-attr]
