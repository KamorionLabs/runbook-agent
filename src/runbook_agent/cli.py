"""Command-line entry point for one-shot execution."""

import argparse
import asyncio
import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

from runbook_agent.adapters.llm.deterministic import DeterministicModelGateway
from runbook_agent.adapters.runbooks.markdown import (
    LocalMarkdownRunbookRepository,
    RunbookValidationError,
)
from runbook_agent.application.run_once import (
    InvalidModelOutputError,
    ModelExecutionError,
    ModelLimitExceededError,
    NoMatchingRunbookError,
    RunOnceProcessor,
    UnsupportedRunbookPolicyError,
)
from runbook_agent.contracts.ticketing import TicketObjectType, TicketReference

_TICKET_FIELDS = {
    "provider",
    "object_type",
    "object_id",
    "title",
    "tags",
    "updated_at",
    "attributes",
}
_MAX_TICKET_BYTES = 1_000_000


class TicketValidationError(ValueError):
    """Raised when a ticket fixture is malformed or outside input bounds."""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="runbook-agent")
    subparsers = parser.add_subparsers(dest="command", required=True)
    run_once = subparsers.add_parser("run-once")
    run_once.add_argument("--ticket", type=Path, required=True)
    run_once.add_argument("--runbooks", type=Path, required=True)
    run_once.add_argument("--repository", required=True)
    run_once.add_argument("--commit-sha", required=True)
    args = parser.parse_args(argv)

    if args.command != "run-once":
        return 2

    try:
        ticket = _load_ticket(args.ticket)
    except (OSError, TicketValidationError) as exc:
        _print_error("invalid_input", str(exc))
        return 4

    try:
        repository = LocalMarkdownRunbookRepository(
            args.runbooks,
            repository=args.repository,
            commit_sha=args.commit_sha,
        )
        snapshot = asyncio.run(repository.snapshot())
    except RunbookValidationError as exc:
        _print_error("invalid_runbook", str(exc))
        return 5

    try:
        result = asyncio.run(
            RunOnceProcessor(model_gateway=DeterministicModelGateway()).process(ticket, snapshot)
        )
    except NoMatchingRunbookError as exc:
        print(
            json.dumps(
                {
                    "reason": str(exc),
                    "status": "rejected",
                    "ticket_id": ticket.object_id,
                },
                sort_keys=True,
            )
        )
        return 3
    except UnsupportedRunbookPolicyError as exc:
        _print_error("invalid_runbook", str(exc))
        return 5
    except InvalidModelOutputError as exc:
        _print_error("invalid_model_output", str(exc))
        return 6
    except ModelLimitExceededError as exc:
        _print_error("model_limit_exceeded", str(exc))
        return 7
    except ModelExecutionError as exc:
        _print_error("model_execution_failed", str(exc))
        return 8
    print(
        json.dumps(
            {
                "run_id": result.run_id,
                "ticket_id": result.ticket_id,
                "capability": result.capability,
                "runbook_name": result.runbook_name,
                "runbook_repository": result.runbook_repository,
                "runbook_commit_sha": result.runbook_commit_sha,
                "output": result.output,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _load_ticket(path: Path) -> TicketReference:
    try:
        with path.open("rb") as stream:
            raw_bytes = stream.read(_MAX_TICKET_BYTES + 1)
    except OSError as exc:
        raise TicketValidationError("unable to read ticket input") from exc
    if len(raw_bytes) > _MAX_TICKET_BYTES:
        raise TicketValidationError("ticket exceeds the 1000000-byte limit")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise TicketValidationError("ticket must be valid UTF-8") from exc
    try:
        raw = json.loads(
            text,
            object_pairs_hook=_unique_json_object,
            parse_constant=_reject_json_constant,
            parse_float=_finite_json_float,
        )
    except TicketValidationError:
        raise
    except RecursionError as exc:
        raise TicketValidationError("ticket JSON nesting is too deep") from exc
    except (ValueError, OverflowError) as exc:
        raise TicketValidationError("ticket must contain valid JSON") from exc
    _validate_json_depth(raw)
    if not isinstance(raw, dict):
        raise TicketValidationError("ticket must be a JSON object")
    if not all(isinstance(key, str) for key in raw):
        raise TicketValidationError("ticket field names must be strings")
    data: Mapping[str, object] = raw

    unsupported = sorted(set(data) - _TICKET_FIELDS)
    if unsupported:
        fields = ", ".join(unsupported)
        raise TicketValidationError(f"ticket contains unsupported fields: {fields}")

    provider = _required_string(data, "provider", max_length=128)
    object_id = _required_string(data, "object_id", max_length=256)
    title = _required_string(data, "title", max_length=1_000)

    object_type_value = data.get("object_type")
    if not isinstance(object_type_value, str):
        raise TicketValidationError("object_type must be a supported string")
    try:
        object_type = TicketObjectType(object_type_value)
    except ValueError as exc:
        raise TicketValidationError("object_type must be a supported string") from exc

    tags_value = data.get("tags")
    if (
        not isinstance(tags_value, list)
        or not tags_value
        or len(tags_value) > 100
        or not all(isinstance(tag, str) and 0 < len(tag) <= 128 for tag in tags_value)
    ):
        raise TicketValidationError("tags must be a non-empty list of strings")

    updated_at = data.get("updated_at")
    if not isinstance(updated_at, str) or not _is_timestamp_with_timezone(updated_at):
        raise TicketValidationError("updated_at must be an ISO-8601 timestamp with timezone")

    attributes_value = data.get("attributes", {})
    if not isinstance(attributes_value, dict) or not all(
        isinstance(key, str) for key in attributes_value
    ):
        raise TicketValidationError("attributes must be a JSON object with string keys")
    attributes: Mapping[str, object] = attributes_value

    return TicketReference(
        provider=provider,
        object_type=object_type,
        object_id=object_id,
        title=title,
        tags=tuple(tags_value),
        updated_at=updated_at,
        attributes=attributes,
    )


def _required_string(
    data: Mapping[str, object],
    field: str,
    *,
    max_length: int,
) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise TicketValidationError(f"{field} must be a non-empty string")
    return value


def _is_timestamp_with_timezone(value: str) -> bool:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None and parsed.utcoffset() is not None


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise TicketValidationError(f"ticket JSON contains duplicate key: {key}")
        result[key] = value
    return result


def _reject_json_constant(value: str) -> object:
    raise TicketValidationError(f"ticket JSON contains non-standard constant: {value}")


def _finite_json_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise TicketValidationError("ticket JSON contains a non-finite number")
    return parsed


def _validate_json_depth(value: object, depth: int = 0) -> None:
    if depth > 50:
        raise TicketValidationError("ticket JSON nesting is too deep")
    if isinstance(value, dict):
        for item in value.values():
            _validate_json_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _validate_json_depth(item, depth + 1)


def _print_error(status: str, reason: str) -> None:
    print(json.dumps({"reason": reason, "status": status}, sort_keys=True))
