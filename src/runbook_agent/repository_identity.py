"""Canonical repository identity policy shared by core and Git adapters."""

import ipaddress
import re
from urllib.parse import urlsplit

RepositoryIdentity = tuple[str, int | None, str]


def repository_identity(value: str) -> RepositoryIdentity | None:
    """Return a canonical complete forge identity, or ``None`` when invalid."""
    if value != value.strip() or any(
        character.isspace() or character == "\\" or ord(character) < 32 or ord(character) == 127
        for character in value
    ):
        return None

    candidate = value
    host: str | None = None
    normalized_port: int | None = None
    if "://" in candidate:
        try:
            parsed = urlsplit(candidate)
            parsed_host = parsed.hostname
            parsed_port = parsed.port
        except ValueError:
            return None
        if (
            parsed.scheme not in {"https", "ssh"}
            or parsed_host is None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (parsed.scheme == "https" and parsed.username is not None)
            or (parsed.scheme == "ssh" and parsed.username != "git")
        ):
            return None
        host = _canonical_host(parsed_host)
        if host is None:
            return None
        normalized_port = parsed_port
        if (parsed.scheme == "https" and parsed_port == 443) or (
            parsed.scheme == "ssh" and parsed_port == 22
        ):
            normalized_port = None
        candidate = parsed.path
    elif "@" in candidate and ":" in candidate:
        scp_match = re.fullmatch(
            r"(?P<user>[^@/:]+)@(?P<host>\[[^\]]+\]|[^/:]+):(?P<path>.+)",
            candidate,
        )
        if scp_match is None or scp_match.group("user") != "git":
            return None
        scp_host = scp_match.group("host")
        if scp_host.startswith("[") and scp_host.endswith("]"):
            scp_host = scp_host[1:-1]
        host = _canonical_host(scp_host)
        if host is None:
            return None
        candidate = scp_match.group("path")
    else:
        return None

    path = candidate.strip("/").removesuffix(".git")
    if (
        not path
        or "?" in path
        or "#" in path
        or any(part in {"", ".", ".."} for part in path.split("/"))
    ):
        return None
    return host, normalized_port, path


def repository_matches_origin(expected: str, origin: str) -> bool:
    """Compare complete expected and origin identities after canonicalization."""
    expected_identity = repository_identity(expected)
    origin_identity = repository_identity(origin)
    return expected_identity is not None and expected_identity == origin_identity


def _canonical_host(value: str) -> str | None:
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        candidate = value.removesuffix(".").lower()
        if not candidate or len(candidate) > 253:
            return None
        labels = candidate.split(".")
        if not all(
            re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) is not None
            for label in labels
        ):
            return None
        return candidate
