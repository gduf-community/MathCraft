"""Wall-clock deadline for HTTP requests made by a bounded material worker."""

import asyncio
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from functools import partial
import socket
from threading import BoundedSemaphore
from time import monotonic

import httpx

from app.services.generation_cancellation import GenerationCanceled

_POLL_SECONDS = 0.1
_DNS_WORKERS = 4
_dns_pool = ThreadPoolExecutor(max_workers=_DNS_WORKERS, thread_name_prefix="material-dns")
_dns_slots = BoundedSemaphore(_DNS_WORKERS)
_budget: ContextVar[tuple[float, Callable[[], bool]] | None] = ContextVar(
    "material_http_budget", default=None,
)


class _MaterialRequestLoop(asyncio.SelectorEventLoop):
    """Keep blocking DNS outside the request loop's default executor."""

    async def getaddrinfo(
        self, host: str | bytes | None, port: str | int | None, *, family: int = 0,
        type: int = 0, proto: int = 0, flags: int = 0,
    ) -> list[tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple]]:
        """Wait for resolver capacity within the caller's cancelable HTTP request."""
        resolve = partial(socket.getaddrinfo, host, port, family, type, proto, flags)
        while not _dns_slots.acquire(blocking=False):
            await asyncio.sleep(_POLL_SECONDS)
        try:
            lookup = _dns_pool.submit(resolve)
        except BaseException:
            _dns_slots.release()
            raise
        lookup.add_done_callback(lambda _: _dns_slots.release())
        return await asyncio.wrap_future(lookup)


@contextmanager
def use_deadline(deadline: float, stopped: Callable[[], bool]) -> Iterator[None]:
    """Scope one absolute deadline to all HTTP calls made by the worker."""
    token = _budget.set((deadline, stopped))
    try:
        yield
    finally:
        _budget.reset(token)


def has_deadline() -> bool:
    """Tell synchronous callers whether they are in the bounded material worker."""
    return _budget.get() is not None


def post(url: str, *, headers: dict[str, str], json: dict[str, object]) -> httpx.Response:
    """Read the complete HTTP response within the remaining worker budget."""
    budget = _budget.get()
    if budget is None:
        raise RuntimeError("Missing material HTTP deadline")
    deadline, stopped = budget

    async def request() -> httpx.Response:
        if stopped():
            raise GenerationCanceled()
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        async with asyncio.timeout(remaining):
            async with httpx.AsyncClient(timeout=min(60.0, remaining)) as client:
                pending = asyncio.create_task(client.post(url, headers=headers, json=json))
                try:
                    while not pending.done():
                        await asyncio.wait({pending}, timeout=_POLL_SECONDS)
                        if stopped():
                            raise GenerationCanceled()
                    return pending.result()
                finally:
                    if not pending.done():
                        pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)

    with asyncio.Runner(loop_factory=_MaterialRequestLoop) as runner:
        return runner.run(request())
