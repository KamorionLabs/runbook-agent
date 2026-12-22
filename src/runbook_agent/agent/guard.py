"""The few constraints pydantic-ai does not express, checked inside every tool.

Exposure (only the runbook's tools), total call limits, output validation and human
approval of writes come from pydantic-ai itself. This guard adds a per-run write budget,
refuses secret-like write arguments, and records what was executed for the audit.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from runbook_agent.capabilities import WRITE_TOOLS
from runbook_agent.security import contains_sensitive_material

MAX_TOOL_CALLS = 40
MAX_WRITE_CALLS = 10
MAX_ARGUMENT_CHARACTERS = 20_000


class ToolRefusedError(RuntimeError):
    """A tool call outside the contract. The run stops; nothing falls back."""


@dataclass(frozen=True, slots=True)
class ToolCallRecord:
    tool: str
    arguments: Mapping[str, str]


class ToolGuard:
    def __init__(
        self,
        *,
        allowed_tools: frozenset[str],
        max_writes: int = MAX_WRITE_CALLS,
    ) -> None:
        if not allowed_tools or not 0 <= max_writes <= MAX_TOOL_CALLS:
            raise ValueError("tool guard limits are invalid")
        self._allowed = allowed_tools
        self._max_writes = max_writes
        self._records: list[ToolCallRecord] = []

    def authorize(self, tool: str, arguments: Mapping[str, str]) -> None:
        if tool not in self._allowed:
            raise ToolRefusedError("tool is not declared by the runbook")
        is_write = tool in WRITE_TOOLS
        if is_write and self.write_count >= self._max_writes:
            raise ToolRefusedError("write budget exhausted")
        for value in arguments.values():
            if len(value) > MAX_ARGUMENT_CHARACTERS:
                raise ToolRefusedError("tool argument is too long")
            if is_write and contains_sensitive_material(value):
                raise ToolRefusedError("tool argument contains secret-like material")
        self._records.append(ToolCallRecord(tool=tool, arguments=dict(arguments)))

    @property
    def write_count(self) -> int:
        return sum(record.tool in WRITE_TOOLS for record in self._records)

    @property
    def records(self) -> tuple[ToolCallRecord, ...]:
        return tuple(self._records)
