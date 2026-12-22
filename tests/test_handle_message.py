import asyncio
import io
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from runbook_agent.agent.executor import (
    AgentRunFailedError,
    ExecutionRefusedError,
    ExecutionResult,
    Outcome,
    PendingWrite,
    TokenUsage,
)
from runbook_agent.application.handle_message import (
    ApprovalPolicy,
    Disposition,
    MessageHandler,
    QueueMessage,
)
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import (
    RunbookDefinition,
    RunbookLimits,
    RunbookSnapshot,
)
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.runtime.knowledge import KnowledgeReadError, LocalKnowledge
from runbook_agent.runtime.pending import PendingRun, S3PendingStore
from runbook_agent.runtime.storage import ClaimRecord, ClaimState

RUNBOOK = RunbookDefinition(
    name="handle-access-request",
    version="1",
    capability="ticket.handle",
    trigger_tag="AgentRunbook",
    object_types=(TicketObjectType.ITSM_TICKET,),
    allowed_tools=("ticket.note.private", "ticket.read"),
    limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
    instructions="Answer the ticket.",
)
SNAPSHOT = RunbookSnapshot(
    repository="https://example.invalid/runbooks.git", commit_sha="a" * 40, runbooks=(RUNBOOK,)
)
APPROVALS = ApprovalPolicy(approve_tag="AgentApproved", reject_tag="AgentRejected")


def body(trigger: str = "AgentRunbook", actor: str | None = "2000123") -> bytes:
    event: dict[str, str] = {
        "version": "1",
        "source": "freshservice",
        "object_type": "itsm_ticket",
        "object_id": "12345",
        "trigger": trigger,
        "occurred_at": "2026-12-19T08:00:00Z",
    }
    if actor is not None:
        event["actor_id"] = actor
    return json.dumps(event).encode()


class FakeQueue:
    def __init__(self, *messages: QueueMessage) -> None:
        self.messages = list(messages)
        self.deleted: list[str] = []
        self.retried: list[str] = []

    def receive_one(self) -> QueueMessage | None:
        return self.messages.pop(0) if self.messages else None

    def delete(self, receipt: str) -> None:
        self.deleted.append(receipt)

    def retry_later(self, receipt: str) -> None:
        self.retried.append(receipt)


class FakeClaims:
    def __init__(self) -> None:
        self.records: dict[str, ClaimRecord] = {}

    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool:
        if run_id in self.records:
            return False
        self.records[run_id] = ClaimRecord(run_id, ClaimState.CLAIMED, metadata, "e")
        return True

    def find(self, run_id: str) -> ClaimRecord | None:
        return self.records.get(run_id)

    def transition(self, run_id: str, state: ClaimState, metadata: Mapping[str, object]) -> None:
        self.records[run_id] = ClaimRecord(run_id, state, metadata, "e2")


class FakeAudits:
    def __init__(self) -> None:
        self.records: list[Mapping[str, object]] = []

    def write(self, run_id: str, record: Mapping[str, object]) -> str:
        self.records.append(record)
        return run_id


class FakePending:
    def __init__(self) -> None:
        self.runs: dict[str, PendingRun] = {}

    def save(self, pending: PendingRun) -> None:
        self.runs[pending.event.object_id] = pending

    def load(self, event: AgentEvent) -> PendingRun | None:
        return self.runs.get(event.object_id)

    def delete(self, event: AgentEvent) -> None:
        self.runs.pop(event.object_id, None)


def result(outcome: Outcome, pending: tuple[PendingWrite, ...] = ()) -> ExecutionResult:
    return ExecutionResult(
        outcome=outcome,
        report=None,
        pending_writes=pending,
        tool_calls=(),
        usage=TokenUsage(1, 100, 80, 0, 10),
        model_alias=None,
        history=b"[]",
    )


class FakeExecutor:
    def __init__(self, *outcomes: ExecutionResult | Exception) -> None:
        self.outcomes = list(outcomes)
        self.resumed: list[Mapping[str, bool]] = []

    async def run(self, *, runbook: RunbookDefinition, event: AgentEvent) -> ExecutionResult:
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def resume(
        self,
        *,
        runbook: RunbookDefinition,
        event: AgentEvent,
        history: bytes,
        decisions: Mapping[str, bool],
    ) -> ExecutionResult:
        self.resumed.append(decisions)
        return await self.run(runbook=runbook, event=event)


def handler(
    queue: FakeQueue,
    executor: FakeExecutor,
    *,
    claims: FakeClaims | None = None,
    pending: FakePending | None = None,
    approvals: ApprovalPolicy = APPROVALS,
) -> tuple[MessageHandler, FakeClaims, FakeAudits, FakePending]:
    claims = claims or FakeClaims()
    audits = FakeAudits()
    pending = pending or FakePending()
    return (
        MessageHandler(
            queue=queue,
            claims=claims,
            audits=audits,
            pending=pending,
            executor=executor,
            snapshot=SNAPSHOT,
            approvals=approvals,
            agent_actor_ids=frozenset({"9000001"}),
        ),
        claims,
        audits,
        pending,
    )


def handle(target: MessageHandler) -> Disposition:
    return asyncio.run(target.handle_one())


def test_completed_run_is_audited_and_deleted() -> None:
    queue = FakeQueue(QueueMessage(body(), "r1", 1))
    target, claims, audits, _ = handler(queue, FakeExecutor(result(Outcome.COMPLETED)))

    assert handle(target) is Disposition.COMPLETED
    assert queue.deleted == ["r1"]
    assert audits.records[0]["usage"] == {
        "requests": 1,
        "input_tokens": 100,
        "cache_read_tokens": 80,
        "cache_write_tokens": 0,
        "output_tokens": 10,
    }
    assert [record.state for record in claims.records.values()] == [ClaimState.SUCCEEDED]


def test_empty_queue_invalid_and_self_caused_events() -> None:
    queue = FakeQueue(QueueMessage(b"{}", "bad", 1), QueueMessage(body(actor="9000001"), "self", 1))
    target, claims, _, _ = handler(queue, FakeExecutor())

    assert handle(target) is Disposition.REJECTED
    assert handle(target) is Disposition.SELF_CAUSED
    assert handle(target) is Disposition.EMPTY
    assert queue.deleted == ["bad", "self"]
    assert claims.records == {}


def test_duplicate_delivery_runs_once() -> None:
    queue = FakeQueue(QueueMessage(body(), "r1", 1), QueueMessage(body(), "r2", 1))
    executor = FakeExecutor(result(Outcome.COMPLETED))
    target, _, _, _ = handler(queue, executor)

    assert handle(target) is Disposition.COMPLETED
    assert handle(target) is Disposition.DUPLICATE
    assert queue.deleted == ["r1", "r2"]


def test_transient_failure_before_any_write_is_retried() -> None:
    queue = FakeQueue(QueueMessage(body(), "r1", 1), QueueMessage(body(), "r1b", 2))
    executor = FakeExecutor(
        AgentRunFailedError("provider down", writes_executed=0), result(Outcome.COMPLETED)
    )
    target, _, _, _ = handler(queue, executor)

    assert handle(target) is Disposition.RETRY
    assert queue.deleted == []
    assert queue.retried == ["r1"]
    assert handle(target) is Disposition.COMPLETED
    assert queue.deleted == ["r1b"]


def test_failure_after_a_write_is_never_retried() -> None:
    queue = FakeQueue(QueueMessage(body(), "r1", 1), QueueMessage(body(), "r1b", 2))
    executor = FakeExecutor(AgentRunFailedError("timeout", writes_executed=1))
    target, _, _, _ = handler(queue, executor)

    assert handle(target) is Disposition.FAILED
    assert queue.deleted == ["r1"]


def test_run_killed_mid_way_is_never_retried() -> None:
    claims = FakeClaims()
    queue = FakeQueue(QueueMessage(body(), "r1b", 2))
    target, _, _, _ = handler(queue, FakeExecutor(), claims=claims)
    first_run = next(iter(_claim_ids(target, claims)))
    claims.records[first_run] = ClaimRecord(first_run, ClaimState.CLAIMED, {}, "e")

    assert handle(target) is Disposition.DUPLICATE
    assert queue.deleted == ["r1b"]


def _claim_ids(target: MessageHandler, claims: FakeClaims) -> list[str]:
    from runbook_agent.application.handle_message import _run_id
    from runbook_agent.contracts.events import parse_event

    return [_run_id(parse_event(body()), 1)]


def test_contract_violation_is_dropped() -> None:
    queue = FakeQueue(QueueMessage(body(trigger="Unknown"), "r1", 1))
    target, _, audits, _ = handler(queue, FakeExecutor())

    assert handle(target) is Disposition.REJECTED
    assert queue.deleted == ["r1"]
    assert audits.records[0]["status"] == "rejected"


def test_proposal_then_approval_resumes_the_same_run() -> None:
    pending_write = PendingWrite(call_id="c2", tool="ticket_note_private", arguments="{}")
    queue = FakeQueue(
        QueueMessage(body(), "r1", 1),
        QueueMessage(body(trigger="AgentApproved", actor="2000999"), "r2", 1),
    )
    executor = FakeExecutor(
        result(Outcome.AWAITING_APPROVAL, (pending_write,)), result(Outcome.COMPLETED)
    )
    target, _, _, pending = handler(queue, executor)

    assert handle(target) is Disposition.AWAITING_APPROVAL
    assert "12345" in pending.runs
    assert handle(target) is Disposition.COMPLETED
    assert executor.resumed == [{"c2": True}]
    assert pending.runs == {}


def test_rejection_refuses_every_pending_write() -> None:
    pending_write = PendingWrite(call_id="c2", tool="ticket_note_private", arguments="{}")
    queue = FakeQueue(
        QueueMessage(body(), "r1", 1),
        QueueMessage(body(trigger="AgentRejected", actor="2000999"), "r2", 1),
    )
    executor = FakeExecutor(
        result(Outcome.AWAITING_APPROVAL, (pending_write,)), result(Outcome.INCOMPLETE)
    )
    target, _, _, _ = handler(queue, executor)
    handle(target)

    assert handle(target) is Disposition.INCOMPLETE
    assert executor.resumed == [{"c2": False}]


def test_only_listed_approvers_may_decide() -> None:
    policy = ApprovalPolicy("AgentApproved", "AgentRejected", frozenset({"2000777"}))
    queue = FakeQueue(QueueMessage(body(trigger="AgentApproved", actor="2000999"), "r2", 1))
    target, _, _, _ = handler(queue, FakeExecutor(), approvals=policy)

    assert handle(target) is Disposition.REJECTED


def test_approval_without_pending_run_is_rejected() -> None:
    queue = FakeQueue(QueueMessage(body(trigger="AgentApproved"), "r1", 1))
    target, _, _, _ = handler(queue, FakeExecutor())

    assert handle(target) is Disposition.REJECTED


def test_trigger_colliding_with_approval_tag_is_refused() -> None:
    with pytest.raises(ValueError):
        handler(
            FakeQueue(),
            FakeExecutor(),
            approvals=ApprovalPolicy(approve_tag="AgentRunbook", reject_tag="AgentRejected"),
        )


def test_executor_refusal_is_not_retried() -> None:
    queue = FakeQueue(QueueMessage(body(), "r1", 1))
    target, _, _, _ = handler(queue, FakeExecutor(ExecutionRefusedError("bad report")))

    assert handle(target) is Disposition.REJECTED
    assert queue.deleted == ["r1"]


class MemoryS3:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.kwargs: list[dict[str, Any]] = []

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        self.kwargs.append(kwargs)
        self.objects[kwargs["Key"]] = kwargs["Body"]
        return {}

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        if kwargs["Key"] not in self.objects:
            error = RuntimeError("missing")
            error.response = {"Error": {"Code": "NoSuchKey"}}  # type: ignore[attr-defined]
            raise error
        return {"Body": io.BytesIO(self.objects[kwargs["Key"]])}

    def delete_object(self, **kwargs: Any) -> dict[str, Any]:
        self.objects.pop(kwargs["Key"], None)
        return {}


def test_s3_pending_store_round_trip_encryption_and_expiry() -> None:
    from runbook_agent.contracts.events import parse_event

    s3 = MemoryS3()
    clock = [datetime(2026, 12, 19, tzinfo=UTC)]
    store = S3PendingStore(s3, bucket="bucket", now=lambda: clock[0])
    event = parse_event(body())
    run = PendingRun(
        event=event,
        runbook_name="handle-access-request",
        runbook_commit_sha="a" * 40,
        pending_writes=(PendingWrite("c2", "ticket_note_private", '{"body":"x"}'),),
        history=b'[{"kind":"request"}]',
    )

    store.save(run)

    assert s3.kwargs[0]["ServerSideEncryption"] == "aws:kms"
    assert "12345" not in s3.kwargs[0]["Key"]
    assert store.load(event) == run
    other = AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="999",
        trigger="AgentRunbook",
        occurred_at="2026-12-19T08:00:00Z",
    )
    assert store.load(other) is None
    clock[0] += timedelta(days=8)
    assert store.load(event) is None
    store.delete(event)
    assert s3.objects == {}


def test_local_knowledge_stays_inside_the_checkout(tmp_path: Path) -> None:
    (tmp_path / "decisions").mkdir()
    (tmp_path / "decisions" / "ADR-001.md").write_text("Decision")
    (tmp_path / "decisions" / "link.md").symlink_to("/etc/hosts")
    knowledge = LocalKnowledge(tmp_path)

    assert asyncio.run(knowledge.read("decisions/ADR-001.md")) == "Decision"
    for path in ("decisions/link.md", "../outside.md", "decisions/missing.md"):
        with pytest.raises(KnowledgeReadError):
            asyncio.run(knowledge.read(path))


class FakeSqs:
    def __init__(self, response: dict[str, Any]) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    def receive_message(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return self.response

    def delete_message(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {}


def test_sqs_queue_receives_one_message_with_its_delivery_count() -> None:
    from runbook_agent.runtime.sqs import SqsQueue

    url = "https://sqs.eu-central-1.amazonaws.com/000000000000/agent-events"
    sqs = FakeSqs(
        {
            "Messages": [
                {"Body": "{}", "ReceiptHandle": "h", "Attributes": {"ApproximateReceiveCount": "3"}}
            ]
        }
    )
    queue = SqsQueue(sqs, queue_url=url)

    assert queue.receive_one() == QueueMessage(b"{}", "h", 3)
    assert sqs.calls[0]["MaxNumberOfMessages"] == 1
    assert SqsQueue(FakeSqs({}), queue_url=url).receive_one() is None
    queue.delete("h")
    assert sqs.calls[-1] == {"QueueUrl": url, "ReceiptHandle": "h"}
    with pytest.raises(ValueError):
        SqsQueue(sqs, queue_url="http://insecure")
