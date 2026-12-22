import gzip
import io
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from runbook_agent.runtime.storage import AuditStore, ClaimState, S3ClaimStore


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.versions: dict[tuple[str, str], int] = {}

    def put_object(self, **kwargs: Any) -> dict[str, Any]:
        key = (kwargs["Bucket"], kwargs["Key"])
        if kwargs.get("IfNoneMatch") == "*" and key in self.objects:
            error = RuntimeError("precondition")
            error.response = {"Error": {"Code": "PreconditionFailed"}}  # type: ignore[attr-defined]
            raise error
        if "IfMatch" in kwargs and kwargs["IfMatch"] != f'"v{self.versions.get(key, 0)}"':
            error = RuntimeError("precondition")
            error.response = {"Error": {"Code": "PreconditionFailed"}}  # type: ignore[attr-defined]
            raise error
        self.versions[key] = self.versions.get(key, 0) + 1
        self.objects[key] = kwargs["Body"]
        return {"ETag": f'"v{self.versions[key]}"'}

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        key = (kwargs["Bucket"], kwargs["Key"])
        return {
            "Body": io.BytesIO(self.objects[key]),
            "ETag": f'"v{self.versions[key]}"',
        }


def test_conditional_s3_claim_has_one_winner_and_persists_state() -> None:
    client = FakeS3()
    store = S3ClaimStore(client, bucket="audit")

    assert store.claim("run-1", {"ticket_id": "42"})
    assert not store.claim("run-1", {"ticket_id": "42"})
    document = json.loads(client.objects[("audit", "claims/run-1.json")])
    assert document["state"] == ClaimState.CLAIMED


def test_claim_transition_persists_terminal_state() -> None:
    client = FakeS3()
    store = S3ClaimStore(client, bucket="audit")
    run_id = "a" * 64

    assert store.claim(run_id, {"ticket_id": "42"})
    store.transition(run_id, ClaimState.SUCCEEDED, {"ticket_id": "42"})

    document = json.loads(client.objects[("audit", f"claims/{run_id}.json")])
    assert document == {
        "metadata": {"ticket_id": "42"},
        "run_id": run_id,
        "state": ClaimState.SUCCEEDED,
    }


def test_claim_terminal_state_cannot_be_overwritten() -> None:
    client = FakeS3()
    store = S3ClaimStore(client, bucket="audit")
    run_id = "c" * 64
    assert store.claim(run_id, {"ticket_id": "42"})
    store.transition(run_id, ClaimState.SUCCEEDED, {"ticket_id": "42"})

    with pytest.raises(RuntimeError, match="not claimed"):
        store.transition(run_id, ClaimState.FAILED, {"ticket_id": "42"})

    document = json.loads(client.objects[("audit", f"claims/{run_id}.json")])
    assert document["state"] == ClaimState.SUCCEEDED


def test_claim_does_not_swallow_non_precondition_failure() -> None:
    class BrokenS3(FakeS3):
        def put_object(self, **kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("network secret details")

    with pytest.raises(RuntimeError, match="claim storage failed"):
        S3ClaimStore(BrokenS3(), bucket="audit").claim("run-1", {})


def test_audit_is_redacted_bounded_gzip_json() -> None:
    client = FakeS3()
    audit = AuditStore(client, bucket="audit", max_uncompressed_bytes=10_000)

    key = audit.write(
        "a" * 64,
        {
            "api_key": "top-secret",
            "summary": "ghp_" + "x" * 40,
            "nested": {"token": "hidden"},
        },
        now=datetime(2026, 8, 6, tzinfo=UTC),
    )

    assert key == f"runs/2026/08/06/{'a' * 64}/event.json.gz"
    body = gzip.decompress(client.objects[("audit", key)])
    assert b"top-secret" not in body and b"hidden" not in body and b"ghp_" not in body
    assert json.loads(body)["api_key"] == "[REDACTED]"


def test_audit_never_overwrites_existing_run_record() -> None:
    client = FakeS3()
    audit = AuditStore(client, bucket="audit")
    run_id = "b" * 64
    now = datetime(2026, 8, 6, tzinfo=UTC)

    key = audit.write(run_id, {"status": "succeeded", "summary": "first"}, now=now)
    original = client.objects[("audit", key)]
    assert audit.write(run_id, {"status": "succeeded", "summary": "second"}, now=now) == key
    duplicate_key = audit.write(run_id, {"status": "duplicate_claim"}, now=now)

    assert client.objects[("audit", key)] == original
    assert json.loads(gzip.decompress(original))["status"] == "succeeded"
    assert duplicate_key != key
    assert json.loads(gzip.decompress(client.objects[("audit", duplicate_key)]))["status"] == (
        "duplicate_claim"
    )
