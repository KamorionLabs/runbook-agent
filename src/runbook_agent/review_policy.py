"""Which pull requests the agent may approve.

Configuration, not runbook: a runbook says when a review is good enough, the operator says
whose changes an approval may let through. The scope is applied by code on every approve
vote, whatever the forge. Without a scope, the agent never approves.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase

from runbook_agent.agent.ports import PullRequestInfo, PullRequestState

_PATTERN = re.compile(r"[A-Za-z0-9*?._/@+-]{1,200}")
_KEYS = frozenset({"authors", "repositories", "target_branches"})
MAX_ENTRIES = 200


class ApprovalScopeError(ValueError):
    """The approval scope configuration is invalid."""


@dataclass(frozen=True, slots=True)
class ApprovalScope:
    """Every non-empty criterion must match; at least one criterion is required.

    *authors* are author ids or logins, compared case-insensitively. *repositories* and
    *target_branches* are shell-style patterns (``*``, ``?``), case-sensitive.
    """

    authors: frozenset[str] = frozenset()
    repositories: tuple[str, ...] = ()
    target_branches: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        entries = (*self.authors, *self.repositories, *self.target_branches)
        if not entries or len(entries) > MAX_ENTRIES:
            raise ApprovalScopeError("approval scope needs at least one criterion")
        if not all(_PATTERN.fullmatch(entry) for entry in entries):
            raise ApprovalScopeError("approval scope entry is invalid")

    @classmethod
    def from_config(cls, value: object) -> ApprovalScope | None:
        if value is None:
            return None
        if not isinstance(value, Mapping) or not set(value) <= _KEYS:
            raise ApprovalScopeError("approval scope has unknown keys")

        def strings(key: str) -> tuple[str, ...]:
            items = value.get(key, [])
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise ApprovalScopeError(f"approval scope {key} must be a list of strings")
            return tuple(items)

        return cls(
            authors=frozenset(author.lower() for author in strings("authors")),
            repositories=strings("repositories"),
            target_branches=strings("target_branches"),
        )

    def allows(self, pull_request: PullRequestInfo, *, agent_ids: frozenset[str]) -> bool:
        identities = {pull_request.author_id.lower(), pull_request.author_login.lower()} - {""}
        if (
            pull_request.state is not PullRequestState.OPEN
            or pull_request.is_draft
            or not identities
            or identities & {agent.lower() for agent in agent_ids}
        ):
            return False
        if self.authors and not identities & self.authors:
            return False
        if self.repositories and not any(
            fnmatchcase(pull_request.repository, pattern) for pattern in self.repositories
        ):
            return False
        return not self.target_branches or any(
            fnmatchcase(pull_request.target_branch, pattern) for pattern in self.target_branches
        )
