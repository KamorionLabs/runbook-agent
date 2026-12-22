"""Read-only AWS and EKS access for the agent tools.

The model names a configured account or cluster, never a role or an endpoint. The adapter
assumes that account's read role with the pod's own identity, allows only read operations
(``describe_*``, ``get_*``, ``list_*``...) minus anything that returns credentials or
decrypted data, and bounds and redacts every response. IAM on the read role stays the real
boundary; these checks keep the agent from even asking for more.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import ssl
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

from runbook_agent.agent.ports import ReadRefusedError
from runbook_agent.runtime.fresh_http import _NoRedirect
from runbook_agent.security import redact_sensitive_material

MAX_PARAMETERS = 10_000
MAX_RESULT = 150_000
MAX_K8S_ITEMS = 200
LOG_TAIL_LINES = 300
ACCOUNT = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
ROLE_ARN = re.compile(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]{1,128}")
REGION = re.compile(r"[a-z]{2}(?:-[a-z]+){1,2}-[0-9]")
_SERVICE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_OPERATION = re.compile(r"[a-z][a-z0-9_]{0,99}")
_READ_PREFIXES = (
    "describe_",
    "get_",
    "list_",
    "lookup_",
    "search_",
    "batch_get_",
    "batch_describe_",
)
_NEVER = re.compile(r"token|credential|password|secret_value|login|decrypt|presign|download")
_NEVER_SERVICES = frozenset({"sts", "sso", "sso-oidc", "cognito-identity", "signin"})
_API_VERSION = re.compile(r"v1|[a-z0-9][a-z0-9.-]{0,99}/v[0-9][a-z0-9]{0,15}")
_RESOURCE = re.compile(r"[a-z][a-z0-9]{0,62}")
_NAMESPACE = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,252}")
_SELECTOR = re.compile(r"[A-Za-z0-9._/=!, ()-]{1,200}")
_NEVER_RESOURCES = frozenset({"secrets", "serviceaccounts/token"})


class CloudReadError(ReadRefusedError):
    """A refused or failed read. Messages never include response content."""


@dataclass(frozen=True, slots=True)
class AwsAccount:
    role_arn: str
    region: str


@dataclass(frozen=True, slots=True)
class EksCluster:
    name: str
    account: str
    region: str


def bounded_json(value: object) -> str:
    text = json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))
    text = redact_sensitive_material(text)
    if len(text) > MAX_RESULT:
        return text[:MAX_RESULT] + "...[truncated]"
    return text


class AwsReader:
    """Assume each account's read role from the pod identity and call read operations."""

    def __init__(
        self,
        sts: Any,
        accounts: Mapping[str, AwsAccount],
        *,
        client_factory: Callable[[str, str, Mapping[str, str]], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not accounts or not all(ACCOUNT.fullmatch(name) for name in accounts):
            raise ValueError("cloud accounts are invalid")
        for account in accounts.values():
            if not ROLE_ARN.fullmatch(account.role_arn) or not REGION.fullmatch(account.region):
                raise ValueError("cloud account role or region is invalid")
        self._sts = sts
        self._accounts = dict(accounts)
        self._factory = client_factory or _boto3_client
        self._clock = clock
        self._cache: dict[str, tuple[float, dict[str, str]]] = {}

    def accounts(self) -> Sequence[str]:
        return sorted(self._accounts)

    def region(self, account: str) -> str:
        return self._account(account).region

    def credentials(self, account: str) -> dict[str, str]:
        role = self._account(account).role_arn
        cached = self._cache.get(account)
        if cached is not None and cached[0] - 120 > self._clock():
            return cached[1]
        try:
            raw = self._sts.assume_role(
                RoleArn=role, RoleSessionName="runbook-agent-read", DurationSeconds=900
            )["Credentials"]
            credentials = {
                "aws_access_key_id": str(raw["AccessKeyId"]),
                "aws_secret_access_key": str(raw["SecretAccessKey"]),
                "aws_session_token": str(raw["SessionToken"]),
            }
            expires = raw["Expiration"]
            expiry = expires.timestamp() if hasattr(expires, "timestamp") else self._clock() + 900
        except Exception as exc:
            raise CloudReadError("unable to assume the account read role") from exc
        self._cache[account] = (expiry, credentials)
        return credentials

    async def call(
        self,
        account: str,
        service: str,
        operation: str,
        parameters: Mapping[str, object],
        region: str | None,
    ) -> Mapping[str, object]:
        if not _SERVICE.fullmatch(service) or service in _NEVER_SERVICES:
            raise CloudReadError("service is not readable")
        if (
            not _OPERATION.fullmatch(operation)
            or not operation.startswith(_READ_PREFIXES)
            or _NEVER.search(operation)
        ):
            raise CloudReadError("operation is not a read operation")
        if region is not None and not REGION.fullmatch(region):
            raise CloudReadError("region is invalid")
        if len(json.dumps(parameters, default=str)) > MAX_PARAMETERS:
            raise CloudReadError("parameters are too large")
        return await asyncio.to_thread(
            self._call, account, service, operation, dict(parameters), region
        )

    def _call(
        self,
        account: str,
        service: str,
        operation: str,
        parameters: dict[str, object],
        region: str | None,
    ) -> Mapping[str, object]:
        client = self._factory(
            service, region or self._account(account).region, self.credentials(account)
        )
        if operation not in getattr(client.meta, "method_to_api_mapping", {}):
            raise CloudReadError("operation does not exist for this service")
        try:
            response = getattr(client, operation)(**parameters)
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            return {"error": str(code or type(exc).__name__), "message": str(exc)[:500]}
        if isinstance(response, Mapping):
            response = {key: value for key, value in response.items() if key != "ResponseMetadata"}
        result = json.loads(bounded_json(response)) if _is_json(response) else response
        return {"result": result}

    def _account(self, account: str) -> AwsAccount:
        try:
            return self._accounts[account]
        except KeyError:
            raise CloudReadError(
                f"unknown account; configured: {', '.join(self.accounts())}"
            ) from None


class EksReader:
    """Kubernetes reads on EKS clusters with a token of the account's read role."""

    def __init__(
        self,
        aws: AwsReader,
        clusters: Mapping[str, EksCluster],
        *,
        eks_factory: Callable[[str, Mapping[str, str]], Any] | None = None,
        transport: Callable[[str, str, str, str], tuple[int, bytes]] | None = None,
    ) -> None:
        if not clusters or not all(ACCOUNT.fullmatch(name) for name in clusters):
            raise ValueError("kubernetes clusters are invalid")
        for cluster in clusters.values():
            if cluster.account not in aws.accounts() or not REGION.fullmatch(cluster.region):
                raise ValueError("kubernetes cluster account or region is invalid")
        self._aws = aws
        self._clusters = dict(clusters)
        self._eks = eks_factory or (lambda region, creds: _boto3_client("eks", region, creds))
        self._transport = transport or _https_get
        self._endpoints: dict[str, tuple[str, str]] = {}

    def clusters(self) -> Sequence[str]:
        return sorted(self._clusters)

    async def read(
        self,
        cluster: str,
        api_version: str,
        resource: str,
        *,
        namespace: str | None,
        name: str | None,
        label_selector: str | None,
        log: bool,
    ) -> object:
        path, params = _kubernetes_path(api_version, resource, namespace, name, label_selector, log)
        return await asyncio.to_thread(self._read, cluster, path, params, log)

    def _read(self, cluster: str, path: str, params: dict[str, str], log: bool) -> object:
        target = self._cluster(cluster)
        credentials = self._aws.credentials(target.account)
        endpoint, ca = self._endpoint(cluster, target, credentials)
        token = _eks_token(target.name, target.region, credentials)
        url = f"{endpoint}{path}" + (f"?{urlencode(params)}" if params else "")
        status, body = self._transport(url, token, ca, "text/plain" if log else "application/json")
        if status != 200:
            return {"error": f"kubernetes API status {status}"}
        if log:
            return redact_sensitive_material(body.decode("utf-8", "replace"))[-MAX_RESULT:]
        try:
            document = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"error": "kubernetes API response is not JSON"}
        return json.loads(bounded_json(_strip_managed_fields(document)))

    def _endpoint(
        self, cluster: str, target: EksCluster, credentials: Mapping[str, str]
    ) -> tuple[str, str]:
        if cluster not in self._endpoints:
            try:
                description = self._eks(target.region, credentials).describe_cluster(
                    name=target.name
                )["cluster"]
                endpoint = str(description["endpoint"])
                ca = base64.b64decode(description["certificateAuthority"]["data"]).decode()
            except Exception as exc:
                raise CloudReadError("unable to describe the cluster") from exc
            if not endpoint.startswith("https://"):
                raise CloudReadError("cluster endpoint is invalid")
            self._endpoints[cluster] = (endpoint, ca)
        return self._endpoints[cluster]

    def _cluster(self, cluster: str) -> EksCluster:
        try:
            return self._clusters[cluster]
        except KeyError:
            raise CloudReadError(
                f"unknown cluster; configured: {', '.join(self.clusters())}"
            ) from None


def _kubernetes_path(
    api_version: str,
    resource: str,
    namespace: str | None,
    name: str | None,
    label_selector: str | None,
    log: bool,
) -> tuple[str, dict[str, str]]:
    if not _API_VERSION.fullmatch(api_version) or not _RESOURCE.fullmatch(resource):
        raise CloudReadError("api version or resource is invalid")
    if resource in _NEVER_RESOURCES:
        raise CloudReadError("this resource is never read by the agent")
    if namespace is not None and not _NAMESPACE.fullmatch(namespace):
        raise CloudReadError("namespace is invalid")
    if name is not None and not _NAME.fullmatch(name):
        raise CloudReadError("name is invalid")
    if label_selector is not None and not _SELECTOR.fullmatch(label_selector):
        raise CloudReadError("label selector is invalid")
    base = "/api/v1" if api_version == "v1" else f"/apis/{api_version}"
    path = base + (f"/namespaces/{quote(namespace)}" if namespace else "") + f"/{resource}"
    params: dict[str, str] = {}
    if name:
        path += f"/{quote(name)}"
    else:
        params["limit"] = str(MAX_K8S_ITEMS)
        if label_selector:
            params["labelSelector"] = label_selector
    if log:
        if resource != "pods" or not name or not namespace:
            raise CloudReadError("logs are read from one named pod")
        path += "/log"
        params = {"tailLines": str(LOG_TAIL_LINES)}
    return path, params


def _strip_managed_fields(document: object) -> object:
    if isinstance(document, dict):
        metadata = document.get("metadata")
        if isinstance(metadata, dict):
            metadata.pop("managedFields", None)
            annotations = metadata.get("annotations")
            if isinstance(annotations, dict):
                annotations.pop("kubectl.kubernetes.io/last-applied-configuration", None)
        for item in document.get("items", []) if isinstance(document.get("items"), list) else []:
            _strip_managed_fields(item)
    return document


def _is_json(value: object) -> bool:
    return isinstance(value, (Mapping, list, str, int, float, bool)) or value is None


def _boto3_client(service: str, region: str, credentials: Mapping[str, str]) -> Any:
    import boto3
    from botocore.config import Config

    return boto3.client(  # type: ignore[call-overload]
        service,
        region_name=region,
        config=Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 3}),
        aws_access_key_id=credentials["aws_access_key_id"],
        aws_secret_access_key=credentials["aws_secret_access_key"],
        aws_session_token=credentials["aws_session_token"],
    )


def _eks_token(cluster: str, region: str, credentials: Mapping[str, str]) -> str:
    import boto3
    from botocore.signers import RequestSigner

    session = boto3.Session(
        region_name=region,
        aws_access_key_id=credentials["aws_access_key_id"],
        aws_secret_access_key=credentials["aws_secret_access_key"],
        aws_session_token=credentials["aws_session_token"],
    )
    signing = session.get_credentials()
    if signing is None:
        raise CloudReadError("no credentials to sign the cluster token")
    sts = session.client("sts", region_name=region)
    signer = RequestSigner(
        sts.meta.service_model.service_id, region, "sts", "v4", signing, session.events
    )
    url = signer.generate_presigned_url(
        {
            "method": "GET",
            "url": f"https://sts.{region}.amazonaws.com/?Action=GetCallerIdentity&Version=2011-06-15",
            "body": {},
            "headers": {"x-k8s-aws-id": cluster},
            "context": {},
        },
        region_name=region,
        expires_in=60,
        operation_name="",
    )
    return "k8s-aws-v1." + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _https_get(url: str, token: str, ca: str, accept: str) -> tuple[int, bytes]:
    with tempfile.NamedTemporaryFile("w", suffix=".pem") as handle:
        handle.write(ca)
        handle.flush()
        context = ssl.create_default_context(cafile=handle.name)
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirect())
    request = Request(url, headers={"Authorization": f"Bearer {token}", "Accept": accept})
    try:
        with opener.open(request, timeout=20) as response:
            return response.status, response.read(MAX_RESULT * 4)
    except HTTPError as response:
        with response:
            return response.code, b""
    except (OSError, TimeoutError) as exc:
        raise CloudReadError("kubernetes API is unreachable") from exc
