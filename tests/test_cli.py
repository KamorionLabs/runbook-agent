import json
from pathlib import Path

import pytest

from runbook_agent.cli import main
from tests.git_helpers import commit_all


def test_run_once_cli_emits_publishable_json(tmp_path: Path, capsys: object) -> None:
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    (runbooks / "estimate-cost.md").write_text(
        """---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [itsm_ticket]
allowed_tools: [aws.cost.read]
limits: {max_cost_usd: 0.25, timeout_seconds: 60}
---
# Estimate AWS cost

Produce a sourced estimate and never mutate resources.
"""
    )
    ticket = tmp_path / "ticket.json"
    ticket.write_text(
        json.dumps(
            {
                "provider": "freshservice",
                "object_type": "itsm_ticket",
                "object_id": "IDGR-99",
                "title": "Estimate monthly cost of an S3 archive",
                "tags": ["FrontDevopsAuto", "Digital"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {"region": "eu-central-1", "status": 2},
            }
        )
    )
    commit_sha = commit_all(tmp_path)

    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(ticket),
            "--runbooks",
            str(runbooks),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            commit_sha,
        ]
    )

    assert exit_code == 0
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    output = json.loads(captured.out)
    assert output["ticket_id"] == "IDGR-99"
    assert output["runbook_repository"] == "https://example.invalid/fixtures/runbooks.git"
    assert output["runbook_commit_sha"] == commit_sha
    assert output["output"]["mutations"] == []


def test_run_once_cli_rejects_ticket_without_exact_trigger(
    tmp_path: Path,
    capsys: object,
) -> None:
    runbooks = tmp_path / "runbooks"
    runbooks.mkdir()
    (runbooks / "estimate-cost.md").write_text(
        """---
name: estimate-aws-cost
version: "1"
capability: cloud.cost.estimate
trigger_tag: FrontDevopsAuto
object_types: [itsm_ticket]
allowed_tools: [aws.cost.read]
limits: {max_cost_usd: 0.25, timeout_seconds: 60}
---
# Estimate AWS cost
"""
    )
    ticket = tmp_path / "ticket.json"
    ticket.write_text(
        json.dumps(
            {
                "provider": "freshservice",
                "object_type": "itsm_ticket",
                "object_id": "IDGR-100",
                "title": "Do not process this ticket",
                "tags": ["Digital"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {"status": 2},
            }
        )
    )
    commit_sha = commit_all(tmp_path)

    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(ticket),
            "--runbooks",
            str(runbooks),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            commit_sha,
        ]
    )

    assert exit_code == 5
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    output = json.loads(captured.out)
    assert output == {
        "reason": "ticket envelope is not authorized",
        "status": "invalid_runbook",
    }


def test_run_once_cli_rejects_nonstandard_or_duplicate_json(
    tmp_path: Path,
    capsys: object,
) -> None:
    cases = [
        (
            '{"provider":"fixture","provider":"spoofed"}',
            "ticket JSON contains duplicate key: provider",
        ),
        (
            '{"provider":"fixture","attributes":{"cost":NaN}}',
            "ticket JSON contains non-standard constant: NaN",
        ),
        (
            '{"provider":"fixture","attributes":{"cost":' + "9" * 5_000 + "}}",
            "ticket must contain valid JSON",
        ),
    ]

    for raw, reason in cases:
        ticket = tmp_path / "ticket.json"
        ticket.write_text(raw)
        exit_code = main(
            [
                "run-once",
                "--ticket",
                str(ticket),
                "--runbooks",
                str(tmp_path),
                "--repository",
                "https://example.invalid/fixtures/runbooks.git",
                "--commit-sha",
                "0" * 40,
            ]
        )
        assert exit_code == 4
        captured = capsys.readouterr()  # type: ignore[attr-defined]
        assert json.loads(captured.out) == {
            "reason": reason,
            "status": "invalid_input",
        }


def test_run_once_cli_handles_missing_ticket_path(
    tmp_path: Path,
    capsys: object,
) -> None:
    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(tmp_path / "missing.json"),
            "--runbooks",
            str(tmp_path),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            "0" * 40,
        ]
    )

    assert exit_code == 4
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert json.loads(captured.out) == {
        "reason": "unable to read ticket input",
        "status": "invalid_input",
    }


def test_run_once_cli_handles_symlink_loop_runbook_path(
    tmp_path: Path,
    capsys: object,
) -> None:
    ticket = tmp_path / "ticket.json"
    ticket.write_text(
        json.dumps(
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
            }
        )
    )
    loop = tmp_path / "loop"
    loop.symlink_to(loop)

    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(ticket),
            "--runbooks",
            str(loop),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            "0" * 40,
        ]
    )

    assert exit_code == 5
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert json.loads(captured.out) == {
        "reason": "unable to resolve runbook path",
        "status": "invalid_runbook",
    }


def test_run_once_cli_handles_missing_runbook_path(
    tmp_path: Path,
    capsys: object,
) -> None:
    ticket = tmp_path / "ticket.json"
    ticket.write_text(
        json.dumps(
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
            }
        )
    )

    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(ticket),
            "--runbooks",
            str(tmp_path / "missing"),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            "0" * 40,
        ]
    )

    assert exit_code == 5
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert json.loads(captured.out) == {
        "reason": "unable to access Git repository",
        "status": "invalid_runbook",
    }


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (None, "ticket must be a JSON object"),
        (
            {
                "provider": None,
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
            },
            "provider must be a non-empty string",
        ),
        (
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": ["DEMO-1"],
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
            },
            "object_id must be a non-empty string",
        ),
        (
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": [],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
            },
            "tags must be a non-empty list of strings",
        ),
        (
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": True,
                "attributes": {},
            },
            "updated_at must be an ISO-8601 timestamp with timezone",
        ),
        (
            {
                "provider": "fixture",
                "object_type": "project_task",
                "object_id": "DEMO-1",
                "title": "Title",
                "tags": ["FrontDevopsAuto"],
                "updated_at": "2026-08-06T18:00:00Z",
                "attributes": {},
                "unexpected": "field",
            },
            "ticket contains unsupported fields: unexpected",
        ),
    ],
)
def test_run_once_cli_rejects_invalid_ticket_input(
    tmp_path: Path,
    capsys: object,
    payload: object,
    reason: str,
) -> None:
    ticket = tmp_path / "ticket.json"
    ticket.write_text(json.dumps(payload))

    exit_code = main(
        [
            "run-once",
            "--ticket",
            str(ticket),
            "--runbooks",
            str(tmp_path),
            "--repository",
            "https://example.invalid/fixtures/runbooks.git",
            "--commit-sha",
            "0" * 40,
        ]
    )

    assert exit_code == 4
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert json.loads(captured.out) == {
        "reason": reason,
        "status": "invalid_input",
    }
