"""Agent tools generated from the runbook's declared capabilities.

Each tool is bound to the one object of the event: the model cannot choose another
ticket or pull request. Every call goes through the ToolGuard first.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from pydantic_ai import Tool

from runbook_agent.agent.guard import ToolGuard, ToolRefusedError
from runbook_agent.agent.ports import (
    CloudReadPort,
    KnowledgePort,
    KubernetesReadPort,
    PullRequestPort,
    ReadRefusedError,
    ReviewVote,
    TicketPort,
)
from runbook_agent.capabilities import WRITE_TOOLS
from runbook_agent.contracts.runbooks import RunbookMode
from runbook_agent.runbook_policy import is_decision_record_path
from runbook_agent.security import contains_sensitive_material

if TYPE_CHECKING:
    from runbook_agent.review_policy import ApprovalScope

MAX_KNOWLEDGE_CHARACTERS = 100_000
MAX_FILE_CHARACTERS = 100_000
_DONE = "Done."
_REPOSITORY_PATH = re.compile(r"[A-Za-z0-9._@+-][A-Za-z0-9 ._/@+-]{0,399}")
_STALE = (
    "Not recorded: the pull request has a newer commit than the one you reviewed. "
    "Report it; the new commit is reviewed on its own event."
)


def tool_name(capability_tool: str) -> str:
    """Provider-safe tool name: ``ticket.note.private`` becomes ``ticket_note_private``."""

    return capability_tool.replace(".", "_")


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


async def read_pull_request(
    port: PullRequestPort,
    object_id: str,
    *,
    approval_scope: ApprovalScope | None,
    agent_ids: frozenset[str],
) -> dict[str, object]:
    """The pull request as the model sees it, with whether code would let an approval through."""

    content = dict(await port.read(object_id))
    info = await port.info(object_id)
    content["approval_allowed"] = approval_scope is not None and approval_scope.allows(
        info, agent_ids=agent_ids
    )
    return content


def build_tools(
    *,
    allowed_tools: Sequence[str],
    mode: RunbookMode,
    guard: ToolGuard,
    object_id: str,
    tickets: TicketPort | None,
    pull_requests: PullRequestPort | None,
    knowledge: KnowledgePort,
    approval_scope: ApprovalScope | None = None,
    agent_ids: frozenset[str] = frozenset(),
    cloud: CloudReadPort | None = None,
    kubernetes: KubernetesReadPort | None = None,
) -> list[Tool[Any]]:
    """Tools for exactly *allowed_tools*, sorted by name so that the prompt prefix is stable.

    In proposal mode, write tools require approval: pydantic-ai stops the run on the exact
    call and the caller resumes it once a human has decided.
    """

    def require[T](port: T | None, name: str) -> T:
        if port is None:
            raise ToolRefusedError(f"no adapter configured for {name}")
        return port

    async def ticket_read() -> str:
        """Read the ticket again: fields, tags and public conversation."""
        guard.authorize("ticket.read", {})
        return canonical_json(await require(tickets, "tickets").read(object_id))

    async def ticket_note_private(body: str) -> str:
        """Add a private note (visible to agents only) to the ticket."""
        guard.authorize("ticket.note.private", {"body": body})
        await require(tickets, "tickets").add_private_note(object_id, body)
        return _DONE

    async def ticket_status_set(status: str) -> str:
        """Set the ticket status, using a status name the runbook asks for."""
        guard.authorize("ticket.status.set", {"status": status})
        await require(tickets, "tickets").set_status(object_id, status)
        return _DONE

    async def pull_request_read() -> str:
        """Read the pull request again: metadata, head commit, changed files and diff."""
        guard.authorize("pull_request.read", {})
        port = require(pull_requests, "pull requests")
        return canonical_json(
            await read_pull_request(
                port, object_id, approval_scope=approval_scope, agent_ids=agent_ids
            )
        )

    async def pull_request_checks() -> str:
        """Read merge requirements and CI results: name, state, and whether each blocks."""
        guard.authorize("pull_request.checks", {})
        port = require(pull_requests, "pull requests")
        return canonical_json(list(await port.checks(object_id)))

    async def pull_request_discussion() -> str:
        """Read the existing review threads: open or resolved, file and comments."""
        guard.authorize("pull_request.discussion", {})
        port = require(pull_requests, "pull requests")
        return canonical_json(list(await port.discussion(object_id)))

    async def pull_request_file(path: str) -> str:
        """Read one repository file at the pull request's current head, by relative path."""
        guard.authorize("pull_request.file", {"path": path})
        if not _REPOSITORY_PATH.fullmatch(path) or ".." in path.split("/"):
            raise ToolRefusedError("repository path is invalid")
        port = require(pull_requests, "pull requests")
        info = await port.info(object_id)
        content = await port.file(object_id, path, info.head_commit)
        if content is None:
            return "[binary or missing file]"
        if contains_sensitive_material(content):
            return "[file redacted: secret-like content]"
        return content[:MAX_FILE_CHARACTERS]

    async def pull_request_comment(body: str, head_commit: str, resolved: bool = False) -> str:
        """Add a review comment about head_commit, the commit you reviewed. resolved=true for
        a summary that must not hold the merge back (an approval's review); false for a
        finding the author has to address."""
        guard.authorize(
            "pull_request.comment",
            {"body": body, "head_commit": head_commit, "resolved": "true" if resolved else "false"},
        )
        port = require(pull_requests, "pull requests")
        if (await port.info(object_id)).head_commit != head_commit:
            return _STALE
        await port.comment(object_id, body, resolved=resolved)
        return _DONE

    async def pull_request_vote(vote: ReviewVote, head_commit: str) -> str:
        """Vote on the pull request for head_commit, the commit you reviewed. approve is
        only possible when the pull request reports approval_allowed."""
        guard.authorize("pull_request.vote", {"vote": vote.value, "head_commit": head_commit})
        port = require(pull_requests, "pull requests")
        info = await port.info(object_id)
        if vote is ReviewVote.APPROVE and (
            approval_scope is None or not approval_scope.allows(info, agent_ids=agent_ids)
        ):
            raise ToolRefusedError("approval is outside the configured scope")
        if info.head_commit != head_commit:
            return _STALE
        await port.vote(object_id, vote)
        return _DONE

    async def cloud_read(
        account: str,
        service: str,
        operation: str,
        parameters: dict[str, Any] | None = None,
        region: str | None = None,
    ) -> str:
        """Call one read-only cloud API operation on a configured account. On AWS, service
        and operation are boto3 client and method names (service "ec2", operation
        "describe_instances"); parameters are the operation's keyword arguments."""
        arguments = canonical_json(parameters or {})
        guard.authorize(
            "cloud.read",
            {
                "account": account,
                "service": service,
                "operation": operation,
                "parameters": arguments,
                "region": region or "",
            },
        )
        port = require(cloud, "cloud reads")
        try:
            result = await port.call(account, service, operation, parameters or {}, region)
        except ReadRefusedError as error:
            return f"Refused: {error}"
        return canonical_json(result)

    async def kubernetes_read(
        cluster: str,
        api_version: str,
        resource: str,
        namespace: str | None = None,
        name: str | None = None,
        label_selector: str | None = None,
        log: bool = False,
    ) -> str:
        """Get or list Kubernetes objects on a configured cluster: api_version "v1" or
        "<group>/<version>", resource in plural ("pods", "deployments"). log=true returns
        the last lines of one named pod's log."""
        guard.authorize(
            "kubernetes.read",
            {
                "cluster": cluster,
                "api_version": api_version,
                "resource": resource,
                "namespace": namespace or "",
                "name": name or "",
                "label_selector": label_selector or "",
                "log": "true" if log else "false",
            },
        )
        port = require(kubernetes, "kubernetes reads")
        try:
            result = await port.read(
                cluster,
                api_version,
                resource,
                namespace=namespace,
                name=name,
                label_selector=label_selector,
                log=log,
            )
        except ReadRefusedError as error:
            return f"Refused: {error}"
        return result if isinstance(result, str) else canonical_json(result)

    async def knowledge_read(path: str) -> str:
        """Read a decision record or runbook of the knowledge repository by relative path."""
        guard.authorize("knowledge.read", {"path": path})
        if not is_decision_record_path(path):
            raise ToolRefusedError("knowledge path is invalid")
        try:
            content = await knowledge.read(path)
        except ReadRefusedError as error:
            return f"Refused: {error}"
        return content[:MAX_KNOWLEDGE_CHARACTERS]

    functions: dict[str, Callable[..., Any]] = {
        "ticket.read": ticket_read,
        "ticket.note.private": ticket_note_private,
        "ticket.status.set": ticket_status_set,
        "pull_request.read": pull_request_read,
        "pull_request.checks": pull_request_checks,
        "pull_request.discussion": pull_request_discussion,
        "pull_request.file": pull_request_file,
        "pull_request.comment": pull_request_comment,
        "pull_request.vote": pull_request_vote,
        "knowledge.read": knowledge_read,
        "cloud.read": cloud_read,
        "kubernetes.read": kubernetes_read,
    }
    targets = {
        "cloud.read": ("Accounts", cloud.accounts() if cloud else ()),
        "kubernetes.read": ("Clusters", kubernetes.clusters() if kubernetes else ()),
    }

    def description(name: str) -> str | None:
        if name not in targets:
            return None
        label, names = targets[name]
        doc = " ".join((functions[name].__doc__ or "").split())
        return f"{doc} {label}: {', '.join(names) or 'none configured'}."

    unknown = sorted(set(allowed_tools) - set(functions))
    if unknown:
        raise ToolRefusedError("runbook declares tools without an agent implementation")
    return [
        Tool(
            functions[name],
            name=tool_name(name),
            description=description(name),
            takes_ctx=False,
            max_retries=1,
            requires_approval=mode is RunbookMode.PROPOSAL and name in WRITE_TOOLS,
        )
        for name in sorted(set(allowed_tools))
    ]
