import json
from pathlib import Path
from typing import Any

import pytest

from runbook_agent.runtime import checkout_entrypoint
from runbook_agent.runtime.config import ConfigurationError
from runbook_agent.runtime.handle_entrypoint import RunbookAuth, load_config

SHA = "a" * 40
REPOSITORY = "https://dev.azure.com/org/project/_git/runbooks"


def config(tmp_path: Path, **runbooks: object) -> dict[str, Any]:
    return {
        "profile": "eks",
        "region": "eu-central-1",
        "queue": {"url": "https://sqs.eu-central-1.amazonaws.com/000000000000/agent-events"},
        "storage": {"bucket": "agent-state"},
        "runbooks": {
            "repository": REPOSITORY,
            "commit_sha": SHA,
            "checkout_dir": str(tmp_path / "runbooks"),
            "path": "runbooks",
            "branch": "main",
            "auth": "entra",
            **runbooks,
        },
        "model_routes_file": "/etc/runbook-agent/models.json",
        "approvals": {"approve_tag": "AgentApproved", "reject_tag": "AgentRejected"},
        "agent_actor_ids": ["9000001"],
        "entra": {"mode": "aws-outbound-federation", "tenant_id": "t", "client_id": "c"},
        "azure_devops": {"organization_url": "https://dev.azure.com/org"},
    }


class Credential:
    def __init__(self) -> None:
        self.scopes: list[str] = []

    def get_token(self, *scopes: str, **kwargs: Any) -> Any:
        self.scopes.extend(scopes)

        class Token:
            token = "entra-token"
            expires_on = 4_102_444_800

        return Token()


class Runner:
    def __init__(self) -> None:
        self.environments: list[dict[str, str]] = []

    def run(self, args: tuple[str, ...], *, cwd: Path, env: dict[str, str]) -> str:
        self.environments.append(env)
        if "rev-parse" in args:
            return SHA
        if "for-each-ref" in args:
            return "refs/remotes/origin/runtime\n"
        if "ls-tree" in args:
            return f"100644 blob {'b' * 40} 3\trunbooks/handle.md\n"
        if "checkout" in args:
            (cwd / "runbooks").mkdir(exist_ok=True)
            (cwd / "runbooks" / "handle.md").write_text("run")
        return ""


def test_entra_checkout_uses_the_azure_devops_scope_by_default(tmp_path: Path) -> None:
    loaded = load_config(json.dumps(config(tmp_path)))
    credential = Credential()
    runner = Runner()

    assert loaded.runbook_auth is RunbookAuth.ENTRA
    assert checkout_entrypoint.checkout(loaded, credential, runner=runner) == SHA
    assert credential.scopes == ["499b84ac-1321-427f-aa17-267ca6975798/.default"]
    assert runner.environments[0]["GIT_CONFIG_VALUE_0"] == "Authorization: Bearer entra-token"


def test_entra_checkout_honours_a_custom_scope(tmp_path: Path) -> None:
    scope = "api://forge-example/.default"
    loaded = load_config(json.dumps(config(tmp_path, token_scope=scope)))
    credential = Credential()

    checkout_entrypoint.checkout(loaded, credential, runner=Runner())

    assert credential.scopes == [scope]


def test_ssh_configuration_is_refused(tmp_path: Path) -> None:
    document = config(tmp_path, auth="ssh", repository="git@example.com:org/runbooks.git")
    loaded = load_config(json.dumps(document))

    with pytest.raises(ConfigurationError):
        checkout_entrypoint.checkout(loaded, Credential(), runner=Runner())


@pytest.mark.parametrize(
    "runbooks",
    [
        {"auth": "token"},
        {"repository": "git@example.com:org/runbooks.git"},
        {"auth": "ssh", "token_scope": "api://x/.default"},
        {"token_scope": "not a scope"},
        {"branch": "../main"},
        {"extra": "key"},
    ],
)
def test_invalid_runbook_settings_fail_closed(tmp_path: Path, runbooks: dict[str, str]) -> None:
    with pytest.raises(ConfigurationError):
        load_config(json.dumps(config(tmp_path, **runbooks)))


def test_entra_checkout_needs_an_entra_identity(tmp_path: Path) -> None:
    document = config(tmp_path)
    del document["entra"]
    del document["azure_devops"]
    document["freshservice"] = {"base_url": "https://example.freshservice.com"}
    with pytest.raises(ConfigurationError):
        load_config(json.dumps(document))


def test_main_reports_errors_without_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config(tmp_path, auth="ssh", repository="git@e.com:o/r.git")))

    assert checkout_entrypoint.main({"RUNBOOK_AGENT_CONFIG": str(path)}) == 1
    assert json.loads(capsys.readouterr().err) == {
        "status": "error",
        "reason": "ConfigurationError",
    }


def test_checkout_without_a_commit_takes_the_head_of_the_branch(tmp_path: Path) -> None:
    document = config(tmp_path)
    del document["runbooks"]["commit_sha"]
    loaded = load_config(json.dumps(document))

    assert loaded.runbook_commit_sha is None
    assert checkout_entrypoint.checkout(loaded, Credential(), runner=Runner()) == SHA
