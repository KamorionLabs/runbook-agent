"""Azure Service Bus queue adapter, for the AKS profile.

Same contract as SQS: one message per Job, peek-lock, the queue's ``MaxDeliveryCount``
moves a message to its dead-letter sub-queue. The lock is renewed while the run lasts.
"""

from __future__ import annotations

from typing import Any

from runbook_agent.application.handle_message import QueueMessage

MAX_BODY_BYTES = 4_096


class ServiceBusQueue:
    def __init__(
        self,
        receiver: Any,
        *,
        renewer: Any = None,
        max_lock_seconds: float = 1_800,
        wait_seconds: float = 20,
    ) -> None:
        """*receiver* is a peek-lock ``ServiceBusReceiver``; *renewer* an ``AutoLockRenewer``."""

        if not 0 < wait_seconds <= 60 or not 0 < max_lock_seconds <= 7_200:
            raise ValueError("queue settings are invalid")
        self._receiver = receiver
        self._renewer = renewer
        self._max_lock_seconds = max_lock_seconds
        self._wait_seconds = wait_seconds
        self._messages: dict[str, Any] = {}

    def receive_one(self) -> QueueMessage | None:
        messages = self._receiver.receive_messages(
            max_message_count=1, max_wait_time=self._wait_seconds
        )
        if not messages:
            return None
        message = messages[0]
        if self._renewer is not None:
            self._renewer.register(
                self._receiver, message, max_lock_renewal_duration=self._max_lock_seconds
            )
        receipt = str(message.lock_token)
        self._messages[receipt] = message
        body = b"".join(bytes(part) for part in message.body)
        count = message.delivery_count if isinstance(message.delivery_count, int) else 1
        return QueueMessage(body=body[: MAX_BODY_BYTES + 1], receipt=receipt, receive_count=count)

    def delete(self, receipt: str) -> None:
        message = self._messages.pop(receipt, None)
        if message is None:
            raise RuntimeError("unknown queue receipt")
        self._receiver.complete_message(message)

    def retry_later(self, receipt: str) -> None:
        message = self._messages.pop(receipt, None)
        if message is None:
            raise RuntimeError("unknown queue receipt")
        self._receiver.abandon_message(message)
