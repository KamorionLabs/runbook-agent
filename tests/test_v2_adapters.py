import asyncio
from collections.abc import Mapping
from typing import Any

import pytest

from runbook_agent.agent.ports import PullRequestState, ReviewVote
from runbook_agent.runtime.azure_devops import AzureDevOpsError, AzureDevOpsPullRequests, HttpResult
from runbook_agent.runtime.fresh_tickets import FreshTicketAdapter, FreshTicketError
from runbook_agent.runtime.freshservice import FreshResponse

SECRET = "AKIA" + "ABCDEFGHIJKLMNOP"


class FakeFresh:
    def __init__(self, responses: Mapping[tuple[str, str], FreshResponse]) -> None:
        self.responses = responses
        self.calls: list[tuple[str, str, object]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: Mapping[str, object] | None = None,
    ) -> FreshResponse:
        self.calls.append((method, path, json_body))
        return self.responses[(method, path)]


def ok(body: object, status: int = 200) -> FreshResponse:
    return FreshResponse(status=status, headers={}, body=body)


def test_fresh_read_projects_and_redacts() -> None:
    fresh = FakeFresh(
        {
            ("GET", "/api/v2/tickets/42"): ok(
                {
                    "ticket": {
                        "id": 42,
                        "subject": "Access",
                        "description_text": f"my key {SECRET}",
                        "requester_id": 7,
                        "to_emails": ["someone@example.com"],
                        "tags": ["AgentRunbook"],
                    }
                }
            ),
            ("GET", "/api/v2/tickets/42/conversations"): ok(
                {"conversations": [{"body_text": "Any update?", "private": False, "id": 9}]}
            ),
        }
    )
    ticket = asyncio.run(FreshTicketAdapter(fresh, statuses={}).read("42"))

    assert ticket["subject"] == "Access"
    assert ticket["description_text"] == "[REDACTED]"
    assert "to_emails" not in ticket
    assert ticket["conversations"] == [{"body_text": "Any update?", "private": False}]


def test_fresh_note_is_private_escaped_and_checked() -> None:
    fresh = FakeFresh({("POST", "/api/v2/tickets/42/notes"): ok({}, 201)})
    adapter = FreshTicketAdapter(fresh, statuses={})

    asyncio.run(adapter.add_private_note("42", "Hello <b>\nworld"))

    assert fresh.calls[0][2] == {"body": "<div>Hello &lt;b&gt;<br>world</div>", "private": True}
    for body in ("", f"key {SECRET}", "x" * 20_001):
        with pytest.raises(FreshTicketError):
            asyncio.run(adapter.add_private_note("42", body))
    with pytest.raises(FreshTicketError):
        asyncio.run(adapter.add_private_note("../1", "hi"))


def test_fresh_status_uses_the_allowlist_only() -> None:
    fresh = FakeFresh({("PUT", "/api/v2/tickets/42"): ok({"ticket": {"status": 3}})})
    adapter = FreshTicketAdapter(fresh, statuses={"pending": 3})

    asyncio.run(adapter.set_status("42", "pending"))
    assert fresh.calls[0][2] == {"status": 3}
    with pytest.raises(FreshTicketError):
        asyncio.run(adapter.set_status("42", "closed"))
    with pytest.raises(ValueError):
        FreshTicketAdapter(fresh, statuses={"closed": True})


PROJECT = "11111111-1111-1111-1111-111111111111"
REPO = "22222222-2222-2222-2222-222222222222"
REVIEWER = "33333333-3333-3333-3333-333333333333"
PR = f"{PROJECT}/{REPO}/7"
BASE = f"/{PROJECT}/_apis/git/repositories/{REPO}"
HEAD, MERGE_BASE = "a" * 40, "b" * 40


class FakeAdo:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Mapping[str, str] | None, object]] = []

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: object = None,
    ) -> HttpResult:
        self.calls.append((method, path, params, json_body))
        if path == "/_apis/connectionData":
            assert params is not None and params["api-version"] == "7.1-preview"
            return HttpResult(200, {"authenticatedUser": {"id": REVIEWER}})
        if path == f"{BASE}/pullrequests/7":
            return HttpResult(
                200,
                {
                    "title": "Add WAF rule",
                    "description": "",
                    "status": "active",
                    "isDraft": False,
                    "repository": {"name": "infra-aws"},
                    "createdBy": {"id": "u1", "uniqueName": "dev@example.com", "displayName": "D"},
                    "sourceRefName": "refs/heads/feature/waf",
                    "targetRefName": "refs/heads/master",
                    "lastMergeSourceCommit": {"commitId": HEAD},
                },
            )
        if path == f"/{PROJECT}/_apis/policy/evaluations":
            assert params is not None and params["api-version"] == "7.1-preview.1"
            assert params["artifactId"] == f"vstfs:///CodeReview/CodeReviewId/{PROJECT}/7"
            return HttpResult(
                200,
                {
                    "value": [
                        {
                            "status": "rejected",
                            "configuration": {
                                "isBlocking": True,
                                "type": {"displayName": "Build"},
                                "settings": {"displayName": "plan"},
                            },
                        }
                    ]
                },
            )
        if path == f"{BASE}/pullRequests/7/statuses":
            return HttpResult(
                200,
                {
                    "value": [
                        {"state": "pending", "context": {"genre": "ci", "name": "lint"}},
                        {"state": "succeeded", "context": {"genre": "ci", "name": "lint"}},
                    ]
                },
            )
        if path.endswith("/threads") and method == "GET":
            return HttpResult(
                200,
                {
                    "value": [
                        {
                            "status": "active",
                            "threadContext": {"filePath": "/main.tf"},
                            "comments": [
                                {
                                    "commentType": "text",
                                    "content": "Why?",
                                    "author": {"displayName": "H"},
                                },
                                {"commentType": "system", "content": "voted"},
                            ],
                        },
                        {"comments": [{"commentType": "system", "content": "policy"}]},
                        {"status": "fixed", "comments": [{"commentType": "text", "content": "ok"}]},
                    ]
                },
            )
        if path == f"{BASE}/pullRequests/7/iterations":
            return HttpResult(
                200,
                {
                    "value": [
                        {
                            "id": 2,
                            "sourceRefCommit": {"commitId": HEAD},
                            "commonRefCommit": {"commitId": MERGE_BASE},
                        }
                    ]
                },
            )
        if path.endswith("/iterations/2/changes"):
            return HttpResult(
                200,
                {
                    "changeEntries": [
                        {"item": {"path": "/main.tf"}, "changeType": "edit"},
                        {"item": {"path": "/new.tf"}, "changeType": "add"},
                        {"item": {"path": "/dir", "isFolder": True}, "changeType": "add"},
                    ]
                },
            )
        if path == f"{BASE}/items":
            assert params is not None
            content = {
                ("/main.tf", MERGE_BASE): "a = 1\n",
                ("/main.tf", HEAD): "a = 2\n",
                ("/new.tf", HEAD): "b = 1\n",
            }[(params["path"], params["versionDescriptor.version"])]
            return HttpResult(200, {"content": content})
        if path.endswith("/threads"):
            return HttpResult(200, {})
        if path.endswith(f"/reviewers/{REVIEWER}"):
            return HttpResult(200, {"vote": json_body["vote"]})  # type: ignore[index]
        raise AssertionError(path)


def test_ado_read_builds_a_bounded_diff() -> None:
    pull_request = asyncio.run(AzureDevOpsPullRequests(FakeAdo(), reviewer_id=REVIEWER).read(PR))

    assert pull_request["title"] == "Add WAF rule"
    assert pull_request["changed_files"] == 2
    files = pull_request["files"]
    assert isinstance(files, list)
    assert "-a = 1" in files[0]["diff"] and "+a = 2" in files[0]["diff"]
    assert "+b = 1" in files[1]["diff"]


def test_ado_comments_open_or_resolved_and_votes() -> None:
    ado = FakeAdo()
    adapter = AzureDevOpsPullRequests(ado, reviewer_id=REVIEWER)

    asyncio.run(adapter.comment(PR, "Missing ADR reference.", resolved=False))
    asyncio.run(adapter.comment(PR, "Reviewed: no blocker.", resolved=True))
    asyncio.run(adapter.vote(PR, ReviewVote.WAIT_FOR_AUTHOR))
    asyncio.run(adapter.vote(PR, ReviewVote.APPROVE))

    assert ado.calls[0][3] == {
        "comments": [{"parentCommentId": 0, "content": "Missing ADR reference.", "commentType": 1}],
        "status": 1,
    }
    assert ado.calls[1][3]["status"] == 4  # type: ignore[index]
    votes = [call[3] for call in ado.calls[2:] if call[0] == "PUT"]
    assert votes == [{"vote": -5}, {"vote": 10}]
    assert [call[1] for call in ado.calls].count("/_apis/connectionData") == 1
    with pytest.raises(ValueError):
        asyncio.run(adapter.vote(PR, "merge"))  # type: ignore[arg-type]
    with pytest.raises(AzureDevOpsError):
        asyncio.run(adapter.comment("not/a/pr", "hi", resolved=False))
    with pytest.raises(AzureDevOpsError):
        asyncio.run(adapter.comment(PR, f"token {SECRET}", resolved=False))


def test_ado_info_checks_discussion_and_file_are_provider_neutral() -> None:
    adapter = AzureDevOpsPullRequests(FakeAdo(), reviewer_id=REVIEWER)

    info = asyncio.run(adapter.info(PR))
    checks = asyncio.run(adapter.checks(PR))
    threads = asyncio.run(adapter.discussion(PR))

    assert (info.repository, info.author_login, info.target_branch, info.head_commit) == (
        "infra-aws",
        "dev@example.com",
        "master",
        HEAD,
    )
    assert info.state is PullRequestState.OPEN and not info.is_draft
    assert checks == [
        {"kind": "policy", "name": "Build / plan", "state": "rejected", "blocking": True},
        {
            "kind": "status",
            "name": "ci/lint",
            "state": "succeeded",
            "description": "",
            "blocking": False,
        },
    ]
    assert threads == [
        {"state": "open", "path": "/main.tf", "comments": [{"author": "H", "text": "Why?"}]},
        {"state": "resolved", "path": "", "comments": [{"author": "", "text": "ok"}]},
    ]
    assert asyncio.run(adapter.file(PR, "main.tf", HEAD)) == "a = 2\n"
    with pytest.raises(AzureDevOpsError):
        asyncio.run(adapter.file(PR, "../x", HEAD))


def test_ado_transport_pins_the_organization() -> None:
    from runbook_agent.runtime.azure_devops import UrllibAdoTransport

    for url in (
        "http://dev.azure.com/org",
        "https://evil.example.com",
        "https://dev.azure.com/org/",
    ):
        with pytest.raises(ValueError):
            UrllibAdoTransport(url, lambda: "token")

    class Opener:
        def open(self, request: Any, *, timeout: float) -> Any:
            raise AssertionError("must not be called")

    transport = UrllibAdoTransport("https://dev.azure.com/org", lambda: "t", opener=Opener())
    with pytest.raises(ValueError):
        asyncio.run(transport.request("DELETE", f"{BASE}/x"))
    with pytest.raises(ValueError):
        asyncio.run(transport.request("GET", "/../other"))


def test_a_refused_vote_names_the_status_code_and_type_but_not_the_message() -> None:
    class Refusing:
        async def request(
            self,
            method: str,
            path: str,
            *,
            params: Mapping[str, str] | None = None,
            json_body: object = None,
        ) -> HttpResult:
            if path == "/_apis/connectionData":
                return HttpResult(200, {"authenticatedUser": {"id": REVIEWER}})
            return HttpResult(
                400,
                {
                    "message": "TF401181: secret repository text from main.tf",
                    "typeKey": "InvalidArgumentValueException",
                },
            )

    adapter = AzureDevOpsPullRequests(Refusing(), reviewer_id=REVIEWER)

    with pytest.raises(AzureDevOpsError) as failure:
        asyncio.run(adapter.vote(PR, ReviewVote.WAIT_FOR_AUTHOR))

    assert str(failure.value) == (
        "vote was not recorded (HTTP 400 TF401181 InvalidArgumentValueException)"
    )


def test_the_vote_uses_the_authenticated_identity_and_a_wrong_configured_id_fails_early() -> None:
    ado = FakeAdo()
    asyncio.run(AzureDevOpsPullRequests(ado).vote(PR, ReviewVote.APPROVE))
    assert [call[1] for call in ado.calls][-1] == f"{BASE}/pullRequests/7/reviewers/{REVIEWER}"

    storage_key = "33333333-3333-4333-3333-333333333333"
    for adapter in (
        AzureDevOpsPullRequests(FakeAdo(), reviewer_id=storage_key),
        AzureDevOpsPullRequests(FakeAdo(), actor_ids=frozenset({storage_key})),
    ):
        with pytest.raises(AzureDevOpsError, match="authenticated identity"):
            asyncio.run(adapter.info(PR))
