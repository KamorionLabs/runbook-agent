"""Production one-poll composition for the Kubernetes CronJob."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import boto3
from boto3.session import Session
from botocore.config import Config as BotocoreConfig

from runbook_agent.adapters.runbooks.markdown import LocalMarkdownRunbookRepository
from runbook_agent.application.poll_once import PollOnceRunner, PollSummary
from runbook_agent.application.run_once import RunOnceProcessor
from runbook_agent.contracts.runbooks import RunbookSnapshot
from runbook_agent.runtime.async_utils import run_sync_daemon
from runbook_agent.runtime.aws import BedrockGateway, CostExplorerClient, CostExplorerReader
from runbook_agent.runtime.config import RuntimeConfig, read_secret_file
from runbook_agent.runtime.fresh_http import UrllibFreshTransport
from runbook_agent.runtime.freshservice import FreshserviceProvider
from runbook_agent.runtime.git_checkout import BoundedGitRunner, PrivateGitCheckout
from runbook_agent.runtime.storage import AuditStore, S3ClaimStore

_AWS_CONFIG = BotocoreConfig(
    connect_timeout=3,
    read_timeout=30,
    retries={"max_attempts": 2, "mode": "standard"},
    user_agent_extra="runbook-agent/0.1",
)


def main(env: Mapping[str, str] | None = None) -> int:
    """Run exactly one bounded poll and emit one sanitized JSON summary."""
    try:
        config = RuntimeConfig.from_env(env or os.environ)
        summary = asyncio.run(_run(config))
    except Exception:
        print(json.dumps({"reason": "runtime_failed", "status": "error"}, sort_keys=True))
        return 1
    print(json.dumps(asdict(summary), sort_keys=True))
    return 1 if summary.failed or summary.deadline_reached else 0


async def _run(config: RuntimeConfig) -> PollSummary:
    deadline = time.monotonic() + config.deadline_seconds
    api_key = await run_sync_daemon(
        max(0.001, deadline - time.monotonic()),
        read_secret_file,
        config.fresh_api_key_file,
    )
    transport = UrllibFreshTransport(config.fresh_base_url, api_key)
    ticketing = FreshserviceProvider(
        transport=transport,
        search_query=config.fresh_search_query,
        trigger_tag=config.fresh_trigger_tag,
        running_tag=f"{config.fresh_trigger_tag}Running",
        done_tag=f"{config.fresh_trigger_tag}Done",
        error_tag=f"{config.fresh_trigger_tag}Error",
    )

    checkout = PrivateGitCheckout(
        repository=config.runbook_repository,
        ref=config.runbook_ref,
        expected_sha=config.runbook_commit_sha,
        destination=config.runbook_checkout_dir,
        ssh_key_file=config.runbook_ssh_key_file,
        known_hosts_file=config.runbook_known_hosts_file,
        runner=BoundedGitRunner(timeout_seconds=max(0.1, min(30.0, deadline - time.monotonic()))),
    )
    commit_sha = await run_sync_daemon(max(0.001, deadline - time.monotonic()), checkout.fetch)
    runbook_root = config.runbook_checkout_dir / config.runbook_path
    if not runbook_root.is_dir():
        raise RuntimeError("configured runbook path is absent from the pinned checkout")
    repository = LocalMarkdownRunbookRepository(
        runbook_root,
        repository=config.runbook_repository,
        commit_sha=commit_sha,
    )
    snapshot = await _snapshot_with_deadline(repository, deadline)

    def aws_clients() -> tuple[Session, object, object, object]:
        session = Session(region_name=config.workload_region)
        return (
            session,
            session.client("sts", config=_AWS_CONFIG),
            session.client("s3", config=_AWS_CONFIG),
            session.client("bedrock-runtime", config=_AWS_CONFIG),
        )

    session, sts, s3, bedrock = await run_sync_daemon(
        max(0.001, deadline - time.monotonic()), aws_clients
    )

    def ce_factory(credentials: Mapping[str, str], region: str) -> CostExplorerClient:
        return cast(
            CostExplorerClient,
            boto3.client(
                "ce",
                region_name=region,
                config=_AWS_CONFIG,
                aws_access_key_id=credentials["aws_access_key_id"],
                aws_secret_access_key=credentials["aws_secret_access_key"],
                aws_session_token=credentials["aws_session_token"],
            ),
        )

    cost_reader = CostExplorerReader(
        cast(Any, sts),
        ce_factory=ce_factory,
        role_arn=config.cost_explorer_role_arn,
    )
    model_gateway = BedrockGateway(
        cast(Any, bedrock),
        model_id=config.bedrock_model_id,
        input_usd_per_mtok=config.bedrock_input_usd_per_mtok,
        output_usd_per_mtok=config.bedrock_output_usd_per_mtok,
    )

    def evidence_reader(_ticket: object) -> Mapping[str, object]:
        end = datetime.now(UTC).date()
        start = end - timedelta(days=30)
        return {
            "cost_and_usage": cost_reader.cost_and_usage(
                start=start,
                end=end,
                granularity="DAILY",
                dimension="SERVICE",
            ),
            "query": {
                "dimension": "SERVICE",
                "end_exclusive": end.isoformat(),
                "granularity": "DAILY",
                "start": start.isoformat(),
            },
        }

    runner = PollOnceRunner(
        ticketing=ticketing,
        claims=S3ClaimStore(cast(Any, s3), bucket=config.claim_bucket),
        audits=AuditStore(cast(Any, s3), bucket=config.audit_bucket),
        processor=RunOnceProcessor(model_gateway=model_gateway),
        snapshot=snapshot,
        evidence_reader=evidence_reader,
        deadline_seconds=config.deadline_seconds,
        deadline_at=deadline,
        trigger_tag=config.fresh_trigger_tag,
        max_batch=config.max_batch,
    )
    return await runner.run()


async def _snapshot_with_deadline(
    repository: LocalMarkdownRunbookRepository,
    deadline: float,
) -> RunbookSnapshot:
    return await run_sync_daemon(
        max(0.001, deadline - time.monotonic()),
        lambda: asyncio.run(repository.snapshot()),
    )
