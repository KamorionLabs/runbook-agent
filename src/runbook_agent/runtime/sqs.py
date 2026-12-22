"""SQS adapter receiving one message per Job. The queue's redrive policy owns the DLQ."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from runbook_agent.application.handle_message import QueueMessage

MAX_BODY_BYTES = 4_096


class SqsClient(Protocol):
    def receive_message(self, **kwargs: Any) -> Mapping[str, Any]: ...

    def delete_message(self, **kwargs: Any) -> Mapping[str, Any]: ...


class SqsQueue:
    def __init__(self, client: SqsClient, *, queue_url: str, wait_seconds: int = 20) -> None:
        if not queue_url.startswith("https://") or not 0 <= wait_seconds <= 20:
            raise ValueError("queue settings are invalid")
        self._client = client
        self._queue_url = queue_url
        self._wait_seconds = wait_seconds

    def receive_one(self) -> QueueMessage | None:
        response = self._client.receive_message(
            QueueUrl=self._queue_url,
            MaxNumberOfMessages=1,
            WaitTimeSeconds=self._wait_seconds,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        messages = response.get("Messages") or []
        if not messages:
            return None
        message = messages[0]
        body = str(message.get("Body", "")).encode("utf-8")
        receipt = message.get("ReceiptHandle")
        if not isinstance(receipt, str) or not receipt:
            raise RuntimeError("queue message has no receipt handle")
        try:
            count = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
        except ValueError:
            count = 1
        return QueueMessage(body=body[: MAX_BODY_BYTES + 1], receipt=receipt, receive_count=count)

    def delete(self, receipt: str) -> None:
        self._client.delete_message(QueueUrl=self._queue_url, ReceiptHandle=receipt)

    def retry_later(self, receipt: str) -> None:
        """Nothing to do: the visibility timeout expires and SQS redelivers, as a backoff."""

        del receipt
