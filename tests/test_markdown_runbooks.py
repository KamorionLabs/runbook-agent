import asyncio
import os
import subprocess
from pathlib import Path

import pytest

import runbook_agent.adapters.runbooks.markdown as markdown_adapter
from runbook_agent.adapters.runbooks.markdown import (
    LocalMarkdownRunbookRepository,
    RunbookValidationError,
)
from runbook_agent.contracts.ticketing import TicketObjectType
from tests.git_helpers import commit_all, commit_changes


def test_loads_valid_runbook_and_records_snapshot_sha(tmp_path: Path) -> None:
    (tmp_path / "estimate-cost.md").write_text(
        """---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types:
  - project_task
allowed_tools:
  - aws.cost.read
limits:
  max_cost_usd: 0.25
  timeout_seconds: 60
---
# Estimate AWS cost

Produce a sourced cost estimate. Never mutate cloud resources.
"""
    )
    commit_sha = commit_all(tmp_path)
    repository = LocalMarkdownRunbookRepository(
        tmp_path,
        repository="https://example.invalid/fixtures/runbooks.git",
        commit_sha=commit_sha,
    )

    snapshot = asyncio.run(repository.snapshot())

    assert snapshot.repository == "https://example.invalid/fixtures/runbooks.git"
    assert snapshot.commit_sha == commit_sha
    assert len(snapshot.runbooks) == 1
    runbook = snapshot.runbooks[0]
    assert runbook.name == "estimate-aws-cost"
    assert runbook.object_types == (TicketObjectType.PROJECT_TASK,)
    assert runbook.allowed_tools == ("aws.cost.read",)
    assert runbook.instructions.startswith("# Estimate AWS cost")


def test_rejects_arbitrary_command_field(tmp_path: Path) -> None:
    (tmp_path / "unsafe.md").write_text(
        """---
name: unsafe
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [project_task]
allowed_tools: [aws.cost.read]
limits: {max_cost_usd: 0.25, timeout_seconds: 60}
commands:
  - rm -rf /tmp/example
---
# Unsafe
"""
    )
    commit_sha = commit_all(tmp_path)
    repository = LocalMarkdownRunbookRepository(
        tmp_path,
        repository="https://example.invalid/fixtures/runbooks.git",
        commit_sha=commit_sha,
    )

    try:
        asyncio.run(repository.snapshot())
    except RunbookValidationError as exc:
        assert str(exc) == "unsafe.md: unsupported fields: commands"
    else:
        raise AssertionError("unsafe runbook should have been rejected")


def test_reads_runbook_content_from_pinned_commit(tmp_path: Path) -> None:
    runbook_path = tmp_path / "pinned.md"
    runbook_path.write_text(_runbook_text("committed-name"))
    commit_sha = commit_all(tmp_path)
    runbook_path.write_text(_runbook_text("mutable-worktree-name"))

    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=commit_sha,
        ).snapshot()
    )

    assert snapshot.commit_sha == commit_sha
    assert snapshot.runbooks[0].name == "committed-name"


def test_rejects_unregistered_capability(tmp_path: Path) -> None:
    (tmp_path / "unsafe-capability.md").write_text(
        _runbook_text("unsafe").replace("cloud.cost.estimate", "cloud.mutate")
    )
    commit_sha = commit_all(tmp_path)

    try:
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )
    except RunbookValidationError as exc:
        assert str(exc) == "unsafe-capability.md: unsupported capability: cloud.mutate"
    else:
        raise AssertionError("unregistered capability should have been rejected")


def test_rejects_tool_not_registered_for_capability(tmp_path: Path) -> None:
    (tmp_path / "unsafe-tool.md").write_text(
        _runbook_text("unsafe").replace("aws.cost.read", "shell.root")
    )
    commit_sha = commit_all(tmp_path)

    try:
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )
    except RunbookValidationError as exc:
        assert str(exc) == "unsafe-tool.md: unsupported tools: shell.root"
    else:
        raise AssertionError("unregistered tool should have been rejected")


@pytest.mark.parametrize(
    ("limits", "expected"),
    [
        (
            "{max_cost_usd: 0.25, timeout_seconds: 60, extra: 1}",
            "limits contain unsupported fields: extra",
        ),
        (
            "{max_cost_usd: .inf, timeout_seconds: 60}",
            "max_cost_usd must be finite and between 0 and 5",
        ),
        (
            "{max_cost_usd: '0.25', timeout_seconds: 60}",
            "max_cost_usd must be finite and between 0 and 5",
        ),
        (
            "{max_cost_usd: 0.25, timeout_seconds: 999999}",
            "timeout_seconds must be an integer between 1 and 1800",
        ),
    ],
)
def test_rejects_unbounded_or_invalid_limits(
    tmp_path: Path,
    limits: str,
    expected: str,
) -> None:
    text = _runbook_text("invalid-limits").replace(
        "{max_cost_usd: 0.25, timeout_seconds: 60}",
        limits,
    )
    (tmp_path / "invalid-limits.md").write_text(text)
    commit_sha = commit_all(tmp_path)

    with pytest.raises(RunbookValidationError, match=expected):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_oversized_runbook_before_yaml_parsing(tmp_path: Path) -> None:
    (tmp_path / "oversized.md").write_text(_runbook_text("oversized") + "x" * 300_000)
    commit_sha = commit_all(tmp_path)

    with pytest.raises(
        RunbookValidationError,
        match="oversized.md: runbook exceeds 262144-byte limit",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_yaml_aliases(tmp_path: Path) -> None:
    text = _runbook_text("aliases").replace(
        "object_types: [project_task]\nallowed_tools: [aws.cost.read]",
        "object_types: &types [project_task]\nallowed_tools: *types",
    )
    (tmp_path / "aliases.md").write_text(text)
    commit_sha = commit_all(tmp_path)

    with pytest.raises(RunbookValidationError, match="aliases.md: YAML aliases are not allowed"):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_ignores_git_replacement_objects(tmp_path: Path) -> None:
    runbook_path = tmp_path / "valid.md"
    runbook_path.write_text(_runbook_text("authorized-version"))
    authorized_commit = commit_all(tmp_path)
    runbook_path.write_text(_runbook_text("replacement-version"))
    replacement_commit = commit_changes(tmp_path, update_origin=False)
    subprocess.run(
        ["git", "replace", authorized_commit, replacement_commit],
        cwd=tmp_path,
        check=True,
    )

    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=authorized_commit,
        ).snapshot()
    )

    assert snapshot.runbooks[0].name == "authorized-version"


@pytest.mark.parametrize(
    ("origin", "repository"),
    [
        (
            "https://example.invalid/fixtures/runbooks.git",
            "git@example.invalid:fixtures/runbooks.git",
        ),
        (
            "git@example.invalid:fixtures/runbooks.git",
            "https://example.invalid/fixtures/runbooks.git",
        ),
        (
            "ssh://git@example.invalid:22/fixtures/runbooks.git",
            "https://example.invalid/fixtures/runbooks.git",
        ),
        (
            "https://example.invalid:443/fixtures/runbooks.git",
            "ssh://git@example.invalid/fixtures/runbooks.git",
        ),
        (
            "ssh://git@[::1]:22/fixtures/runbooks.git",
            "ssh://git@[::1]/fixtures/runbooks.git",
        ),
        (
            "git@[2001:0db8::1]:fixtures/runbooks.git",
            "ssh://git@[2001:db8::1]/fixtures/runbooks.git",
        ),
        (
            "https://EXAMPLE.INVALID./fixtures/runbooks.git",
            "https://example.invalid/fixtures/runbooks.git",
        ),
    ],
)
def test_accepts_supported_repository_identity_forms(
    tmp_path: Path,
    origin: str,
    repository: str,
) -> None:
    (tmp_path / "valid.md").write_text(_runbook_text("valid"))
    commit_sha = commit_all(tmp_path)
    subprocess.run(
        ["git", "remote", "set-url", "origin", origin],
        cwd=tmp_path,
        check=True,
    )

    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository=repository,
            commit_sha=commit_sha,
        ).snapshot()
    )

    assert snapshot.runbooks[0].name == "valid"


@pytest.mark.parametrize(
    "repository",
    [
        "fixtures/runbooks",
        "attacker/spoofed",
        "https://evil.invalid/fixtures/runbooks.git",
        "https:///fixtures/runbooks.git",
        "evil://example.invalid/fixtures/runbooks.git",
        "https://[invalid",
        "https://bad host.invalid/fixtures/runbooks.git",
        "https://example.invalid\\evil/fixtures/runbooks.git",
        "https://user@example.invalid/fixtures/runbooks.git",
        "https://example.invalid/fixtures/runbooks.git?ref=main",
        "https://example.invalid/fixtures/runbooks.git#fragment",
        "ssh://alice@example.invalid/fixtures/runbooks.git",
        "alice@example.invalid:fixtures/runbooks.git",
    ],
)
def test_rejects_mismatched_repository_identity(
    tmp_path: Path,
    repository: str,
) -> None:
    (tmp_path / "valid.md").write_text(_runbook_text("valid"))
    commit_sha = commit_all(tmp_path)

    with pytest.raises(
        RunbookValidationError,
        match="repository does not match the Git origin remote",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository=repository,
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_ipv6_host_port_identity_collision(tmp_path: Path) -> None:
    (tmp_path / "valid.md").write_text(_runbook_text("valid"))
    commit_sha = commit_all(tmp_path)
    subprocess.run(
        [
            "git",
            "remote",
            "set-url",
            "origin",
            "ssh://git@[::1]:2222/fixtures/runbooks.git",
        ],
        cwd=tmp_path,
        check=True,
    )

    with pytest.raises(
        RunbookValidationError,
        match="repository does not match the Git origin remote",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="ssh://git@[::1:2222]/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_deeply_nested_yaml(tmp_path: Path) -> None:
    deeply_nested = "[" * 2_000 + "0" + "]" * 2_000
    (tmp_path / "deep.md").write_text(
        _runbook_text("deep").replace('version: "1"', f"version: {deeply_nested}")
    )
    commit_sha = commit_all(tmp_path)

    with pytest.raises(RunbookValidationError, match="invalid YAML frontmatter"):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_large_but_parseable_yaml_cost_integer(tmp_path: Path) -> None:
    huge_integer = "9" * 4_000
    (tmp_path / "hostile-cost.md").write_text(
        _runbook_text("hostile-cost").replace(
            "max_cost_usd: 0.25",
            f"max_cost_usd: {huge_integer}",
        )
    )
    commit_sha = commit_all(tmp_path)

    with pytest.raises(
        RunbookValidationError,
        match="max_cost_usd must be finite and between 0 and 5",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_oversized_yaml_integer_scalar(tmp_path: Path) -> None:
    huge_integer = "9" * 5_000
    (tmp_path / "hostile.md").write_text(
        _runbook_text("hostile").replace('version: "1"', f"version: {huge_integer}")
    )
    commit_sha = commit_all(tmp_path)

    with pytest.raises(RunbookValidationError, match="invalid YAML frontmatter"):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_duplicate_yaml_keys(tmp_path: Path) -> None:
    text = _runbook_text("duplicates").replace(
        "capability: cloud.cost.estimate",
        "capability: cloud.cost.estimate\ncapability: cloud.cost.estimate",
    )
    (tmp_path / "duplicates.md").write_text(text)
    commit_sha = commit_all(tmp_path)

    with pytest.raises(
        RunbookValidationError,
        match="duplicates.md: duplicate YAML key: capability",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_rejects_commit_not_reachable_from_origin_ref(tmp_path: Path) -> None:
    runbook_path = tmp_path / "valid.md"
    runbook_path.write_text(_runbook_text("origin-version"))
    commit_all(tmp_path)
    runbook_path.write_text(_runbook_text("local-only-version"))
    local_commit = commit_changes(tmp_path, update_origin=False)

    with pytest.raises(
        RunbookValidationError,
        match="commit is not reachable from an origin remote ref",
    ):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=local_commit,
            ).snapshot()
        )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("blank-name", "blank-name.md: name must be a non-empty string"),
        ("empty-body", "empty-body.md: instructions must be non-empty"),
    ],
)
def test_rejects_blank_runbook_identifiers_or_instructions(
    tmp_path: Path,
    case: str,
    reason: str,
) -> None:
    if case == "blank-name":
        filename = "blank-name.md"
        text = _runbook_text("   ")
    else:
        filename = "empty-body.md"
        text = _runbook_text("empty-body").replace("# Pinned\n", "")
    (tmp_path / filename).write_text(text)
    commit_sha = commit_all(tmp_path)

    with pytest.raises(RunbookValidationError, match=reason):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=commit_sha,
            ).snapshot()
        )


def test_bounds_all_git_command_output(tmp_path: Path) -> None:
    (tmp_path / "valid.md").write_text(_runbook_text("valid"))
    (tmp_path / "large.bin").write_bytes(b"x" * 1_100_000)
    commit_sha = commit_all(tmp_path)
    repository = LocalMarkdownRunbookRepository(
        tmp_path,
        repository="https://example.invalid/fixtures/runbooks.git",
        commit_sha=commit_sha,
    )

    with pytest.raises(
        RunbookValidationError,
        match="Git output exceeds 1048576-byte limit",
    ):
        repository._git("show", f"{commit_sha}:large.bin")


def test_times_out_and_reaps_stalled_git_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    fake_git.write_text("#!/bin/sh\nsleep 5 &\nexit 0\n")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(markdown_adapter, "_GIT_TIMEOUT_SECONDS", 0.05)
    repository = LocalMarkdownRunbookRepository(
        tmp_path,
        repository="https://example.invalid/fixtures/runbooks.git",
        commit_sha="0" * 40,
    )

    with pytest.raises(RunbookValidationError, match="Git command exceeded timeout"):
        repository._git("status")


def _runbook_text(name: str) -> str:
    return f"""---
name: {name}
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [project_task]
allowed_tools: [aws.cost.read]
limits: {{max_cost_usd: 0.25, timeout_seconds: 60}}
---
# Pinned
"""


def test_without_a_commit_reads_the_checked_out_commit(tmp_path: Path) -> None:
    (tmp_path / "estimate.md").write_text(_runbook_text("head-version"))
    commit_sha = commit_all(tmp_path)

    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=None,
        ).snapshot()
    )

    assert snapshot.commit_sha == commit_sha
    assert snapshot.runbooks[0].name == "head-version"


def test_without_a_commit_refuses_an_unpublished_checkout(tmp_path: Path) -> None:
    (tmp_path / "estimate.md").write_text(_runbook_text("published"))
    commit_all(tmp_path)
    (tmp_path / "estimate.md").write_text(_runbook_text("local-only"))
    commit_changes(tmp_path, update_origin=False)

    with pytest.raises(RunbookValidationError, match="not reachable"):
        asyncio.run(
            LocalMarkdownRunbookRepository(
                tmp_path,
                repository="https://example.invalid/fixtures/runbooks.git",
                commit_sha=None,
            ).snapshot()
        )


def test_git_trusts_only_the_working_tree_of_the_runbooks(tmp_path: Path) -> None:
    (tmp_path / "runbooks").mkdir()
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)

    assert markdown_adapter._repository_top(tmp_path / "runbooks") == tmp_path
    assert markdown_adapter._repository_top(tmp_path) == tmp_path


def test_reads_a_checkout_owned_by_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "estimate.md").write_text(_runbook_text("owned-by-root"))
    commit_all(tmp_path)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")

    snapshot = asyncio.run(
        LocalMarkdownRunbookRepository(
            tmp_path,
            repository="https://example.invalid/fixtures/runbooks.git",
            commit_sha=None,
        ).snapshot()
    )

    assert snapshot.runbooks[0].name == "owned-by-root"
