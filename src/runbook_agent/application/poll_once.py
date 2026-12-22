"""One bounded sequential poll suitable for a CronJob invocation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, TypeVar

from runbook_agent.application.run_once import RunOnceProcessor, derive_run_id
from runbook_agent.contracts.runbooks import RunbookSnapshot
from runbook_agent.contracts.ticketing import TicketReference
from runbook_agent.runtime.async_utils import run_sync_daemon
from runbook_agent.runtime.storage import ClaimRecord, ClaimState

_T = TypeVar("_T")


class PollTicketing(Protocol):
    async def list_candidates(self, trigger_tag: str) -> Sequence[TicketReference]: ...
    async def claim(self, ticket: TicketReference, run_id: str) -> bool: ...
    async def result_published(self, ticket: TicketReference, run_id: str) -> bool: ...
    async def publish_result(self, ticket: TicketReference, body: str) -> None: ...
    async def mark_done(self, ticket: TicketReference) -> None: ...
    async def mark_error(self, ticket: TicketReference) -> None: ...


class Claims(Protocol):
    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool: ...
    def transition(
        self, run_id: str, state: ClaimState, metadata: Mapping[str, object]
    ) -> None: ...
    def load(self, run_id: str) -> ClaimRecord: ...


class Audits(Protocol):
    def write(
        self,
        run_id: str,
        record: Mapping[str, object],
        *,
        now: datetime | None = None,
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class PollSummary:
    processed: int
    succeeded: int
    failed: int
    skipped: int
    deadline_reached: bool


class PollOnceRunner:
    def __init__(
        self,
        *,
        ticketing: PollTicketing,
        claims: Claims,
        audits: Audits,
        processor: RunOnceProcessor,
        snapshot: RunbookSnapshot,
        evidence_reader: Callable[[TicketReference], Mapping[str, object]],
        deadline_seconds: int,
        deadline_at: float | None = None,
        trigger_tag: str = "FrontDevopsAuto",
        max_batch: int = 3,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        if not 1 <= deadline_seconds <= 1_800:
            raise ValueError("poll deadline must be between 1 and 1800 seconds")
        if not trigger_tag or len(trigger_tag) > 64 or not 1 <= max_batch <= 3:
            raise ValueError("poll trigger or batch size is invalid")
        self._ticketing = ticketing
        self._claims = claims
        self._audits = audits
        self._processor = processor
        self._snapshot = snapshot
        self._evidence_reader = evidence_reader
        self._deadline_seconds = deadline_seconds
        self._deadline_at = deadline_at
        self._trigger_tag = trigger_tag
        self._max_batch = max_batch
        self._clock = clock
        self._now = now

    async def run(self) -> PollSummary:
        deadline = self._deadline_at or (self._clock() + self._deadline_seconds)
        processed = succeeded = failed = skipped = 0
        deadline_reached = False
        try:
            candidates = tuple(
                await asyncio.wait_for(
                    self._ticketing.list_candidates(self._trigger_tag),
                    timeout=max(0.001, deadline - self._clock()),
                )
            )[: self._max_batch]
        except TimeoutError:
            return PollSummary(0, 0, 0, 0, True)

        for ticket in candidates:
            if self._clock() >= deadline:
                deadline_reached = True
                break
            claimed_run_id = ticket.attributes.get("claimed_run_id")
            recovering = (
                isinstance(claimed_run_id, str)
                and len(claimed_run_id) == 64
                and all(character in "0123456789abcdef" for character in claimed_run_id)
            )
            if recovering:
                assert isinstance(claimed_run_id, str)
                run_id = claimed_run_id
            else:
                run_id = derive_run_id(ticket, self._snapshot)
            metadata = {
                "ticket_id": ticket.object_id,
                "runbook_commit_sha": self._snapshot.commit_sha,
            }
            claimed_source = False
            storage_claimed = False
            publication_attempted = False
            published = False
            terminal = False
            try:
                claimed_source = await asyncio.wait_for(
                    self._ticketing.claim(ticket, run_id),
                    timeout=max(0.001, deadline - self._clock()),
                )
                if not claimed_source:
                    skipped += 1
                    await self._audit(
                        run_id,
                        {**metadata, "status": "source_claim_rejected"},
                        deadline,
                    )
                    continue
                processed += 1
                storage_claimed = await self._sync(
                    self._claims.claim, run_id, metadata, deadline=deadline
                )
                if not storage_claimed and not recovering:
                    skipped += 1
                    await self._audit(
                        run_id,
                        {**metadata, "status": "duplicate_claim"},
                        deadline,
                    )
                    continue
                if recovering:
                    claim_record = await self._sync(self._claims.load, run_id, deadline=deadline)
                    if claim_record.metadata != metadata:
                        raise RuntimeError("persisted claim metadata mismatch")
                    if claim_record.state is ClaimState.SUCCEEDED:
                        await asyncio.wait_for(
                            self._ticketing.mark_done(ticket),
                            timeout=max(0.001, deadline - self._clock()),
                        )
                        terminal = True
                        await self._audit(
                            run_id,
                            {**metadata, "status": "recovered_succeeded"},
                            deadline,
                        )
                        succeeded += 1
                        continue
                    if claim_record.state is ClaimState.FAILED:
                        await asyncio.wait_for(
                            self._ticketing.mark_error(ticket),
                            timeout=max(0.001, deadline - self._clock()),
                        )
                        terminal = True
                        await self._audit(
                            run_id,
                            {**metadata, "status": "recovered_failed"},
                            deadline,
                        )
                        failed += 1
                        continue
                if recovering and await asyncio.wait_for(
                    self._ticketing.result_published(ticket, run_id),
                    timeout=max(0.001, deadline - self._clock()),
                ):
                    await self._sync(
                        self._claims.transition,
                        run_id,
                        ClaimState.SUCCEEDED,
                        metadata,
                        deadline=deadline,
                    )
                    await asyncio.wait_for(
                        self._ticketing.mark_done(ticket),
                        timeout=max(0.001, deadline - self._clock()),
                    )
                    terminal = True
                    await self._audit(
                        run_id,
                        {**metadata, "status": "recovered_succeeded"},
                        deadline,
                    )
                    succeeded += 1
                    continue
                evidence = await self._sync(self._evidence_reader, ticket, deadline=deadline)
                if self._clock() >= deadline:
                    raise TimeoutError
                result = await asyncio.wait_for(
                    self._processor.process(ticket, self._snapshot, evidence=evidence),
                    timeout=max(0.001, deadline - self._clock()),
                )
                publication = json.dumps(
                    {
                        "kind": "runbook-agent-result",
                        "version": 1,
                        "run_id": result.run_id,
                        "runbook_commit_sha": result.runbook_commit_sha,
                        "output": result.output,
                    },
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                publication_attempted = True
                await asyncio.wait_for(
                    self._ticketing.publish_result(ticket, publication),
                    timeout=max(0.001, deadline - self._clock()),
                )
                published = True
                await self._sync(
                    self._claims.transition,
                    run_id,
                    ClaimState.SUCCEEDED,
                    metadata,
                    deadline=deadline,
                )
                await asyncio.wait_for(
                    self._ticketing.mark_done(ticket),
                    timeout=max(0.001, deadline - self._clock()),
                )
                terminal = True
                await self._audit(
                    run_id,
                    {
                        **metadata,
                        "status": "succeeded",
                        "capability": result.capability,
                        "output": result.output,
                    },
                    deadline,
                )
                succeeded += 1
            except Exception as exc:
                failed += 1
                if claimed_source and not publication_attempted and not terminal:
                    if storage_claimed:
                        with contextlib.suppress(Exception):
                            await self._sync(
                                self._claims.transition,
                                run_id,
                                ClaimState.FAILED,
                                metadata,
                                deadline=deadline,
                            )
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            self._ticketing.mark_error(ticket),
                            timeout=max(0.001, deadline - self._clock()),
                        )
                if published and not terminal:
                    status = "published_not_terminal"
                elif publication_attempted:
                    status = "publication_ambiguous"
                else:
                    status = "failed"
                with contextlib.suppress(Exception):
                    await self._audit(
                        run_id,
                        {
                            **metadata,
                            "status": status,
                            "error_type": type(exc).__name__,
                        },
                        deadline,
                    )
            if self._clock() >= deadline:
                deadline_reached = True
                break
        return PollSummary(processed, succeeded, failed, skipped, deadline_reached)

    async def _sync(
        self,
        function: Callable[..., _T],
        *args: Any,
        deadline: float,
        **kwargs: Any,
    ) -> _T:
        return await run_sync_daemon(
            max(0.001, deadline - self._clock()),
            function,
            *args,
            **kwargs,
        )

    async def _audit(self, run_id: str, record: Mapping[str, object], deadline: float) -> None:
        kwargs: dict[str, datetime | None] = {"now": self._now() if self._now else None}
        await self._sync(self._audits.write, run_id, record, deadline=deadline, **kwargs)
