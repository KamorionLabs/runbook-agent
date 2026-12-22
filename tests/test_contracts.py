from runbook_agent.contracts import GitProvider, ModelGateway, RunbookRepository, TicketingProvider
from runbook_agent.contracts.ticketing import validate_exact_tag


def test_public_contracts_are_importable() -> None:
    assert GitProvider is not None
    assert ModelGateway is not None
    assert RunbookRepository is not None
    assert TicketingProvider is not None


def test_trigger_tag_requires_exact_case_sensitive_match() -> None:
    tags = ["Front-End", "FrontDevopsAuto", "Digital"]

    assert validate_exact_tag(tags, "FrontDevopsAuto")
    assert not validate_exact_tag(tags, "frontdevopsauto")
    assert not validate_exact_tag(tags, "FrontDevops")
    assert not validate_exact_tag(["prefix-FrontDevopsAuto"], "FrontDevopsAuto")
