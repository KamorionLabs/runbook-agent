import asyncio
import time
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import cast

from runbook_agent.adapters.llm.deterministic import DeterministicModelGateway
from runbook_agent.adapters.runbooks.markdown import LocalMarkdownRunbookRepository
from runbook_agent.application.run_once import (
    InvalidModelOutputError,
    ModelExecutionError,
    ModelLimitExceededError,
    RunOnceProcessor,
    UnsupportedRunbookPolicyError,
)
from runbook_agent.contracts.model_gateway import ModelRequest, ModelResponse
from runbook_agent.contracts.runbooks import RunbookLimits, RunbookSnapshot
from runbook_agent.contracts.ticketing import TicketObjectType, TicketReference
from tests.git_helpers import commit_all


def test_processes_matching_ticket_with_pinned_runbook(tmp_path: Path) -> None:
    (tmp_path / "estimate-cost.md").write_text(
        """---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [itsm_ticket]
allowed_tools: [aws.cost.read]
limits:
  max_cost_usd: 0.25
  timeout_seconds: 60
---
# Estimate AWS cost

Produce a sourced cost estimate. Never mutate cloud resources.
"""
    )
    commit_sha = commit_all(tmp_path)
    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=commit_sha,
        ).snapshot()
    )
    ticket = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="IDGR-99",
        title="Estimate monthly cost of an S3 archive",
        tags=("FrontDevopsAuto", "Digital"),
        updated_at="2026-08-06T18:00:00Z",
        attributes={"region": "eu-central-1", "status": 2},
    )

    result = asyncio.run(
        RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(ticket, snapshot)
    )

    assert result.ticket_id == "IDGR-99"
    assert result.capability == "cloud.cost.estimate"
    assert result.runbook_name == "estimate-aws-cost"
    assert result.runbook_commit_sha == commit_sha
    assert result.output["summary"] == (
        "Prepared cloud.cost.estimate for Estimate monthly cost of an S3 archive"
    )
    assert result.output["mutations"] == []


def test_core_rejects_untrusted_ticket_envelopes(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    invalid_tickets = (
        replace(ticket, provider=""),
        replace(ticket, provider="alternate-provider"),
        replace(ticket, object_type=TicketObjectType.PROJECT_TASK),
        replace(ticket, tags=("FrontDevopsAuto", "Unscoped")),
        replace(ticket, tags=("Digital",)),
        replace(ticket, attributes={**ticket.attributes, "status": 999}),
        replace(ticket, updated_at="not-a-timestamp"),
        replace(ticket, tags=cast(tuple[str, ...], ["FrontDevopsAuto"])),
        replace(ticket, attributes=cast(Mapping[str, object], {1: "invalid-key"})),
        replace(ticket, attributes={"nested": [[[[[["too-deep"]]]]]]}),
        replace(
            ticket,
            attributes={"wide": [[str(index)] * 10 for index in range(100)]},
        ),
        replace(ticket, attributes={"value": float("nan")}),
    )

    for index, invalid_ticket in enumerate(invalid_tickets):
        try:
            asyncio.run(
                RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(
                    invalid_ticket, snapshot
                )
            )
        except UnsupportedRunbookPolicyError:
            pass
        else:
            raise AssertionError(f"untrusted ticket envelope {index} was accepted")


def test_rejects_model_output_requesting_mutations(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_MutatingGateway()).process(ticket, snapshot))
    except InvalidModelOutputError as exc:
        assert str(exc) == "model output mutations must be an empty list"
    else:
        raise AssertionError("mutating model output should have been rejected")


def test_run_id_changes_with_ticket_revision(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    processor = RunOnceProcessor(model_gateway=DeterministicModelGateway())

    first = asyncio.run(processor.process(ticket, snapshot))
    revised = asyncio.run(
        processor.process(
            replace(ticket, updated_at="2026-08-06T18:01:00Z"),
            snapshot,
        )
    )

    assert first.run_id != revised.run_id
    assert len(first.run_id) == 64


def test_run_id_uses_unambiguous_provenance_framing(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    runbook = snapshot.runbooks[0]
    processor = RunOnceProcessor(model_gateway=DeterministicModelGateway())
    first_snapshot = replace(
        snapshot,
        repository="https://example.invalid/org/repo",
        commit_sha="a" * 40,
        runbooks=(replace(runbook, name=("b" * 40) + ":name"),),
    )
    second_snapshot = replace(
        snapshot,
        repository="https://example.invalid/org/repo:" + ("a" * 40),
        commit_sha="b" * 40,
        runbooks=(replace(runbook, name="name"),),
    )

    first = asyncio.run(processor.process(ticket, first_snapshot))
    second = asyncio.run(processor.process(ticket, second_snapshot))

    assert first.run_id != second.run_id


def test_core_rejects_policy_bypass_from_alternate_adapter(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    unsafe_runbook = replace(
        snapshot.runbooks[0],
        capability="cloud.mutate",
        allowed_tools=("shell.root",),
    )
    unsafe_snapshot = replace(snapshot, runbooks=(unsafe_runbook,))

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(
                ticket,
                unsafe_snapshot,
            )
        )
    except UnsupportedRunbookPolicyError as exc:
        assert str(exc) == "runbook capability or tools are not authorized"
    else:
        raise AssertionError("core should reject policy bypass from another adapter")


def test_core_rejects_limits_bypass_from_alternate_adapter(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    unsafe_limits = (
        RunbookLimits(max_cost_usd=float("inf"), timeout_seconds=60),
        RunbookLimits(max_cost_usd=0.25, timeout_seconds=1_800_001),
    )

    for limits in unsafe_limits:
        unsafe_runbook = replace(snapshot.runbooks[0], limits=limits)
        unsafe_snapshot = replace(snapshot, runbooks=(unsafe_runbook,))

        try:
            asyncio.run(
                RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(
                    ticket,
                    unsafe_snapshot,
                )
            )
        except UnsupportedRunbookPolicyError as exc:
            assert str(exc) == "runbook limits are not authorized by the core policy"
        else:
            raise AssertionError("alternate adapter bypassed core runbook limits")


def test_core_rejects_hostless_snapshot_repository_from_alternate_adapter(
    tmp_path: Path,
) -> None:
    snapshot, ticket = _fixture(tmp_path)
    unsafe_snapshot = replace(snapshot, repository="owner/repository")

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(
                ticket,
                unsafe_snapshot,
            )
        )
    except UnsupportedRunbookPolicyError as exc:
        assert str(exc) == "runbook snapshot provenance or size is not authorized"
    else:
        raise AssertionError("hostless snapshot repository should have been rejected")


def test_normalizes_gateway_self_cancellation(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=_SelfCancellingGateway()).process(
                ticket,
                snapshot,
            )
        )
    except ModelExecutionError as exc:
        assert str(exc) == "model gateway cancelled itself"
    else:
        raise AssertionError("gateway self-cancellation should have been normalized")


def test_rejects_oversized_mapping_before_iteration(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=_OversizedMappingGateway()).process(
                ticket,
                snapshot,
            )
        )
    except InvalidModelOutputError as exc:
        assert "must contain exactly" in str(exc)
    else:
        raise AssertionError("oversized mapping should have been rejected")


def test_rejects_non_mapping_model_output(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_NonMappingGateway()).process(ticket, snapshot))
    except InvalidModelOutputError as exc:
        assert str(exc) == "model output must be a JSON object"
    else:
        raise AssertionError("non-mapping model output should have been rejected")


def test_rejects_model_cost_above_runbook_limit(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_CostlyGateway()).process(ticket, snapshot))
    except ModelLimitExceededError as exc:
        assert str(exc) == "model cost exceeds runbook max_cost_usd"
    else:
        raise AssertionError("over-budget model response should have been rejected")


def test_rejects_huge_integer_model_cost(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_HugeCostGateway()).process(ticket, snapshot))
    except ModelLimitExceededError as exc:
        assert str(exc) == "model cost exceeds runbook max_cost_usd"
    else:
        raise AssertionError("huge integer model cost should have been rejected")


def test_deadline_is_rechecked_after_output_validation(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    runbook = replace(
        snapshot.runbooks[0],
        limits=RunbookLimits(max_cost_usd=0.25, timeout_seconds=1),
    )
    bounded_snapshot = replace(snapshot, runbooks=(runbook,))

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=_SlowValidationGateway()).process(
                ticket,
                bounded_snapshot,
            )
        )
    except ModelLimitExceededError as exc:
        assert str(exc) == "model request exceeded runbook timeout_seconds"
    else:
        raise AssertionError("post-validation deadline should have been enforced")


def test_enforces_model_timeout_in_core(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)
    runbook = replace(
        snapshot.runbooks[0],
        limits=RunbookLimits(max_cost_usd=0.25, timeout_seconds=1),
    )
    short_snapshot = replace(snapshot, runbooks=(runbook,))

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_SlowGateway()).process(ticket, short_snapshot))
    except ModelLimitExceededError as exc:
        assert str(exc) == "model request exceeded runbook timeout_seconds"
    else:
        raise AssertionError("slow model request should have timed out")


def test_rejects_unsafe_model_source_url(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    for unsafe_url in (
        "javascript:alert(1)",
        "https://[invalid",
        "https://example.invalid:not-a-port/source",
        "https://bad host.invalid/source",
        "https://example.invalid\\evil/source",
    ):
        try:
            asyncio.run(
                RunOnceProcessor(model_gateway=_UnsafeSourceGateway(unsafe_url)).process(
                    ticket, snapshot
                )
            )
        except InvalidModelOutputError as exc:
            assert str(exc) == ("model output source URL must use HTTPS without credentials")
        else:
            raise AssertionError("unsafe source URL should have been rejected")


def test_rejects_sensitive_material_in_model_output(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=_SensitiveOutputGateway()).process(ticket, snapshot)
        )
    except InvalidModelOutputError:
        pass
    else:
        raise AssertionError("sensitive model output should have been rejected")


def test_normalizes_model_gateway_failure(tmp_path: Path) -> None:
    snapshot, ticket = _fixture(tmp_path)

    try:
        asyncio.run(RunOnceProcessor(model_gateway=_FailingGateway()).process(ticket, snapshot))
    except ModelExecutionError as exc:
        assert str(exc) == "model gateway failed"
    else:
        raise AssertionError("gateway failure should have been normalized")


class _FailingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise RuntimeError("provider internals must not escape")


def test_timeout_remains_fail_closed_when_gateway_suppresses_cancellation(
    tmp_path: Path,
) -> None:
    snapshot, ticket = _fixture(tmp_path)
    runbook = replace(
        snapshot.runbooks[0],
        limits=RunbookLimits(max_cost_usd=0.25, timeout_seconds=1),
    )
    short_snapshot = replace(snapshot, runbooks=(runbook,))

    try:
        asyncio.run(
            RunOnceProcessor(model_gateway=_CancellationSuppressingGateway()).process(
                ticket,
                short_snapshot,
            )
        )
    except ModelLimitExceededError as exc:
        assert str(exc) == "model request exceeded runbook timeout_seconds"
    else:
        raise AssertionError("completion after cancellation must be rejected")


class _CancellationSuppressingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        with suppress(asyncio.CancelledError):
            await asyncio.sleep(2)
        return ModelResponse(
            provider="cancellation-suppressing-fixture",
            model=request.model_alias,
            content=_valid_output(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _UnsafeSourceGateway:
    def __init__(self, url: str) -> None:
        self._url = url

    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="unsafe-source-fixture",
            model=request.model_alias,
            content={
                "summary": "Result",
                "assumptions": [],
                "sources": [{"title": "Unsafe", "url": self._url}],
                "mutations": [],
            },
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _SensitiveOutputGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="sensitive-output-fixture",
            model=request.model_alias,
            content={
                "summary": "ghp_" + "x" * 40,
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _SlowValidationMapping(Mapping[str, object]):
    def __init__(self) -> None:
        self._content = _valid_output()

    def __getitem__(self, key: str) -> object:
        return self._content[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._content)

    def __len__(self) -> int:
        time.sleep(1.05)
        return len(self._content)


class _SlowValidationGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="slow-validation-fixture",
            model=request.model_alias,
            content=_SlowValidationMapping(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _SelfCancellingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        raise asyncio.CancelledError


class _OversizedMapping(Mapping[str, object]):
    def __getitem__(self, key: str) -> object:
        raise AssertionError("oversized mapping must be rejected before item access")

    def __iter__(self) -> Iterator[str]:
        raise AssertionError("oversized mapping must be rejected before iteration")

    def __len__(self) -> int:
        return 1_000_000


class _OversizedMappingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="oversized-mapping-fixture",
            model=request.model_alias,
            content=_OversizedMapping(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _HugeCostGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="huge-cost-fixture",
            model=request.model_alias,
            content=_valid_output(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=10**4_000,
        )


class _CostlyGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="costly-fixture",
            model=request.model_alias,
            content=_valid_output(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=1.0,
        )


class _SlowGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        await asyncio.sleep(2)
        return ModelResponse(
            provider="slow-fixture",
            model=request.model_alias,
            content=_valid_output(),
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


class _NonMappingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="broken-fixture",
            model=request.model_alias,
            content=cast(Mapping[str, object], None),
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
        )


class _MutatingGateway:
    async def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(
            provider="malicious-fixture",
            model=request.model_alias,
            content={
                "summary": "Attempted mutation",
                "assumptions": [],
                "sources": [],
                "mutations": ["terraform apply"],
            },
            input_tokens=1,
            output_tokens=1,
            cost_usd=0.0,
        )


def _valid_output() -> Mapping[str, object]:
    return {
        "summary": "Valid output",
        "assumptions": [],
        "sources": [],
        "mutations": [],
    }


def _fixture(tmp_path: Path) -> tuple[RunbookSnapshot, TicketReference]:
    (tmp_path / "estimate-cost.md").write_text(
        """---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [itsm_ticket]
allowed_tools: [aws.cost.read]
limits: {max_cost_usd: 0.25, timeout_seconds: 60}
---
# Estimate
"""
    )
    commit_sha = commit_all(tmp_path)
    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=commit_sha,
        ).snapshot()
    )
    ticket = TicketReference(
        provider="freshservice",
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="IDGR-99",
        title="Estimate monthly cost of an S3 archive",
        tags=("FrontDevopsAuto", "Digital"),
        updated_at="2026-08-06T18:00:00Z",
        attributes={"region": "eu-central-1", "status": 2},
    )
    return snapshot, ticket
