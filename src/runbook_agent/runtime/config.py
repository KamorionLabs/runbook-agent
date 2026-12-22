"""Typed, fail-closed runtime configuration."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


class ConfigurationError(ValueError):
    """Raised when deployment configuration is missing or unsafe."""


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    fresh_base_url: str
    fresh_api_key_file: Path
    fresh_search_query: str
    fresh_trigger_tag: str
    audit_bucket: str
    claim_bucket: str
    bedrock_model_id: str
    bedrock_input_usd_per_mtok: float
    bedrock_output_usd_per_mtok: float
    cost_explorer_role_arn: str
    runbook_repository: str
    runbook_ref: str
    runbook_commit_sha: str
    runbook_path: Path
    runbook_ssh_key_file: Path
    runbook_known_hosts_file: Path
    runbook_checkout_dir: Path
    workload_region: str = "eu-central-1"
    cost_explorer_region: str = "us-east-1"
    max_batch: int = 3
    deadline_seconds: int = 1_800

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> RuntimeConfig:
        forbidden = sorted(key for key in env if key in {"FRESH_API_KEY", "RUNBOOK_SSH_KEY"})
        if forbidden:
            raise ConfigurationError("plaintext secret environment variables are forbidden")

        def required(name: str) -> str:
            value = env.get(name, "")
            if not value or value != value.strip() or any(ord(c) < 32 for c in value):
                raise ConfigurationError(f"{name} is required")
            return value

        base_url = required("FRESH_BASE_URL")
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.port
            or parsed.path.strip("/")
            or parsed.query
            or parsed.fragment
            or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}\.freshservice\.com", parsed.hostname) is None
        ):
            raise ConfigurationError("FRESH_BASE_URL is not authorized")
        trigger_tag = required("FRESH_TRIGGER_TAG")
        search_query = required("FRESH_SEARCH_QUERY")
        if (
            trigger_tag != "FrontDevopsAuto"
            or search_query
            != "tag:'FrontDevopsAuto' AND (tag:'Front-End' OR tag:'Digital') "
            "AND (status:2 OR status:3 OR status:6 OR status:7 OR status:8)"
        ):
            raise ConfigurationError("Freshservice search configuration is invalid")
        try:
            max_batch = int(env.get("MAX_BATCH", "3"))
            deadline = int(env.get("DEADLINE_SECONDS", "1800"))
            input_price = float(required("BEDROCK_INPUT_USD_PER_MTOK"))
            output_price = float(required("BEDROCK_OUTPUT_USD_PER_MTOK"))
        except ValueError as exc:
            raise ConfigurationError("numeric runtime configuration is invalid") from exc
        if not 1 <= max_batch <= 3:
            raise ConfigurationError("MAX_BATCH must be between 1 and 3")
        if not 1 <= deadline <= 1_800:
            raise ConfigurationError("DEADLINE_SECONDS must be between 1 and 1800")
        if input_price != 3 or output_price != 15:
            raise ConfigurationError("Bedrock prices are not authorized")
        audit_bucket = required("AUDIT_BUCKET")
        claim_bucket = required("CLAIM_BUCKET")
        if (
            audit_bucket != claim_bucket
            or re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", audit_bucket) is None
        ):
            raise ConfigurationError("audit and claim bucket configuration is invalid")
        runbook_path = Path(env.get("RUNBOOK_PATH", "examples/runbooks"))
        if runbook_path != Path("examples/runbooks"):
            raise ConfigurationError("RUNBOOK_PATH must be a safe relative path")
        workload_region = env.get("AWS_REGION", "eu-central-1")
        if workload_region != "eu-central-1":
            raise ConfigurationError("AWS_REGION must be eu-central-1")
        ce_region = env.get("COST_EXPLORER_REGION", "us-east-1")
        if ce_region != "us-east-1":
            raise ConfigurationError("COST_EXPLORER_REGION must be us-east-1")
        model_id = required("BEDROCK_MODEL_ID")
        role_arn = required("COST_EXPLORER_ROLE_ARN")
        repository = required("RUNBOOK_REPOSITORY")
        runbook_ref = required("RUNBOOK_REF")
        commit_sha = required("RUNBOOK_COMMIT_SHA")
        if (
            model_id != "eu.anthropic.claude-sonnet-5"
            or re.fullmatch(r"arn:aws:iam::[0-9]{12}:role/[A-Za-z0-9+=,.@_/-]{1,512}", role_arn)
            is None
            or repository != "git@github.com:KamorionLabs/runbook-agent.git"
            or runbook_ref != "refs/heads/main"
            or re.fullmatch(r"[0-9a-f]{40}", commit_sha) is None
        ):
            raise ConfigurationError("runtime authorization scope is invalid")
        return cls(
            fresh_base_url=base_url.rstrip("/"),
            fresh_api_key_file=Path(required("FRESH_API_KEY_FILE")),
            fresh_search_query=search_query,
            fresh_trigger_tag=trigger_tag,
            audit_bucket=audit_bucket,
            claim_bucket=claim_bucket,
            bedrock_model_id=model_id,
            bedrock_input_usd_per_mtok=input_price,
            bedrock_output_usd_per_mtok=output_price,
            cost_explorer_role_arn=role_arn,
            runbook_repository=repository,
            runbook_ref=runbook_ref,
            runbook_commit_sha=commit_sha,
            runbook_path=runbook_path,
            runbook_ssh_key_file=Path(required("RUNBOOK_SSH_KEY_FILE")),
            runbook_known_hosts_file=Path(required("RUNBOOK_KNOWN_HOSTS_FILE")),
            runbook_checkout_dir=Path(required("RUNBOOK_CHECKOUT_DIR")),
            workload_region=workload_region,
            cost_explorer_region=ce_region,
            max_batch=max_batch,
            deadline_seconds=deadline,
        )


def read_secret_file(path: Path, *, max_bytes: int = 65_536) -> str:
    """Read a confined regular mounted secret with strict bounds."""
    try:
        mount_root = path.parent.resolve(strict=True)
        resolved = path.resolve(strict=True)
        resolved.relative_to(mount_root)
        flags = os.O_RDONLY | os.O_NONBLOCK
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(resolved, flags)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ConfigurationError("mounted secret must be a regular file")
            raw = os.read(descriptor, max_bytes + 1)
        finally:
            os.close(descriptor)
    except (OSError, ValueError) as exc:
        raise ConfigurationError("unable to read mounted secret file") from exc
    if not raw or len(raw) > max_bytes:
        raise ConfigurationError("mounted secret file is empty or too large")
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise ConfigurationError("mounted secret file must be UTF-8") from exc
    if not value or "\x00" in value:
        raise ConfigurationError("mounted secret file is invalid")
    return value
