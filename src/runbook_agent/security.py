"""Shared fail-closed detection for secret-like values."""

from __future__ import annotations

import re

_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY-----"),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)(?:secret|password|api[_ -]?key|token|credential)"
        r"\s*[:=]\s*\S{8,}"
    ),
)


def contains_sensitive_material(value: str) -> bool:
    """Return whether a string contains a recognized secret representation."""

    return any(pattern.search(value) for pattern in _SENSITIVE_VALUE_PATTERNS)


def redact_sensitive_material(value: str) -> str:
    """Replace every recognized secret representation with ``[REDACTED]``."""

    for pattern in _SENSITIVE_VALUE_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value
