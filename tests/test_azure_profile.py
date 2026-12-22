import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError

from runbook_agent.application.handle_message import QueueMessage
from runbook_agent.runtime.azure_blob import AzureBlobObjectStore
from runbook_agent.runtime.servicebus import ServiceBusQueue
from runbook_agent.runtime.storage import ClaimState, ClaimStore, ObjectAuditStore


@dataclass
class Properties:
    etag: str


@dataclass
class Downloader:
    data: bytes
    etag: str

    @property
    def size(self) -> int:
        return len(self.data)

    @property
    def properties(self) -> Properties:
        return Properties(self.etag)

    def readall(self) -> bytes:
        return self.data


@dataclass
class FakeContainer:
    blobs: dict[str, tuple[bytes, int]] = field(default_factory=dict)

    def upload_blob(self, name: str, data: bytes, **kwargs: Any) -> None:
        if not kwargs["overwrite"] and name in self.blobs:
            raise ResourceExistsError("exists")
        if "etag" in kwargs and (
            name not in self.blobs or kwargs["etag"] != f"v{self.blobs[name][1]}"
        ):
            raise ResourceModifiedError("modified")
        version = self.blobs[name][1] + 1 if name in self.blobs else 1
        self.blobs[name] = (data, version)

    def download_blob(self, name: str) -> Downloader:
        if name not in self.blobs:
            raise ResourceNotFoundError("missing")
        data, version = self.blobs[name]
        return Downloader(data, f"v{version}")

    def delete_blob(self, name: str) -> None:
        if name not in self.blobs:
            raise ResourceNotFoundError("missing")
        del self.blobs[name]


def test_claims_and_audits_work_on_azure_blob() -> None:
    container = FakeContainer()
    claims = ClaimStore(AzureBlobObjectStore(container))

    assert claims.claim("run-1", {"ticket": "42"})
    assert not claims.claim("run-1", {"ticket": "42"})
    assert claims.find("run-2") is None
    claims.transition("run-1", ClaimState.SUCCEEDED, {})
    record = claims.find("run-1")
    assert record is not None and record.state is ClaimState.SUCCEEDED
    with pytest.raises(RuntimeError, match="not claimed"):
        claims.transition("run-1", ClaimState.FAILED, {})

    audits = ObjectAuditStore(AzureBlobObjectStore(container))
    key = audits.write("run-1", {"status": "completed", "token": "hidden"})
    assert audits.write("run-1", {"status": "completed"}) == key
    assert b"hidden" not in container.blobs[key][0]


def test_blob_size_limit_and_idempotent_delete() -> None:
    container = FakeContainer()
    store = AzureBlobObjectStore(container)
    store.put("a", b"x" * 10, content_type="application/json")

    with pytest.raises(ValueError):
        store.get("a", max_bytes=5)
    store.delete("a")
    store.delete("a")
    assert json.dumps(container.blobs) == "{}"


@dataclass
class FakeMessage:
    body: list[bytes]
    lock_token: str
    delivery_count: int


@dataclass
class FakeReceiver:
    messages: list[FakeMessage]
    completed: list[str] = field(default_factory=list)
    abandoned: list[str] = field(default_factory=list)

    def receive_messages(self, **kwargs: Any) -> list[FakeMessage]:
        return [self.messages.pop(0)] if self.messages else []

    def complete_message(self, message: FakeMessage) -> None:
        self.completed.append(message.lock_token)

    def abandon_message(self, message: FakeMessage) -> None:
        self.abandoned.append(message.lock_token)


@dataclass
class FakeRenewer:
    registered: list[float] = field(default_factory=list)

    def register(self, receiver: Any, message: Any, *, max_lock_renewal_duration: float) -> None:
        self.registered.append(max_lock_renewal_duration)


def test_service_bus_queue_matches_the_sqs_contract() -> None:
    receiver = FakeReceiver([FakeMessage([b"{", b"}"], "t1", 1), FakeMessage([b"{}"], "t2", 2)])
    renewer = FakeRenewer()
    queue = ServiceBusQueue(receiver, renewer=renewer, max_lock_seconds=900)

    assert queue.receive_one() == QueueMessage(b"{}", "t1", 1)
    queue.delete("t1")
    assert queue.receive_one() == QueueMessage(b"{}", "t2", 2)
    queue.retry_later("t2")
    assert queue.receive_one() is None
    assert receiver.completed == ["t1"] and receiver.abandoned == ["t2"]
    assert renewer.registered == [900, 900]
    with pytest.raises(RuntimeError):
        queue.delete("t1")


def test_outbound_federation_asks_sts_for_an_entra_audience_token() -> None:
    from runbook_agent.runtime.entra import EntraMode, entra_credential, sts_assertion

    class FakeSts:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def get_web_identity_token(self, **kwargs: Any) -> dict[str, str]:
            self.calls.append(kwargs)
            return {"WebIdentityToken": "signed.jwt.value"}

    sts = FakeSts()
    assert sts_assertion(sts)() == "signed.jwt.value"
    assert sts.calls == [
        {
            "Audience": ["api://AzureADTokenExchange"],
            "SigningAlgorithm": "RS256",
            "DurationSeconds": 900,
        }
    ]
    with pytest.raises(ValueError):
        entra_credential(EntraMode.AWS_OUTBOUND_FEDERATION, tenant_id="t")
    entra_credential(
        EntraMode.AWS_OUTBOUND_FEDERATION,
        tenant_id="00000000-0000-0000-0000-000000000001",
        client_id="00000000-0000-0000-0000-000000000002",
        sts=sts,
    )
