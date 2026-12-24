"""Run one runbook against one event with a bounded agent loop, then check the result."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel, Field
from pydantic_ai import Agent, DeferredToolRequests, DeferredToolResults, ModelRetry, ToolDenied
from pydantic_ai.capabilities import Caching
from pydantic_ai.exceptions import OutputRetriesExceeded
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter
from pydantic_ai.usage import UsageLimits

from runbook_agent.agent.guard import MAX_TOOL_CALLS, ToolCallRecord, ToolGuard, ToolRefusedError
from runbook_agent.agent.ports import (
    AdapterError,
    CloudReadPort,
    KnowledgePort,
    KubernetesReadPort,
    PullRequestPort,
    TicketPort,
)
from runbook_agent.agent.prompt import build_instructions, build_user_prompt
from runbook_agent.agent.tools import build_tools, read_pull_request
from runbook_agent.application.run_once import _validate_runbook_policy
from runbook_agent.capabilities import (
    PULL_REQUEST_REVIEW,
    SINGLE_CALL_CAPABILITIES,
    TICKET_HANDLE,
)
from runbook_agent.contracts.events import AgentEvent
from runbook_agent.contracts.runbooks import RunbookDefinition
from runbook_agent.contracts.ticketing import TicketObjectType

if TYPE_CHECKING:
    from pydantic_ai.models import Model

    from runbook_agent.review_policy import ApprovalScope

MAX_DECISION_RECORD_CHARACTERS = 200_000
MAX_MODEL_REQUESTS = 30
MAX_FAILURE_DETAIL = 200

_OBJECT_TYPES_BY_CAPABILITY = {
    TICKET_HANDLE: frozenset({TicketObjectType.ITSM_TICKET}),
    PULL_REQUEST_REVIEW: frozenset({TicketObjectType.PULL_REQUEST}),
}


class ExecutionRefusedError(RuntimeError):
    """The runbook, the event or the agent's report breaks the contract."""


class AlreadyReviewedError(RuntimeError):
    """Another event already started the review of this pull request at this commit."""


class ReviewLedger(Protocol):
    def first_review(self, object_id: str, revision: str, event_key: str) -> bool:
        """True for the first event that reviews *object_id* at *revision*, and its retries."""
        ...


class AgentRunFailedError(RuntimeError):
    """The run failed for another reason (provider, network, timeout).

    *writes_executed* tells the caller whether a retry could repeat a change.
    """

    def __init__(self, message: str, *, writes_executed: int) -> None:
        super().__init__(message)
        self.writes_executed = writes_executed


class StepStatus(StrEnum):
    DONE = "done"
    IMPOSSIBLE = "impossible"
    STOPPED = "stopped"


class StepResult(BaseModel):
    step: str = Field(max_length=200)
    status: StepStatus
    evidence: str = Field(max_length=2_000)


class AgentReport(BaseModel):
    summary: str = Field(max_length=4_000)
    steps: list[StepResult] = Field(max_length=30)


class Outcome(StrEnum):
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    AWAITING_APPROVAL = "awaiting_approval"


@dataclass(frozen=True, slots=True)
class PendingWrite:
    """A write tool call the model made in proposal mode, waiting for a human decision."""

    call_id: str
    tool: str
    arguments: str


@dataclass(frozen=True, slots=True)
class TokenUsage:
    requests: int
    input_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    output_tokens: int


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    outcome: Outcome
    report: AgentReport | None
    pending_writes: tuple[PendingWrite, ...]
    tool_calls: tuple[ToolCallRecord, ...]
    usage: TokenUsage
    model_alias: str | None
    history: bytes
    """Serialized conversation, needed to resume after approval. It holds object content:
    store it like the object itself, never in logs."""


class AgentExecutor:
    def __init__(
        self,
        *,
        model_for_alias: Callable[[str | None], Model],
        knowledge: KnowledgePort,
        tickets: TicketPort | None = None,
        pull_requests: PullRequestPort | None = None,
        approval_scope: ApprovalScope | None = None,
        agent_ids: frozenset[str] = frozenset(),
        reviews: ReviewLedger | None = None,
        cloud: CloudReadPort | None = None,
        kubernetes: KubernetesReadPort | None = None,
    ) -> None:
        self._cloud = cloud
        self._kubernetes = kubernetes
        self._model_for_alias = model_for_alias
        self._knowledge = knowledge
        self._tickets = tickets
        self._pull_requests = pull_requests
        self._approval_scope = approval_scope
        self._agent_ids = agent_ids
        self._reviews = reviews

    async def run(self, *, runbook: RunbookDefinition, event: AgentEvent) -> ExecutionResult:
        self._check(runbook, event)
        payload = await self._read_object(event)
        if event.object_type is TicketObjectType.PULL_REQUEST and self._reviews is not None:
            revision = str(payload.get("head_commit", ""))
            if not revision or not self._reviews.first_review(
                event.object_id, revision, event.dedupe_key()
            ):
                raise AlreadyReviewedError("pull request already reviewed at this commit")
        prompt = build_user_prompt(
            trigger=event.trigger, object_type=event.object_type.value, payload=payload
        )
        return await self._run_agent(runbook, event, prompt=prompt)

    async def resume(
        self,
        *,
        runbook: RunbookDefinition,
        event: AgentEvent,
        history: bytes,
        decisions: Mapping[str, bool],
    ) -> ExecutionResult:
        """Continue a run stopped for approval. *decisions* maps each call id to approved."""

        self._check(runbook, event)
        messages = ModelMessagesTypeAdapter.validate_json(history)
        results = DeferredToolResults(
            approvals={
                call_id: True if approved else ToolDenied("A human refused this change.")
                for call_id, approved in decisions.items()
            }
        )
        return await self._run_agent(
            runbook, event, prompt=None, messages=messages, deferred=results
        )

    def _check(self, runbook: RunbookDefinition, event: AgentEvent) -> None:
        _validate_runbook_policy(runbook)
        if runbook.capability in SINGLE_CALL_CAPABILITIES:
            raise ExecutionRefusedError("capability is served by the single-call processor")
        if (
            event.object_type not in runbook.object_types
            or event.object_type not in _OBJECT_TYPES_BY_CAPABILITY[runbook.capability]
            or event.trigger != runbook.trigger_tag
        ):
            raise ExecutionRefusedError("event does not match the runbook")

    async def _run_agent(
        self,
        runbook: RunbookDefinition,
        event: AgentEvent,
        *,
        prompt: str | None,
        messages: list[ModelMessage] | None = None,
        deferred: DeferredToolResults | None = None,
    ) -> ExecutionResult:
        records = await self._read_decision_records(runbook)
        guard = ToolGuard(allowed_tools=frozenset(runbook.allowed_tools))
        agent: Agent[None, AgentReport | DeferredToolRequests] = Agent(
            self._model_for_alias(runbook.model),
            instructions=build_instructions(runbook, records),
            output_type=[AgentReport, DeferredToolRequests],
            tools=build_tools(
                allowed_tools=runbook.allowed_tools,
                mode=runbook.mode,
                guard=guard,
                object_id=event.object_id,
                tickets=self._tickets,
                pull_requests=self._pull_requests,
                knowledge=self._knowledge,
                approval_scope=self._approval_scope,
                agent_ids=self._agent_ids,
                cloud=self._cloud,
                kubernetes=self._kubernetes,
            ),
            capabilities=[Caching()],
            retries=1,
        )

        @agent.output_validator
        def _steps_in_order(
            output: AgentReport | DeferredToolRequests,
        ) -> AgentReport | DeferredToolRequests:
            reported = (
                [result.step for result in output.steps]
                if isinstance(output, AgentReport)
                else None
            )
            if reported is not None and runbook.steps and reported != list(runbook.steps):
                raise ModelRetry(
                    "Report every runbook step once, in this order, with exactly this text: "
                    + json.dumps(list(runbook.steps))
                )
            return output

        try:
            result = await asyncio.wait_for(
                agent.run(
                    prompt,
                    message_history=messages,
                    deferred_tool_results=deferred,
                    usage_limits=UsageLimits(
                        request_limit=MAX_MODEL_REQUESTS, tool_calls_limit=MAX_TOOL_CALLS
                    ),
                ),
                timeout=runbook.limits.timeout_seconds,
            )
        except (ExecutionRefusedError, ToolRefusedError, AlreadyReviewedError):
            raise
        except OutputRetriesExceeded as error:
            raise ExecutionRefusedError(
                "report does not list every runbook step in order"
            ) from error
        except TimeoutError as error:
            raise AgentRunFailedError(
                "agent run exceeded the runbook timeout", writes_executed=guard.write_count
            ) from error
        except Exception as error:
            reason = f"agent run failed: {type(error).__name__}"
            if isinstance(error, AdapterError) and str(error):
                reason += f": {str(error)[:MAX_FAILURE_DETAIL]}"
            raise AgentRunFailedError(reason, writes_executed=guard.write_count) from error

        output = result.output
        usage = result.usage
        if isinstance(output, DeferredToolRequests):
            if output.calls:
                raise ExecutionRefusedError("agent produced external calls it may not make")
            report = None
            outcome = Outcome.AWAITING_APPROVAL
            pending = tuple(
                PendingWrite(
                    call_id=call.tool_call_id,
                    tool=call.tool_name,
                    arguments=call.args_as_json_str(),
                )
                for call in output.approvals
            )
        else:
            report = output
            outcome = check_report(runbook, output)
            pending = ()
        return ExecutionResult(
            outcome=outcome,
            report=report,
            pending_writes=pending,
            tool_calls=guard.records,
            usage=TokenUsage(
                requests=usage.requests,
                input_tokens=usage.input_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
                output_tokens=usage.output_tokens,
            ),
            model_alias=runbook.model,
            history=ModelMessagesTypeAdapter.dump_json(result.all_messages()),
        )

    async def _read_object(self, event: AgentEvent) -> Mapping[str, object]:
        if event.object_type is TicketObjectType.PULL_REQUEST:
            if self._pull_requests is None:
                raise ExecutionRefusedError("no pull request adapter configured")
            return await read_pull_request(
                self._pull_requests,
                event.object_id,
                approval_scope=self._approval_scope,
                agent_ids=self._agent_ids,
            )
        if self._tickets is None:
            raise ExecutionRefusedError("no ticket adapter configured")
        return await self._tickets.read(event.object_id)

    async def _read_decision_records(
        self, runbook: RunbookDefinition
    ) -> tuple[tuple[str, str], ...]:
        records: list[tuple[str, str]] = []
        total = 0
        for path in runbook.decision_records:
            content = await self._knowledge.read(path)
            total += len(content)
            if total > MAX_DECISION_RECORD_CHARACTERS:
                raise ExecutionRefusedError("cited decision records are too large")
            records.append((path, content))
        return tuple(records)


def check_report(runbook: RunbookDefinition, report: AgentReport) -> Outcome:
    """'Nothing less': every runbook step is reported once, in order, with a status."""

    reported = [result.step for result in report.steps]
    if runbook.steps and reported != list(runbook.steps):
        raise ExecutionRefusedError("report does not list every runbook step in order")
    if all(result.status is StepStatus.DONE for result in report.steps):
        return Outcome.COMPLETED
    return Outcome.INCOMPLETE
