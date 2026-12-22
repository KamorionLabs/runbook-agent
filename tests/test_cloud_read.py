import asyncio
import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from runbook_agent.agent.executor import AgentExecutor
from runbook_agent.contracts.events import AgentEvent, EventSource
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookLimits, RunbookMode
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.runtime import cloud_read
from runbook_agent.runtime.cloud_read import (
    AwsAccount,
    AwsReader,
    CloudReadError,
    EksCluster,
    EksReader,
)

ROLE = "arn:aws:iam::111122223333:role/agent-read"
FAKE_ACCESS_KEY = "AKIAABCDEFGHIJKLMNOP"  # gitleaks:allow
ACCOUNTS = {"int": AwsAccount(ROLE, "eu-central-1"), "prd": AwsAccount(ROLE, "eu-central-1")}


class Sts:
    def __init__(self) -> None:
        self.calls = 0

    def assume_role(self, **kwargs: Any) -> Mapping[str, Any]:
        self.calls += 1
        assert kwargs["RoleArn"] == ROLE
        return {
            "Credentials": {
                "AccessKeyId": "id",
                "SecretAccessKey": "secret",
                "SessionToken": "session",
                "Expiration": datetime.now(UTC) + timedelta(minutes=15),
            }
        }


class Client:
    class meta:  # noqa: N801
        method_to_api_mapping = {"describe_instances": "DescribeInstances", "get_role": "GetRole"}

    def describe_instances(self, **kwargs: Any) -> Mapping[str, Any]:
        return {
            "Reservations": [{"InstanceId": "i-1", "Note": FAKE_ACCESS_KEY}],
            "ResponseMetadata": {"RequestId": "r"},
            "Filters": kwargs.get("Filters"),
        }

    def get_role(self, **kwargs: Any) -> Mapping[str, Any]:
        error = Exception("User is not authorized")
        error.response = {"Error": {"Code": "AccessDenied"}}  # type: ignore[attr-defined]
        raise error


def reader(sts: Sts | None = None) -> AwsReader:
    return AwsReader(sts or Sts(), ACCOUNTS, client_factory=lambda service, region, creds: Client())


def test_aws_reads_strip_metadata_redact_and_cache_credentials() -> None:
    sts = Sts()
    aws = reader(sts)
    filters = [{"Name": "tag:env", "Values": ["int"]}]

    first = asyncio.run(aws.call("int", "ec2", "describe_instances", {"Filters": filters}, None))
    asyncio.run(aws.call("int", "ec2", "describe_instances", {}, "eu-west-3"))

    result = first["result"]
    assert isinstance(result, dict) and "ResponseMetadata" not in result
    assert result["Reservations"][0]["Note"] == "[REDACTED]"
    assert result["Filters"] == filters
    assert sts.calls == 1


def test_aws_errors_are_returned_to_the_model() -> None:
    result = asyncio.run(reader().call("int", "iam", "get_role", {"RoleName": "x"}, None))

    assert result["error"] == "AccessDenied"


@pytest.mark.parametrize(
    ("account", "service", "operation", "region"),
    [
        ("int", "s3", "put_object", None),
        ("int", "ec2", "terminate_instances", None),
        ("int", "secretsmanager", "get_secret_value", None),
        ("int", "ecr", "get_authorization_token", None),
        ("int", "kms", "decrypt", None),
        ("int", "sts", "get_caller_identity", None),
        ("int", "s3", "generate_presigned_url", None),
        ("int", "ec2", "describe_vpcs", None),
        ("int", "ec2", "describe_instances", "Frankfurt"),
        ("dev", "ec2", "describe_instances", None),
    ],
)
def test_aws_refuses_anything_but_configured_reads(
    account: str, service: str, operation: str, region: str | None
) -> None:
    with pytest.raises(CloudReadError):
        asyncio.run(reader().call(account, service, operation, {}, region))


def test_unknown_account_names_the_configured_ones() -> None:
    with pytest.raises(CloudReadError, match="int, prd"):
        asyncio.run(reader().call("dev", "ec2", "describe_instances", {}, None))


class Eks:
    def describe_cluster(self, name: str) -> Mapping[str, Any]:
        return {
            "cluster": {
                "endpoint": "https://cluster.example",
                "certificateAuthority": {"data": base64.b64encode(b"CA").decode()},
            }
        }


def eks(monkeypatch: pytest.MonkeyPatch, calls: list[tuple[str, str]], body: bytes) -> EksReader:
    monkeypatch.setattr(cloud_read, "_eks_token", lambda cluster, region, creds: "k8s-token")

    def transport(url: str, token: str, ca: str, accept: str) -> tuple[int, bytes]:
        assert token == "k8s-token" and ca == "CA"
        calls.append((url, accept))
        return 200, body

    return EksReader(
        reader(),
        {"int": EksCluster("k8s-int", "int", "eu-central-1")},
        eks_factory=lambda region, creds: Eks(),
        transport=transport,
    )


def test_kubernetes_paths_and_managed_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    body = json.dumps(
        {"items": [{"metadata": {"name": "web", "managedFields": [{"x": 1}]}}]}
    ).encode()
    client = eks(monkeypatch, calls, body)

    listed = asyncio.run(
        client.read(
            "int",
            "apps/v1",
            "deployments",
            namespace="app-int",
            name=None,
            label_selector="app=web",
            log=False,
        )
    )
    asyncio.run(
        client.read(
            "int", "v1", "nodes", namespace=None, name="ip-10-0-0-1", label_selector=None, log=False
        )
    )

    assert listed == {"items": [{"metadata": {"name": "web"}}]}
    assert calls[0][0] == (
        "https://cluster.example/apis/apps/v1/namespaces/app-int/deployments"
        "?limit=200&labelSelector=app%3Dweb"
    )
    assert calls[1][0] == "https://cluster.example/api/v1/nodes/ip-10-0-0-1"


def test_kubernetes_logs_come_from_one_named_pod(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str]] = []
    client = eks(monkeypatch, calls, b"line 1\nline 2\n")

    text = asyncio.run(
        client.read(
            "int", "v1", "pods", namespace="ns", name="web-0", label_selector=None, log=True
        )
    )

    assert text == "line 1\nline 2\n"
    assert calls == [
        ("https://cluster.example/api/v1/namespaces/ns/pods/web-0/log?tailLines=300", "text/plain")
    ]


@pytest.mark.parametrize(
    ("cluster", "api_version", "resource", "namespace", "name", "log"),
    [
        ("int", "v1", "secrets", "ns", None, False),
        ("int", "v1", "pods", None, None, True),
        ("int", "v1", "pods", "../x", None, False),
        ("int", "apps", "deployments", None, None, False),
        ("prd", "v1", "pods", None, None, False),
    ],
)
def test_kubernetes_refusals(
    monkeypatch: pytest.MonkeyPatch,
    cluster: str,
    api_version: str,
    resource: str,
    namespace: str | None,
    name: str | None,
    log: bool,
) -> None:
    client = eks(monkeypatch, [], b"{}")
    with pytest.raises(CloudReadError):
        asyncio.run(
            client.read(
                cluster,
                api_version,
                resource,
                namespace=namespace,
                name=name,
                label_selector=None,
                log=log,
            )
        )


def test_tools_show_targets_and_return_refusals_to_the_model() -> None:
    runbook = RunbookDefinition(
        name="diagnose",
        version="1",
        capability="ticket.handle",
        trigger_tag="AgentRunbook",
        object_types=(TicketObjectType.ITSM_TICKET,),
        allowed_tools=("cloud.read", "ticket.read"),
        limits=RunbookLimits(max_cost_usd=1.0, timeout_seconds=60),
        instructions="Diagnose.",
        decision_records=(),
        steps=("Diagnose",),
        mode=RunbookMode.AUTONOMOUS,
    )
    event = AgentEvent(
        source=EventSource.FRESHSERVICE,
        object_type=TicketObjectType.ITSM_TICKET,
        object_id="1",
        trigger="AgentRunbook",
        occurred_at="2026-12-22T08:00:00Z",
    )
    seen: dict[str, Any] = {}

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        if not seen:
            seen["description"] = next(
                tool.description for tool in info.function_tools if tool.name == "cloud_read"
            )
            call = {"account": "int", "service": "ec2", "operation": "delete_vpc"}
            return ModelResponse(parts=[ToolCallPart("cloud_read", call)])
        seen["return"] = messages[-1].parts[0].content  # type: ignore[union-attr]
        report = {
            "summary": "s",
            "steps": [{"step": "Diagnose", "status": "done", "evidence": "e"}],
        }
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, report)])

    class Tickets:
        async def read(self, object_id: str) -> Mapping[str, object]:
            return {"id": object_id}

    asyncio.run(
        AgentExecutor(
            model_for_alias=lambda alias: FunctionModel(respond),
            knowledge=None,  # type: ignore[arg-type]
            tickets=Tickets(),  # type: ignore[arg-type]
            cloud=reader(),
        ).run(runbook=runbook, event=event)
    )

    assert seen["description"].endswith("Accounts: int, prd.")
    assert str(seen["return"]).startswith("Refused: operation is not a read operation")
