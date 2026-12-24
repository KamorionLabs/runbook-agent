import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from runbook_agent.runtime.git_checkout import (
    BoundedGitRunner,
    GitCheckoutError,
    PrivateGitCheckout,
    _validate_tree_inventory,
)


class Runner:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls: list[tuple[tuple[str, ...], dict[str, str]]] = []
        self.tree = ""

    def run(self, args: tuple[str, ...], *, cwd: Path, env: dict[str, str]) -> str:
        self.calls.append((args, env))
        output = self.outputs.pop(0) if self.outputs else ""
        if "ls-tree" in args:
            self.tree = output
        if "checkout" in args:
            for line in filter(None, self.tree.split("\0")):
                _, path = line.split("\t", maxsplit=1)
                target = cwd / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("runbook")
        return output


def test_private_checkout_fetches_remote_tracking_ref_with_strict_ssh(tmp_path: Path) -> None:
    key, known = tmp_path / "key", tmp_path / "known_hosts"
    key.write_text("secret")
    known.write_text("github.com ssh-ed25519 AAAA")
    runner = Runner(
        [
            "",
            "",
            "",
            "a" * 40,
            "refs/remotes/origin/runtime\n",
            f"100644 blob {'b' * 40} 12\texamples/runbooks/cost.md\0",
            "",
        ]
    )
    checkout = PrivateGitCheckout(
        repository="git@github.com:KamorionLabs/runbooks.git",
        ref="main",
        expected_sha="a" * 40,
        destination=tmp_path / "checkout",
        ssh_key_file=key,
        known_hosts_file=known,
        runner=runner,
    )

    sha = checkout.fetch()

    assert sha == "a" * 40
    fetch, environment = runner.calls[2]
    destination = tmp_path / "checkout"
    assert fetch[:5] == (
        "git",
        "--no-replace-objects",
        "-c",
        f"safe.directory={destination}",
        "fetch",
    )
    assert all(args[3] == f"safe.directory={destination}" for args, _ in runner.calls)
    assert "--depth=1" in fetch
    assert not any(argument.startswith("--filter") for argument in fetch)
    assert "StrictHostKeyChecking=yes" in environment["GIT_SSH_COMMAND"]
    assert environment["GIT_ALLOW_PROTOCOL"] == "ssh"
    assert environment["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert environment["GIT_CONFIG_COUNT"] == "0"
    assert "GIT_CONFIG_KEY_0" not in environment
    assert "secret" not in repr(runner.calls)
    assert runner.calls[-1][0] == (
        "git",
        "--no-replace-objects",
        "-c",
        f"safe.directory={destination}",
        "-c",
        "core.sparseCheckout=true",
        "checkout",
        "--quiet",
        "--detach",
        "a" * 40,
    )


def test_private_checkout_rejects_non_full_sha_or_unpublished_ref(tmp_path: Path) -> None:
    key, known = tmp_path / "key", tmp_path / "known"
    key.write_text("x")
    known.write_text("x")
    checkout = PrivateGitCheckout(
        repository="git@github.com:KamorionLabs/runbooks.git",
        ref="main",
        expected_sha="a" * 40,
        destination=tmp_path / "checkout",
        ssh_key_file=key,
        known_hosts_file=known,
        runner=Runner(["", "", "", "short"]),
    )
    with pytest.raises(GitCheckoutError, match="full commit"):
        checkout.fetch()


def test_bounded_runner_kills_descendant_after_leader_exits(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    script = tmp_path / "spawn.py"
    script.write_text(
        "import subprocess,sys\n"
        "child=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
    )
    runner = BoundedGitRunner(timeout_seconds=0.2)

    with pytest.raises(GitCheckoutError, match="timeout"):
        runner.run((sys.executable, str(script)), cwd=tmp_path, env=dict(os.environ))

    child_pid = int(pid_file.read_text())
    for _ in range(50):
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.02)
    else:
        raise AssertionError("descendant process survived runner timeout")


def test_private_checkout_materializes_pinned_tree_with_real_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    remote = tmp_path / "remote.git"
    source.mkdir()
    subprocess.run(("git", "init", "--quiet"), cwd=source, check=True)
    subprocess.run(("git", "config", "user.email", "test@example.invalid"), cwd=source, check=True)
    subprocess.run(("git", "config", "user.name", "Test"), cwd=source, check=True)
    runbook = source / "examples" / "runbooks" / "cost.md"
    runbook.parent.mkdir(parents=True)
    runbook.write_text("pinned runbook\n")
    subprocess.run(("git", "add", "."), cwd=source, check=True)
    subprocess.run(("git", "commit", "--quiet", "-m", "test"), cwd=source, check=True)
    sha = subprocess.run(
        ("git", "rev-parse", "HEAD"), cwd=source, check=True, capture_output=True, text=True
    ).stdout.strip()
    branch = subprocess.run(
        ("git", "branch", "--show-current"),
        cwd=source,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(("git", "clone", "--quiet", "--bare", str(source), str(remote)), check=True)

    repository = "git@github.com:KamorionLabs/runbooks.git"
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.file://{remote}/.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", repository)
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "protocol.file.allow")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "always")
    key, known = tmp_path / "key", tmp_path / "known_hosts"
    key.write_text("test")
    known.write_text("github.com ssh-ed25519 AAAA")
    destination = tmp_path / "checkout"

    with pytest.raises(GitCheckoutError, match="Git command failed"):
        PrivateGitCheckout(
            repository=repository,
            ref=branch,
            expected_sha=sha,
            destination=destination,
            ssh_key_file=key,
            known_hosts_file=known,
        ).fetch()

    assert not (destination / "examples" / "runbooks" / "cost.md").exists()


def test_private_checkout_rejects_symlink_tree_entry(tmp_path: Path) -> None:
    key = tmp_path / "key"
    known_hosts = tmp_path / "known_hosts"
    key.write_text("key")
    known_hosts.write_text("github.com ssh-ed25519 AAAA")
    sha = "a" * 40
    runner = Runner(
        [
            "",
            "",
            "",
            sha,
            "refs/remotes/origin/runtime\n",
            f"120000 blob {'b' * 40} 12\texamples/runbooks/escape.md\0",
        ]
    )

    with pytest.raises(GitCheckoutError, match="tree is invalid"):
        PrivateGitCheckout(
            repository="git@github.com:KamorionLabs/private-runbooks.git",
            ref="refs/heads/main",
            expected_sha=sha,
            destination=tmp_path / "checkout",
            ssh_key_file=key,
            known_hosts_file=known_hosts,
            runner=runner,
        ).fetch()


def test_bearer_checkout_sends_the_token_as_a_header_over_https_only(tmp_path: Path) -> None:
    runner = Runner(
        [
            "",
            "",
            "",
            "a" * 40,
            "refs/remotes/origin/runtime\n",
            f"100644 blob {'b' * 40} 12\trunbooks/handle.md\0",
            "",
        ]
    )
    destination = tmp_path / "checkout"
    destination.mkdir()
    (destination / "stale.md").write_text("old")
    repository = "https://dev.azure.com/org/project/_git/runbooks"

    sha = PrivateGitCheckout(
        repository=repository,
        ref="refs/heads/main",
        expected_sha="a" * 40,
        destination=destination,
        bearer_token=lambda: "entra-token",
        runner=runner,
    ).fetch()

    assert sha == "a" * 40
    assert destination.is_dir() and not (destination / "stale.md").exists()
    fetch, environment = runner.calls[2]
    assert environment["GIT_ALLOW_PROTOCOL"] == "https"
    assert environment["GIT_CONFIG_KEY_0"] == "http.extraHeader"
    assert environment["GIT_CONFIG_VALUE_0"] == "Authorization: Bearer entra-token"
    assert environment["GIT_CONFIG_KEY_1"] == "http.followRedirects"
    assert environment["GIT_CONFIG_VALUE_1"] == "false"
    assert "GIT_SSH_COMMAND" not in environment
    assert all("entra-token" not in " ".join(args) for args, _ in runner.calls)


@pytest.mark.parametrize(
    ("repository", "token"),
    [
        ("git@github.com:KamorionLabs/runbooks.git", "token"),
        ("https://dev.azure.com/org/project/_git/runbooks", "two words"),
        ("https://dev.azure.com/org/project/_git/runbooks", ""),
    ],
)
def test_bearer_checkout_refuses_ssh_remotes_and_malformed_tokens(
    tmp_path: Path, repository: str, token: str
) -> None:
    with pytest.raises(GitCheckoutError):
        PrivateGitCheckout(
            repository=repository,
            ref="main",
            expected_sha="a" * 40,
            destination=tmp_path / "checkout",
            bearer_token=lambda: token,
            runner=Runner([]),
        ).fetch()


def test_checkout_needs_exactly_one_authentication(tmp_path: Path) -> None:
    key, known = tmp_path / "key", tmp_path / "known"
    key.write_text("x")
    known.write_text("x")
    for kwargs in (
        {},
        {"ssh_key_file": key, "known_hosts_file": known, "bearer_token": lambda: "t"},
    ):
        with pytest.raises(GitCheckoutError):
            PrivateGitCheckout(
                repository="https://dev.azure.com/org/project/_git/runbooks",
                ref="main",
                expected_sha="a" * 40,
                destination=tmp_path / "checkout",
                **kwargs,  # type: ignore[arg-type]
            )


def test_inventory_keeps_markdown_only_and_accepts_unicode_names() -> None:
    blob = "b" * 40
    inventory = "\0".join(
        [
            f"100644 blob {blob}      120\tbrain/decisions/2026-12-23 — Décision.md",
            f"100644 blob {blob}  5935997\tdeck/template.potx",
            f"160000 commit {blob}       -\tvendor/module",
            f"100644 blob {blob}       64\tagent-runbooks/review.md",
            "",
        ]
    )

    paths = _validate_tree_inventory(inventory)

    assert paths == (
        Path("brain/decisions/2026-12-23 — Décision.md"),
        Path("agent-runbooks/review.md"),
    )


@pytest.mark.parametrize(
    "entry",
    [
        f"120000 blob {'b' * 40} 12\tbrain/link.md",
        f"100644 blob {'b' * 40} 12\tbrain/../escape.md",
        f"100644 blob {'b' * 40} 12\tbrain/bad|name.md",
        f"100644 blob {'b' * 40} 2000000\tbrain/huge.md",
    ],
)
def test_inventory_refuses_unsafe_markdown_entries(entry: str) -> None:
    with pytest.raises(GitCheckoutError):
        _validate_tree_inventory(entry + "\0")


def test_include_restricts_the_listing_and_the_sparse_patterns(tmp_path: Path) -> None:
    key, known = tmp_path / "key", tmp_path / "known_hosts"
    key.write_text("key")
    known.write_text("github.com ssh-ed25519 AAAA")
    sha = "a" * 40
    runner = Runner(
        [
            "",
            "",
            "",
            sha,
            "refs/remotes/origin/runtime\n",
            f"100644 blob {'b' * 40} 12\tagent-runbooks/review.md\0",
            "",
        ]
    )
    destination = tmp_path / "checkout"

    PrivateGitCheckout(
        repository="git@github.com:KamorionLabs/runbooks.git",
        ref="refs/heads/main",
        expected_sha=None,
        destination=destination,
        ssh_key_file=key,
        known_hosts_file=known,
        include=("agent-runbooks", "brain"),
        runner=runner,
    ).fetch()

    listing = next(args for args, _ in runner.calls if "ls-tree" in args)
    assert listing[-3:] == ("--", "agent-runbooks", "brain")
    patterns = (destination / ".git" / "info" / "sparse-checkout").read_text().splitlines()
    assert patterns == ["/agent-runbooks/**/*.md", "/brain/**/*.md"]


@pytest.mark.parametrize("include", [("../brain",), ("/brain",), ("brain dir",), ("",)])
def test_include_paths_are_validated(tmp_path: Path, include: tuple[str, ...]) -> None:
    with pytest.raises(GitCheckoutError, match="include"):
        PrivateGitCheckout(
            repository="https://dev.azure.com/org/project/_git/runbooks",
            ref="refs/heads/main",
            expected_sha=None,
            destination=tmp_path / "checkout",
            bearer_token=lambda: "token",
            include=include,
        )


def test_failed_git_step_is_named_without_its_arguments(tmp_path: Path) -> None:
    runner = BoundedGitRunner(timeout_seconds=10)

    with pytest.raises(GitCheckoutError, match=r"^Git command failed \(git, exit 3\)$"):
        runner.run(
            (sys.executable, "-c", "import sys; sys.exit(3)", "https://secret.example/repo"),
            cwd=tmp_path,
            env=dict(os.environ),
        )
