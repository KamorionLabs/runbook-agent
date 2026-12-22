import asyncio
import json
import time
from dataclasses import replace
from datetime import date, timedelta
from io import BytesIO
from typing import Any, cast

import pytest

from runbook_agent.contracts.model_gateway import ModelMessage, ModelRequest
from runbook_agent.runtime.aws import (
    BedrockGateway,
    CostExplorerReader,
    ProviderExecutionError,
    ProviderThrottledError,
    ProviderValidationError,
)


class FakeSTS:
    def __init__(self) -> None:
        self.role: str | None = None

    def assume_role(self, **kwargs: Any) -> dict[str, Any]:
        self.role = kwargs["RoleArn"]
        return {
            "Credentials": {
                "AccessKeyId": "x",
                "SecretAccessKey": "y",
                "SessionToken": "z",
            }
        }


class FakeCE:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def get_cost_and_usage(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"ResultsByTime": [{"TimePeriod": kwargs["TimePeriod"], "Groups": []}]}

    def get_dimension_values(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"DimensionValues": [{"Value": "AmazonEC2"}]}


def test_cost_reader_assumes_only_configured_role_and_bounds_queries() -> None:
    sts, ce = FakeSTS(), FakeCE()
    reader = CostExplorerReader(
        sts,
        ce_factory=lambda credentials, region: ce,
        role_arn="arn:aws:iam::111122223333:role/CostRead",
    )

    result = reader.cost_and_usage(
        start=date(2026, 8, 1), end=date(2026, 8, 6), granularity="DAILY", dimension="SERVICE"
    )

    assert sts.role == "arn:aws:iam::111122223333:role/CostRead"
    assert result["ResultsByTime"]
    assert ce.calls[0]["GroupBy"] == [{"Type": "DIMENSION", "Key": "SERVICE"}]


def test_cost_reader_rejects_oversized_window_and_unknown_dimension() -> None:
    reader = CostExplorerReader(FakeSTS(), ce_factory=lambda c, r: FakeCE(), role_arn="role")
    with pytest.raises(ProviderValidationError):
        reader.cost_and_usage(
            start=date.today() - timedelta(days=367),
            end=date.today(),
            granularity="DAILY",
            dimension="LINKED_ACCOUNT_NAME",
        )


class FakeBedrock:
    def __init__(self, payload: object | None = None, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.call: dict[str, Any] | None = None

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.call = kwargs
        if self.error:
            raise self.error
        raw = json.dumps(self.payload).encode()
        return {"body": BytesIO(raw)}


class BlockingBody:
    def read(self, _size: int = -1) -> bytes:
        time.sleep(5)
        return b"{}"


class BlockingBodyBedrock:
    def invoke_model(self, **_kwargs: Any) -> dict[str, Any]:
        return {"body": BlockingBody()}


def request() -> ModelRequest:
    return ModelRequest(
        model_alias="reasoning.primary",
        messages=(ModelMessage(role="user", content="bounded"),),
        output_schema={"type": "object"},
        max_cost_usd=2,
        timeout_seconds=10,
    )


def test_bedrock_gateway_uses_configured_model_and_accounts_cost() -> None:
    provider = FakeBedrock(
        {
            "id": "msg_bdrk_01",
            "model": "configured-id",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"summary": "ok", "assumptions": [], "sources": [], "mutations": []}
                    ),
                }
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
    )
    gateway = BedrockGateway(
        provider,
        model_id="configured-id",
        input_usd_per_mtok=3,
        output_usd_per_mtok=15,
    )

    response = asyncio.run(gateway.complete(request()))

    assert provider.call and provider.call["modelId"] == "configured-id"
    assert response.content["summary"] == "ok"
    assert response.cost_usd == pytest.approx(0.0006)


def test_bedrock_gateway_bounds_non_cooperative_body_read() -> None:
    gateway = BedrockGateway(
        BlockingBodyBedrock(),
        model_id="configured-id",
        input_usd_per_mtok=3,
        output_usd_per_mtok=15,
    )
    started = time.monotonic()

    with pytest.raises(ProviderExecutionError, match="read timed out"):
        asyncio.run(gateway.complete(replace(request(), timeout_seconds=cast(Any, 0.05))))

    assert time.monotonic() - started < 0.5


def test_bedrock_gateway_places_system_messages_in_top_level_system() -> None:
    provider = FakeBedrock(
        {
            "id": "msg_bdrk_01",
            "model": "configured-id",
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {"summary": "ok", "assumptions": [], "sources": [], "mutations": []}
                    ),
                }
            ],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 20},
        }
    )
    gateway = BedrockGateway(
        provider,
        model_id="configured-id",
        input_usd_per_mtok=3,
        output_usd_per_mtok=15,
    )
    system = ModelMessage(role="system", content="trusted runbook instructions")
    user = ModelMessage(role="user", content="ticket evidence")

    asyncio.run(gateway.complete(replace(request(), messages=(system, user))))

    assert provider.call
    body = json.loads(provider.call["body"])
    assert body["messages"] == [{"role": "user", "content": "ticket evidence"}]
    assert "trusted runbook instructions" in body["system"]


def test_bedrock_gateway_rejects_unaffordable_request_before_provider_call() -> None:
    provider = FakeBedrock()
    gateway = BedrockGateway(
        provider,
        model_id="configured-id",
        input_usd_per_mtok=1_000,
        output_usd_per_mtok=1_000,
    )

    with pytest.raises(ProviderValidationError, match="budget"):
        asyncio.run(gateway.complete(replace(request(), max_cost_usd=0.000001)))

    assert provider.call is None


def test_bedrock_gateway_rejects_large_or_malformed_response() -> None:
    provider = FakeBedrock({"content": [{"text": "x" * 1_100_000}], "usage": {}})
    with pytest.raises(ProviderValidationError):
        asyncio.run(
            BedrockGateway(
                provider, model_id="m", input_usd_per_mtok=1, output_usd_per_mtok=1
            ).complete(request())
        )


def test_bedrock_gateway_normalizes_throttle_without_provider_details() -> None:
    error = RuntimeError("sensitive provider details")
    error.response = {"Error": {"Code": "ThrottlingException"}}  # type: ignore[attr-defined]
    gateway = BedrockGateway(
        FakeBedrock(error=error), model_id="m", input_usd_per_mtok=1, output_usd_per_mtok=1
    )
    with pytest.raises(ProviderThrottledError, match="throttled"):
        asyncio.run(gateway.complete(request()))
