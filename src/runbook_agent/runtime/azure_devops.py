"""Azure DevOps pull requests behind the agent's PullRequestPort.

The agent reads the pull request, its changed files and a bounded unified diff built from
file contents at the merge base and at the source commit, the branch policy evaluations and
statuses, the human review threads, and single files at a commit. It comments (open or
closed threads) and votes; whether an approval is allowed is decided above this adapter.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

from runbook_agent.agent.ports import AdapterError, PullRequestInfo, PullRequestState, ReviewVote
from runbook_agent.runtime.fresh_http import _NoRedirect
from runbook_agent.security import contains_sensitive_material

API_VERSION = "7.1"
CONNECTION_API_VERSION = "7.1-preview"
POLICY_API_VERSION = "7.1-preview.1"
AZURE_DEVOPS_SCOPE = "499b84ac-1321-427f-aa17-267ca6975798/.default"
MAX_RESPONSE_BYTES = 2_000_000
MAX_FILES = 30
MAX_FILE_DIFF = 20_000
MAX_TOTAL_DIFF = 150_000
MAX_COMMENT = 20_000
MAX_CHECKS = 100
MAX_THREADS = 100
MAX_THREAD_COMMENT = 2_000
MAX_DISCUSSION = 100_000
_GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_OBJECT_ID = re.compile(rf"({_GUID})/({_GUID})/([1-9][0-9]{{0,9}})")
_ORG_URL = re.compile(r"https://dev\.azure\.com/[A-Za-z0-9][A-Za-z0-9-]{0,49}")
_VOTES = {ReviewVote.APPROVE: 10, ReviewVote.WAIT_FOR_AUTHOR: -5, ReviewVote.NO_VOTE: 0}
_STATES = {
    "active": PullRequestState.OPEN,
    "completed": PullRequestState.MERGED,
    "abandoned": PullRequestState.CLOSED,
}
_THREAD_OPEN = frozenset({"active", "pending"})
_THREAD_ACTIVE, _THREAD_CLOSED = 1, 4


class AzureDevOpsError(AdapterError):
    """Controlled failure. Messages never include repository content."""


@dataclass(frozen=True, slots=True)
class HttpResult:
    status: int
    body: object


class AdoTransport(Protocol):
    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: object = None,
    ) -> HttpResult: ...


class UrllibAdoTransport:
    def __init__(
        self,
        organization_url: str,
        token: Callable[[], str],
        *,
        opener: Any = None,
        timeout_seconds: float = 30,
    ) -> None:
        if not _ORG_URL.fullmatch(organization_url):
            raise ValueError("Azure DevOps organization URL is invalid")
        self._base = organization_url
        self._token = token
        self._opener = opener or build_opener(ProxyHandler({}), _NoRedirect())
        self._timeout = timeout_seconds

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: object = None,
    ) -> HttpResult:
        return await asyncio.to_thread(self._request, method, path, params, json_body)

    def _request(
        self,
        method: str,
        path: str,
        params: Mapping[str, str] | None,
        json_body: object,
    ) -> HttpResult:
        if method not in {"GET", "POST", "PUT"} or not path.startswith("/") or ".." in path:
            raise ValueError("Azure DevOps method or path is invalid")
        query = urlencode({"api-version": API_VERSION, **(params or {})})
        data = None if json_body is None else json.dumps(json_body).encode()
        request = Request(
            f"{self._base}{path}?{query}",
            data=data,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": f"Bearer {self._token()}",
                "Content-Type": "application/json",
                "User-Agent": "runbook-agent/0.2",
            },
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return _result(response.status, response.read(MAX_RESPONSE_BYTES + 1))
        except HTTPError as response:
            with response:
                return _result(response.code, response.read(MAX_RESPONSE_BYTES + 1))
        except (OSError, TimeoutError) as exc:
            raise AzureDevOpsError("Azure DevOps transport failed") from exc


_ERROR_CODE = re.compile(r"\b(?:TF|VS)[0-9]{4,6}\b")
_TYPE_KEY = re.compile(r"[A-Za-z]{1,80}")


def _failure(response: HttpResult) -> str:
    """HTTP status plus Azure DevOps' error code and type key: never the message text."""

    parts = [f"HTTP {response.status}"]
    body = response.body if isinstance(response.body, Mapping) else {}
    message = body.get("message")
    code = _ERROR_CODE.search(message) if isinstance(message, str) else None
    if code:
        parts.append(code.group(0))
    type_key = body.get("typeKey")
    if isinstance(type_key, str) and _TYPE_KEY.fullmatch(type_key):
        parts.append(type_key)
    return " ".join(parts)


def _result(status: int, raw: bytes) -> HttpResult:
    if len(raw) > MAX_RESPONSE_BYTES:
        raise AzureDevOpsError("Azure DevOps response is too large")
    try:
        return HttpResult(status=status, body=json.loads(raw) if raw else {})
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AzureDevOpsError("Azure DevOps response is not JSON") from exc


class AzureDevOpsPullRequests:
    def __init__(
        self,
        transport: AdoTransport,
        *,
        reviewer_id: str | None = None,
        actor_ids: frozenset[str] = frozenset(),
    ) -> None:
        """The agent votes as the identity its token authenticates, read from connectionData.

        A configured *reviewer_id*, and *actor_ids* when given, must name that identity:
        a mismatch fails the run before any write instead of at the vote."""

        if reviewer_id is not None and not re.fullmatch(_GUID, reviewer_id):
            raise ValueError("reviewer id is invalid")
        self._transport = transport
        self._configured_reviewer_id = reviewer_id
        self._actor_ids = actor_ids
        self._reviewer_id: str | None = None

    async def identity(self) -> str:
        if self._reviewer_id is None:
            data = await self._get("/_apis/connectionData", {"api-version": CONNECTION_API_VERSION})
            identity = _plain(_mapping(data.get("authenticatedUser")).get("id"))
            if not re.fullmatch(_GUID, identity):
                raise AzureDevOpsError("authenticated identity id is invalid")
            if self._configured_reviewer_id not in (None, identity):
                raise AzureDevOpsError("configured reviewer_id is not the authenticated identity")
            if self._actor_ids and identity not in self._actor_ids:
                raise AzureDevOpsError("agent_actor_ids do not include the authenticated identity")
            self._reviewer_id = identity
        return self._reviewer_id

    async def info(self, object_id: str) -> PullRequestInfo:
        project, repository, number = _parse(object_id)
        await self.identity()
        pull_request = await self._get(
            f"/{project}/_apis/git/repositories/{repository}/pullrequests/{number}"
        )
        author = _mapping(pull_request.get("createdBy"))
        return PullRequestInfo(
            repository=_plain(_mapping(pull_request.get("repository")).get("name")),
            author_id=_plain(author.get("id")),
            author_login=_plain(author.get("uniqueName")),
            source_branch=_branch(pull_request.get("sourceRefName")),
            target_branch=_branch(pull_request.get("targetRefName")),
            head_commit=_commit(pull_request.get("lastMergeSourceCommit")),
            is_draft=pull_request.get("isDraft") is True,
            state=_STATES.get(str(pull_request.get("status")), PullRequestState.CLOSED),
        )

    async def read(self, object_id: str) -> Mapping[str, object]:
        project, repository, number = _parse(object_id)
        base = f"/{project}/_apis/git/repositories/{repository}"
        pull_request = await self._get(f"{base}/pullrequests/{number}")
        iterations = await self._get(f"{base}/pullRequests/{number}/iterations")
        values = iterations.get("value")
        if not isinstance(values, list) or not values or not isinstance(values[-1], Mapping):
            raise AzureDevOpsError("pull request has no iteration")
        last = values[-1]
        head = _commit(last.get("sourceRefCommit"))
        merge_base = _commit(last.get("commonRefCommit"))
        changes = await self._get(
            f"{base}/pullRequests/{number}/iterations/{last.get('id')}/changes",
            {"$top": str(MAX_FILES * 4)},
        )
        entries = [
            entry
            for entry in changes.get("changeEntries", [])
            if isinstance(entry, Mapping)
            and isinstance(entry.get("item"), Mapping)
            and not entry["item"].get("isFolder")
        ]
        files: list[dict[str, object]] = []
        total = 0
        for entry in entries[:MAX_FILES]:
            path = str(entry["item"].get("path", ""))
            change = str(entry.get("changeType", ""))
            diff = await self._diff(base, path, change, merge_base, head)
            if total + len(diff) > MAX_TOTAL_DIFF:
                diff = "[diff omitted: size budget reached]"
            total += len(diff)
            files.append({"path": path, "change": change, "diff": diff})
        author = _mapping(pull_request.get("createdBy"))
        return {
            "id": number,
            "repository": _plain(_mapping(pull_request.get("repository")).get("name")),
            "title": _text(pull_request.get("title")),
            "description": _text(pull_request.get("description")),
            "author": {
                "id": _plain(author.get("id")),
                "login": _plain(author.get("uniqueName")),
                "name": _plain(author.get("displayName")),
            },
            "source_branch": _branch(pull_request.get("sourceRefName")),
            "target_branch": _branch(pull_request.get("targetRefName")),
            "state": _STATES.get(str(pull_request.get("status")), PullRequestState.CLOSED).value,
            "is_draft": pull_request.get("isDraft") is True,
            "head_commit": head,
            "changed_files": len(entries),
            "files": files,
        }

    async def checks(self, object_id: str) -> Sequence[Mapping[str, object]]:
        project, repository, number = _parse(object_id)
        evaluations = await self._get(
            f"/{project}/_apis/policy/evaluations",
            {
                "artifactId": f"vstfs:///CodeReview/CodeReviewId/{project}/{number}",
                "api-version": POLICY_API_VERSION,
            },
        )
        statuses = await self._get(
            f"/{project}/_apis/git/repositories/{repository}/pullRequests/{number}/statuses"
        )
        checks: list[dict[str, object]] = []
        for evaluation in _values(evaluations):
            configuration = _mapping(evaluation.get("configuration"))
            names = (
                _mapping(configuration.get("type")).get("displayName"),
                _mapping(configuration.get("settings")).get("displayName"),
            )
            checks.append(
                {
                    "kind": "policy",
                    "name": " / ".join(_plain(name) for name in names if _plain(name)),
                    "state": _plain(evaluation.get("status")),
                    "blocking": configuration.get("isBlocking") is True,
                }
            )
        latest: dict[str, dict[str, object]] = {}
        for status in _values(statuses):
            context = _mapping(status.get("context"))
            name = "/".join(
                _plain(part) for part in (context.get("genre"), context.get("name")) if part
            )
            latest[name] = {
                "kind": "status",
                "name": name,
                "state": _plain(status.get("state")),
                "description": _text(status.get("description"))[:500],
                "blocking": False,
            }
        return [*checks, *latest.values()][:MAX_CHECKS]

    async def discussion(self, object_id: str) -> Sequence[Mapping[str, object]]:
        project, repository, number = _parse(object_id)
        threads = await self._get(
            f"/{project}/_apis/git/repositories/{repository}/pullRequests/{number}/threads"
        )
        result: list[dict[str, object]] = []
        total = 0
        for thread in _values(threads):
            if thread.get("isDeleted") is True:
                continue
            comments = [
                {
                    "author": _plain(_mapping(comment.get("author")).get("displayName")),
                    "text": _text(comment.get("content"))[:MAX_THREAD_COMMENT],
                }
                for comment in thread.get("comments", [])
                if isinstance(comment, Mapping)
                and comment.get("commentType") == "text"
                and comment.get("isDeleted") is not True
            ]
            if not comments:
                continue
            total += sum(len(str(comment["text"])) for comment in comments)
            if total > MAX_DISCUSSION or len(result) >= MAX_THREADS:
                break
            result.append(
                {
                    "state": "open" if thread.get("status") in _THREAD_OPEN else "resolved",
                    "path": _plain(_mapping(thread.get("threadContext")).get("filePath")),
                    "comments": comments,
                }
            )
        return result

    async def file(self, object_id: str, path: str, commit: str) -> str | None:
        project, repository, _ = _parse(object_id)
        if not re.fullmatch(r"[0-9a-f]{40}", commit) or ".." in path.split("/"):
            raise AzureDevOpsError("file request is invalid")
        content = await self._content(
            f"/{project}/_apis/git/repositories/{repository}", "/" + path.lstrip("/"), commit
        )
        return content or None

    async def comment(self, object_id: str, body: str, *, resolved: bool) -> None:
        project, repository, number = _parse(object_id)
        if not body.strip() or len(body) > MAX_COMMENT or contains_sensitive_material(body):
            raise AzureDevOpsError("comment body is invalid")
        response = await self._transport.request(
            "POST",
            f"/{project}/_apis/git/repositories/{repository}/pullRequests/{number}/threads",
            json_body={
                "comments": [{"parentCommentId": 0, "content": body, "commentType": 1}],
                "status": _THREAD_CLOSED if resolved else _THREAD_ACTIVE,
            },
        )
        if response.status not in {200, 201}:
            raise AzureDevOpsError(f"comment was not created ({_failure(response)})")

    async def vote(self, object_id: str, vote: ReviewVote) -> None:
        project, repository, number = _parse(object_id)
        value = _VOTES[ReviewVote(vote)]
        reviewer_id = await self.identity()
        response = await self._transport.request(
            "PUT",
            f"/{project}/_apis/git/repositories/{repository}/pullRequests/{number}"
            f"/reviewers/{reviewer_id}",
            json_body={"vote": value},
        )
        if response.status != 200 or not isinstance(response.body, Mapping):
            raise AzureDevOpsError(f"vote was not recorded ({_failure(response)})")
        if response.body.get("vote") != value:
            raise AzureDevOpsError("vote was not persisted")

    async def _diff(self, base: str, path: str, change: str, merge_base: str, head: str) -> str:
        before = "" if "add" in change else await self._content(base, path, merge_base)
        after = "" if "delete" in change else await self._content(base, path, head)
        if before is None or after is None:
            return "[binary or unreadable file]"
        lines = difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a{path}",
            tofile=f"b{path}",
        )
        diff = "".join(lines)
        if contains_sensitive_material(diff):
            return "[diff redacted: secret-like content]"
        return diff[:MAX_FILE_DIFF]

    async def _content(self, base: str, path: str, commit: str) -> str | None:
        response = await self._transport.request(
            "GET",
            f"{base}/items",
            params={
                "path": path,
                "versionDescriptor.version": commit,
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                "$format": "json",
            },
        )
        if response.status == 404:
            return ""
        if response.status != 200 or not isinstance(response.body, Mapping):
            raise AzureDevOpsError(f"file content request failed ({_failure(response)})")
        metadata = response.body.get("contentMetadata")
        if isinstance(metadata, Mapping) and metadata.get("isBinary"):
            return None
        content = response.body.get("content")
        return content if isinstance(content, str) else None

    async def _get(self, path: str, params: Mapping[str, str] | None = None) -> Mapping[str, Any]:
        for delay in (0.5, 1.0, 2.0, None):
            response = await self._transport.request("GET", path, params=params)
            if response.status in {429, 500, 502, 503, 504} and delay is not None:
                await asyncio.sleep(delay)
                continue
            if response.status != 200 or not isinstance(response.body, Mapping):
                raise AzureDevOpsError(f"Azure DevOps request failed ({_failure(response)})")
            return response.body
        raise AzureDevOpsError("retry budget exhausted")


def _parse(object_id: str) -> tuple[str, str, str]:
    match = _OBJECT_ID.fullmatch(object_id)
    if match is None:
        raise AzureDevOpsError("pull request id is invalid")
    project, repository, number = match.groups()
    return quote(project), quote(repository), number


def _commit(value: object) -> str:
    commit = value.get("commitId") if isinstance(value, Mapping) else None
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise AzureDevOpsError("pull request iteration commit is invalid")
    return commit


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _values(body: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    values = body.get("value")
    if not isinstance(values, list):
        return []
    return [value for value in values if isinstance(value, Mapping)]


def _plain(value: object) -> str:
    return value[:256] if isinstance(value, str) else ""


def _branch(value: object) -> str:
    return _plain(value).removeprefix("refs/heads/")


def _text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "[REDACTED]" if contains_sensitive_material(value) else value[:MAX_COMMENT]
