"""In-process serialization of writes to one repository's graph.

A rebuild or an incremental update spans many transactions, a GDS projection
and community labeling, so two of them running at once for one repository
would mix their results. Every such operation holds this lock from its first
write to its last; different repositories never wait for each other.

The lock covers one event loop in one process only. Several API workers, or a
script run beside the API, can still overlap on the same repository.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary


# An entry lives only while a holder or waiter refers to its lock. Contended
# asyncio locks are bound to their event loop, so the loop is part of the key.
_locks: WeakValueDictionary[
    tuple[asyncio.AbstractEventLoop, str], asyncio.Lock
] = WeakValueDictionary()


@asynccontextmanager
async def repository_write_lock(repo_name: str) -> AsyncIterator[None]:
    """Hold the exclusive right to change ``repo_name``'s graph.

    Waiters are served in arrival order. The lock is not reentrant: code that
    already holds it writes through ``RepositoryGraphWriter``.
    """

    lock = _locks.setdefault((asyncio.get_running_loop(), repo_name), asyncio.Lock())
    async with lock:
        yield
