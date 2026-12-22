import asyncio
import json
import time
from collections.abc import Mapping
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.request import Request

from runbook_agent.application.poll_once import PollSummary
from runbook_agent.runtime import entrypoint
from runbook_agent.runtime.config import RuntimeConfig
from runbook_agent.runtime.fresh_http import UrllibFreshTransport


class Response:
    def __init__(self, body: bytes, *, status: int = 200) -> None:
        self._body = body
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "application/json"
        self.headers["Retry-After"] = "1"

    def __enter__(self) -> "Response":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, amount: int = -1) -> bytes:
        return self._body[:amount]


class Opener:
    def __init__(self, response: Response) -> None:
        self.response = response
        self.requests: list[Request] = []

    def open(self, request: Request, *, timeout: float) -> Response:
        assert timeout == 30
        self.requests.append(request)
        return self.response


class BlockingSnapshotRepository:
    async def snapshot(self) -> object:
        time.sleep(5)
        raise AssertionError("unreachable")


def valid_env(tmp_path: Path) -> dict[str, str]:
    api_key = tmp_path / "api-key"
    ssh_key = tmp_path / "ssh-key"
    known_hosts = tmp_path / "known-hosts"
    for path in (api_key, ssh_key, known_hosts):
        path.write_text("mounted-value")
    return {
        "FRESH_BASE_URL": "https://example.freshservice.com",
        "FRESH_API_KEY_FILE": str(api_key),
        "FRESH_TRIGGER_TAG": "FrontDevopsAuto",
        "FRESH_SEARCH_QUERY": (
            "tag:'FrontDevopsAuto' AND (tag:'Front-End' OR tag:'Digital') "
            "AND (status:2 OR status:3 OR status:6 OR status:7 OR status:8)"
        ),
        "AUDIT_BUCKET": "agent-audit-example",
        "CLAIM_BUCKET": "agent-audit-example",
        "BEDROCK_MODEL_ID": "eu.anthropic.claude-sonnet-5",
        "BEDROCK_INPUT_USD_PER_MTOK": "3",
        "BEDROCK_OUTPUT_USD_PER_MTOK": "15",
        "COST_EXPLORER_ROLE_ARN": ("arn:aws:iam::111122223333:role/agent-cost-read"),
        "RUNBOOK_REPOSITORY": "git@github.com:KamorionLabs/runbook-agent.git",
        "RUNBOOK_REF": "refs/heads/main",
        "RUNBOOK_COMMIT_SHA": "a" * 40,
        "RUNBOOK_PATH": "examples/runbooks",
        "RUNBOOK_SSH_KEY_FILE": str(ssh_key),
        "RUNBOOK_KNOWN_HOSTS_FILE": str(known_hosts),
        "RUNBOOK_CHECKOUT_DIR": str(tmp_path / "checkout"),
    }


def test_fresh_transport_builds_bounded_https_request_without_raw_secret() -> None:
    opener = Opener(Response(b'{"tickets":[]}'))
    transport = UrllibFreshTransport(
        "https://example.freshservice.com",
        "secret-value",
        opener=opener,
    )

    response = asyncio.run(
        transport.request("GET", "/api/v2/tickets", params={"page": 1, "per_page": 100})
    )

    assert response.status == 200
    assert response.body == {"tickets": []}
    assert response.headers == {"Retry-After": "1"}
    request = opener.requests[0]
    assert request.full_url == "https://example.freshservice.com/api/v2/tickets?page=1&per_page=100"
    assert "secret-value" not in request.get_header("Authorization", "")


def test_fresh_transport_rejects_unbounded_or_cross_origin_inputs() -> None:
    transport = UrllibFreshTransport(
        "https://example.freshservice.com",
        "secret-value",
        opener=Opener(Response(b"{" + b"x" * 1_000_001)),
    )

    for path in ("https://evil.example/api/v2/tickets", "//evil.example/api/v2/tickets"):
        try:
            asyncio.run(transport.request("GET", path))
        except ValueError as exc:
            assert "path" in str(exc)
        else:
            raise AssertionError("cross-origin path was accepted")

    try:
        asyncio.run(transport.request("GET", "/api/v2/tickets"))
    except RuntimeError as exc:
        assert "bounded JSON" in str(exc)
        assert "secret-value" not in str(exc)
    else:
        raise AssertionError("oversized response was accepted")


def test_runtime_main_emits_bounded_summary(monkeypatch: Any, capsys: Any, tmp_path: Path) -> None:
    async def fake_run(config: RuntimeConfig) -> PollSummary:
        assert config.runbook_path == Path("examples/runbooks")
        return PollSummary(processed=2, succeeded=1, failed=1, skipped=0, deadline_reached=False)

    monkeypatch.setattr(entrypoint, "_run", fake_run)

    assert entrypoint.main(valid_env(tmp_path)) == 1
    output: Mapping[str, object] = json.loads(capsys.readouterr().out)
    assert output == {
        "deadline_reached": False,
        "failed": 1,
        "processed": 2,
        "skipped": 0,
        "succeeded": 1,
    }


def test_runtime_main_sanitizes_failures(monkeypatch: Any, capsys: Any, tmp_path: Path) -> None:
    async def failing_run(config: RuntimeConfig) -> PollSummary:
        raise RuntimeError("provider leaked secret-value")

    monkeypatch.setattr(entrypoint, "_run", failing_run)

    assert entrypoint.main(valid_env(tmp_path)) == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {"reason": "runtime_failed", "status": "error"}
    assert "secret-value" not in output


def test_markdown_snapshot_does_not_extend_process_deadline() -> None:
    started = time.monotonic()

    try:
        asyncio.run(
            entrypoint._snapshot_with_deadline(
                cast(Any, BlockingSnapshotRepository()),
                time.monotonic() + 0.05,
            )
        )
    except TimeoutError:
        pass
    else:
        raise AssertionError("blocking snapshot was accepted")

    assert time.monotonic() - started < 0.5
