"""Handle exactly one queue message: the unit of work of one KEDA Job.

Delivery rules, in order of priority:

1. Never repeat a change. A run that may have executed a write is never retried: a pod
   killed mid-run leaves its claim in ``claimed`` and later deliveries are dropped.
2. Retry what is safe. A transient failure before any write leaves the message in the
   queue; SQS redelivers it, then moves it to the dead-letter queue after
   ``maxReceiveCount`` deliveries.
3. Drop what can never succeed. Invalid events and contract violations are audited and
   deleted, so they do not loop.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from runbook_agent.agent.executor import (
    AgentRunFailedError,
    AlreadyReviewedError,
    ExecutionRefusedError,
    ExecutionResult,
    Outcome,
)
from runbook_agent.agent.guard import ToolRefusedError
from runbook_agent.agent.models import ModelConfigError
from runbook_agent.application.run_once import UnsupportedRunbookPolicyError
from runbook_agent.capabilities import SINGLE_CALL_CAPABILITIES
from runbook_agent.contracts.events import AgentEvent, InvalidEventError, parse_event
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookSnapshot
from runbook_agent.runtime.pending import PendingRun
from runbook_agent.runtime.storage import ClaimRecord, ClaimState

MAX_DELIVERIES = 5

_CONTRACT_ERRORS = (
    ExecutionRefusedError,
    ToolRefusedError,
    UnsupportedRunbookPolicyError,
    ModelConfigError,
)


@dataclass(frozen=True, slots=True)
class QueueMessage:
    body: bytes
    receipt: str
    receive_count: int


class QueuePort(Protocol):
    def receive_one(self) -> QueueMessage | None: ...

    def delete(self, receipt: str) -> None: ...

    def retry_later(self, receipt: str) -> None:
        """Give the message back for a later delivery (SQS: let visibility expire)."""
        ...


class ClaimPort(Protocol):
    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool: ...

    def find(self, run_id: str) -> ClaimRecord | None: ...

    def transition(
        self, run_id: str, state: ClaimState, metadata: Mapping[str, object]
    ) -> None: ...


class AuditPort(Protocol):
    def write(self, run_id: str, record: Mapping[str, object]) -> str: ...


class PendingPort(Protocol):
    def save(self, pending: PendingRun) -> None: ...

    def load(self, event: AgentEvent) -> PendingRun | None: ...

    def delete(self, event: AgentEvent) -> None: ...


class ExecutorPort(Protocol):
    async def run(self, *, runbook: RunbookDefinition, event: AgentEvent) -> ExecutionResult: ...

    async def resume(
        self,
        *,
        runbook: RunbookDefinition,
        event: AgentEvent,
        history: bytes,
        decisions: Mapping[str, bool],
    ) -> ExecutionResult: ...


class ClaimReviewLedger:
    """One review per pull request revision, recorded in the claim store.

    The first event that reaches a revision claims it; its own retries may proceed, any
    other event for the same revision (a reviewer added, a comment, a duplicate hook) is a
    duplicate. A new commit is a new revision.
    """

    def __init__(self, claims: ClaimPort) -> None:
        self._claims = claims

    def first_review(self, object_id: str, revision: str, event_key: str) -> bool:
        key = "review-" + hashlib.sha256(f"{object_id}@{revision}".encode()).hexdigest()
        if self._claims.claim(key, {"event": event_key}):
            return True
        record = self._claims.find(key)
        return record is not None and record.metadata.get("event") == event_key


class Disposition(StrEnum):
    EMPTY = "empty"
    COMPLETED = "completed"
    INCOMPLETE = "incomplete"
    AWAITING_APPROVAL = "awaiting_approval"
    REJECTED = "rejected"
    DUPLICATE = "duplicate"
    SELF_CAUSED = "self_caused"
    RETRY = "retry"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ApprovalPolicy:
    approve_tag: str
    reject_tag: str
    approver_ids: frozenset[str] = frozenset()
    """When set, only these actors may approve or refuse."""

    def __post_init__(self) -> None:
        if not self.approve_tag or self.approve_tag == self.reject_tag:
            raise ValueError("approval tags must be distinct and non-empty")


class MessageHandler:
    def __init__(
        self,
        *,
        queue: QueuePort,
        claims: ClaimPort,
        audits: AuditPort,
        pending: PendingPort,
        executor: ExecutorPort,
        snapshot: RunbookSnapshot,
        approvals: ApprovalPolicy,
        agent_actor_ids: frozenset[str],
    ) -> None:
        self._queue = queue
        self._claims = claims
        self._audits = audits
        self._pending = pending
        self._executor = executor
        self._snapshot = snapshot
        self._approvals = approvals
        self._agent_actor_ids = agent_actor_ids
        triggers = {runbook.trigger_tag for runbook in snapshot.runbooks}
        if triggers & {approvals.approve_tag, approvals.reject_tag}:
            raise ValueError("a runbook trigger tag collides with an approval tag")

    async def handle_one(self) -> Disposition:
        message = self._queue.receive_one()
        if message is None:
            return Disposition.EMPTY
        try:
            event = parse_event(message.body)
        except InvalidEventError:
            self._audits.write(
                hashlib.sha256(message.body).hexdigest(),
                {"status": "rejected", "reason": "invalid"},
            )
            self._queue.delete(message.receipt)
            return Disposition.REJECTED

        if event.caused_by(self._agent_actor_ids):
            self._queue.delete(message.receipt)
            return Disposition.SELF_CAUSED

        attempt = min(max(message.receive_count, 1), MAX_DELIVERIES)
        if message.receive_count > MAX_DELIVERIES or not self._earlier_attempts_retryable(
            event, attempt
        ):
            self._queue.delete(message.receipt)
            return Disposition.DUPLICATE
        run_id = _run_id(event, attempt)
        if not self._claims.claim(run_id, _event_metadata(event)):
            self._queue.delete(message.receipt)
            return Disposition.DUPLICATE

        disposition, record = await self._process(event, run_id)
        self._audits.write(run_id, record)
        state = (
            ClaimState.FAILED
            if disposition in {Disposition.REJECTED, Disposition.RETRY, Disposition.FAILED}
            else ClaimState.SUCCEEDED
        )
        self._claims.transition(
            run_id,
            state,
            {"disposition": disposition.value, "retryable": disposition is Disposition.RETRY},
        )
        if disposition is Disposition.RETRY:
            self._queue.retry_later(message.receipt)
        else:
            self._queue.delete(message.receipt)
        return disposition

    def _earlier_attempts_retryable(self, event: AgentEvent, attempt: int) -> bool:
        for earlier in range(1, attempt):
            record = self._claims.find(_run_id(event, earlier))
            if record is None:
                continue
            if (
                record.state is not ClaimState.FAILED
                or record.metadata.get("retryable") is not True
            ):
                return False
        return True

    async def _process(
        self, event: AgentEvent, run_id: str
    ) -> tuple[Disposition, dict[str, object]]:
        base: dict[str, object] = {
            "run_id": run_id,
            "event": _event_metadata(event),
            "runbook_repository": self._snapshot.repository,
            "runbook_commit_sha": self._snapshot.commit_sha,
        }
        try:
            if event.trigger in (self._approvals.approve_tag, self._approvals.reject_tag):
                return await self._resume(event, base)
            runbook = self._select(event)
            base["runbook"] = runbook.name
            result = await self._executor.run(runbook=runbook, event=event)
            return self._settle(event, runbook, result, base)
        except AlreadyReviewedError as error:
            return Disposition.DUPLICATE, {**base, "status": "duplicate", "reason": str(error)}
        except _CONTRACT_ERRORS as error:
            return Disposition.REJECTED, {**base, "status": "rejected", "reason": str(error)}
        except AgentRunFailedError as error:
            disposition = Disposition.RETRY if error.writes_executed == 0 else Disposition.FAILED
            return disposition, {
                **base,
                "status": disposition.value,
                "reason": str(error),
                "writes_executed": error.writes_executed,
            }

    async def _resume(
        self, event: AgentEvent, base: dict[str, object]
    ) -> tuple[Disposition, dict[str, object]]:
        approvers = self._approvals.approver_ids
        if approvers and (event.actor_id is None or event.actor_id not in approvers):
            raise ExecutionRefusedError("actor may not decide on pending changes")
        pending = self._pending.load(event)
        if pending is None:
            raise ExecutionRefusedError("no pending run for this object")
        if pending.runbook_commit_sha != self._snapshot.commit_sha:
            raise ExecutionRefusedError("runbooks changed since the proposal; run it again")
        runbook = self._runbook_named(pending.runbook_name)
        base["runbook"] = runbook.name
        approved = event.trigger == self._approvals.approve_tag
        result = await self._executor.resume(
            runbook=runbook,
            event=pending.event,
            history=pending.history,
            decisions={write.call_id: approved for write in pending.pending_writes},
        )
        self._pending.delete(event)
        return self._settle(pending.event, runbook, result, {**base, "approved": approved})

    def _settle(
        self,
        event: AgentEvent,
        runbook: RunbookDefinition,
        result: ExecutionResult,
        base: dict[str, object],
    ) -> tuple[Disposition, dict[str, object]]:
        if result.outcome is Outcome.AWAITING_APPROVAL:
            self._pending.save(
                PendingRun(
                    event=event,
                    runbook_name=runbook.name,
                    runbook_commit_sha=self._snapshot.commit_sha,
                    pending_writes=result.pending_writes,
                    history=result.history,
                )
            )
        disposition = Disposition(result.outcome.value)
        return disposition, {
            **base,
            "status": disposition.value,
            "model_alias": result.model_alias,
            "usage": {
                "requests": result.usage.requests,
                "input_tokens": result.usage.input_tokens,
                "cache_read_tokens": result.usage.cache_read_tokens,
                "cache_write_tokens": result.usage.cache_write_tokens,
                "output_tokens": result.usage.output_tokens,
            },
            "tool_calls": [
                {"tool": call.tool, "arguments": dict(call.arguments)} for call in result.tool_calls
            ],
            "pending_writes": [
                {"call_id": write.call_id, "tool": write.tool, "arguments": write.arguments}
                for write in result.pending_writes
            ],
            "report": None if result.report is None else result.report.model_dump(mode="json"),
        }

    def _select(self, event: AgentEvent) -> RunbookDefinition:
        matches = [
            runbook
            for runbook in self._snapshot.runbooks
            if runbook.capability not in SINGLE_CALL_CAPABILITIES
            and event.object_type in runbook.object_types
            and runbook.trigger_tag == event.trigger
        ]
        if len(matches) != 1:
            raise ExecutionRefusedError(f"expected exactly one runbook, found {len(matches)}")
        return matches[0]

    def _runbook_named(self, name: str) -> RunbookDefinition:
        matches = [runbook for runbook in self._snapshot.runbooks if runbook.name == name]
        if len(matches) != 1:
            raise ExecutionRefusedError("pending runbook is no longer unique")
        return matches[0]


def _run_id(event: AgentEvent, attempt: int) -> str:
    return f"{event.dedupe_key()}-{attempt}"


def _event_metadata(event: AgentEvent) -> dict[str, object]:
    return {
        "source": event.source.value,
        "object_type": event.object_type.value,
        "object_id": event.object_id,
        "trigger": event.trigger,
        "occurred_at": event.occurred_at,
    }
