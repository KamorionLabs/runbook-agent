"""Run bounded synchronous SDK calls without blocking event-loop shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from collections.abc import Callable
from typing import ParamSpec, TypeVar

_P = ParamSpec("_P")
_T = TypeVar("_T")


async def run_sync_daemon(  # noqa: UP047
    timeout: float,
    function: Callable[_P, _T],
    *args: _P.args,
    **kwargs: _P.kwargs,
) -> _T:
    """Run a synchronous call in an unjoined daemon thread with a hard wait bound."""
    if timeout <= 0:
        raise TimeoutError
    loop = asyncio.get_running_loop()
    result: asyncio.Future[_T] = loop.create_future()

    def settle(value: _T | None = None, error: BaseException | None = None) -> None:
        if result.done():
            return
        if error is not None:
            result.set_exception(error)
        else:
            result.set_result(value)  # type: ignore[arg-type]

    def worker() -> None:
        try:
            value = function(*args, **kwargs)
        except BaseException as exc:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, None, exc)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(settle, value, None)

    # The CronJob process exits immediately after a deadline. A daemon prevents an
    # uncooperative SDK call from extending process lifetime during interpreter exit.
    thread = threading.Thread(target=worker, name="bounded-sync-call", daemon=True)
    thread.start()
    return await asyncio.wait_for(result, timeout=timeout)
