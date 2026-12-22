"""Model routes: a runbook names an alias, the deployment maps it to a provider.

No credential is ever read from this configuration. Keys come from mounted files,
cloud identities (Pod Identity; Entra through AWS outbound federation on EKS or
workload identity on AKS), or are injected by an agent
gateway in front of the provider.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from runbook_agent.runbook_policy import is_model_alias
from runbook_agent.runtime.entra import TokenCredential, async_bearer_provider

if TYPE_CHECKING:
    from pydantic_ai.models import Model

GATEWAY_INJECTED_KEY = "injected-by-gateway"
FOUNDRY_SCOPE = "https://ai.azure.com/.default"
AZURE_OPENAI_SCOPE = "https://cognitiveservices.azure.com/.default"
MAX_CONFIG_BYTES = 16_384

_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}")
_REGION = re.compile(r"[a-z]{2}(?:-[a-z]+){1,2}-[0-9]")
_RESOURCE = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
_API_VERSION = re.compile(r"[0-9a-z.-]{1,32}")


class ModelConfigError(ValueError):
    """The model routes are invalid. Messages never include credentials."""


class Provider(StrEnum):
    BEDROCK = "bedrock"
    ANTHROPIC = "anthropic"
    ANTHROPIC_FOUNDRY = "anthropic-foundry"
    AZURE_OPENAI = "azure-openai"
    OPENAI_COMPATIBLE = "openai-compatible"


class Auth(StrEnum):
    CLOUD_IDENTITY = "cloud-identity"
    API_KEY_FILE = "api-key-file"
    GATEWAY = "gateway"


_ALLOWED_AUTH = {
    Provider.BEDROCK: {Auth.CLOUD_IDENTITY},
    Provider.ANTHROPIC: {Auth.API_KEY_FILE, Auth.GATEWAY},
    Provider.ANTHROPIC_FOUNDRY: {Auth.CLOUD_IDENTITY, Auth.API_KEY_FILE, Auth.GATEWAY},
    Provider.AZURE_OPENAI: {Auth.CLOUD_IDENTITY, Auth.API_KEY_FILE, Auth.GATEWAY},
    Provider.OPENAI_COMPATIBLE: {Auth.API_KEY_FILE, Auth.GATEWAY},
}
_FIELDS = frozenset(
    {"provider", "model", "auth", "region", "base_url", "resource", "api_key_file", "api_version"}
)


@dataclass(frozen=True, slots=True)
class ModelRoute:
    alias: str
    provider: Provider
    model: str
    auth: Auth
    region: str | None = None
    base_url: str | None = None
    resource: str | None = None
    api_key_file: str | None = None
    api_version: str | None = None


@dataclass(frozen=True, slots=True)
class ModelRoutes:
    default_alias: str
    routes: Mapping[str, ModelRoute]

    def route(self, alias: str | None) -> ModelRoute:
        selected = alias or self.default_alias
        if selected not in self.routes:
            raise ModelConfigError("runbook model alias has no route in this deployment")
        return self.routes[selected]


def parse_model_routes(text: str) -> ModelRoutes:
    """Parse ``{"default": alias, "routes": {alias: {...}}}`` strictly."""

    if len(text.encode("utf-8")) > MAX_CONFIG_BYTES:
        raise ModelConfigError("model routes are too large")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        raise ModelConfigError("model routes are not valid JSON") from error
    if not isinstance(payload, dict) or set(payload) != {"default", "routes"}:
        raise ModelConfigError("model routes must have exactly 'default' and 'routes'")
    default, raw_routes = payload["default"], payload["routes"]
    if not is_model_alias(default) or not isinstance(raw_routes, dict) or not raw_routes:
        raise ModelConfigError("model routes need a default alias and at least one route")
    routes = {alias: _parse_route(alias, value) for alias, value in raw_routes.items()}
    if default not in routes:
        raise ModelConfigError("default alias has no route")
    return ModelRoutes(default_alias=default, routes=routes)


def _parse_route(alias: object, value: object) -> ModelRoute:
    if not is_model_alias(alias) or not isinstance(value, dict):
        raise ModelConfigError("model route alias or body is invalid")
    assert isinstance(alias, str)
    if not set(value) <= _FIELDS or not all(isinstance(item, str) for item in value.values()):
        raise ModelConfigError(f"route {alias}: unknown or non-string fields")
    try:
        provider = Provider(value.get("provider", ""))
        auth = Auth(value.get("auth", ""))
    except ValueError as error:
        raise ModelConfigError(f"route {alias}: unknown provider or auth") from error
    if auth not in _ALLOWED_AUTH[provider]:
        raise ModelConfigError(f"route {alias}: auth not supported by this provider")
    model = value.get("model", "")
    if not _MODEL_ID.fullmatch(model):
        raise ModelConfigError(f"route {alias}: model identifier is invalid")
    route = ModelRoute(
        alias=alias,
        provider=provider,
        model=model,
        auth=auth,
        region=value.get("region"),
        base_url=value.get("base_url"),
        resource=value.get("resource"),
        api_key_file=value.get("api_key_file"),
        api_version=value.get("api_version"),
    )
    _check_route(route)
    return route


def _check_route(route: ModelRoute) -> None:
    name = route.alias
    if route.region is not None and not _REGION.fullmatch(route.region):
        raise ModelConfigError(f"route {name}: region is invalid")
    if route.resource is not None and not _RESOURCE.fullmatch(route.resource):
        raise ModelConfigError(f"route {name}: resource name is invalid")
    if route.api_version is not None and not _API_VERSION.fullmatch(route.api_version):
        raise ModelConfigError(f"route {name}: api_version is invalid")
    if route.base_url is not None and not _is_allowed_url(route.base_url):
        raise ModelConfigError(
            f"route {name}: base_url must be https, or http to an in-cluster service"
        )
    if (route.auth is Auth.API_KEY_FILE) != (route.api_key_file is not None):
        raise ModelConfigError(f"route {name}: api_key_file goes with auth api-key-file only")
    if route.api_key_file is not None and not Path(route.api_key_file).is_absolute():
        raise ModelConfigError(f"route {name}: api_key_file must be an absolute path")
    if route.auth is Auth.GATEWAY and route.base_url is None:
        raise ModelConfigError(f"route {name}: auth gateway needs the gateway base_url")
    if route.provider is Provider.BEDROCK and route.region is None:
        raise ModelConfigError(f"route {name}: bedrock needs an explicit region")
    if route.provider is Provider.ANTHROPIC_FOUNDRY and (route.resource is None) == (
        route.base_url is None
    ):
        raise ModelConfigError(f"route {name}: anthropic-foundry needs resource or base_url")
    if route.provider is Provider.AZURE_OPENAI and (
        route.base_url is None or route.api_version is None
    ):
        raise ModelConfigError(f"route {name}: azure-openai needs base_url and api_version")
    if route.provider is Provider.OPENAI_COMPATIBLE and route.base_url is None:
        raise ModelConfigError(f"route {name}: openai-compatible needs base_url")


def _is_allowed_url(url: str) -> bool:
    parts = urlsplit(url)
    if parts.username or parts.password or parts.query or parts.fragment or not parts.hostname:
        return False
    if parts.scheme == "https":
        return True
    return parts.scheme == "http" and (
        parts.hostname.endswith(".svc") or parts.hostname.endswith(".svc.cluster.local")
    )


def _read_key(route: ModelRoute) -> str:
    if route.auth is Auth.GATEWAY:
        return GATEWAY_INJECTED_KEY
    assert route.api_key_file is not None
    try:
        key = Path(route.api_key_file).read_text(encoding="utf-8").strip()
    except OSError as error:
        raise ModelConfigError(f"route {route.alias}: api key file is unreadable") from error
    if not key or len(key) > 4_096 or any(character.isspace() for character in key):
        raise ModelConfigError(f"route {route.alias}: api key file content is invalid")
    return key


def build_model(route: ModelRoute, *, entra: TokenCredential | None = None) -> Model:
    """Build the pydantic-ai model of one route. Imports stay local to each provider.

    Azure routes with ``cloud-identity`` need *entra*, the deployment's Entra credential.
    """

    def azure_token(scope: str) -> Callable[[], Awaitable[str]]:
        if entra is None:
            raise ModelConfigError(f"route {route.alias}: no Entra credential configured")
        return async_bearer_provider(entra, scope)

    if route.provider is Provider.BEDROCK:
        import boto3
        from pydantic_ai.models.bedrock import BedrockConverseModel
        from pydantic_ai.providers.bedrock import BedrockProvider

        bedrock = boto3.client("bedrock-runtime", region_name=route.region)
        return BedrockConverseModel(route.model, provider=BedrockProvider(bedrock_client=bedrock))

    if route.provider in (Provider.ANTHROPIC, Provider.ANTHROPIC_FOUNDRY):
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        if route.provider is Provider.ANTHROPIC:
            provider = AnthropicProvider(api_key=_read_key(route), base_url=route.base_url)
        else:
            from anthropic import AsyncAnthropicFoundry

            token_provider = (
                azure_token(FOUNDRY_SCOPE) if route.auth is Auth.CLOUD_IDENTITY else None
            )
            api_key = None if token_provider is not None else _read_key(route)
            if route.base_url is not None:
                foundry = AsyncAnthropicFoundry(
                    base_url=route.base_url, api_key=api_key, azure_ad_token_provider=token_provider
                )
            else:
                foundry = AsyncAnthropicFoundry(
                    resource=route.resource, api_key=api_key, azure_ad_token_provider=token_provider
                )
            provider = AnthropicProvider(anthropic_client=foundry)
        return AnthropicModel(route.model, provider=provider)

    from pydantic_ai.models.openai import OpenAIChatModel

    if route.provider is Provider.AZURE_OPENAI:
        from openai import AsyncAzureOpenAI
        from pydantic_ai.providers.azure import AzureProvider

        assert route.base_url is not None
        azure_client = (
            AsyncAzureOpenAI(
                azure_endpoint=route.base_url,
                api_version=route.api_version,
                azure_ad_token_provider=azure_token(AZURE_OPENAI_SCOPE),
            )
            if route.auth is Auth.CLOUD_IDENTITY
            else AsyncAzureOpenAI(
                azure_endpoint=route.base_url,
                api_version=route.api_version,
                api_key=_read_key(route),
            )
        )
        return OpenAIChatModel(route.model, provider=AzureProvider(openai_client=azure_client))

    from pydantic_ai.providers.openai import OpenAIProvider

    return OpenAIChatModel(
        route.model, provider=OpenAIProvider(base_url=route.base_url, api_key=_read_key(route))
    )
