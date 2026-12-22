"""Process one normalized ticket against a pinned runbook snapshot."""

import asyncio
import hashlib
import ipaddress
import json
import math
import re
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlsplit

from runbook_agent.capabilities import (
    SINGLE_CALL_CAPABILITIES,
    SUPPORTED_CAPABILITIES,
    TOOLS_BY_CAPABILITY,
)
from runbook_agent.contracts.model_gateway import ModelGateway, ModelMessage, ModelRequest
from runbook_agent.contracts.runbooks import (
    RunbookDefinition,
    RunbookLimits,
    RunbookMode,
    RunbookSnapshot,
)
from runbook_agent.contracts.ticketing import (
    TicketObjectType,
    TicketReference,
    validate_exact_tag,
)
from runbook_agent.repository_identity import repository_identity
from runbook_agent.runbook_policy import are_decision_records, are_steps, is_model_alias
from runbook_agent.security import contains_sensitive_material


class NoMatchingRunbookError(LookupError):
    """Raised when no runbook authorizes a ticket."""


class InvalidModelOutputError(ValueError):
    """Raised when a model gateway returns unsafe or malformed output."""


class ModelLimitExceededError(RuntimeError):
    """Raised when a model gateway exceeds a core-enforced runbook limit."""


class ModelExecutionError(RuntimeError):
    """Raised when a model gateway fails before returning a response."""


class UnsupportedRunbookPolicyError(ValueError):
    """Raised when an adapter supplies a runbook outside the code policy."""


@dataclass(frozen=True, slots=True)
class RunResult:
    """Provider-neutral result suitable for publication back to a ticket."""

    run_id: str
    ticket_id: str
    capability: str
    runbook_name: str
    runbook_repository: str
    runbook_commit_sha: str
    output: Mapping[str, object]


class RunOnceProcessor:
    """Select one authorized runbook and execute it through a model gateway."""

    def __init__(self, *, model_gateway: ModelGateway) -> None:
        self._model_gateway = model_gateway

    async def process(
        self,
        ticket: TicketReference,
        snapshot: RunbookSnapshot,
        *,
        evidence: Mapping[str, object] | None = None,
    ) -> RunResult:
        _validate_ticket_policy(ticket)
        _validate_snapshot_policy(snapshot)
        for candidate in snapshot.runbooks:
            _validate_runbook_policy(candidate)
        runbook = self._select_runbook(ticket, snapshot)
        payload = self._payload(ticket, runbook, evidence=evidence)
        run_id = _run_id_from_payload(self._payload(ticket, runbook), snapshot, runbook)
        request = ModelRequest(
            model_alias="reasoning.primary",
            messages=(
                ModelMessage(role="system", content=runbook.instructions),
                ModelMessage(role="user", content=payload),
            ),
            output_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["summary", "assumptions", "sources", "mutations"],
                "properties": {
                    "summary": {"type": "string"},
                    "assumptions": {"type": "array", "items": {"type": "string"}},
                    "sources": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["title", "url"],
                            "properties": {
                                "title": {"type": "string"},
                                "url": {"type": "string"},
                            },
                        },
                    },
                    "mutations": {"type": "array", "maxItems": 0},
                },
            },
            max_cost_usd=runbook.limits.max_cost_usd,
            timeout_seconds=runbook.limits.timeout_seconds,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + runbook.limits.timeout_seconds
        gateway_task = asyncio.create_task(self._model_gateway.complete(request))
        try:
            done, _ = await asyncio.wait(
                {gateway_task},
                timeout=runbook.limits.timeout_seconds,
            )
        except asyncio.CancelledError:
            gateway_task.cancel()
            gateway_task.add_done_callback(_consume_task_result)
            raise
        if not done or loop.time() >= deadline:
            gateway_task.cancel()
            gateway_task.add_done_callback(_consume_task_result)
            raise ModelLimitExceededError("model request exceeded runbook timeout_seconds")
        try:
            response = gateway_task.result()
        except asyncio.CancelledError as exc:
            raise ModelExecutionError("model gateway cancelled itself") from exc
        except Exception as exc:
            raise ModelExecutionError("model gateway failed") from exc
        cost_usd = getattr(response, "cost_usd", None)
        if (
            isinstance(cost_usd, bool)
            or not isinstance(cost_usd, (int, float))
            or (isinstance(cost_usd, float) and not math.isfinite(cost_usd))
            or cost_usd < 0
            or cost_usd > runbook.limits.max_cost_usd
        ):
            raise ModelLimitExceededError("model cost exceeds runbook max_cost_usd")
        output = _validated_model_output(getattr(response, "content", None))
        if loop.time() >= deadline:
            raise ModelLimitExceededError("model request exceeded runbook timeout_seconds")
        return RunResult(
            run_id=run_id,
            ticket_id=ticket.object_id,
            capability=runbook.capability,
            runbook_name=runbook.name,
            runbook_repository=snapshot.repository,
            runbook_commit_sha=snapshot.commit_sha,
            output=output,
        )

    @staticmethod
    def _select_runbook(
        ticket: TicketReference,
        snapshot: RunbookSnapshot,
    ) -> RunbookDefinition:
        matches = [
            runbook
            for runbook in snapshot.runbooks
            if runbook.capability in SINGLE_CALL_CAPABILITIES
            and ticket.object_type in runbook.object_types
            and validate_exact_tag(ticket.tags, runbook.trigger_tag)
        ]
        if len(matches) != 1:
            raise NoMatchingRunbookError(
                f"expected exactly one matching runbook, found {len(matches)}"
            )
        return matches[0]

    @staticmethod
    def _payload(
        ticket: TicketReference,
        runbook: RunbookDefinition,
        *,
        evidence: Mapping[str, object] | None = None,
    ) -> str:
        if evidence is not None:
            try:
                evidence_json = json.dumps(evidence, sort_keys=True)
            except (TypeError, ValueError, RecursionError) as exc:
                raise UnsupportedRunbookPolicyError(
                    "runtime evidence must be bounded JSON"
                ) from exc
            if len(evidence_json.encode()) > 500_000:
                raise UnsupportedRunbookPolicyError("runtime evidence exceeds size limit")
        return json.dumps(
            {
                "capability": runbook.capability,
                "allowed_tools": runbook.allowed_tools,
                "evidence": evidence or {},
                "ticket": {
                    "provider": ticket.provider,
                    "object_type": ticket.object_type.value,
                    "object_id": ticket.object_id,
                    "title": ticket.title,
                    "tags": ticket.tags,
                    "updated_at": ticket.updated_at,
                    "attributes": ticket.attributes,
                },
            },
            sort_keys=True,
        )


def derive_run_id(ticket: TicketReference, snapshot: RunbookSnapshot) -> str:
    """Derive the replay key before any model or source mutation."""
    _validate_ticket_policy(ticket)
    _validate_snapshot_policy(snapshot)
    for candidate in snapshot.runbooks:
        _validate_runbook_policy(candidate)
    runbook = RunOnceProcessor._select_runbook(ticket, snapshot)
    payload = RunOnceProcessor._payload(ticket, runbook)
    return _run_id_from_payload(payload, snapshot, runbook)


def _run_id_from_payload(
    payload: str, snapshot: RunbookSnapshot, runbook: RunbookDefinition
) -> str:
    source = json.dumps(
        {
            "payload_sha": hashlib.sha256(payload.encode()).hexdigest(),
            "repository": snapshot.repository,
            "runbook_commit_sha": snapshot.commit_sha,
            "runbook_name": runbook.name,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    )
    return hashlib.sha256(source.encode()).hexdigest()


def _consume_task_result(task: asyncio.Task[object]) -> None:
    if task.cancelled():
        return
    with suppress(asyncio.CancelledError):
        _ = task.exception()


def _validate_ticket_policy(ticket: TicketReference) -> None:
    status = ticket.attributes.get("status") if type(ticket.attributes) is dict else None
    if (
        type(ticket) is not TicketReference
        or ticket.provider != "freshservice"
        or ticket.object_type is not TicketObjectType.ITSM_TICKET
        or not _is_policy_string(ticket.object_id, max_length=256)
        or not _is_policy_string(ticket.title, max_length=1_000)
        or not _is_policy_string(ticket.updated_at, max_length=64)
        or not _is_aware_iso_timestamp(ticket.updated_at)
        or type(ticket.tags) is not tuple
        or not ticket.tags
        or len(ticket.tags) > 100
        or not all(_is_policy_string(tag, max_length=64) for tag in ticket.tags)
        or len(set(ticket.tags)) != len(ticket.tags)
        or "FrontDevopsAuto" not in ticket.tags
        or not {"Front-End", "Digital"}.intersection(ticket.tags)
        or type(ticket.attributes) is not dict
        or len(ticket.attributes) > 50
        or not _is_bounded_json(ticket.attributes)
        or type(status) is not int
        or status not in {2, 3, 6, 7, 8}
    ):
        raise UnsupportedRunbookPolicyError("ticket envelope is not authorized")


def _is_aware_iso_timestamp(value: str) -> bool:
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return timestamp.tzinfo is not None


def _is_bounded_json(value: object, *, depth: int = 0, budget: list[int] | None = None) -> bool:
    if budget is None:
        budget = [1_000]
    budget[0] -= 1
    if budget[0] < 0 or depth > 5:
        return False
    if value is None or type(value) is bool:
        return True
    if type(value) is int:
        return -(10**18) <= value <= 10**18
    if type(value) is float:
        return math.isfinite(value)
    if type(value) is str:
        return _is_policy_string(value, max_length=10_000)
    if type(value) is list:
        return len(value) <= 100 and all(
            _is_bounded_json(item, depth=depth + 1, budget=budget) for item in value
        )
    if type(value) is dict:
        return len(value) <= 100 and all(
            _is_policy_string(key, max_length=128)
            and _is_bounded_json(item, depth=depth + 1, budget=budget)
            for key, item in value.items()
        )
    return False


def _validate_snapshot_policy(snapshot: RunbookSnapshot) -> None:
    if (
        not isinstance(snapshot, RunbookSnapshot)
        or not _is_policy_string(snapshot.repository, max_length=2_048)
        or repository_identity(snapshot.repository) is None
        or not isinstance(snapshot.commit_sha, str)
        or re.fullmatch(r"[0-9a-f]{40}", snapshot.commit_sha) is None
        or not isinstance(snapshot.runbooks, Sequence)
        or isinstance(snapshot.runbooks, (str, bytes))
        or len(snapshot.runbooks) > 100
    ):
        raise UnsupportedRunbookPolicyError("runbook snapshot provenance or size is not authorized")


def _validate_runbook_policy(runbook: RunbookDefinition) -> None:
    if not isinstance(runbook, RunbookDefinition):
        raise UnsupportedRunbookPolicyError("runbook definition is not authorized")
    if (
        not _is_policy_string(runbook.name, max_length=256)
        or not _is_policy_string(runbook.version, max_length=256)
        or not _is_policy_string(runbook.trigger_tag, max_length=256)
        or not _is_policy_string(runbook.capability, max_length=256)
        or not isinstance(runbook.instructions, str)
        or not runbook.instructions.strip()
        or len(runbook.instructions) > 262_144
        or _has_invalid_instruction_character(runbook.instructions)
        or not isinstance(runbook.object_types, tuple)
        or not runbook.object_types
        or not all(
            isinstance(object_type, TicketObjectType) for object_type in runbook.object_types
        )
        or len(set(runbook.object_types)) != len(runbook.object_types)
    ):
        raise UnsupportedRunbookPolicyError("runbook metadata or instructions are not authorized")
    if (
        runbook.capability not in SUPPORTED_CAPABILITIES
        or not isinstance(runbook.allowed_tools, tuple)
        or not runbook.allowed_tools
        or not all(_is_policy_string(tool, max_length=256) for tool in runbook.allowed_tools)
        or len(set(runbook.allowed_tools)) != len(runbook.allowed_tools)
        or not set(runbook.allowed_tools).issubset(TOOLS_BY_CAPABILITY[runbook.capability])
    ):
        raise UnsupportedRunbookPolicyError("runbook capability or tools are not authorized")
    if (
        (runbook.model is not None and not is_model_alias(runbook.model))
        or not isinstance(runbook.decision_records, tuple)
        or not are_decision_records(runbook.decision_records)
        or not isinstance(runbook.steps, tuple)
        or not are_steps(runbook.steps)
        or not isinstance(runbook.mode, RunbookMode)
    ):
        raise UnsupportedRunbookPolicyError("runbook v2 fields are not authorized")

    limits = runbook.limits
    if (
        not isinstance(limits, RunbookLimits)
        or isinstance(limits.max_cost_usd, bool)
        or not isinstance(limits.max_cost_usd, (int, float))
        or (isinstance(limits.max_cost_usd, float) and not math.isfinite(limits.max_cost_usd))
        or not 0 < limits.max_cost_usd <= 5
        or isinstance(limits.timeout_seconds, bool)
        or not isinstance(limits.timeout_seconds, int)
        or not 1 <= limits.timeout_seconds <= 1_800
    ):
        raise UnsupportedRunbookPolicyError("runbook limits are not authorized by the core policy")


def _is_policy_string(value: object, *, max_length: int) -> bool:
    return (
        isinstance(value, str)
        and value == value.strip()
        and bool(value)
        and len(value) <= max_length
        and not any(
            ord(character) < 32 or ord(character) == 127 or 0xD800 <= ord(character) <= 0xDFFF
            for character in value
        )
    )


def _has_invalid_instruction_character(value: str) -> bool:
    return any(
        (ord(character) < 32 and character not in "\t\n\r")
        or ord(character) == 127
        or 0xD800 <= ord(character) <= 0xDFFF
        for character in value
    )


def _validated_model_output(content: object) -> Mapping[str, object]:
    if not isinstance(content, Mapping):
        raise InvalidModelOutputError("model output must be a JSON object")
    required = {"summary", "assumptions", "sources", "mutations"}
    if len(content) != len(required) or set(content) != required:
        raise InvalidModelOutputError(
            "model output must contain exactly summary, assumptions, sources, mutations"
        )

    summary = content["summary"]
    if (
        not isinstance(summary, str)
        or not summary.strip()
        or len(summary) > 10_000
        or contains_sensitive_material(summary)
    ):
        raise InvalidModelOutputError("model output summary must be a non-empty string")

    assumptions = _validated_string_list(
        content["assumptions"],
        field="assumptions",
        max_items=100,
        max_length=2_000,
    )

    sources_value = content["sources"]
    if not isinstance(sources_value, list) or len(sources_value) > 100:
        raise InvalidModelOutputError("model output sources must be a bounded list")
    sources: list[dict[str, str]] = []
    for source in sources_value:
        if not isinstance(source, dict) or len(source) != 2 or set(source) != {"title", "url"}:
            raise InvalidModelOutputError("model output sources must contain only title and url")
        title = source["title"]
        url = source["url"]
        if (
            not isinstance(title, str)
            or not title.strip()
            or len(title) > 1_000
            or not isinstance(url, str)
            or not url.strip()
            or len(url) > 2_048
        ):
            raise InvalidModelOutputError(
                "model output source title and url must be non-empty strings"
            )
        if not _is_safe_source_url(url):
            raise InvalidModelOutputError(
                "model output source URL must use HTTPS without credentials"
            )
        if contains_sensitive_material(title) or contains_sensitive_material(url):
            raise InvalidModelOutputError("model output contains sensitive material")
        sources.append({"title": title.strip(), "url": url})

    mutations = content["mutations"]
    if not isinstance(mutations, list) or mutations:
        raise InvalidModelOutputError("model output mutations must be an empty list")

    return {
        "summary": summary,
        "assumptions": assumptions,
        "sources": sources,
        "mutations": [],
    }


def _is_safe_source_url(value: str) -> bool:
    if value != value.strip() or any(
        character.isspace() or character == "\\" or ord(character) < 32 or ord(character) == 127
        for character in value
    ):
        return False
    try:
        parsed = urlsplit(value)
        parsed_host = parsed.hostname
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and parsed_host is not None
        and _is_valid_source_host(parsed_host)
        and parsed.username is None
        and parsed.password is None
    )


def _is_valid_source_host(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
    except ValueError:
        candidate = value.removesuffix(".")
        if not candidate or len(candidate) > 253:
            return False
        return all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label) is not None
            for label in candidate.split(".")
        )
    return True


def _validated_string_list(
    value: object,
    *,
    field: str,
    max_items: int,
    max_length: int,
) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > max_items
        or not all(
            isinstance(item, str)
            and 0 < len(item) <= max_length
            and not contains_sensitive_material(item)
            for item in value
        )
    ):
        raise InvalidModelOutputError(f"model output {field} must be a bounded list of strings")
    return list(value)
