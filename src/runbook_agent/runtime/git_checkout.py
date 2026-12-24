"""Authenticated, bounded checkout of a private immutable runbook snapshot."""

from __future__ import annotations

import contextlib
import os
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

from runbook_agent.repository_identity import repository_identity
from runbook_agent.runbook_policy import is_decision_record_path


class GitCheckoutError(RuntimeError):
    """A sanitized private-checkout failure."""


MAX_TREE_ENTRIES = 5_000
MAX_TREE_BYTES = 52_428_800
MAX_BLOB_BYTES = 1_048_576
_INCLUDE = re.compile(r"[A-Za-z0-9._-]{1,100}(?:/[A-Za-z0-9._-]{1,100}){0,9}")


class GitRunner(Protocol):
    def run(self, args: tuple[str, ...], *, cwd: Path, env: dict[str, str]) -> str: ...


class BoundedGitRunner:
    def __init__(self, *, timeout_seconds: float = 30, max_output_bytes: int = 1_000_000) -> None:
        self._timeout = timeout_seconds
        self._max_output = max_output_bytes

    def run(self, args: tuple[str, ...], *, cwd: Path, env: dict[str, str]) -> str:
        process: subprocess.Popen[bytes] | None = None
        try:
            process = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            if process.stdout is None:
                raise GitCheckoutError("Git output unavailable")
            descriptor = process.stdout.fileno()
            os.set_blocking(descriptor, False)
            deadline = time.monotonic() + self._timeout
            chunks: list[bytes] = []
            total = 0
            eof = False
            with selectors.DefaultSelector() as selector:
                selector.register(descriptor, selectors.EVENT_READ)
                while not eof:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise GitCheckoutError("Git command exceeded timeout")
                    events = selector.select(remaining)
                    if not events:
                        raise GitCheckoutError("Git command exceeded timeout")
                    for _key, _mask in events:
                        chunk = os.read(descriptor, 65_536)
                        if not chunk:
                            eof = True
                            break
                        total += len(chunk)
                        if total > self._max_output:
                            raise GitCheckoutError("Git command output exceeded limit")
                        chunks.append(chunk)
            code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
            if code != 0:
                raise GitCheckoutError(f"Git command failed ({_subcommand(args)}, exit {code})")
            return b"".join(chunks).decode("utf-8")
        except GitCheckoutError:
            if process is not None:
                _kill_group(process)
            raise
        except (OSError, UnicodeDecodeError, subprocess.TimeoutExpired) as exc:
            if process is not None:
                _kill_group(process)
            raise GitCheckoutError("Git command failed") from exc


class PrivateGitCheckout:
    def __init__(
        self,
        *,
        repository: str,
        ref: str,
        expected_sha: str | None,
        destination: Path,
        ssh_key_file: Path | None = None,
        known_hosts_file: Path | None = None,
        bearer_token: Callable[[], str] | None = None,
        include: tuple[str, ...] = (),
        runner: GitRunner | None = None,
    ) -> None:
        """Authenticate with an SSH key and known_hosts, or with a bearer token over HTTPS.

        ``expected_sha`` pins the commit; ``None`` takes the head of ``ref`` at fetch time.
        Only Markdown files are checked out, under ``include`` when it names directories:
        runbooks and decision records are Markdown, and a repository that also holds decks,
        images or notes in other formats stays within the size policy.
        """

        if repository_identity(repository) is None:
            raise GitCheckoutError("runbook repository identity is invalid")
        if (bearer_token is None) == (ssh_key_file is None and known_hosts_file is None):
            raise GitCheckoutError("use either SSH files or a bearer token")
        if bearer_token is not None and urlsplit(repository).scheme != "https":
            raise GitCheckoutError("bearer token authentication needs an https repository")
        if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,255}", ref) is None or ".." in ref:
            raise GitCheckoutError("runbook ref is invalid")
        if expected_sha is not None and re.fullmatch(r"[0-9a-f]{40}", expected_sha) is None:
            raise GitCheckoutError("expected runbook commit is invalid")
        if bearer_token is None and (
            ssh_key_file is None
            or known_hosts_file is None
            or not ssh_key_file.is_file()
            or not known_hosts_file.is_file()
        ):
            raise GitCheckoutError("SSH key or known_hosts file is unavailable")
        self._repository = repository
        self._ref = ref
        self._expected_sha = expected_sha
        self._destination = destination
        self._key = ssh_key_file
        self._known = known_hosts_file
        self._bearer = bearer_token
        if any(
            _INCLUDE.fullmatch(path) is None or any(part in {".", ".."} for part in path.split("/"))
            for path in include
        ):
            raise GitCheckoutError("runbook include path is invalid")
        self._include = include
        self._runner = runner or BoundedGitRunner(timeout_seconds=120)

    def fetch(self) -> str:
        self._reset_destination()
        environment = {
            "HOME": "/nonexistent",
            "XDG_CONFIG_HOME": "/nonexistent",
            "PATH": "/usr/bin:/bin",
            "LANG": "C",
            "LC_ALL": "C",
            "GIT_NO_LAZY_FETCH": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            **self._authentication(),
        }
        self._git(("init", "--quiet"), environment)
        self._git(("remote", "add", "origin", self._repository), environment)
        self._git(
            (
                "fetch",
                "--no-tags",
                "--depth=1",
                "origin",
                f"+{self._ref}:refs/remotes/origin/runtime",
            ),
            environment,
        )
        sha = self._git(("rev-parse", "refs/remotes/origin/runtime^{commit}"), environment).strip()
        if re.fullmatch(r"[0-9a-f]{40}", sha) is None:
            raise GitCheckoutError("fetched ref did not resolve to a full commit SHA")
        if self._expected_sha is not None and sha != self._expected_sha:
            raise GitCheckoutError("fetched ref did not match the expected commit SHA")
        refs = self._git(
            (
                "for-each-ref",
                "--format=%(refname)",
                "--contains",
                sha,
                "refs/remotes/origin/",
            ),
            environment,
        )
        if "refs/remotes/origin/runtime" not in refs.splitlines():
            raise GitCheckoutError("commit is not published by the fetched origin ref")
        tree = self._git(
            ("ls-tree", "-r", "-l", "-z", "--full-tree", sha, "--", *self._include), environment
        )
        paths = _validate_tree_inventory(tree)
        self._write_sparse_patterns()
        self._git(
            ("-c", "core.sparseCheckout=true", "checkout", "--quiet", "--detach", sha), environment
        )
        _validate_materialized_tree(self._destination, paths)
        return sha

    def _authentication(self) -> dict[str, str]:
        if self._bearer is not None:
            token = self._bearer()
            if not token or any(character.isspace() for character in token):
                raise GitCheckoutError("bearer token is invalid")
            return {
                "GIT_ALLOW_PROTOCOL": "https",
                "GIT_CONFIG_COUNT": "2",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": f"Authorization: Bearer {token}",
                "GIT_CONFIG_KEY_1": "http.followRedirects",
                "GIT_CONFIG_VALUE_1": "false",
            }
        return {
            "GIT_ALLOW_PROTOCOL": "ssh",
            "GIT_CONFIG_COUNT": "0",
            "GIT_SSH_COMMAND": "/usr/bin/ssh -F /dev/null -o BatchMode=yes "
            "-o IdentitiesOnly=yes -o StrictHostKeyChecking=yes "
            f"-o UserKnownHostsFile={shlex.quote(str(self._known))} "
            f"-i {shlex.quote(str(self._key))}",
        }

    def _write_sparse_patterns(self) -> None:
        patterns = [f"/{path}/**/*.md" for path in self._include] or ["*.md"]
        try:
            info = self._destination / ".git" / "info"
            info.mkdir(parents=True, exist_ok=True)
            (info / "sparse-checkout").write_text("\n".join(patterns) + "\n", encoding="utf-8")
        except OSError as exc:
            raise GitCheckoutError("unable to restrict the checkout") from exc

    def _reset_destination(self) -> None:
        """Empty the destination in place: it may be a mounted volume that cannot be removed."""

        try:
            if not self._destination.exists():
                self._destination.mkdir(parents=True, mode=0o700)
                return
            for child in self._destination.iterdir():
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
        except OSError as exc:
            raise GitCheckoutError("unable to reset ephemeral checkout") from exc

    def _git(self, args: tuple[str, ...], environment: dict[str, str]) -> str:
        """The checkout volume may belong to root (emptyDir): trust this directory only."""

        return self._runner.run(
            ("git", "--no-replace-objects", "-c", f"safe.directory={self._destination}", *args),
            cwd=self._destination,
            env=environment,
        )


_SUBCOMMANDS = ("init", "remote", "fetch", "rev-parse", "for-each-ref", "ls-tree", "checkout")


def _subcommand(args: tuple[str, ...]) -> str:
    """Name the Git step in an error, from a fixed vocabulary: arguments may carry URLs."""

    return next((arg for arg in args if arg in _SUBCOMMANDS), "git")


def _kill_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        if process.poll() is None:
            process.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        process.wait(timeout=1)


def _validate_tree_inventory(inventory: str) -> tuple[Path, ...]:
    """Select the Markdown entries of ``ls-tree -r -l -z`` and hold them to the size policy."""

    total_size = 0
    paths: list[Path] = []
    for entry in inventory.split("\0"):
        if not entry:
            continue
        match = re.fullmatch(r"([0-9]{6}) ([a-z]+) ([0-9a-f]{40}) +(-|[0-9]{1,10})\t(.+)", entry)
        if match is None:
            raise GitCheckoutError("runbook repository tree is invalid")
        mode, kind, size_text, name = match.group(1), match.group(2), match.group(4), match.group(5)
        if not name.endswith(".md"):
            continue
        if mode not in {"100644", "100755"} or kind != "blob" or not is_decision_record_path(name):
            raise GitCheckoutError("runbook repository tree is invalid")
        paths.append(Path(name))
        if len(paths) > MAX_TREE_ENTRIES:
            raise GitCheckoutError("runbook repository tree is outside size policy")
        size = int(size_text)
        if size > MAX_BLOB_BYTES:
            raise GitCheckoutError("runbook repository blob exceeds size policy")
        total_size += size
        if total_size > MAX_TREE_BYTES:
            raise GitCheckoutError("runbook repository tree exceeds size policy")
    if not paths:
        raise GitCheckoutError("runbook repository tree is outside size policy")
    return tuple(paths)


def _validate_materialized_tree(root: Path, paths: tuple[Path, ...]) -> None:
    resolved_root = root.resolve(strict=True)
    for relative in paths:
        candidate = root / relative
        if candidate.is_symlink() or not candidate.is_file():
            raise GitCheckoutError("checked-out runbook tree is invalid")
        try:
            candidate.resolve(strict=True).relative_to(resolved_root)
        except (OSError, ValueError) as exc:
            raise GitCheckoutError("checked-out runbook tree escaped repository root") from exc
