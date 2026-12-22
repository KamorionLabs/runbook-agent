"""Git forge contract."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class PullRequestRequest:
    """Provider-neutral request for a reviewable pull request."""

    repository: str
    base_branch: str
    branch: str
    title: str
    description: str
    changed_paths: Sequence[str]
    metadata: Mapping[str, str]


@dataclass(frozen=True, slots=True)
class PullRequestResult:
    """Normalized pull request result."""

    provider: str
    identifier: str
    url: str


class GitProvider(Protocol):
    """Minimal forge operations exposed to the core."""

    async def create_pull_request(self, request: PullRequestRequest) -> PullRequestResult: ...
