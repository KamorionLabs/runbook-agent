"""`runbook-agent-checkout`: init container that checks the runbooks out.

It reads the same configuration file as ``runbook-agent-handle``. With ``runbooks.auth =
"entra"``, the pod's Entra identity (AWS outbound federation on EKS, workload identity on AKS)
gets a short-lived token for ``runbooks.token_scope`` (Azure DevOps by default), sent as an
HTTP header that never reaches the command line, the remote URL or the checkout. With
``"ssh"``, a deploy key and a pinned known_hosts file are mounted. The commit is pinned when
``runbooks.commit_sha`` is set; otherwise the head of the branch is taken, and the handler
reads that commit from the checkout.

With ``--defer-failure`` a failed checkout empties the checkout directory and exits 0: the
handler then receives the message first and fails on the missing checkout, so the message goes
back to the queue and reaches the dead-letter queue after ``maxReceiveCount`` deliveries. A
failing init container would leave the message unread, and the autoscaler would start a new Job
for it at every polling interval.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from runbook_agent.runtime.azure_devops import AZURE_DEVOPS_SCOPE
from runbook_agent.runtime.config import ConfigurationError
from runbook_agent.runtime.entra import TokenCredential, bearer_provider
from runbook_agent.runtime.errors import failure
from runbook_agent.runtime.git_checkout import GitRunner, PrivateGitCheckout
from runbook_agent.runtime.handle_entrypoint import (
    HandleConfig,
    RunbookAuth,
    _absolute,
    build_entra,
    load_config,
)

SSH_KEY_FILE = Path("/secrets/git/ssh-privatekey")
KNOWN_HOSTS_FILE = Path("/secrets/known-hosts/known_hosts")


def checkout(
    config: HandleConfig,
    credential: TokenCredential | None,
    *,
    runner: GitRunner | None = None,
    ssh_key_file: Path = SSH_KEY_FILE,
    known_hosts_file: Path = KNOWN_HOSTS_FILE,
) -> str:
    common: dict[str, Any] = {
        "repository": config.runbook_repository,
        "ref": f"refs/heads/{config.runbook_branch}",
        "expected_sha": config.runbook_commit_sha,
        "destination": config.runbook_checkout_dir,
        "include": config.runbook_include,
        "runner": runner,
    }
    if config.runbook_auth is RunbookAuth.ENTRA:
        if credential is None:
            raise ConfigurationError("runbook-agent-checkout needs an Entra identity")
        scope = config.runbook_token_scope or AZURE_DEVOPS_SCOPE
        sha = PrivateGitCheckout(bearer_token=bearer_provider(credential, scope), **common).fetch()
    else:
        sha = _ssh_checkout(common, ssh_key_file, known_hosts_file)
    if not (config.runbook_checkout_dir / config.runbook_path).is_dir():
        raise ConfigurationError("configured runbook path is absent from the checkout")
    return sha


def _ssh_checkout(common: dict[str, Any], key: Path, known_hosts: Path) -> str:
    """OpenSSH refuses a group-readable key: use a private copy, removed after the fetch."""

    descriptor, name = tempfile.mkstemp(prefix="git-key-")
    private = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as copy:
            copy.write(key.read_bytes())
        private.chmod(0o600)
        return PrivateGitCheckout(
            ssh_key_file=private, known_hosts_file=known_hosts, **common
        ).fetch()
    finally:
        private.unlink(missing_ok=True)


def _empty(directory: Path) -> None:
    if not directory.is_dir():
        return
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def main(
    env: Mapping[str, str] | None = None,
    *,
    session: Any = None,
    argv: Sequence[str] | None = None,
) -> int:
    """Check the runbooks out and print one sanitized JSON line."""

    environment = env or os.environ
    arguments = list(sys.argv[1:] if argv is None else argv)
    if any(argument != "--defer-failure" for argument in arguments):
        print(json.dumps({"status": "error", "reason": "usage"}), file=sys.stderr)
        return 2
    defer = "--defer-failure" in arguments
    config: HandleConfig | None = None
    try:
        config_path = _absolute(environment.get("RUNBOOK_AGENT_CONFIG", ""))
        config = load_config(config_path.read_text(encoding="utf-8"))
        credential = (
            build_entra(config, session) if config.runbook_auth is RunbookAuth.ENTRA else None
        )
        sha = checkout(config, credential)
    except Exception as exc:
        print(
            json.dumps(failure(exc, deferred=defer)),
            file=sys.stderr,
        )
        if not defer:
            return 1
        if config is not None:
            _empty(config.runbook_checkout_dir)
        return 0
    print(json.dumps({"status": "ok", "commit": sha}))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
