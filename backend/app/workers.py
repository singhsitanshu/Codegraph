"""Run blocking work in threads that must finish before their caller unwinds.

Cancelling ``asyncio.to_thread`` abandons its thread, which keeps running. Work
on a temporary checkout has to finish first, or the checkout is removed while a
thread still reads it.
"""

import asyncio
import logging
from collections.abc import Callable, Iterable
from contextlib import suppress
from contextvars import copy_context
from functools import partial

from anyio import CancelScope


logger = logging.getLogger(__name__)


async def drain(futures: Iterable[asyncio.Future]) -> None:
    """Wait until every future is done, then raise any cancellation received meanwhile."""

    pending = {future for future in futures if not future.done()}
    cancellation = None
    # The shield stops AnyIO, which cancels requests, from interrupting every wait.
    with CancelScope(shield=True):
        while pending:
            try:
                _, pending = await asyncio.wait(pending)
            except asyncio.CancelledError as exc:
                cancellation = cancellation or exc
                pending = {future for future in pending if not future.done()}
    if cancellation is not None:
        raise cancellation


async def run_checkout_worker[**P, T](
    function: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run ``function`` in a thread, outlasting it even when cancelled."""

    # An executor future survives event loop shutdown, which cancels all tasks.
    call = partial(copy_context().run, function, *args, **kwargs)
    worker = asyncio.get_running_loop().run_in_executor(None, call)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        with suppress(asyncio.CancelledError):
            await drain((worker,))
        if not worker.cancelled() and (error := worker.exception()) is not None:
            logger.warning("Checkout worker failed during cancellation", exc_info=error)
        raise
