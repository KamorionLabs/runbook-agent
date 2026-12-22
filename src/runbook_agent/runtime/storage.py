"""Claims, audit records and pending runs on a cloud-neutral object store.

S3 (EKS) and Azure Blob Storage (AKS) both offer the two primitives the engine needs:
create-if-absent and replace-if-unchanged (ETag). Claims and audits rely on nothing else.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Protocol

from runbook_agent.security import contains_sensitive_material

MAX_CLAIM_BYTES = 65_536


class ConditionFailedError(RuntimeError):
    """A conditional write lost: the object exists, or changed since it was read."""


class ObjectMissingError(RuntimeError):
    """The object does not exist."""


@dataclass(frozen=True, slots=True)
class StoredObject:
    body: bytes
    etag: str


class ObjectStore(Protocol):
    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        content_encoding: str | None = None,
        if_absent: bool = False,
        if_match: str | None = None,
    ) -> None:
        """Write; raise ConditionFailedError when a condition does not hold."""
        ...

    def get(self, key: str, *, max_bytes: int) -> StoredObject:
        """Read; raise ObjectMissingError when absent, ValueError when too large."""
        ...

    def delete(self, key: str) -> None: ...


class S3Client(Protocol):
    def put_object(self, **kwargs: Any) -> Mapping[str, Any]: ...

    def get_object(self, **kwargs: Any) -> Mapping[str, Any]: ...


class S3ObjectStore:
    def __init__(
        self,
        client: S3Client,
        *,
        bucket: str,
        kms: bool = False,
        kms_key_id: str | None = None,
    ) -> None:
        self._client = client
        self._bucket = bucket
        self._kms = kms or kms_key_id is not None
        self._kms_key_id = kms_key_id

    def put(
        self,
        key: str,
        body: bytes,
        *,
        content_type: str,
        content_encoding: str | None = None,
        if_absent: bool = False,
        if_match: str | None = None,
    ) -> None:
        arguments: dict[str, Any] = {
            "Bucket": self._bucket,
            "Key": key,
            "Body": body,
            "ContentType": content_type,
        }
        if content_encoding:
            arguments["ContentEncoding"] = content_encoding
        if if_absent:
            arguments["IfNoneMatch"] = "*"
        if if_match is not None:
            arguments["IfMatch"] = if_match
        if self._kms:
            arguments["ServerSideEncryption"] = "aws:kms"
        if self._kms_key_id is not None:
            arguments["SSEKMSKeyId"] = self._kms_key_id
        try:
            self._client.put_object(**arguments)
        except Exception as exc:
            if _is_precondition_failure(exc):
                raise ConditionFailedError("conditional write lost") from exc
            raise

    def get(self, key: str, *, max_bytes: int) -> StoredObject:
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except Exception as exc:
            if _is_missing(exc):
                raise ObjectMissingError("object does not exist") from exc
            raise
        etag = response.get("ETag")
        reader = getattr(response.get("Body"), "read", None)
        if not callable(reader):
            raise ValueError("invalid object body")
        raw = reader(max_bytes + 1)
        if not isinstance(raw, bytes) or len(raw) > max_bytes:
            raise ValueError("object exceeds size limit")
        return StoredObject(body=raw, etag=etag if isinstance(etag, str) else "")

    def delete(self, key: str) -> None:
        delete = getattr(self._client, "delete_object", None)
        if not callable(delete):
            raise RuntimeError("storage client cannot delete")
        delete(Bucket=self._bucket, Key=key)


class ClaimState(StrEnum):
    CLAIMED = "claimed"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class ClaimRecord:
    run_id: str
    state: ClaimState
    metadata: Mapping[str, object]
    etag: str


class ClaimStore:
    def __init__(self, store: ObjectStore) -> None:
        self._store = store

    def claim(self, run_id: str, metadata: Mapping[str, object]) -> bool:
        _validate_run_id(run_id)
        document = {"run_id": run_id, "state": ClaimState.CLAIMED, "metadata": metadata}
        body = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
        try:
            self._store.put(
                f"claims/{run_id}.json", body, content_type="application/json", if_absent=True
            )
        except ConditionFailedError:
            return False
        except Exception as exc:
            raise RuntimeError("claim storage failed") from exc
        return True

    def transition(
        self,
        run_id: str,
        state: ClaimState,
        metadata: Mapping[str, object],
    ) -> None:
        _validate_run_id(run_id)
        if state not in {ClaimState.SUCCEEDED, ClaimState.FAILED}:
            raise ValueError("claim transition state is invalid")
        current = self.load(run_id)
        if current.state is not ClaimState.CLAIMED:
            raise RuntimeError("claim is not claimed")
        document = {"run_id": run_id, "state": state, "metadata": metadata}
        body = json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
        if len(body) > MAX_CLAIM_BYTES:
            raise ValueError("claim transition metadata exceeds size limit")
        try:
            self._store.put(
                f"claims/{run_id}.json",
                body,
                content_type="application/json",
                if_match=current.etag,
            )
        except ConditionFailedError as exc:
            raise RuntimeError("claim transition lost conditional race") from exc
        except Exception as exc:
            raise RuntimeError("claim transition failed") from exc

    def find(self, run_id: str) -> ClaimRecord | None:
        """Load a claim, or None when it does not exist."""

        try:
            return self.load(run_id)
        except RuntimeError as exc:
            if _is_missing(exc.__cause__):
                return None
            raise

    def load(self, run_id: str) -> ClaimRecord:
        _validate_run_id(run_id)
        try:
            stored = self._store.get(f"claims/{run_id}.json", max_bytes=MAX_CLAIM_BYTES)
            if not stored.etag or len(stored.etag) > 256:
                raise ValueError("invalid claim ETag")
            parsed = json.loads(stored.body.decode("utf-8"))
            if not isinstance(parsed, dict) or set(parsed) != {"run_id", "state", "metadata"}:
                raise ValueError("claim document schema is invalid")
            if parsed["run_id"] != run_id or not isinstance(parsed["metadata"], dict):
                raise ValueError("claim document identity is invalid")
            state = ClaimState(parsed["state"])
        except Exception as exc:
            raise RuntimeError("claim load failed") from exc
        return ClaimRecord(
            run_id=run_id, state=state, metadata=parsed["metadata"], etag=stored.etag
        )


class S3ClaimStore(ClaimStore):
    def __init__(self, client: S3Client, *, bucket: str) -> None:
        super().__init__(S3ObjectStore(client, bucket=bucket))


class ObjectAuditStore:
    def __init__(self, store: ObjectStore, *, max_uncompressed_bytes: int = 1_000_000) -> None:
        self._store = store
        self._max_bytes = max_uncompressed_bytes

    def write(
        self,
        run_id: str,
        record: Mapping[str, object],
        *,
        now: datetime | None = None,
    ) -> str:
        _validate_run_id(run_id)
        timestamp = (now or datetime.now(UTC)).astimezone(UTC)
        redacted = _redact(record)
        raw = json.dumps(
            redacted, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        ).encode()
        if len(raw) > self._max_bytes:
            raise ValueError("audit record exceeds uncompressed size limit")
        status = redacted.get("status", "event") if isinstance(redacted, Mapping) else "event"
        if not isinstance(status, str) or re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", status) is None:
            status = "event"
        key = f"runs/{timestamp:%Y/%m/%d}/{run_id}/{status}.json.gz"
        try:
            self._store.put(
                key,
                gzip.compress(raw, mtime=0),
                content_type="application/json",
                content_encoding="gzip",
                if_absent=True,
            )
        except ConditionFailedError:
            return key
        except Exception as exc:
            raise RuntimeError("audit storage failed") from exc
        return key


class AuditStore(ObjectAuditStore):
    def __init__(
        self,
        client: S3Client,
        *,
        bucket: str,
        max_uncompressed_bytes: int = 1_000_000,
    ) -> None:
        super().__init__(
            S3ObjectStore(client, bucket=bucket), max_uncompressed_bytes=max_uncompressed_bytes
        )


def _validate_run_id(run_id: str) -> None:
    if (
        re.fullmatch(r"[0-9a-f]{64}", run_id) is None
        and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id) is None
    ):
        raise ValueError("invalid run_id")


def _is_missing(exc: BaseException | None) -> bool:
    if isinstance(exc, ObjectMissingError):
        return True
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            return error.get("Code") in {"NoSuchKey", "404"}
    return False


def _is_precondition_failure(exc: BaseException) -> bool:
    if isinstance(exc, ConditionFailedError):
        return True
    response = getattr(exc, "response", None)
    code: object = None
    if isinstance(response, Mapping):
        error = response.get("Error")
        if isinstance(error, Mapping):
            code = error.get("Code")
    return code in {"PreconditionFailed", "ConditionalRequestConflict", "412"}


def _redact(value: object, *, key: str = "") -> object:
    lowered = key.lower()
    if any(
        marker in lowered for marker in ("secret", "password", "api_key", "token", "credential")
    ):
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {str(item_key): _redact(item, key=str(item_key)) for item_key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_redact(item) for item in value]
    if isinstance(value, str):
        if contains_sensitive_material(value):
            return "[REDACTED]"
        return value[:20_000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return "[REDACTED]"
