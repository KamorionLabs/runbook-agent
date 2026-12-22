"""Bounded HTTPS transport for Freshservice without redirects or proxy inheritance."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from typing import Any, Protocol, cast
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import (
    HTTPRedirectHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    build_opener,
)

from runbook_agent.runtime.async_utils import run_sync_daemon
from runbook_agent.runtime.freshservice import FreshResponse

_MAX_RESPONSE_BYTES = 1_000_000
_MAX_REQUEST_BYTES = 100_000
_PATH = re.compile(r"/api/v2/[A-Za-z0-9._~!$&'()*+,;=:@%/-]{1,2000}")


class ResponseLike(Protocol):
    status: int
    headers: Any

    def __enter__(self) -> ResponseLike: ...
    def __exit__(self, *args: object) -> object: ...
    def read(self, amount: int = -1) -> bytes: ...


class OpenerLike(Protocol):
    def open(self, request: Request, *, timeout: float) -> ResponseLike: ...


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        return None


class UrllibFreshTransport:
    """Freshservice transport with one pinned origin and bounded JSON envelopes."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        opener: OpenerLike | None = None,
        timeout_seconds: float = 30,
    ) -> None:
        if not base_url.startswith("https://") or base_url.endswith("/"):
            raise ValueError("Freshservice base URL must be normalized HTTPS")
        if not api_key or any(ord(character) < 32 for character in api_key):
            raise ValueError("Freshservice API key is invalid")
        if not 1 <= timeout_seconds <= 30:
            raise ValueError("Freshservice timeout is invalid")
        self._base_url = base_url
        self._authorization = "Basic " + base64.b64encode(f"{api_key}:X".encode()).decode("ascii")
        self._opener = opener or _default_opener()
        self._timeout = timeout_seconds

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, object] | None = None,
        json_body: object = None,
    ) -> FreshResponse:
        return await run_sync_daemon(
            self._timeout,
            self._request_sync,
            method,
            path,
            params,
            json_body,
        )

    def _request_sync(
        self,
        method: str,
        path: str,
        params: Mapping[str, object] | None,
        json_body: object,
    ) -> FreshResponse:
        if method not in {"GET", "POST", "PUT"} or _PATH.fullmatch(path) is None or "//" in path:
            raise ValueError("Freshservice method or path is invalid")
        query = _query_string(params)
        url = self._base_url + path + (f"?{query}" if query else "")
        body: bytes | None = None
        if json_body is not None:
            try:
                body = json.dumps(
                    json_body,
                    ensure_ascii=True,
                    separators=(",", ":"),
                    sort_keys=True,
                ).encode()
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError("Freshservice request body must be bounded JSON") from exc
            if len(body) > _MAX_REQUEST_BYTES:
                raise ValueError("Freshservice request body must be bounded JSON")
        request = Request(
            url,
            data=body,
            method=method,
            headers={
                "Accept": "application/json",
                "Authorization": self._authorization,
                "Content-Type": "application/json",
                "User-Agent": "runbook-agent/0.1",
            },
        )
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return _response(response)
        except HTTPError as response:
            with response:
                return _response(cast(ResponseLike, response))
        except (OSError, TimeoutError) as exc:
            raise RuntimeError("Freshservice transport failed") from exc


def _default_opener() -> OpenerDirector:
    return build_opener(ProxyHandler({}), _NoRedirect())


def _query_string(params: Mapping[str, object] | None) -> str:
    if params is None:
        return ""
    if len(params) > 20:
        raise ValueError("Freshservice query is invalid")
    normalized: list[tuple[str, str]] = []
    for key, value in params.items():
        if (
            re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", key) is None
            or isinstance(value, bool)
            or not isinstance(value, (int, str))
            or len(str(value)) > 256
        ):
            raise ValueError("Freshservice query is invalid")
        normalized.append((key, str(value)))
    return urlencode(normalized)


def _response(response: ResponseLike) -> FreshResponse:
    raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise RuntimeError("Freshservice response must be bounded JSON")
    try:
        body = json.loads(raw) if raw else {}
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RuntimeError("Freshservice response must be bounded JSON") from exc
    retry_after = response.headers.get("Retry-After")
    headers = {"Retry-After": retry_after} if isinstance(retry_after, str) else {}
    return FreshResponse(status=response.status, body=body, headers=headers)
