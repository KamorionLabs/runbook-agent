"""Runs stopped for human approval, kept until a decision tag arrives.

The serialized history holds ticket or pull request content. It is stored encrypted
(SSE-KMS on S3; Azure Storage encrypts at rest, with a customer key if the account sets
one), one object per ticket or pull request, never logged, and refused once older than
``max_age``. A lifecycle rule on ``pending/`` should expire objects as well.
"""

from __future__ import annotations

import base64
import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from runbook_agent.agent.executor import PendingWrite
from runbook_agent.contracts.events import EVENT_VERSION, AgentEvent, parse_event
from runbook_agent.runtime.storage import (
    ObjectMissingError,
    ObjectStore,
    S3Client,
    S3ObjectStore,
)

MAX_PENDING_BYTES = 2_000_000


@dataclass(frozen=True, slots=True)
class PendingRun:
    event: AgentEvent
    runbook_name: str
    runbook_commit_sha: str
    pending_writes: tuple[PendingWrite, ...]
    history: bytes


class PendingStoreError(RuntimeError):
    """Pending storage failed or holds an invalid document. Never echoes content."""


class PendingStore:
    def __init__(
        self,
        store: ObjectStore,
        *,
        max_age: timedelta = timedelta(days=7),
        now: Any = None,
    ) -> None:
        self._store = store
        self._max_age = max_age
        self._now = now or (lambda: datetime.now(UTC))

    def save(self, pending: PendingRun) -> None:
        document = {
            "event": _event_json(pending.event),
            "runbook_name": pending.runbook_name,
            "runbook_commit_sha": pending.runbook_commit_sha,
            "pending_writes": [
                {"call_id": write.call_id, "tool": write.tool, "arguments": write.arguments}
                for write in pending.pending_writes
            ],
            "history": base64.b64encode(pending.history).decode("ascii"),
            "created_at": self._now().astimezone(UTC).isoformat(),
        }
        body = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
        if len(body) > MAX_PENDING_BYTES:
            raise PendingStoreError("pending run exceeds size limit")
        try:
            self._store.put(_key(pending.event), body, content_type="application/json")
        except Exception as exc:
            raise PendingStoreError("pending storage failed") from exc

    def load(self, event: AgentEvent) -> PendingRun | None:
        try:
            stored = self._store.get(_key(event), max_bytes=MAX_PENDING_BYTES)
        except ObjectMissingError:
            return None
        except Exception as exc:
            raise PendingStoreError("pending load failed") from exc
        try:
            document = json.loads(stored.body)
            stored_event = parse_event(json.dumps(document["event"]))
            created = datetime.fromisoformat(document["created_at"])
            writes = tuple(
                PendingWrite(
                    call_id=str(item["call_id"]),
                    tool=str(item["tool"]),
                    arguments=str(item["arguments"]),
                )
                for item in document["pending_writes"]
            )
            pending = PendingRun(
                event=stored_event,
                runbook_name=str(document["runbook_name"]),
                runbook_commit_sha=str(document["runbook_commit_sha"]),
                pending_writes=writes,
                history=base64.b64decode(document["history"], validate=True),
            )
        except Exception as exc:
            raise PendingStoreError("pending document is invalid") from exc
        if (
            stored_event.source is not event.source
            or stored_event.object_type is not event.object_type
            or stored_event.object_id != event.object_id
        ):
            raise PendingStoreError("pending document does not belong to this object")
        if self._now() - created > self._max_age:
            return None
        return pending

    def delete(self, event: AgentEvent) -> None:
        try:
            self._store.delete(_key(event))
        except Exception as exc:
            raise PendingStoreError("pending delete failed") from exc


class S3PendingStore(PendingStore):
    """S3 flavour: objects are written with SSE-KMS."""

    def __init__(
        self,
        client: S3Client,
        *,
        bucket: str,
        max_age: timedelta = timedelta(days=7),
        now: Any = None,
    ) -> None:
        super().__init__(S3ObjectStore(client, bucket=bucket, kms=True), max_age=max_age, now=now)


def _key(event: AgentEvent) -> str:
    identity = f"{event.source.value}/{event.object_type.value}/{event.object_id}"
    return f"pending/{hashlib.sha256(identity.encode()).hexdigest()}.json"


def _event_json(event: AgentEvent) -> dict[str, str]:
    document = {
        "version": EVENT_VERSION,
        "source": event.source.value,
        "object_type": event.object_type.value,
        "object_id": event.object_id,
        "trigger": event.trigger,
        "occurred_at": event.occurred_at,
    }
    if event.actor_id is not None:
        document["actor_id"] = event.actor_id
    return document
