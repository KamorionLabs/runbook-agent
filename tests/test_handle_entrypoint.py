import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.models import parse_model_routes
from runbook_agent.application.handle_message import Disposition, QueueMessage
from runbook_agent.runtime import handle_entrypoint
from runbook_agent.runtime.config import ConfigurationError
from runbook_agent.runtime.handle_entrypoint import Clients, compose, load_config
from runbook_agent.runtime.storage import ConditionFailedError, ObjectMissingError, StoredObject
from tests.git_helpers import commit_all

ROUTES = parse_model_routes(
    json.dumps(
        {
            "default": "agent",
            "routes": {
                "agent": {
                    "provider": "openai-compatible",
                    "model": "m",
                    "auth": "gateway",
                    "base_url": "https://gateway.example.com/v1",
                }
            },
        }
    )
)


def eks(**overrides: object) -> dict[str, object]:
    config: dict[str, object] = {
        "profile": "eks",
        "region": "eu-central-1",
        "queue": {"url": "https://sqs.eu-central-1.amazonaws.com/000000000000/agent-events"},
        "storage": {"bucket": "agent-state"},
        "runbooks": {
            "repository": "https://example.invalid/fixtures/runbooks.git",
            "commit_sha": "a" * 40,
            "checkout_dir": "/work/runbooks",
        },
        "model_routes_file": "/etc/runbook-agent/models.json",
        "approvals": {"approve_tag": "AgentApproved", "reject_tag": "AgentRejected"},
        "agent_actor_ids": ["9000001"],
        "freshservice": {
            "base_url": "https://example.freshservice.com",
            "api_key_file": "/var/run/secrets/fresh/api-key",
            "statuses": {"pending": 3},
        },
    }
    config.update(overrides)
    return config


CLOUD = {"aws": {"accounts": {"int": {"role_arn": "arn:aws:iam::111122223333:role/agent-read"}}}}
CLUSTERS = {"clusters": {"int": {"provider": "eks", "name": "k8s-int", "account": "int"}}}


def aks(**overrides: object) -> dict[str, object]:
    config = eks(
        profile="aks",
        queue={"namespace": "example.servicebus.windows.net", "name": "agent-events"},
        storage={"account_url": "https://example.blob.core.windows.net", "container": "agent"},
        entra={"mode": "workload-identity"},
        azure_devops={
            "organization_url": "https://dev.azure.com/example",
            "reviewer_id": "33333333-3333-3333-3333-333333333333",
        },
    )
    del config["region"]
    config.update(overrides)
    return config


def test_valid_profiles() -> None:
    assert load_config(json.dumps(eks())).profile.value == "eks"
    assert load_config(json.dumps(aks())).profile.value == "aks"
    federated = eks(
        entra={"mode": "aws-outbound-federation", "tenant_id": "t", "client_id": "c"},
        azure_devops={
            "organization_url": "https://dev.azure.com/example",
            "reviewer_id": "33333333-3333-3333-3333-333333333333",
        },
    )
    assert load_config(json.dumps(federated)).azure_devops is not None
    scoped = aks(pull_requests={"approve": {"authors": ["Dev@Example.com"]}})
    scope = load_config(json.dumps(scoped)).approval_scope
    assert scope is not None and scope.authors == frozenset({"dev@example.com"})
    assert load_config(json.dumps(aks())).approval_scope is None
    reads = load_config(json.dumps(eks(cloud=CLOUD, kubernetes=CLUSTERS)))
    assert reads.aws_accounts["int"].region == "eu-central-1"
    assert reads.eks_clusters["int"].name == "k8s-int"
    key = "arn:aws:kms:eu-central-1:111122223333:alias/agent-state"
    with_key = load_config(json.dumps(eks(storage={"bucket": "agent-state", "kms_key_id": key})))
    assert with_key.storage["kms_key_id"] == key


def test_s3_writes_use_the_configured_key() -> None:
    from runbook_agent.runtime.storage import S3ObjectStore

    calls: list[dict[str, object]] = []

    class Client:
        def put_object(self, **kwargs: object) -> dict[str, object]:
            calls.append(kwargs)
            return {}

        def get_object(self, **kwargs: object) -> dict[str, object]:
            raise AssertionError

    key = "arn:aws:kms:eu-central-1:111122223333:key/11111111-1111-1111-1111-111111111111"
    S3ObjectStore(Client(), bucket="b", kms_key_id=key).put("k", b"x", content_type="text/plain")
    S3ObjectStore(Client(), bucket="b").put("k", b"x", content_type="text/plain")

    assert calls[0]["ServerSideEncryption"] == "aws:kms"
    assert calls[0]["SSEKMSKeyId"] == key
    assert "ServerSideEncryption" not in calls[1]


@pytest.mark.parametrize(
    "config",
    [
        eks(unknown=1),
        eks(agent_actor_ids=[]),
        eks(entra={"mode": "workload-identity"}),
        eks(region=None),
        eks(queue={"namespace": "x", "name": "y"}),
        eks(storage={"bucket": "agent-state", "kms_key_id": "alias/agent-state"}),
        eks(storage={"bucket": "agent-state", "other": "x"}),
        eks(model_routes_file="relative.json"),
        eks(
            runbooks={
                "repository": "r",
                "commit_sha": "a" * 40,
                "checkout_dir": "/w",
                "path": "../outside",
            }
        ),
        eks(azure_devops={"organization_url": "https://dev.azure.com/x", "reviewer_id": "x"}),
        eks(approvals={"approve_tag": "Same", "reject_tag": "Same"}),
        aks(entra={"mode": "aws-outbound-federation", "tenant_id": "t", "client_id": "c"}),
        aks(storage={"account_url": "http://example.blob.core.windows.net", "container": "c"}),
        aks(max_run_seconds=10),
        aks(pull_requests={"approve": {}}),
        aks(pull_requests={"approve": {"authors": ["a"]}, "merge": {}}),
        eks(pull_requests={"approve": {"authors": ["a"]}}),
        aks(cloud=CLOUD),
        eks(kubernetes=CLUSTERS),
        eks(cloud={"gcp": {}}),
        eks(cloud={"aws": {"accounts": {"int": {"role_arn": "arn:aws:iam::1:role/x"}}}}),
        eks(cloud=CLOUD, kubernetes={"clusters": {"int": {"provider": "gke", "name": "c"}}}),
        eks(
            cloud=CLOUD,
            kubernetes={"clusters": {"x": {"provider": "eks", "name": "c", "account": "prd"}}},
        ),
    ],
)
def test_invalid_configurations_fail_closed(config: dict[str, object]) -> None:
    with pytest.raises((ConfigurationError, ValueError)):
        load_config(json.dumps(config))


class MemoryObjects:
    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, int]] = {}

    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        content_encoding: str | None = None,
        if_absent: bool = False,
        if_match: str | None = None,
    ) -> None:
        if if_absent and key in self.objects:
            raise ConditionFailedError("exists")
        if if_match is not None and f"v{self.objects.get(key, (b'', 0))[1]}" != if_match:
            raise ConditionFailedError("changed")
        self.objects[key] = (body, self.objects.get(key, (b"", 0))[1] + 1)

    def get(self, key: str, *, max_bytes: int) -> StoredObject:
        if key not in self.objects:
            raise ObjectMissingError("missing")
        body, version = self.objects[key]
        return StoredObject(body, f"v{version}")

    def delete(self, key: str) -> None:
        self.objects.pop(key, None)


class OneMessage:
    def __init__(self, body: bytes) -> None:
        self.messages = [QueueMessage(body, "r1", 1)]
        self.deleted: list[str] = []

    def receive_one(self) -> QueueMessage | None:
        return self.messages.pop(0) if self.messages else None

    def delete(self, receipt: str) -> None:
        self.deleted.append(receipt)

    def retry_later(self, receipt: str) -> None:
        raise AssertionError("no retry expected")


class FakeTickets:
    notes: list[str] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def read(self, object_id: str) -> Mapping[str, object]:
        return {"id": object_id, "subject": "Access request"}

    async def add_private_note(self, object_id: str, body: str) -> None:
        FakeTickets.notes.append(body)

    async def set_status(self, object_id: str, status: str) -> None:
        raise AssertionError("not declared")


RUNBOOK = """---
name: handle-access-request
version: "1"
capability: ticket.handle
trigger_tag: AgentRunbook
object_types: [itsm_ticket]
allowed_tools: [ticket.note.private, ticket.read, knowledge.read]
limits: {max_cost_usd: 1, timeout_seconds: 60}
decision_records: [decisions/ADR-001 Access.md]
steps: [Read the ticket, Post the proposed answer as a private note]
---
# Handle an access request

Read the ticket, then propose an answer in a private note.
"""


def test_end_to_end_proposal_on_a_pinned_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "runbooks").mkdir()
    (tmp_path / "runbooks" / "handle.md").write_text(RUNBOOK)
    (tmp_path / "decisions").mkdir()
    (tmp_path / "decisions" / "ADR-001 Access.md").write_text("Read-only access first.")
    commit = commit_all(tmp_path)
    config = load_config(
        json.dumps(
            eks(
                runbooks={
                    "repository": "https://example.invalid/fixtures/runbooks.git",
                    "commit_sha": commit,
                    "checkout_dir": str(tmp_path),
                }
            )
        )
    )

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        assert "Read-only access first." in (info.instructions or "")
        return ModelResponse(
            parts=[ToolCallPart("ticket_note_private", {"body": "Granted read-only."}, "c1")]
        )

    monkeypatch.setattr(
        handle_entrypoint, "build_model", lambda route, entra=None: FunctionModel(respond)
    )
    monkeypatch.setattr("runbook_agent.runtime.fresh_tickets.FreshTicketAdapter", FakeTickets)
    objects = MemoryObjects()
    queue = OneMessage(
        json.dumps(
            {
                "version": "1",
                "source": "freshservice",
                "object_type": "itsm_ticket",
                "object_id": "42",
                "trigger": "AgentRunbook",
                "occurred_at": "2026-12-19T08:00:00Z",
                "actor_id": "2000123",
            }
        ).encode()
    )
    handler = compose(
        config,
        Clients(queue=queue, objects=objects, entra=None),
        routes=ROUTES,
        read_secret=lambda path: "test-key",
    )

    outcome = __import__("asyncio").run(handler.handle_one())
    assert outcome is Disposition.AWAITING_APPROVAL
    assert queue.deleted == ["r1"]
    assert FakeTickets.notes == []
    assert any(key.startswith("pending/") for key in objects.objects)
    assert any(key.startswith("claims/") for key in objects.objects)


def _main_config(tmp_path: Path, **runbooks: object) -> dict[str, str]:
    routes = tmp_path / "models.json"
    routes.write_text(
        json.dumps(
            {
                "default": "agent",
                "routes": {
                    "agent": {
                        "provider": "openai-compatible",
                        "model": "m",
                        "auth": "gateway",
                        "base_url": "https://gateway.example.com/v1",
                    }
                },
            }
        )
    )
    document = eks(
        model_routes_file=str(routes),
        runbooks={
            "repository": "https://example.invalid/fixtures/runbooks.git",
            "checkout_dir": str(tmp_path / "runbooks"),
            **runbooks,
        },
    )
    del document["freshservice"]
    document["entra"] = {"mode": "aws-outbound-federation", "tenant_id": "t", "client_id": "c"}
    document["azure_devops"] = {"organization_url": "https://dev.azure.com/org"}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(document))
    return {"RUNBOOK_AGENT_CONFIG": str(path), "RUNBOOK_AGENT_STARTUP_BACKOFF_SECONDS": "7"}


def test_a_failure_after_receiving_leaves_the_message_to_the_queue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "runbooks").mkdir()
    queue = OneMessage(b'{"version": "1"}')
    monkeypatch.setattr(
        handle_entrypoint,
        "build_clients",
        lambda config: Clients(queue=queue, objects=MemoryObjects(), entra=object()),  # type: ignore[arg-type]
    )
    slept: list[float] = []

    code = handle_entrypoint.main(_main_config(tmp_path), sleep=slept.append)

    assert code == 1
    assert queue.messages == []
    assert queue.deleted == []
    assert slept == []
    assert json.loads(capsys.readouterr().err)["phase"] == "handling"


def test_a_failure_before_receiving_backs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_identity(config: object) -> Clients:
        raise ConfigurationError("identity unavailable")

    monkeypatch.setattr(handle_entrypoint, "build_clients", no_identity)
    slept: list[float] = []

    code = handle_entrypoint.main(_main_config(tmp_path), sleep=slept.append)

    assert code == 1
    assert slept == [7.0]
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "phase": "startup",
        "reason": "ConfigurationError",
        "detail": "identity unavailable",
    }


def test_an_empty_queue_ends_the_job_without_composing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    queue = OneMessage(b"")
    queue.messages.clear()
    monkeypatch.setattr(
        handle_entrypoint,
        "build_clients",
        lambda config: Clients(queue=queue, objects=MemoryObjects(), entra=None),
    )

    assert handle_entrypoint.main(_main_config(tmp_path), sleep=lambda _: None) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "ok", "disposition": "empty"}


@pytest.mark.parametrize(
    ("value", "expected"), [(None, 300.0), ("x", 300.0), ("-5", 0.0), ("99999", 3600.0)]
)
def test_startup_backoff_is_bounded(value: str | None, expected: float) -> None:
    environment = {} if value is None else {"RUNBOOK_AGENT_STARTUP_BACKOFF_SECONDS": value}
    assert handle_entrypoint._backoff(environment) == expected


def test_include_must_contain_the_runbook_path() -> None:
    document = eks()
    document["runbooks"] = {**document["runbooks"], "path": "runbooks", "include": ["brain"]}  # type: ignore[dict-item]
    with pytest.raises(ConfigurationError, match="include"):
        load_config(json.dumps(document))
