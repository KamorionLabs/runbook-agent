"""Model provider contract."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class ModelMessage:
    """Provider-neutral model message."""

    role: str
    content: str


@dataclass(frozen=True, slots=True)
class ModelRequest:
    """A bounded request sent through a model adapter."""

    model_alias: str
    messages: Sequence[ModelMessage]
    output_schema: Mapping[str, object]
    max_cost_usd: float
    timeout_seconds: int


@dataclass(frozen=True, slots=True)
class ModelResponse:
    """Normalized model response."""

    provider: str
    model: str
    content: Mapping[str, object]
    input_tokens: int
    output_tokens: int
    cost_usd: float


class ModelGateway(Protocol):
    """Adapter boundary for Bedrock, Anthropic, and OpenAI-compatible providers."""

    async def complete(self, request: ModelRequest) -> ModelResponse: ...
