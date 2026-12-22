"""Entra ID credentials for Azure services (Foundry, Azure OpenAI, Azure DevOps).

On EKS the pod only knows AWS: its IAM role (Pod Identity) asks STS for a signed web
identity token (IAM outbound identity federation) and Entra trusts that token through a
federated credential on the app registration. On AKS, Entra workload identity is native.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Any, Protocol

TOKEN_EXCHANGE_AUDIENCE = "api://AzureADTokenExchange"


class EntraMode(StrEnum):
    AWS_OUTBOUND_FEDERATION = "aws-outbound-federation"
    WORKLOAD_IDENTITY = "workload-identity"


class StsClient(Protocol):
    def get_web_identity_token(self, **kwargs: Any) -> Any: ...


class TokenCredential(Protocol):
    def get_token(self, *scopes: str, **kwargs: Any) -> Any: ...


def entra_credential(
    mode: EntraMode,
    *,
    tenant_id: str | None = None,
    client_id: str | None = None,
    sts: StsClient | None = None,
    duration_seconds: int = 900,
) -> TokenCredential:
    if mode is EntraMode.WORKLOAD_IDENTITY:
        from azure.identity import WorkloadIdentityCredential

        return WorkloadIdentityCredential()
    if not tenant_id or not client_id or sts is None:
        raise ValueError("AWS outbound federation needs tenant_id, client_id and an STS client")
    from azure.identity import ClientAssertionCredential

    return ClientAssertionCredential(
        tenant_id, client_id, sts_assertion(sts, duration_seconds=duration_seconds)
    )


def sts_assertion(sts: StsClient, *, duration_seconds: int = 900) -> Callable[[], str]:
    """A client assertion signed by STS for the pod's IAM role (outbound federation)."""

    if not 60 <= duration_seconds <= 3_600:
        raise ValueError("assertion duration is invalid")

    def assertion() -> str:
        response = sts.get_web_identity_token(
            Audience=[TOKEN_EXCHANGE_AUDIENCE],
            SigningAlgorithm="RS256",
            DurationSeconds=duration_seconds,
        )
        token = response.get("WebIdentityToken") if hasattr(response, "get") else None
        if not isinstance(token, str) or not token:
            raise RuntimeError("STS returned no web identity token")
        return token

    return assertion


def bearer_provider(credential: TokenCredential, scope: str) -> Callable[[], str]:
    from azure.identity import get_bearer_token_provider

    return get_bearer_token_provider(credential, scope)


def async_bearer_provider(credential: TokenCredential, scope: str) -> Callable[[], Awaitable[str]]:
    provider = bearer_provider(credential, scope)

    async def token() -> str:
        return await asyncio.to_thread(provider)

    return token
