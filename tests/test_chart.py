import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from runbook_agent.agent.models import parse_model_routes
from runbook_agent.runtime.handle_entrypoint import load_config

CHART = Path(__file__).parent.parent / "charts" / "runbook-agent"
pytestmark = pytest.mark.skipif(shutil.which("helm") is None, reason="helm is not installed")


def render(*arguments: str) -> list[dict[str, Any]]:
    output = subprocess.run(
        ["helm", "template", "t", str(CHART), *arguments],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return [document for document in yaml.safe_load_all(output) if document]


def kinds(documents: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [document for document in documents if document["kind"] == kind]


@pytest.mark.parametrize(
    ("profile", "runtime_class", "trigger"),
    [
        ("eks", "isolated-sandbox", "aws-sqs-queue"),
        ("aks", "kata-vm-isolation", "azure-servicebus"),
    ],
)
def test_rendered_configuration_is_accepted_by_the_engine(
    profile: str, runtime_class: str, trigger: str
) -> None:
    documents = render("-f", str(CHART / "ci" / f"{profile}-values.yaml"))
    data = kinds(documents, "ConfigMap")[0]["data"]
    config = load_config(data["config.json"])
    parse_model_routes(data["models.json"])
    job = kinds(documents, "ScaledJob")[0]["spec"]
    pod = job["jobTargetRef"]["template"]["spec"]

    assert config.profile.value == profile
    assert job["triggers"][0]["type"] == trigger
    assert pod["runtimeClassName"] == runtime_class
    assert pod["automountServiceAccountToken"] is False
    assert job["jobTargetRef"]["backoffLimit"] == 0
    agent = pod["containers"][0]
    assert agent["securityContext"]["readOnlyRootFilesystem"] is True
    assert all(mount.get("readOnly") for mount in agent["volumeMounts"] if mount["name"] != "tmp")
    assert "git-key" not in {mount["name"] for mount in agent["volumeMounts"]}


def test_agent_only_gets_dns_and_declared_egress() -> None:
    documents = render("-f", str(CHART / "ci" / "aks-values.yaml"))
    policy = kinds(documents, "NetworkPolicy")[0]["spec"]

    assert policy["ingress"] == []
    assert len(policy["egress"]) == 1


@pytest.mark.parametrize(
    "override",
    [
        "runbooks.commitSha=main",
        "agent.agent_actor_ids=null",
        "profile=gke",
        "serviceAccount.annotations=null",
    ],
)
def test_missing_or_unsafe_values_fail_rendering(override: str) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        render("-f", str(CHART / "ci" / "aks-values.yaml"), "--set", override)


def test_entra_checkout_renders_without_git_secrets() -> None:
    documents = render(
        "-f",
        str(CHART / "ci" / "eks-values.yaml"),
        "--set",
        "runbooks.auth=entra",
        "--set",
        "runbooks.repository=https://dev.azure.com/example/project/_git/runbooks",
        "--set",
        "runbooks.sshKeySecret=",
        "--set",
        "runbooks.knownHostsConfigMap=",
    )
    config = load_config(kinds(documents, "ConfigMap")[0]["data"]["config.json"])
    pod = kinds(documents, "ScaledJob")[0]["spec"]["jobTargetRef"]["template"]["spec"]
    init = pod["initContainers"][0]

    assert config.runbook_auth.value == "entra"
    assert init["command"] == ["runbook-agent-checkout", "--defer-failure"]
    assert {volume["name"] for volume in pod["volumes"]}.isdisjoint({"git-key", "known-hosts"})
    assert {mount["name"] for mount in init["volumeMounts"]} == {"runbooks", "init-tmp", "config"}


@pytest.mark.parametrize(
    "overrides",
    [
        ["runbooks.auth=entra"],
        ["runbooks.auth=entra", "runbooks.repository=https://e.com/r", "agent.entra=null"],
        ["runbooks.auth=token"],
    ],
)
def test_runbook_auth_is_validated(overrides: list[str]) -> None:
    arguments = [part for override in overrides for part in ("--set", override)]
    with pytest.raises(subprocess.CalledProcessError):
        render("-f", str(CHART / "ci" / "eks-values.yaml"), *arguments)


def test_approval_scope_reaches_the_engine() -> None:
    documents = render(
        "-f",
        str(CHART / "ci" / "eks-values.yaml"),
        "--set-json",
        'agent.pull_requests={"approve":{"authors":["dev@example.com"],"target_branches":["main"]}}',
    )
    config = load_config(kinds(documents, "ConfigMap")[0]["data"]["config.json"])

    assert config.approval_scope is not None
    assert config.approval_scope.target_branches == ("main",)


def test_cloud_and_kubernetes_reads_reach_the_engine() -> None:
    documents = render(
        "-f",
        str(CHART / "ci" / "eks-values.yaml"),
        "--set-json",
        'agent.cloud={"aws":{"accounts":{"int":{"role_arn":"arn:aws:iam::111122223333:role/r"}}}}',
        "--set-json",
        'agent.kubernetes={"clusters":{"int":{"provider":"eks","name":"k8s-int","account":"int"}}}',
    )
    config = load_config(kinds(documents, "ConfigMap")[0]["data"]["config.json"])

    assert set(config.aws_accounts) == {"int"}
    assert config.eks_clusters["int"].account == "int"


def test_empty_commit_follows_the_branch() -> None:
    documents = render("-f", str(CHART / "ci" / "eks-values.yaml"), "--set", "runbooks.commitSha=")
    config = load_config(kinds(documents, "ConfigMap")[0]["data"]["config.json"])

    assert config.runbook_commit_sha is None
    assert config.runbook_branch == "main"


def test_failures_cannot_loop_through_the_autoscaler() -> None:
    documents = render("-f", str(CHART / "ci" / "eks-values.yaml"))
    job = kinds(documents, "ScaledJob")[0]["spec"]
    init = job["jobTargetRef"]["template"]["spec"]["initContainers"][0]

    assert job["triggers"][0]["metadata"]["scaleOnInFlight"] == "false"
    assert init["command"] == ["runbook-agent-checkout", "--defer-failure"]
    assert {mount["name"] for mount in init["volumeMounts"]} >= {"config", "git-key"}


def test_include_reaches_the_engine() -> None:
    documents = render(
        "-f",
        str(CHART / "ci" / "eks-values.yaml"),
        "--set-json",
        'runbooks.include=["runbooks","decisions"]',
    )
    config = load_config(kinds(documents, "ConfigMap")[0]["data"]["config.json"])

    assert config.runbook_include == ("runbooks", "decisions")
