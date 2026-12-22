import asyncio
import dataclasses
from pathlib import Path

import pytest

from runbook_agent.adapters.runbooks.markdown import (
    LocalMarkdownRunbookRepository,
    RunbookValidationError,
)
from runbook_agent.application.run_once import (
    UnsupportedRunbookPolicyError,
    _validate_runbook_policy,
)
from runbook_agent.contracts.runbooks import RunbookDefinition, RunbookMode
from runbook_agent.runbook_policy import (
    MAX_DECISION_RECORDS,
    MAX_STEPS,
    are_decision_records,
    are_steps,
    is_decision_record_path,
    is_model_alias,
)
from tests.git_helpers import commit_all

BASE = """---
name: triage-ticket
version: "2"
capability: cloud.cost.estimate
trigger_tag: AgentRunbook
object_types: [itsm_ticket]
allowed_tools: [aws.cost.read]
limits: {max_cost_usd: 0.25, timeout_seconds: 60}
"""


def load(tmp_path: Path, extra: str) -> RunbookDefinition:
    (tmp_path / "runbook.md").write_text(BASE + extra + "---\n# Triage\n\nFollow the steps.\n")
    commit_sha = commit_all(tmp_path)
    repository = LocalMarkdownRunbookRepository(
        tmp_path,
        repository="https://example.invalid/fixtures/runbooks.git",
        commit_sha=commit_sha,
    )
    return asyncio.run(repository.snapshot()).runbooks[0]


def test_v1_runbook_gets_v2_defaults(tmp_path: Path) -> None:
    runbook = load(tmp_path, "")

    assert runbook.model is None
    assert runbook.decision_records == ()
    assert runbook.steps == ()
    assert runbook.mode is RunbookMode.PROPOSAL
    _validate_runbook_policy(runbook)


def test_v2_fields_are_loaded(tmp_path: Path) -> None:
    runbook = load(
        tmp_path,
        """model: agent-hard
decision_records:
  - "decisions/ADR-024 Découpage des dépôts IaC, socle Workloads-Core.md"
  - runbooks/handle-ticket.md
steps:
  - Read the ticket and its public notes
  - Post the proposed answer as a private note
mode: autonomous
""",
    )

    assert runbook.model == "agent-hard"
    assert runbook.decision_records == (
        "decisions/ADR-024 Découpage des dépôts IaC, socle Workloads-Core.md",
        "runbooks/handle-ticket.md",
    )
    assert runbook.steps == (
        "Read the ticket and its public notes",
        "Post the proposed answer as a private note",
    )
    assert runbook.mode is RunbookMode.AUTONOMOUS
    _validate_runbook_policy(runbook)


@pytest.mark.parametrize(
    "extra",
    [
        "model: anthropic.claude-opus-5-5\n",
        "model: Agent\n",
        "model: 3\n",
        "decision_records: decisions/ADR-001.md\n",
        "decision_records: [../secrets.md]\n",
        "decision_records: [/etc/passwd.md]\n",
        "decision_records: [decisions/ADR-001.txt]\n",
        "decision_records: [decisions/a.md, decisions/a.md]\n",
        "steps: [Read the ticket, Read the ticket]\n",
        'steps: ["line one\\nline two"]\n',
        "steps: [3]\n",
        "mode: yolo\n",
    ],
)
def test_invalid_v2_fields_are_rejected(tmp_path: Path, extra: str) -> None:
    with pytest.raises(RunbookValidationError):
        load(tmp_path, extra)


def test_core_policy_rejects_v2_fields_that_bypass_the_adapter(tmp_path: Path) -> None:
    runbook = load(tmp_path, "")

    for change in (
        {"model": "us.anthropic.claude"},
        {"decision_records": ("../outside.md",)},
        {"decision_records": ["decisions/a.md"]},
        {"steps": ("",)},
        {"mode": "autonomous"},
    ):
        with pytest.raises(UnsupportedRunbookPolicyError):
            _validate_runbook_policy(dataclasses.replace(runbook, **change))


def test_policy_helpers_bound_sizes() -> None:
    assert is_model_alias("bg")
    assert not is_model_alias("a" * 33)
    assert is_decision_record_path("decisions/ADR-031 Placement (exception).md")
    assert not is_decision_record_path("decisions//ADR.md")
    assert not is_decision_record_path("decisions\\ADR.md")
    assert are_decision_records([f"d/{index}.md" for index in range(MAX_DECISION_RECORDS)])
    assert not are_decision_records([f"d/{index}.md" for index in range(MAX_DECISION_RECORDS + 1)])
    assert are_steps([f"step {index}" for index in range(MAX_STEPS)])
    assert not are_steps([f"step {index}" for index in range(MAX_STEPS + 1)])
    assert not are_steps("step")
