"""One sanitized line per failure: the error type, plus its message when it is known to be safe."""

from __future__ import annotations

from runbook_agent.adapters.runbooks.markdown import RunbookValidationError
from runbook_agent.runtime.config import ConfigurationError
from runbook_agent.runtime.git_checkout import GitCheckoutError

_SAFE_MESSAGES = (ConfigurationError, GitCheckoutError, RunbookValidationError)
"""Errors raised with fixed texts or with runbook file names, never with secrets or content."""

MAX_DETAIL = 200


def failure(exc: BaseException, **fields: object) -> dict[str, object]:
    line: dict[str, object] = {"status": "error", **fields, "reason": type(exc).__name__}
    if isinstance(exc, _SAFE_MESSAGES) and str(exc):
        line["detail"] = str(exc)[:MAX_DETAIL]
    return line
