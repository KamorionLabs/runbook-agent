"""Validation of the v2 runbook fields, shared by the adapter and the core."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TypeGuard

MAX_DECISION_RECORDS = 20
MAX_STEPS = 30
MAX_STEP_LENGTH = 200
MAX_PATH_LENGTH = 512

_MODEL_ALIAS = re.compile(r"[a-z][a-z0-9-]{0,31}")
_FORBIDDEN_PATH_CHARACTERS = frozenset('\\:*?"<>|')


def is_model_alias(value: object) -> bool:
    """A deployment-level alias such as ``agent`` or ``agent-hard``, never a provider id."""

    return isinstance(value, str) and _MODEL_ALIAS.fullmatch(value) is not None


def is_decision_record_path(value: object) -> bool:
    """A relative Markdown path inside the knowledge repository."""

    if not isinstance(value, str) or not value or len(value) > MAX_PATH_LENGTH:
        return False
    if value != value.strip() or value.startswith("/") or not value.endswith(".md"):
        return False
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return False
    if any(character in _FORBIDDEN_PATH_CHARACTERS for character in value):
        return False
    return all(part not in ("", ".", "..") for part in value.split("/"))


def is_step(value: object) -> bool:
    """One short, single-line checklist item."""

    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and len(value) <= MAX_STEP_LENGTH
        and not any(ord(character) < 32 or ord(character) == 127 for character in value)
    )


def are_decision_records(values: object) -> bool:
    return _is_bounded_unique(values, MAX_DECISION_RECORDS) and all(
        is_decision_record_path(value) for value in values
    )


def are_steps(values: object) -> bool:
    return _is_bounded_unique(values, MAX_STEPS) and all(is_step(value) for value in values)


def _is_bounded_unique(values: object, maximum: int) -> TypeGuard[Sequence[object]]:
    if not isinstance(values, Sequence) or isinstance(values, (str, bytes)):
        return False
    return len(values) <= maximum and len(set(values)) == len(values)
