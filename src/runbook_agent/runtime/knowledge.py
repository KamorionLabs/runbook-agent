"""Read decision records from the knowledge checkout pinned at the snapshot commit."""

from __future__ import annotations

import asyncio
from pathlib import Path

from runbook_agent.agent.ports import ReadRefusedError
from runbook_agent.runbook_policy import is_decision_record_path

MAX_FILE_BYTES = 200_000


class KnowledgeReadError(ReadRefusedError):
    """The path is outside the checkout, missing or too large. Never echoes content."""


class LocalKnowledge:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve(strict=True)

    async def read(self, path: str) -> str:
        return await asyncio.to_thread(self._read, path)

    def _read(self, path: str) -> str:
        if not is_decision_record_path(path):
            raise KnowledgeReadError("knowledge path is invalid")
        candidate = self._root / path
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise KnowledgeReadError("knowledge file does not exist") from exc
        if not resolved.is_relative_to(self._root) or not resolved.is_file():
            raise KnowledgeReadError("knowledge path leaves the checkout")
        if resolved.stat().st_size > MAX_FILE_BYTES:
            raise KnowledgeReadError("knowledge file is too large")
        try:
            return resolved.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise KnowledgeReadError("knowledge file is unreadable") from exc
