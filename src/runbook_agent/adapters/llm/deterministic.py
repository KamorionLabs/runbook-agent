"""Deterministic model adapter for tests and local demonstrations."""

import json

from runbook_agent.contracts.model_gateway import ModelRequest, ModelResponse


class DeterministicModelGateway:
    """Produce bounded output without making a network call."""

    async def complete(self, request: ModelRequest) -> ModelResponse:
        payload = json.loads(request.messages[-1].content)
        capability = str(payload["capability"])
        title = str(payload["ticket"]["title"])
        return ModelResponse(
            provider="deterministic",
            model=request.model_alias,
            content={
                "summary": f"Prepared {capability} for {title}",
                "assumptions": [],
                "sources": [],
                "mutations": [],
            },
            input_tokens=0,
            output_tokens=0,
            cost_usd=0.0,
        )
