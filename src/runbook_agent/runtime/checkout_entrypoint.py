"""`runbook-agent-checkout`: init container that checks the runbooks out over HTTPS.

It reads the same configuration file as ``runbook-agent-handle`` and runs only with
``runbooks.auth = "entra"``: the pod's Entra identity (AWS outbound federation on EKS,
workload identity on AKS) gets a short-lived token for ``runbooks.token_scope`` (Azure DevOps
by default), sent as an HTTP header that never reaches the command line, the remote URL or
the checkout. The commit is pinned when ``runbooks.commit_sha`` is set; otherwise the head of the
branch is taken, and the handler reads that commit from the checkout.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping
from typing import Any

from runbook_agent.runtime.azure_devops import AZURE_DEVOPS_SCOPE
from runbook_agent.runtime.config import ConfigurationError
from runbook_agent.runtime.entra import TokenCredential, bearer_provider
from runbook_agent.runtime.git_checkout import GitRunner, PrivateGitCheckout
from runbook_agent.runtime.handle_entrypoint import (
    HandleConfig,
    RunbookAuth,
    _absolute,
    build_entra,
    load_config,
)


def checkout(
    config: HandleConfig,
    credential: TokenCredential,
    *,
    runner: GitRunner | None = None,
) -> str:
    if config.runbook_auth is not RunbookAuth.ENTRA:
        raise ConfigurationError("runbook-agent-checkout needs runbooks.auth entra")
    scope = config.runbook_token_scope or AZURE_DEVOPS_SCOPE
    sha = PrivateGitCheckout(
        repository=config.runbook_repository,
        ref=f"refs/heads/{config.runbook_branch}",
        expected_sha=config.runbook_commit_sha,
        destination=config.runbook_checkout_dir,
        bearer_token=bearer_provider(credential, scope),
        runner=runner,
    ).fetch()
    if not (config.runbook_checkout_dir / config.runbook_path).is_dir():
        raise ConfigurationError("configured runbook path is absent from the checkout")
    return sha


def main(env: Mapping[str, str] | None = None, *, session: Any = None) -> int:
    """Check the runbooks out and print one sanitized JSON line."""

    environment = env or os.environ
    try:
        config_path = _absolute(environment.get("RUNBOOK_AGENT_CONFIG", ""))
        config = load_config(config_path.read_text(encoding="utf-8"))
        credential = build_entra(config, session)
        if credential is None:
            raise ConfigurationError("runbook-agent-checkout needs an Entra identity")
        sha = checkout(config, credential)
    except Exception as exc:
        print(json.dumps({"status": "error", "reason": type(exc).__name__}), file=sys.stderr)
        return 1
    print(json.dumps({"status": "ok", "commit": sha}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
