"""`runbook-agent-handle`: one KEDA Job, one queue message, on EKS or AKS.

Configuration is one JSON file (``RUNBOOK_AGENT_CONFIG``), usually a ConfigMap. It names
files for secrets, never secrets. The runbook repository is checked out at a pinned commit
by an init container (SSH key, or an Entra token over HTTPS with ``runbook-agent-checkout``),
so the agent container never holds Git credentials.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, cast

from runbook_agent.adapters.runbooks.markdown import LocalMarkdownRunbookRepository
from runbook_agent.agent.executor import AgentExecutor
from runbook_agent.agent.models import ModelRoutes, build_model, parse_model_routes
from runbook_agent.application.handle_message import (
    ApprovalPolicy,
    ClaimReviewLedger,
    Disposition,
    MessageHandler,
    QueueMessage,
    QueuePort,
)
from runbook_agent.review_policy import ApprovalScope, ApprovalScopeError
from runbook_agent.runtime.cloud_read import (
    ACCOUNT,
    REGION,
    ROLE_ARN,
    AwsAccount,
    AwsReader,
    EksCluster,
    EksReader,
)
from runbook_agent.runtime.config import ConfigurationError, read_secret_file
from runbook_agent.runtime.entra import (
    EntraMode,
    TokenCredential,
    bearer_provider,
    entra_credential,
)
from runbook_agent.runtime.errors import failure
from runbook_agent.runtime.knowledge import LocalKnowledge
from runbook_agent.runtime.pending import PendingStore
from runbook_agent.runtime.storage import ClaimStore, ObjectAuditStore, ObjectStore

MAX_CONFIG_BYTES = 32_768
_TAG = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9 ._:-]{0,62}[A-Za-z0-9])?")
_ACTOR = re.compile(r"[A-Za-z0-9-]{1,64}")
_HTTPS_HOST = re.compile(r"https://[a-z0-9][a-z0-9.-]{1,252}[a-z0-9]")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")
_TOKEN_SCOPE = re.compile(r"[A-Za-z0-9:/._-]{1,200}/\.default")
_RUNBOOK_KEYS = frozenset(
    {
        "repository",
        "commit_sha",
        "checkout_dir",
        "path",
        "branch",
        "auth",
        "token_scope",
        "include",
    }
)


class RunbookAuth(StrEnum):
    SSH = "ssh"
    ENTRA = "entra"


_KMS_KEY = re.compile(
    r"arn:aws[a-z-]*:kms:[a-z]{2}(?:-[a-z]+){1,2}-[0-9]:[0-9]{12}:(?:key/[0-9a-f-]{36}|alias/[A-Za-z0-9/_-]{1,250})"
)


class Profile(StrEnum):
    EKS = "eks"
    AKS = "aks"


@dataclass(frozen=True, slots=True)
class EntraSettings:
    mode: EntraMode
    tenant_id: str | None = None
    client_id: str | None = None


@dataclass(frozen=True, slots=True)
class HandleConfig:
    profile: Profile
    queue: Mapping[str, str]
    storage: Mapping[str, str]
    runbook_repository: str
    runbook_commit_sha: str | None
    runbook_checkout_dir: Path
    runbook_path: Path
    model_routes_file: Path
    approvals: ApprovalPolicy
    agent_actor_ids: frozenset[str]
    region: str | None = None
    entra: EntraSettings | None = None
    freshservice: Mapping[str, Any] | None = None
    azure_devops: Mapping[str, str] | None = None
    approval_scope: ApprovalScope | None = None
    aws_accounts: Mapping[str, AwsAccount] = field(default_factory=dict)
    eks_clusters: Mapping[str, EksCluster] = field(default_factory=dict)
    max_run_seconds: int = 1_800
    runbook_branch: str = "main"
    runbook_auth: RunbookAuth = RunbookAuth.SSH
    runbook_token_scope: str | None = None
    runbook_include: tuple[str, ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)


def load_config(text: str) -> HandleConfig:
    if len(text.encode()) > MAX_CONFIG_BYTES:
        raise ConfigurationError("configuration is too large")
    try:
        document = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigurationError("configuration is not JSON") from exc
    allowed = {
        "profile",
        "region",
        "queue",
        "storage",
        "runbooks",
        "model_routes_file",
        "approvals",
        "agent_actor_ids",
        "entra",
        "freshservice",
        "azure_devops",
        "pull_requests",
        "cloud",
        "kubernetes",
        "max_run_seconds",
    }
    if not isinstance(document, dict) or not set(document) <= allowed:
        raise ConfigurationError("configuration has unknown keys")
    try:
        profile = Profile(document["profile"])
        runbooks = document["runbooks"]
        if not isinstance(runbooks, dict) or not set(runbooks) <= _RUNBOOK_KEYS:
            raise ConfigurationError("runbooks has unknown keys")
        approvals = document["approvals"]
        config = HandleConfig(
            profile=profile,
            region=document.get("region"),
            queue=_strings(document["queue"]),
            storage=_strings(document["storage"]),
            runbook_repository=str(runbooks["repository"]),
            runbook_commit_sha=str(runbooks["commit_sha"]) if runbooks.get("commit_sha") else None,
            runbook_checkout_dir=_absolute(runbooks["checkout_dir"]),
            runbook_path=_relative(runbooks.get("path", "runbooks")),
            runbook_branch=str(runbooks.get("branch", "main")),
            runbook_auth=RunbookAuth(runbooks.get("auth", "ssh")),
            runbook_token_scope=(
                str(runbooks["token_scope"]) if "token_scope" in runbooks else None
            ),
            runbook_include=_include(runbooks.get("include", [])),
            model_routes_file=_absolute(document["model_routes_file"]),
            approvals=ApprovalPolicy(
                approve_tag=str(approvals["approve_tag"]),
                reject_tag=str(approvals["reject_tag"]),
                approver_ids=frozenset(str(item) for item in approvals.get("approver_ids", [])),
            ),
            agent_actor_ids=frozenset(str(item) for item in document["agent_actor_ids"]),
            entra=_entra(document.get("entra")),
            freshservice=document.get("freshservice"),
            azure_devops=_strings(document["azure_devops"]) if "azure_devops" in document else None,
            approval_scope=_approval_scope(document.get("pull_requests")),
            aws_accounts=_aws_accounts(document.get("cloud"), document.get("region")),
            eks_clusters=_eks_clusters(document.get("kubernetes"), document.get("region")),
            max_run_seconds=int(document.get("max_run_seconds", 1_800)),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigurationError("configuration is invalid") from exc
    _check(config)
    return config


def _aws_accounts(value: object, default_region: object) -> dict[str, AwsAccount]:
    if value is None:
        return {}
    if not isinstance(value, dict) or set(value) != {"aws"}:
        raise ConfigurationError("cloud supports aws only")
    aws = value["aws"]
    if (
        not isinstance(aws, dict)
        or set(aws) != {"accounts"}
        or not isinstance(aws["accounts"], dict)
    ):
        raise ConfigurationError("cloud.aws needs accounts")
    accounts: dict[str, AwsAccount] = {}
    for name, entry in aws["accounts"].items():
        settings = _strings(entry)
        if not set(settings) <= {"role_arn", "region"} or not ACCOUNT.fullmatch(name):
            raise ConfigurationError("cloud.aws account is invalid")
        account = AwsAccount(
            role_arn=settings["role_arn"], region=settings.get("region", str(default_region))
        )
        if not ROLE_ARN.fullmatch(account.role_arn) or not REGION.fullmatch(account.region):
            raise ConfigurationError("cloud.aws account role or region is invalid")
        accounts[name] = account
    return accounts


def _eks_clusters(value: object, default_region: object) -> dict[str, EksCluster]:
    if value is None:
        return {}
    if (
        not isinstance(value, dict)
        or set(value) != {"clusters"}
        or not isinstance(value["clusters"], dict)
    ):
        raise ConfigurationError("kubernetes needs clusters")
    clusters: dict[str, EksCluster] = {}
    for label, entry in value["clusters"].items():
        settings = _strings(entry)
        if (
            not set(settings) <= {"provider", "name", "account", "region"}
            or settings.get("provider") != "eks"
            or not ACCOUNT.fullmatch(label)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", settings.get("name", ""))
        ):
            raise ConfigurationError("kubernetes cluster is invalid (provider eks only)")
        cluster = EksCluster(
            name=settings["name"],
            account=settings.get("account", ""),
            region=settings.get("region", str(default_region)),
        )
        if not REGION.fullmatch(cluster.region):
            raise ConfigurationError("kubernetes cluster region is invalid")
        clusters[label] = cluster
    return clusters


def _approval_scope(value: object) -> ApprovalScope | None:
    if value is None:
        return None
    if not isinstance(value, dict) or not set(value) <= {"approve"}:
        raise ConfigurationError("pull_requests has unknown keys")
    try:
        return ApprovalScope.from_config(value.get("approve"))
    except ApprovalScopeError as exc:
        raise ConfigurationError(str(exc)) from exc


def _include(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigurationError("runbooks include must be a list of directories")
    return tuple(item.strip("/") for item in value)


def _strings(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    ):
        raise ValueError("expected an object of strings")
    return dict(value)


def _absolute(value: object) -> Path:
    path = Path(str(value))
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("expected an absolute path")
    return path


def _relative(value: object) -> Path:
    path = Path(str(value))
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ValueError("expected a relative path inside the checkout")
    return path


def _entra(value: object) -> EntraSettings | None:
    if value is None:
        return None
    settings = _strings(value)
    return EntraSettings(
        mode=EntraMode(settings["mode"]),
        tenant_id=settings.get("tenant_id"),
        client_id=settings.get("client_id"),
    )


def _check(config: HandleConfig) -> None:
    approvals = config.approvals
    if not _TAG.fullmatch(approvals.approve_tag) or not _TAG.fullmatch(approvals.reject_tag):
        raise ConfigurationError("approval tags are invalid")
    if not config.agent_actor_ids or not all(
        _ACTOR.fullmatch(actor) for actor in config.agent_actor_ids | approvals.approver_ids
    ):
        raise ConfigurationError("agent_actor_ids are required and must be identifiers")
    if config.runbook_commit_sha is not None and not re.fullmatch(
        r"[0-9a-f]{40}", config.runbook_commit_sha
    ):
        raise ConfigurationError("runbook commit must be a full SHA")
    if config.runbook_include and not any(
        config.runbook_path == Path(path) or Path(path) in config.runbook_path.parents
        for path in config.runbook_include
    ):
        raise ConfigurationError("runbooks path must be inside an include directory")
    if not _BRANCH.fullmatch(config.runbook_branch) or ".." in config.runbook_branch:
        raise ConfigurationError("runbook branch is invalid")
    if config.runbook_auth is RunbookAuth.ENTRA:
        if config.entra is None or not config.runbook_repository.startswith("https://"):
            raise ConfigurationError("runbook auth entra needs an Entra identity and https")
    elif config.runbook_token_scope is not None:
        raise ConfigurationError("runbooks.token_scope only applies to auth entra")
    if config.runbook_token_scope is not None and not _TOKEN_SCOPE.fullmatch(
        config.runbook_token_scope
    ):
        raise ConfigurationError("runbooks.token_scope is invalid")
    if not 60 <= config.max_run_seconds <= 3_600:
        raise ConfigurationError("max_run_seconds is out of bounds")
    if config.profile is Profile.EKS:
        if (
            set(config.queue) != {"url"}
            or "bucket" not in config.storage
            or not set(config.storage) <= {"bucket", "kms_key_id"}
        ):
            raise ConfigurationError("eks profile needs queue.url and storage.bucket")
        if "kms_key_id" in config.storage and not _KMS_KEY.fullmatch(config.storage["kms_key_id"]):
            raise ConfigurationError("storage.kms_key_id must be a KMS key or alias ARN")
        if not config.region or not re.fullmatch(r"[a-z]{2}(?:-[a-z]+){1,2}-[0-9]", config.region):
            raise ConfigurationError("eks profile needs a region")
        if config.entra is not None and config.entra.mode is not EntraMode.AWS_OUTBOUND_FEDERATION:
            raise ConfigurationError("on eks, Entra tokens come from AWS outbound federation")
    else:
        if set(config.queue) != {"namespace", "name"} or set(config.storage) != {
            "account_url",
            "container",
        }:
            raise ConfigurationError("aks profile needs queue namespace/name and storage")
        if not _HTTPS_HOST.fullmatch(config.storage["account_url"]):
            raise ConfigurationError("storage account_url is invalid")
        if config.entra is None or config.entra.mode is not EntraMode.WORKLOAD_IDENTITY:
            raise ConfigurationError("aks profile needs Entra workload identity")
    if config.freshservice is None and config.azure_devops is None:
        raise ConfigurationError("configure at least one of freshservice and azure_devops")
    if config.azure_devops is not None and config.entra is None:
        raise ConfigurationError("azure_devops needs an Entra identity")
    if config.aws_accounts and config.profile is not Profile.EKS:
        raise ConfigurationError("cloud.aws needs the eks profile and its pod identity")
    if any(cluster.account not in config.aws_accounts for cluster in config.eks_clusters.values()):
        raise ConfigurationError("every kubernetes cluster names a cloud.aws account")
    if config.approval_scope is not None and config.azure_devops is None:
        raise ConfigurationError("pull_requests.approve needs a pull request source")


@dataclass(frozen=True, slots=True)
class Clients:
    """What a profile provides. Built once per Job."""

    queue: QueuePort
    objects: ObjectStore
    entra: TokenCredential | None
    aws: Any = None
    """The pod's boto3 session on eks, base identity of the cloud read roles."""


def build_entra(config: HandleConfig, session: Any = None) -> TokenCredential | None:
    """Entra credential: AWS outbound federation on eks, workload identity on aks."""

    if config.entra is None:
        return None
    if config.profile is Profile.AKS:
        return entra_credential(config.entra.mode)
    if session is None:
        import boto3

        session = boto3.Session(region_name=config.region)
    return entra_credential(
        config.entra.mode,
        tenant_id=config.entra.tenant_id,
        client_id=config.entra.client_id,
        sts=cast(Any, session.client("sts")),
    )


def build_clients(config: HandleConfig) -> Clients:
    if config.profile is Profile.EKS:
        import boto3

        from runbook_agent.runtime.sqs import SqsQueue
        from runbook_agent.runtime.storage import S3ObjectStore

        session = boto3.Session(region_name=config.region)
        entra = build_entra(config, session)
        return Clients(
            queue=SqsQueue(cast(Any, session.client("sqs")), queue_url=config.queue["url"]),
            objects=S3ObjectStore(
                cast(Any, session.client("s3")),
                bucket=config.storage["bucket"],
                kms=True,
                kms_key_id=config.storage.get("kms_key_id"),
            ),
            entra=entra,
            aws=session,
        )

    from azure.servicebus import AutoLockRenewer, ServiceBusClient, ServiceBusReceiveMode
    from azure.storage.blob import BlobServiceClient

    from runbook_agent.runtime.azure_blob import AzureBlobObjectStore
    from runbook_agent.runtime.servicebus import ServiceBusQueue

    credential = build_entra(config)
    assert credential is not None
    receiver = ServiceBusClient(config.queue["namespace"], credential).get_queue_receiver(
        config.queue["name"], receive_mode=ServiceBusReceiveMode.PEEK_LOCK
    )
    container = BlobServiceClient(
        config.storage["account_url"],
        credential=credential,
    ).get_container_client(config.storage["container"])
    return Clients(
        queue=ServiceBusQueue(
            receiver, renewer=AutoLockRenewer(), max_lock_seconds=config.max_run_seconds
        ),
        objects=AzureBlobObjectStore(container),
        entra=credential,
    )


def compose(
    config: HandleConfig,
    clients: Clients,
    *,
    routes: ModelRoutes,
    read_secret: Callable[[Path], str] = read_secret_file,
) -> MessageHandler:
    repository = LocalMarkdownRunbookRepository(
        config.runbook_checkout_dir / config.runbook_path,
        repository=config.runbook_repository,
        commit_sha=config.runbook_commit_sha,
    )
    snapshot = asyncio.run(repository.snapshot())

    tickets = None
    if config.freshservice is not None:
        from runbook_agent.runtime.fresh_http import UrllibFreshTransport
        from runbook_agent.runtime.fresh_tickets import FreshTicketAdapter

        fresh = config.freshservice
        base_url = str(fresh["base_url"])
        if not _HTTPS_HOST.fullmatch(base_url) or not base_url.endswith(".freshservice.com"):
            raise ConfigurationError("freshservice base_url is invalid")
        api_key = read_secret(_absolute(fresh["api_key_file"]))
        statuses = fresh.get("statuses", {})
        if not isinstance(statuses, dict):
            raise ConfigurationError("freshservice statuses are invalid")
        tickets = FreshTicketAdapter(
            UrllibFreshTransport(base_url, api_key),
            statuses={str(name): int(value) for name, value in statuses.items()},
        )

    pull_requests = None
    if config.azure_devops is not None:
        from runbook_agent.runtime.azure_devops import (
            AZURE_DEVOPS_SCOPE,
            AzureDevOpsPullRequests,
            UrllibAdoTransport,
        )

        if clients.entra is None:
            raise ConfigurationError("azure_devops needs an Entra identity")
        pull_requests = AzureDevOpsPullRequests(
            UrllibAdoTransport(
                config.azure_devops["organization_url"],
                bearer_provider(clients.entra, AZURE_DEVOPS_SCOPE),
            ),
            reviewer_id=config.azure_devops.get("reviewer_id"),
            actor_ids=config.agent_actor_ids,
        )

    cloud = kubernetes = None
    if config.aws_accounts:
        if clients.aws is None:
            raise ConfigurationError("cloud.aws needs the pod's AWS identity")
        cloud = AwsReader(clients.aws.client("sts"), config.aws_accounts)
        if config.eks_clusters:
            kubernetes = EksReader(cloud, config.eks_clusters)

    claims = ClaimStore(clients.objects)
    executor = AgentExecutor(
        model_for_alias=lambda alias: build_model(routes.route(alias), entra=clients.entra),
        knowledge=LocalKnowledge(config.runbook_checkout_dir),
        tickets=tickets,
        pull_requests=pull_requests,
        approval_scope=config.approval_scope,
        agent_ids=config.agent_actor_ids,
        reviews=ClaimReviewLedger(claims),
        cloud=cloud,
        kubernetes=kubernetes,
    )
    return MessageHandler(
        queue=clients.queue,
        claims=claims,
        audits=ObjectAuditStore(clients.objects),
        pending=PendingStore(clients.objects),
        executor=executor,
        snapshot=snapshot,
        approvals=config.approvals,
        agent_actor_ids=config.agent_actor_ids,
    )


STARTUP_FAILURE_BACKOFF_SECONDS = 300


class _Received:
    """The queue, with the message already received before the handler was composed."""

    def __init__(self, queue: QueuePort, message: QueueMessage) -> None:
        self._queue = queue
        self._message: QueueMessage | None = message

    def receive_one(self) -> QueueMessage | None:
        message, self._message = self._message, None
        return message

    def delete(self, receipt: str) -> None:
        self._queue.delete(receipt)

    def retry_later(self, receipt: str) -> None:
        self._queue.retry_later(receipt)


def main(
    env: Mapping[str, str] | None = None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Handle one message and print one sanitized JSON line. Exit 0 unless the Job failed.

    The message is received before anything that depends on the network, the checkout or the
    model, so that a failure afterwards leaves it to the queue: it comes back after the
    visibility timeout and reaches the dead-letter queue after ``maxReceiveCount`` deliveries.
    A failure before the message is received (configuration, identity) waits
    ``RUNBOOK_AGENT_STARTUP_BACKOFF_SECONDS`` before exiting: the autoscaler counts the Job as
    running meanwhile and does not start another one for the same message.
    """

    environment = env or os.environ
    try:
        config_path = _absolute(environment.get("RUNBOOK_AGENT_CONFIG", ""))
        config = load_config(config_path.read_text(encoding="utf-8"))
        clients = build_clients(config)
        message = clients.queue.receive_one()
    except Exception as exc:
        print(
            json.dumps(failure(exc, phase="startup")),
            file=sys.stderr,
        )
        sleep(_backoff(environment))
        return 1
    if message is None:
        print(json.dumps({"status": "ok", "disposition": Disposition.EMPTY.value}))
        return 0
    try:
        routes = parse_model_routes(config.model_routes_file.read_text(encoding="utf-8"))
        received = Clients(
            queue=_Received(clients.queue, message),
            objects=clients.objects,
            entra=clients.entra,
            aws=clients.aws,
        )
        handler = compose(config, received, routes=routes)
        disposition = asyncio.run(handler.handle_one())
    except Exception as exc:
        print(
            json.dumps(failure(exc, phase="handling")),
            file=sys.stderr,
        )
        return 1
    print(json.dumps({"status": "ok", "disposition": disposition.value}))
    return 1 if disposition is Disposition.FAILED else 0


def _backoff(environment: Mapping[str, str]) -> float:
    value = environment.get("RUNBOOK_AGENT_STARTUP_BACKOFF_SECONDS")
    try:
        seconds = float(value) if value is not None else STARTUP_FAILURE_BACKOFF_SECONDS
    except ValueError:
        seconds = STARTUP_FAILURE_BACKOFF_SECONDS
    return min(max(seconds, 0.0), 3_600.0)
