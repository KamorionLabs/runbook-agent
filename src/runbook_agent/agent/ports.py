"""Ports used by the agent tools. Adapters bind them to Freshservice, Azure DevOps, Git."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class ReviewVote(StrEnum):
    """Provider-neutral votes. ``approve`` is only cast inside the configured approval scope."""

    APPROVE = "approve"
    WAIT_FOR_AUTHOR = "wait_for_author"
    NO_VOTE = "no_vote"


class PullRequestState(StrEnum):
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class PullRequestInfo:
    """What every forge adapter reports about a pull request, without its content."""

    repository: str
    author_id: str
    author_login: str
    source_branch: str
    target_branch: str
    head_commit: str
    is_draft: bool
    state: PullRequestState


class TicketPort(Protocol):
    async def read(self, object_id: str) -> Mapping[str, object]: ...

    async def add_private_note(self, object_id: str, body: str) -> None: ...

    async def set_status(self, object_id: str, status: str) -> None:
        """The adapter maps *status* through its own allowlist and refuses anything else."""
        ...


class PullRequestPort(Protocol):
    """One forge (Azure DevOps, GitHub, GitLab...). Content it returns is untrusted."""

    async def info(self, object_id: str) -> PullRequestInfo: ...

    async def read(self, object_id: str) -> Mapping[str, object]:
        """Metadata, changed files and a bounded diff of ``head_commit`` against the base."""
        ...

    async def checks(self, object_id: str) -> Sequence[Mapping[str, object]]:
        """Merge requirements and CI results: name, state, and whether it blocks the merge."""
        ...

    async def discussion(self, object_id: str) -> Sequence[Mapping[str, object]]:
        """Human review threads: open or resolved, file path, comments."""
        ...

    async def file(self, object_id: str, path: str, commit: str) -> str | None:
        """One file of the repository at *commit*; ``None`` for a binary or missing file."""
        ...

    async def comment(self, object_id: str, body: str, *, resolved: bool) -> None:
        """A review comment; *resolved* ones do not hold the merge back."""
        ...

    async def vote(self, object_id: str, vote: ReviewVote) -> None: ...


class KnowledgePort(Protocol):
    async def read(self, path: str) -> str:
        """Read one Markdown file of the knowledge repository at its pinned commit."""
        ...


class AdapterError(RuntimeError):
    """An adapter failure whose message names the step, never the content: safe to log."""


class ReadRefusedError(RuntimeError):
    """A read the adapter refuses; the message is safe to show the model."""


class CloudReadPort(Protocol):
    """Read-only calls to a cloud provider's API, on accounts named by the configuration."""

    def accounts(self) -> Sequence[str]: ...

    async def call(
        self,
        account: str,
        service: str,
        operation: str,
        parameters: Mapping[str, object],
        region: str | None,
    ) -> Mapping[str, object]: ...


class KubernetesReadPort(Protocol):
    """Read-only Kubernetes API calls on clusters named by the configuration."""

    def clusters(self) -> Sequence[str]: ...

    async def read(
        self,
        cluster: str,
        api_version: str,
        resource: str,
        *,
        namespace: str | None,
        name: str | None,
        label_selector: str | None,
        log: bool,
    ) -> object: ...
