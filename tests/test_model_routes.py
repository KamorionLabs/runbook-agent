import json
from pathlib import Path

import pytest
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel

from runbook_agent.agent.models import (
    Auth,
    ModelConfigError,
    Provider,
    build_model,
    parse_model_routes,
)

ROUTES = {
    "default": "agent",
    "routes": {
        "agent": {
            "provider": "bedrock",
            "model": "eu.anthropic.claude-sonnet-5-5",
            "auth": "cloud-identity",
            "region": "eu-central-1",
        },
        "agent-foundry": {
            "provider": "anthropic-foundry",
            "model": "claude-sonnet-5-5",
            "auth": "cloud-identity",
            "resource": "example-resource",
        },
        "agent-azure": {
            "provider": "azure-openai",
            "model": "gpt-deployment",
            "auth": "cloud-identity",
            "base_url": "https://example.openai.azure.com",
            "api_version": "2025-04-01-preview",
        },
        "agent-gateway": {
            "provider": "anthropic",
            "model": "claude-sonnet-5-5",
            "auth": "gateway",
            "base_url": "http://agentgateway.agents.svc.cluster.local:8080",
        },
    },
}


def parse(payload: object) -> object:
    return parse_model_routes(json.dumps(payload))


def test_routes_cover_aws_azure_and_gateway() -> None:
    routes = parse_model_routes(json.dumps(ROUTES))

    assert routes.route(None).provider is Provider.BEDROCK
    assert routes.route("agent-foundry").provider is Provider.ANTHROPIC_FOUNDRY
    assert routes.route("agent-azure").auth is Auth.CLOUD_IDENTITY
    with pytest.raises(ModelConfigError):
        routes.route("agent-hard")


@pytest.mark.parametrize(
    "route",
    [
        {"provider": "bedrock", "model": "m", "auth": "cloud-identity"},
        {"provider": "bedrock", "model": "m", "auth": "gateway", "region": "eu-central-1"},
        {"provider": "anthropic-foundry", "model": "m", "auth": "cloud-identity"},
        {
            "provider": "azure-openai",
            "model": "m",
            "auth": "cloud-identity",
            "base_url": "https://example.openai.azure.com",
        },
        {
            "provider": "openai-compatible",
            "model": "m",
            "auth": "gateway",
            "base_url": "http://gateway.example.com",
        },
        {
            "provider": "anthropic",
            "model": "m",
            "auth": "gateway",
            "base_url": "https://user:pass@gateway.example.com",
        },
        {
            "provider": "anthropic",
            "model": "m",
            "auth": "api-key-file",
            "api_key_file": "relative/key",
        },
        {
            "provider": "anthropic",
            "model": "m",
            "auth": "gateway",
            "base_url": "https://g",
            "api_key": "inline-secret",
        },
        {"provider": "unknown", "model": "m", "auth": "gateway"},
    ],
)
def test_invalid_routes_are_rejected(route: dict[str, str]) -> None:
    with pytest.raises(ModelConfigError):
        parse({"default": "agent", "routes": {"agent": route}})


def test_errors_never_echo_the_configuration() -> None:
    marker = "sk-not-a-real-key-0123456789"
    with pytest.raises(ModelConfigError) as error:
        parse({"default": "agent", "routes": {"agent": {"provider": "x", "model": marker}}})
    assert marker not in str(error.value)


def test_foundry_route_builds_an_anthropic_model_from_a_key_file(tmp_path: Path) -> None:
    key = tmp_path / "foundry-key"
    key.write_text("test-key-value\n")
    routes = parse_model_routes(
        json.dumps(
            {
                "default": "agent",
                "routes": {
                    "agent": {
                        "provider": "anthropic-foundry",
                        "model": "claude-sonnet-5-5",
                        "auth": "api-key-file",
                        "resource": "example-resource",
                        "api_key_file": str(key),
                    }
                },
            }
        )
    )

    model = build_model(routes.route(None))

    assert isinstance(model, AnthropicModel)
    assert model.model_name == "claude-sonnet-5-5"


def test_gateway_routes_carry_no_real_key() -> None:
    routes = parse_model_routes(json.dumps(ROUTES))

    assert isinstance(build_model(routes.route("agent-gateway")), AnthropicModel)
    openai_route = parse_model_routes(
        json.dumps(
            {
                "default": "agent",
                "routes": {
                    "agent": {
                        "provider": "openai-compatible",
                        "model": "any-model",
                        "auth": "gateway",
                        "base_url": "https://gateway.example.com/v1",
                    }
                },
            }
        )
    )
    assert isinstance(build_model(openai_route.route(None)), OpenAIChatModel)
