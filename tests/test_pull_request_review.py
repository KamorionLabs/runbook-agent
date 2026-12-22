import asyncio
import dataclasses
from collections.abc import Mapping, Sequence

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.executor import AgentExecutor, AlreadyReviewedError, Outcome
from runbook_agent.agent.guard import ToolRefusedError
from runbook_agent.agent.ports import PullRequestInfo, PullRequestState, ReviewVote
from runbook_agent.application.handle_message import ClaimReviewLedger
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookMode
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.review_policy import ApprovalScope, ApprovalScopeError
from runbook_agent.runtime.storage import ClaimRecord, ClaimState

HEAD, NEWER = "a" * 40, "c" * 40
AGENT = "agent-identity"
STEPS = ("Review the change", "Publish the review")
RUNBOOK = RunbookDefinition(
    name="review-iac",
    version="1",
    capability="pull_request.review",
    trigger_tag="git.pullrequest.updated",
    object_types=(TicketObjectType.PULL_REQUEST,),
    allowed_tools=(
        "pull_request.checks",
        "pull_request.comment",
        "pull_request.discussion",
        "pull_request.file",
        "pull_request.read",
        "pull_request.vote",
    ),
    limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
    instructions="Review the change, then publish the review.",
    decision_records=(),
    steps=STEPS,
    mode=RunbookMode.AUTONOMOUS,
)
EVENT = AgentEvent(
    source=EventSource.AZURE_DEVOPS,
    object_type=TicketObjectType.PULL_REQUEST,
    object_id="p/r/7",
    trigger="git.pullrequest.updated",
    occurred_at="2026-12-22T08:00:00Z",
)
INFO = PullRequestInfo(
    repository="infra-aws",
    author_id="author-1",
    author_login="Dev@Example.com",
    source_branch="feature/waf",
    target_branch="master",
    head_commit=HEAD,
    is_draft=False,
    state=PullRequestState.OPEN,
)


class FakePullRequests:
    def __init__(self, info: PullRequestInfo = INFO) -> None:
        self.info_value = info
        self.comments: list[tuple[str, bool]] = []
        self.votes: list[ReviewVote] = []
        self.files: list[tuple[str, str]] = []

    async def info(self, object_id: str) -> PullRequestInfo:
        return self.info_value

    async def read(self, object_id: str) -> Mapping[str, object]:
        return {"id": "7", "head_commit": HEAD, "files": []}

    async def checks(self, object_id: str) -> Sequence[Mapping[str, object]]:
        return [{"kind": "policy", "name": "Build", "state": "approved", "blocking": True}]

    async def discussion(self, object_id: str) -> Sequence[Mapping[str, object]]:
        return []

    async def file(self, object_id: str, path: str, commit: str) -> str | None:
        self.files.append((path, commit))
        return "resource {}"

    async def comment(self, object_id: str, body: str, *, resolved: bool) -> None:
        self.comments.append((body, resolved))

    async def vote(self, object_id: str, vote: ReviewVote) -> None:
        self.votes.append(vote)


class FakeKnowledge:
    async def read(self, path: str) -> str:
        return ""


class MemoryClaims:
    def __init__(self) -> None:
        self.records: dict[str, Mapping[str, object]] = {}

    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool:
        if run_id in self.records:
            return False
        self.records[run_id] = metadata
        return True

    def find(self, run_id: str) -> ClaimRecord | None:
        if run_id not in self.records:
            return None
        return ClaimRecord(run_id, ClaimState.CLAIMED, self.records[run_id], "etag")

    def transition(self, run_id: str, state: ClaimState, metadata: Mapping[str, object]) -> None:
        raise AssertionError("not used")


def scripted(*turns: list[ToolCallPart]) -> tuple[FunctionModel, list[str]]:
    remaining = list(turns)
    returns: list[str] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        for message in messages[-1:]:
            for part in message.parts:
                if part.part_kind == "tool-return":
                    returns.append(str(part.content))
        if not remaining:
            report = {
                "summary": "Reviewed.",
                "steps": [{"step": step, "status": "done", "evidence": "ok"} for step in STEPS],
            }
            return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])
        return ModelResponse(parts=remaining.pop(0))

    return FunctionModel(respond), returns


def executor(
    model: FunctionModel,
    port: FakePullRequests,
    scope: ApprovalScope | None,
    reviews: ClaimReviewLedger | None = None,
) -> AgentExecutor:
    return AgentExecutor(
        model_for_alias=lambda alias: model,
        knowledge=FakeKnowledge(),
        pull_requests=port,
        approval_scope=scope,
        agent_ids=frozenset({AGENT}),
        reviews=reviews,
    )


def vote(value: str, head: str = HEAD) -> ToolCallPart:
    return ToolCallPart("pull_request_vote", {"vote": value, "head_commit": head})


def test_scope_matches_every_configured_criterion() -> None:
    scope = ApprovalScope.from_config(
        {"authors": ["dev@example.com"], "repositories": ["infra-*"], "target_branches": ["master"]}
    )
    assert scope is not None and scope.allows(INFO, agent_ids=frozenset({AGENT}))
    for info in (
        dataclasses.replace(INFO, author_login="other@example.com", author_id="x"),
        dataclasses.replace(INFO, repository="app"),
        dataclasses.replace(INFO, target_branch="develop"),
        dataclasses.replace(INFO, is_draft=True),
        dataclasses.replace(INFO, state=PullRequestState.MERGED),
        dataclasses.replace(INFO, author_id=AGENT),
    ):
        assert not scope.allows(info, agent_ids=frozenset({AGENT}))


@pytest.mark.parametrize(
    "value",
    [{}, {"authors": []}, {"teams": ["x"]}, {"authors": "dev"}, {"repositories": ["a b"]}],
)
def test_scope_configuration_fails_closed(value: object) -> None:
    with pytest.raises(ApprovalScopeError):
        ApprovalScope.from_config(value)


def test_approval_inside_the_scope_comments_resolved_then_votes() -> None:
    port = FakePullRequests()
    model, _ = scripted(
        [
            ToolCallPart("pull_request_checks", {}),
            ToolCallPart("pull_request_file", {"path": "stacks/waf/main.tf"}),
        ],
        [
            ToolCallPart(
                "pull_request_comment",
                {"body": "Checked the WAF rule.", "head_commit": HEAD, "resolved": True},
            )
        ],
        [vote("approve")],
    )
    scope = ApprovalScope(repositories=("infra-*",))

    result = asyncio.run(executor(model, port, scope).run(runbook=RUNBOOK, event=EVENT))

    assert result.outcome is Outcome.COMPLETED
    assert port.files == [("stacks/waf/main.tf", HEAD)]
    assert port.comments == [("Checked the WAF rule.", True)]
    assert port.votes == [ReviewVote.APPROVE]


@pytest.mark.parametrize("scope", [None, ApprovalScope(repositories=("other",))])
def test_approval_outside_the_scope_stops_the_run(scope: ApprovalScope | None) -> None:
    port = FakePullRequests()
    model, _ = scripted([vote("approve")])

    with pytest.raises(ToolRefusedError):
        asyncio.run(executor(model, port, scope).run(runbook=RUNBOOK, event=EVENT))
    assert port.votes == []


def test_blocking_findings_need_no_scope() -> None:
    port = FakePullRequests()
    model, _ = scripted(
        [
            ToolCallPart(
                "pull_request_comment",
                {"body": "The role can delete any AMI.", "head_commit": HEAD},
            )
        ],
        [vote("wait_for_author")],
    )

    asyncio.run(executor(model, port, None).run(runbook=RUNBOOK, event=EVENT))

    assert port.comments == [("The role can delete any AMI.", False)]
    assert port.votes == [ReviewVote.WAIT_FOR_AUTHOR]


def test_vote_on_a_moved_head_is_not_recorded() -> None:
    port = FakePullRequests(dataclasses.replace(INFO, head_commit=NEWER))
    model, returns = scripted([vote("approve")])
    scope = ApprovalScope(repositories=("*",))

    asyncio.run(executor(model, port, scope).run(runbook=RUNBOOK, event=EVENT))

    assert port.votes == []
    assert any("newer commit" in value for value in returns)


def test_the_model_learns_whether_approval_is_allowed() -> None:
    port = FakePullRequests()
    model, returns = scripted([ToolCallPart("pull_request_read", {})])

    asyncio.run(executor(model, port, None).run(runbook=RUNBOOK, event=EVENT))

    assert '"approval_allowed":false' in returns[0]


@pytest.mark.parametrize("path", ["../etc/passwd", "a/../../b", "", "a\nb"])
def test_file_paths_stay_inside_the_repository(path: str) -> None:
    model, _ = scripted([ToolCallPart("pull_request_file", {"path": path})])

    with pytest.raises(ToolRefusedError):
        asyncio.run(executor(model, FakePullRequests(), None).run(runbook=RUNBOOK, event=EVENT))


def test_one_review_per_revision_and_retries_of_the_same_event() -> None:
    ledger = ClaimReviewLedger(MemoryClaims())

    for _ in range(2):
        model, _ = scripted()
        asyncio.run(
            executor(model, FakePullRequests(), None, ledger).run(runbook=RUNBOOK, event=EVENT)
        )
    other = dataclasses.replace(EVENT, occurred_at="2026-12-22T08:05:00Z")
    model, _ = scripted()
    with pytest.raises(AlreadyReviewedError):
        asyncio.run(
            executor(model, FakePullRequests(), None, ledger).run(runbook=RUNBOOK, event=other)
        )


def test_comment_on_a_moved_head_is_not_published() -> None:
    port = FakePullRequests(dataclasses.replace(INFO, head_commit=NEWER))
    model, returns = scripted(
        [ToolCallPart("pull_request_comment", {"body": "Stale finding.", "head_commit": HEAD})]
    )

    asyncio.run(executor(model, port, None).run(runbook=RUNBOOK, event=EVENT))

    assert port.comments == []
    assert any("newer commit" in value for value in returns)
