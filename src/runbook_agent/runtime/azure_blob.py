"""Azure Blob Storage object store, for the AKS profile."""

from __future__ import annotations

from typing import Any

from runbook_agent.runtime.storage import ConditionFailedError, ObjectMissingError, StoredObject


class AzureBlobObjectStore:
    def __init__(self, container: Any) -> None:
        """*container* is an ``azure.storage.blob.ContainerClient``."""

        self._container = container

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
        from azure.core import MatchConditions
        from azure.core.exceptions import ResourceExistsError, ResourceModifiedError
        from azure.storage.blob import ContentSettings

        arguments: dict[str, Any] = {
            "overwrite": not if_absent,
            "content_settings": ContentSettings(
                content_type=content_type, content_encoding=content_encoding
            ),
        }
        if if_match is not None:
            arguments["etag"] = if_match
            arguments["match_condition"] = MatchConditions.IfNotModified
        try:
            self._container.upload_blob(key, body, **arguments)
        except (ResourceExistsError, ResourceModifiedError) as exc:
            raise ConditionFailedError("conditional write lost") from exc

    def get(self, key: str, *, max_bytes: int) -> StoredObject:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            downloader = self._container.download_blob(key)
        except ResourceNotFoundError as exc:
            raise ObjectMissingError("object does not exist") from exc
        size = getattr(downloader, "size", None)
        if not isinstance(size, int) or size > max_bytes:
            raise ValueError("object exceeds size limit")
        raw = downloader.readall()
        if not isinstance(raw, bytes) or len(raw) > max_bytes:
            raise ValueError("object exceeds size limit")
        etag = getattr(downloader.properties, "etag", "")
        return StoredObject(body=raw, etag=etag if isinstance(etag, str) else "")

    def delete(self, key: str) -> None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            self._container.delete_blob(key)
        except ResourceNotFoundError:
            return
