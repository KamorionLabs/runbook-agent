"""Validated Markdown runbook repository backed by immutable Git objects."""

import math
import os
import re
import selectors
import signal
import subprocess
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from runbook_agent.capabilities import SUPPORTED_CAPABILITIES, TOOLS_BY_CAPABILITY
from runbook_agent.contracts.runbooks import (
    RunbookDefinition,
    RunbookLimits,
    RunbookMode,
    RunbookSnapshot,
)
from runbook_agent.contracts.ticketing import TicketObjectType
from runbook_agent.repository_identity import repository_matches_origin
from runbook_agent.runbook_policy import are_decision_records, are_steps, is_model_alias

_MAX_RUNBOOKS = 100
_MAX_RUNBOOK_BYTES = 262_144
_MAX_GIT_OUTPUT_BYTES = 1_048_576
_MAX_TREE_LISTING_BYTES = 4_194_304
_GIT_TIMEOUT_SECONDS = 30.0


def _repository_top(path: Path) -> Path:
    """The working tree that holds ``path``: the only directory Git is told to trust.

    The checkout volume may belong to root (an emptyDir) while the agent runs as another
    user, and Git then refuses the repository as of dubious ownership.
    """

    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return path


class RunbookValidationError(ValueError):
    """Raised when a Markdown runbook violates the supported schema."""


def _terminate_process_group(process: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if process.poll() is None:
            process.kill()
    try:
        process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        if process.poll() is None:
            process.kill()
        with suppress(subprocess.TimeoutExpired):
            process.wait(timeout=1)


class LocalMarkdownRunbookRepository:
    """Read runbooks from a verified commit in the Git repository containing ``root``.

    ``commit_sha`` names that commit; ``None`` takes the commit checked out (``HEAD``), which must
    still be reachable from an origin remote ref.
    """

    def __init__(self, root: Path, *, repository: str, commit_sha: str | None) -> None:
        try:
            self._root = root.resolve()
        except (OSError, RuntimeError) as exc:
            raise RunbookValidationError("unable to resolve runbook path") from exc
        self._repository = repository
        self._commit_sha = commit_sha

    async def snapshot(self) -> RunbookSnapshot:
        commit_sha = self._verified_commit()
        try:
            git_root = Path(self._git("rev-parse", "--show-toplevel").strip()).resolve()
        except (OSError, RuntimeError) as exc:
            raise RunbookValidationError("unable to resolve Git repository path") from exc
        origin = self._git("remote", "get-url", "origin", cwd=git_root).strip()
        if not repository_matches_origin(self._repository, origin):
            raise RunbookValidationError("repository does not match the Git origin remote")
        origin_refs = self._git(
            "for-each-ref",
            "--format=%(refname)",
            "--contains",
            commit_sha,
            "refs/remotes/origin/",
            cwd=git_root,
        )
        if not origin_refs.strip():
            raise RunbookValidationError("commit is not reachable from an origin remote ref")
        try:
            relative_root = self._root.relative_to(git_root)
        except ValueError as exc:
            raise RunbookValidationError("runbook path is outside its Git repository") from exc

        tree_bytes = self._git_bytes_bounded(
            "ls-tree",
            "-r",
            "--name-only",
            "-z",
            commit_sha,
            "--",
            relative_root.as_posix(),
            cwd=git_root,
            max_bytes=_MAX_TREE_LISTING_BYTES,
        )
        try:
            tree_entries = tuple(
                entry.decode("utf-8") for entry in tree_bytes.split(b"\0") if entry
            )
        except UnicodeDecodeError as exc:
            raise RunbookValidationError("Git tree paths must be valid UTF-8") from exc
        paths = tuple(
            Path(entry)
            for entry in tree_entries
            if Path(entry).suffix == ".md" and Path(entry).parent == relative_root
        )
        if len(paths) > _MAX_RUNBOOKS:
            raise RunbookValidationError(f"runbook snapshot exceeds {_MAX_RUNBOOKS}-file limit")
        runbooks = tuple(
            self._load(path, self._read_blob(git_root, commit_sha, path)) for path in sorted(paths)
        )
        return RunbookSnapshot(
            repository=self._repository,
            commit_sha=commit_sha,
            runbooks=runbooks,
        )

    def _verified_commit(self) -> str:
        if self._commit_sha is None:
            head = self._git("rev-parse", "--verify", "HEAD^{commit}").strip()
            if re.fullmatch(r"[0-9a-f]{40}", head) is None:
                raise RunbookValidationError("checked out commit is not a full Git SHA")
            return head
        if re.fullmatch(r"[0-9a-f]{40}", self._commit_sha) is None:
            raise RunbookValidationError("commit_sha must be a full 40-character lowercase Git SHA")
        resolved = self._git("rev-parse", "--verify", f"{self._commit_sha}^{{commit}}").strip()
        if resolved != self._commit_sha:
            raise RunbookValidationError("commit_sha did not resolve to the requested commit")
        return resolved

    def _read_blob(self, git_root: Path, commit_sha: str, path: Path) -> str:
        object_name = f"{commit_sha}:{path.as_posix()}"
        size_text = self._git("cat-file", "-s", object_name, cwd=git_root).strip()
        try:
            size = int(size_text)
        except ValueError as exc:
            raise RunbookValidationError(f"{path.name}: invalid Git blob size") from exc
        if size > _MAX_RUNBOOK_BYTES:
            raise RunbookValidationError(
                f"{path.name}: runbook exceeds {_MAX_RUNBOOK_BYTES}-byte limit"
            )
        return self._git("show", object_name, cwd=git_root)

    def _git_bytes_bounded(
        self,
        *args: str,
        cwd: Path,
        max_bytes: int,
    ) -> bytes:
        process: subprocess.Popen[bytes] | None = None
        try:
            environment = os.environ.copy()
            environment.update(
                {
                    "GIT_NO_LAZY_FETCH": "1",
                    "GIT_TERMINAL_PROMPT": "0",
                }
            )
            process = subprocess.Popen(
                [
                    "git",
                    "--no-replace-objects",
                    "-c",
                    f"safe.directory={_repository_top(cwd)}",
                    "-C",
                    str(cwd),
                    *args,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=environment,
                start_new_session=True,
            )
            if process.stdout is None:
                raise RunbookValidationError("unable to access Git repository")

            file_descriptor = process.stdout.fileno()
            os.set_blocking(file_descriptor, False)
            deadline = time.monotonic() + _GIT_TIMEOUT_SECONDS
            chunks: list[bytes] = []
            total = 0
            reached_eof = False
            with selectors.DefaultSelector() as selector:
                selector.register(file_descriptor, selectors.EVENT_READ)
                while not reached_eof:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise RunbookValidationError("Git command exceeded timeout")
                    events = selector.select(timeout=remaining)
                    if not events:
                        raise RunbookValidationError("Git command exceeded timeout")
                    for _key, _events in events:
                        try:
                            chunk = os.read(file_descriptor, 65_536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            reached_eof = True
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise RunbookValidationError(
                                f"Git output exceeds {max_bytes}-byte limit"
                            )
                        chunks.append(chunk)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RunbookValidationError("Git command exceeded timeout")
            try:
                return_code = process.wait(timeout=remaining)
            except subprocess.TimeoutExpired as exc:
                raise RunbookValidationError("Git command exceeded timeout") from exc
            if return_code != 0:
                raise RunbookValidationError("unable to access Git repository")
            return b"".join(chunks)
        except RunbookValidationError:
            if process is not None:
                _terminate_process_group(process)
            raise
        except OSError as exc:
            if process is not None:
                _terminate_process_group(process)
            raise RunbookValidationError("unable to access Git repository") from exc

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        output = self._git_bytes_bounded(
            *args,
            cwd=cwd or self._root,
            max_bytes=_MAX_GIT_OUTPUT_BYTES,
        )
        try:
            return output.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RunbookValidationError("Git output must be valid UTF-8") from exc

    @staticmethod
    def _load(path: Path, text: str) -> RunbookDefinition:
        if not text.startswith("---\n"):
            raise RunbookValidationError(f"{path.name}: missing YAML frontmatter")
        try:
            frontmatter, instructions = text[4:].split("\n---\n", maxsplit=1)
        except ValueError as exc:
            raise RunbookValidationError(f"{path.name}: unterminated YAML frontmatter") from exc

        try:
            if any(isinstance(event, yaml.AliasEvent) for event in yaml.parse(frontmatter)):
                raise RunbookValidationError(f"{path.name}: YAML aliases are not allowed")
            yaml_node = yaml.compose(frontmatter)
            if yaml_node is None:
                raise RunbookValidationError(f"{path.name}: frontmatter must be a mapping")
            duplicate_key = _duplicate_yaml_key(yaml_node)
            if duplicate_key is not None:
                raise RunbookValidationError(f"{path.name}: duplicate YAML key: {duplicate_key}")
            metadata = yaml.safe_load(frontmatter)
        except RunbookValidationError:
            raise
        except (yaml.YAMLError, ValueError, OverflowError, RecursionError) as exc:
            raise RunbookValidationError(f"{path.name}: invalid YAML frontmatter") from exc
        if not isinstance(metadata, dict):
            raise RunbookValidationError(f"{path.name}: frontmatter must be a mapping")
        supported_fields = {
            "name",
            "version",
            "capability",
            "trigger_tag",
            "object_types",
            "allowed_tools",
            "limits",
            "model",
            "decision_records",
            "steps",
            "mode",
        }
        unsupported_fields = sorted(str(key) for key in metadata if key not in supported_fields)
        if unsupported_fields:
            fields = ", ".join(unsupported_fields)
            raise RunbookValidationError(f"{path.name}: unsupported fields: {fields}")

        def required_string(key: str) -> str:
            value = metadata.get(key)
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise RunbookValidationError(f"{path.name}: {key} must be a non-empty string")
            return value.strip()

        object_types = _string_list(metadata, "object_types", path)
        allowed_tools = _string_list(metadata, "allowed_tools", path)
        capability = required_string("capability")
        if capability not in SUPPORTED_CAPABILITIES:
            raise RunbookValidationError(f"{path.name}: unsupported capability: {capability}")
        unsupported_tools = sorted(set(allowed_tools) - TOOLS_BY_CAPABILITY[capability])
        if unsupported_tools:
            tools = ", ".join(unsupported_tools)
            raise RunbookValidationError(f"{path.name}: unsupported tools: {tools}")
        limits = metadata.get("limits")
        if not isinstance(limits, dict):
            raise RunbookValidationError(f"{path.name}: limits must be a mapping")

        try:
            normalized_types = tuple(TicketObjectType(value) for value in object_types)
        except ValueError as exc:
            raise RunbookValidationError(f"{path.name}: unsupported object type") from exc

        normalized_instructions = instructions.strip()
        if not normalized_instructions:
            raise RunbookValidationError(f"{path.name}: instructions must be non-empty")

        model = metadata.get("model")
        if model is not None and not is_model_alias(model):
            raise RunbookValidationError(f"{path.name}: model must be a deployment alias")
        decision_records = metadata.get("decision_records", [])
        if not isinstance(decision_records, list) or not are_decision_records(decision_records):
            raise RunbookValidationError(
                f"{path.name}: decision_records must be unique relative Markdown paths"
            )
        steps = metadata.get("steps", [])
        if not isinstance(steps, list) or not are_steps(steps):
            raise RunbookValidationError(f"{path.name}: steps must be unique single-line strings")
        try:
            mode = RunbookMode(metadata.get("mode", RunbookMode.PROPOSAL.value))
        except ValueError as exc:
            raise RunbookValidationError(f"{path.name}: unsupported mode") from exc

        return RunbookDefinition(
            name=required_string("name"),
            version=required_string("version"),
            capability=capability,
            trigger_tag=required_string("trigger_tag"),
            object_types=normalized_types,
            allowed_tools=allowed_tools,
            limits=_validated_limits(limits, path),
            instructions=normalized_instructions,
            model=model,
            decision_records=tuple(decision_records),
            steps=tuple(steps),
            mode=mode,
        )


def _string_list(metadata: dict[str, Any], key: str, path: Path) -> tuple[str, ...]:
    value = metadata.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        raise RunbookValidationError(f"{path.name}: {key} must be a non-empty list of strings")
    return tuple(value)


def _duplicate_yaml_key(node: Node) -> str | None:
    if isinstance(node, MappingNode):
        seen: set[str] = set()
        for key_node, value_node in node.value:
            if isinstance(key_node, ScalarNode):
                key = str(key_node.value)
                if key in seen:
                    return key
                seen.add(key)
            nested = _duplicate_yaml_key(value_node)
            if nested is not None:
                return nested
    elif isinstance(node, SequenceNode):
        for item in node.value:
            nested = _duplicate_yaml_key(item)
            if nested is not None:
                return nested
    return None


def _validated_limits(value: dict[Any, Any], path: Path) -> RunbookLimits:
    supported = {"max_cost_usd", "timeout_seconds"}
    unsupported = sorted(str(key) for key in value if key not in supported)
    if unsupported:
        fields = ", ".join(unsupported)
        raise RunbookValidationError(f"{path.name}: limits contain unsupported fields: {fields}")

    max_cost_usd = value.get("max_cost_usd")
    if (
        isinstance(max_cost_usd, bool)
        or not isinstance(max_cost_usd, (int, float))
        or (isinstance(max_cost_usd, float) and not math.isfinite(max_cost_usd))
        or not 0 < max_cost_usd <= 5
    ):
        raise RunbookValidationError(
            f"{path.name}: max_cost_usd must be finite and between 0 and 5"
        )

    timeout_seconds = value.get("timeout_seconds")
    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, int)
        or not 1 <= timeout_seconds <= 1800
    ):
        raise RunbookValidationError(
            f"{path.name}: timeout_seconds must be an integer between 1 and 1800"
        )

    return RunbookLimits(
        max_cost_usd=float(max_cost_usd),
        timeout_seconds=timeout_seconds,
    )
