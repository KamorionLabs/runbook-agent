"""Bounded read-only AWS Cost Explorer and Bedrock adapters."""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import Callable, Mapping
from datetime import date
from typing import Any, BinaryIO, Protocol, cast

from runbook_agent.contracts.model_gateway import ModelRequest, ModelResponse
from runbook_agent.runtime.async_utils import run_sync_daemon


class ProviderValidationError(ValueError):
    """Provider input or response violated a runtime bound."""


class ProviderThrottledError(RuntimeError):
    """A provider applied rate limiting."""


class ProviderExecutionError(RuntimeError):
    """A provider operation failed without exposing provider details."""


class STSClient(Protocol):
    def assume_role(self, **kwargs: Any) -> Mapping[str, Any]: ...


class CostExplorerClient(Protocol):
    def get_cost_and_usage(self, **kwargs: Any) -> Mapping[str, Any]: ...
    def get_dimension_values(self, **kwargs: Any) -> Mapping[str, Any]: ...


class CostExplorerReader:
    """Run fixed, read-only Cost Explorer queries through one configured role."""

    _DIMENSIONS = frozenset({"SERVICE", "LINKED_ACCOUNT", "REGION", "USAGE_TYPE"})
    _GRANULARITIES = frozenset({"DAILY", "MONTHLY"})

    def __init__(
        self,
        sts: STSClient,
        *,
        ce_factory: Callable[[Mapping[str, str], str], CostExplorerClient],
        role_arn: str,
    ) -> None:
        if not role_arn:
            raise ProviderValidationError("configured Cost Explorer role is required")
        self._sts = sts
        self._factory = ce_factory
        self._role_arn = role_arn

    def _client(self) -> CostExplorerClient:
        try:
            response = self._sts.assume_role(
                RoleArn=self._role_arn,
                RoleSessionName="runbook-agent-cost-read",
                DurationSeconds=900,
            )
            raw = response["Credentials"]
            if not isinstance(raw, Mapping):
                raise KeyError
            credentials = {
                "aws_access_key_id": str(raw["AccessKeyId"]),
                "aws_secret_access_key": str(raw["SecretAccessKey"]),
                "aws_session_token": str(raw["SessionToken"]),
            }
        except Exception as exc:
            raise ProviderExecutionError("unable to assume configured cost-read role") from exc
        return self._factory(credentials, "us-east-1")

    def cost_and_usage(
        self,
        *,
        start: date,
        end: date,
        granularity: str,
        dimension: str,
    ) -> Mapping[str, Any]:
        _validate_cost_query(start, end, granularity, dimension, self._DIMENSIONS)
        try:
            return self._client().get_cost_and_usage(
                TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
                Granularity=granularity,
                Metrics=["UnblendedCost"],
                GroupBy=[{"Type": "DIMENSION", "Key": dimension}],
            )
        except ProviderExecutionError:
            raise
        except Exception as exc:
            raise ProviderExecutionError("Cost Explorer query failed") from exc

    def dimension_values(self, *, start: date, end: date, dimension: str) -> Mapping[str, Any]:
        _validate_cost_query(start, end, "DAILY", dimension, self._DIMENSIONS)
        try:
            return self._client().get_dimension_values(
                TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
                Dimension=dimension,
                Context="COST_AND_USAGE",
                MaxResults=100,
            )
        except ProviderExecutionError:
            raise
        except Exception as exc:
            raise ProviderExecutionError("Cost Explorer dimension query failed") from exc


def _validate_cost_query(
    start: date,
    end: date,
    granularity: str,
    dimension: str,
    dimensions: frozenset[str],
) -> None:
    days = (end - start).days
    if not 1 <= days <= 366:
        raise ProviderValidationError("Cost Explorer window must be between 1 and 366 days")
    if granularity not in CostExplorerReader._GRANULARITIES:
        raise ProviderValidationError("unsupported Cost Explorer granularity")
    if dimension not in dimensions:
        raise ProviderValidationError("unsupported Cost Explorer dimension")


class BedrockClient(Protocol):
    def invoke_model(self, **kwargs: Any) -> Mapping[str, Any]: ...


class BedrockGateway:
    """Strict JSON Bedrock gateway with deployment-owned model and pricing."""

    def __init__(
        self,
        client: BedrockClient,
        *,
        model_id: str,
        input_usd_per_mtok: float,
        output_usd_per_mtok: float,
        max_response_bytes: int = 1_000_000,
        max_tokens: int = 200_000,
    ) -> None:
        if not model_id:
            raise ProviderValidationError("configured Bedrock model is required")
        if min(input_usd_per_mtok, output_usd_per_mtok) <= 0:
            raise ProviderValidationError("configured Bedrock prices must be positive")
        self._client = client
        self._model_id = model_id
        self._input_price = input_usd_per_mtok
        self._output_price = output_usd_per_mtok
        self._max_bytes = max_response_bytes
        self._max_tokens = max_tokens

    async def complete(self, request: ModelRequest) -> ModelResponse:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + request.timeout_seconds
        system_messages = [
            message.content for message in request.messages if message.role == "system"
        ]
        if len(system_messages) > 1 or any(
            message.role not in {"system", "user", "assistant"} for message in request.messages
        ):
            raise ProviderValidationError("Bedrock message roles are invalid")
        messages = [
            {"role": message.role, "content": message.content}
            for message in request.messages
            if message.role != "system"
        ]
        if not messages or messages[0]["role"] != "user":
            raise ProviderValidationError("Bedrock user message is required")
        payload = {
            "anthropic_version": "bedrock-2023-05-31",
            "max_tokens": 1,
            "messages": messages,
            "system": (system_messages[0] + "\n\n" if system_messages else "")
            + "Return only JSON matching this schema: "
            + json.dumps(request.output_schema, separators=(",", ":"), sort_keys=True),
            "temperature": 0,
        }
        body = ""
        for _attempt in range(4):
            body = json.dumps(payload, separators=(",", ":"))
            estimated_input_tokens = len(body.encode("utf-8"))
            available_output_cost = (
                request.max_cost_usd * 1_000_000 - estimated_input_tokens * self._input_price
            )
            affordable_output_tokens = math.floor(available_output_cost / self._output_price)
            if affordable_output_tokens < 1:
                raise ProviderValidationError("Bedrock request budget is insufficient")
            bounded_tokens = min(8_192, self._max_tokens, affordable_output_tokens)
            if payload["max_tokens"] == bounded_tokens:
                break
            payload["max_tokens"] = bounded_tokens
        body = json.dumps(payload, separators=(",", ":"))
        try:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise TimeoutError
            response = await run_sync_daemon(
                remaining,
                self._client.invoke_model,
                modelId=self._model_id,
                contentType="application/json",
                accept="application/json",
                body=body,
            )
        except TimeoutError as exc:
            raise ProviderExecutionError("Bedrock request timed out") from exc
        except Exception as exc:
            code = _provider_error_code(exc)
            if code in {"ThrottlingException", "TooManyRequestsException"}:
                raise ProviderThrottledError("Bedrock request throttled") from exc
            raise ProviderExecutionError("Bedrock request failed") from exc
        raw_body = response.get("body")
        if not hasattr(raw_body, "read"):
            raise ProviderValidationError("Bedrock response body is missing")
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise ProviderExecutionError("Bedrock response deadline expired")
        try:
            raw = await run_sync_daemon(
                remaining,
                _bounded_read,
                cast(BinaryIO, raw_body),
                self._max_bytes,
            )
        except TimeoutError as exc:
            raise ProviderExecutionError("Bedrock response read timed out") from exc
        try:
            document = json.loads(raw)
            if not isinstance(document, dict):
                raise ValueError
            required_document_keys = {
                "id",
                "model",
                "type",
                "role",
                "content",
                "stop_reason",
                "stop_sequence",
                "usage",
            }
            if set(document) != required_document_keys:
                raise ValueError
            if (
                document["type"] != "message"
                or document["role"] != "assistant"
                or not isinstance(document["id"], str)
                or not 0 < len(document["id"]) <= 128
                or document["model"] != self._model_id
                or (
                    document["stop_reason"] is not None
                    and not isinstance(document["stop_reason"], str)
                )
                or (
                    document["stop_sequence"] is not None
                    and not isinstance(document["stop_sequence"], str)
                )
            ):
                raise ValueError
            usage = document["usage"]
            content = document["content"]
            if not isinstance(usage, dict) or set(usage) != {
                "input_tokens",
                "output_tokens",
            }:
                raise ValueError
            input_tokens = usage["input_tokens"]
            output_tokens = usage["output_tokens"]
            if (
                isinstance(input_tokens, bool)
                or isinstance(output_tokens, bool)
                or not isinstance(input_tokens, int)
                or not isinstance(output_tokens, int)
                or not 0 <= input_tokens <= self._max_tokens
                or not 0 <= output_tokens <= self._max_tokens
                or not isinstance(content, list)
                or len(content) != 1
                or not isinstance(content[0], dict)
                or set(content[0]) != {"type", "text"}
                or content[0]["type"] != "text"
                or not isinstance(content[0]["text"], str)
            ):
                raise ValueError
            normalized = json.loads(content[0]["text"])
            if not isinstance(normalized, dict):
                raise ValueError
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise ProviderValidationError("Bedrock returned malformed bounded JSON") from exc
        cost = (input_tokens * self._input_price + output_tokens * self._output_price) / 1_000_000
        if not math.isfinite(cost) or cost > request.max_cost_usd:
            raise ProviderValidationError("Bedrock token cost exceeds request budget")
        return ModelResponse(
            provider="bedrock",
            model=self._model_id,
            content=normalized,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )


def _bounded_read(stream: BinaryIO, limit: int) -> bytes:
    try:
        raw = stream.read(limit + 1)
    except Exception as exc:
        raise ProviderExecutionError("unable to read Bedrock response") from exc
    if not isinstance(raw, bytes) or len(raw) > limit:
        raise ProviderValidationError("Bedrock response exceeds size limit")
    return raw


def _provider_error_code(exc: Exception) -> object:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            return error.get("Code")
    return None
