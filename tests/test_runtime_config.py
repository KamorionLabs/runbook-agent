import os
import time
from pathlib import Path

import pytest

from runbook_agent.runtime.config import ConfigurationError, RuntimeConfig, read_secret_file


def valid_env(tmp_path: Path) -> dict[str, str]:
    key = tmp_path / "fresh.key"
    ssh = tmp_path / "deploy.key"
    known = tmp_path / "known_hosts"
    for path in (key, ssh, known):
        path.write_text("mounted-secret\n")
    return {
        "FRESH_BASE_URL": "https://example.freshservice.com",
        "FRESH_API_KEY_FILE": str(key),
        "FRESH_TRIGGER_TAG": "FrontDevopsAuto",
        "FRESH_SEARCH_QUERY": (
            "tag:'FrontDevopsAuto' AND (tag:'Front-End' OR tag:'Digital') "
            "AND (status:2 OR status:3 OR status:6 OR status:7 OR status:8)"
        ),
        "AUDIT_BUCKET": "agent-audit-example",
        "CLAIM_BUCKET": "agent-audit-example",
        "BEDROCK_MODEL_ID": "eu.anthropic.claude-sonnet-5",
        "BEDROCK_INPUT_USD_PER_MTOK": "3",
        "BEDROCK_OUTPUT_USD_PER_MTOK": "15",
        "COST_EXPLORER_ROLE_ARN": ("arn:aws:iam::111122223333:role/agent-cost-read"),
        "RUNBOOK_REPOSITORY": "git@github.com:KamorionLabs/runbook-agent.git",
        "RUNBOOK_REF": "refs/heads/main",
        "RUNBOOK_COMMIT_SHA": "a" * 40,
        "RUNBOOK_PATH": "examples/runbooks",
        "RUNBOOK_SSH_KEY_FILE": str(ssh),
        "RUNBOOK_KNOWN_HOSTS_FILE": str(known),
        "RUNBOOK_CHECKOUT_DIR": str(tmp_path / "checkout"),
    }


def test_read_secret_accepts_confined_kubernetes_style_symlink(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    data = mount / "..data"
    data.mkdir(parents=True)
    (data / "api-key").write_text("value\n")
    (mount / "api-key").symlink_to(Path("..data/api-key"))

    assert read_secret_file(mount / "api-key") == "value"


def test_read_secret_rejects_external_symlink_and_fifo_without_blocking(tmp_path: Path) -> None:
    mount = tmp_path / "mount"
    mount.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("value")
    (mount / "escape").symlink_to(outside)
    fifo = mount / "fifo"
    os.mkfifo(fifo)

    with pytest.raises(ConfigurationError):
        read_secret_file(mount / "escape")
    started = time.monotonic()
    with pytest.raises(ConfigurationError):
        read_secret_file(fifo)
    assert time.monotonic() - started < 0.5


def test_runtime_config_is_fail_closed_and_never_loads_secret_contents(tmp_path: Path) -> None:
    env = valid_env(tmp_path)

    config = RuntimeConfig.from_env(env)

    assert config.workload_region == "eu-central-1"
    assert config.cost_explorer_region == "us-east-1"
    assert config.fresh_api_key_file.name == "fresh.key"
    assert "mounted-secret" not in repr(config)


def test_runtime_config_requires_model_and_rejects_plaintext_secret(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    env.pop("BEDROCK_MODEL_ID")
    env["FRESH_API_KEY"] = "must-not-be-accepted"

    with pytest.raises(ConfigurationError, match="plaintext secret"):
        RuntimeConfig.from_env(env)


def test_runtime_config_bounds_batch_and_deadline(tmp_path: Path) -> None:
    env = valid_env(tmp_path)
    env["MAX_BATCH"] = "4"

    with pytest.raises(ConfigurationError, match="MAX_BATCH"):
        RuntimeConfig.from_env(env)


@pytest.mark.parametrize(
    ("key", "value"),
    (
        ("FRESH_BASE_URL", "https://freshservice.example.com"),
        ("FRESH_BASE_URL", "https://example.freshservice.com/api"),
        ("FRESH_TRIGGER_TAG", "OtherTrigger"),
        ("FRESH_SEARCH_QUERY", "tag:'FrontDevopsAuto'"),
        ("BEDROCK_MODEL_ID", "other-model"),
        ("BEDROCK_INPUT_USD_PER_MTOK", "0.01"),
        ("COST_EXPLORER_ROLE_ARN", "arn:aws:iam::not-an-account:role/Other"),
        ("RUNBOOK_REPOSITORY", "git@github.com:Other/repository.git"),
        ("RUNBOOK_REF", "refs/heads/feature"),
        ("RUNBOOK_COMMIT_SHA", "not-a-sha"),
    ),
)
def test_runtime_config_rejects_scope_expansion(tmp_path: Path, key: str, value: str) -> None:
    env = valid_env(tmp_path)
    env[key] = value

    with pytest.raises(ConfigurationError):
        RuntimeConfig.from_env(env)
