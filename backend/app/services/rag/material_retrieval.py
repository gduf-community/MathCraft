"""Bounded retrieval of published material for conversation prefetch and SDK tools."""

import asyncio
from collections.abc import Callable, Collection
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from threading import BoundedSemaphore, Event
from time import monotonic
from typing import TypeVar

from app.db import SessionLocal
from app.models.bank import Document, RetrievalSource
from app.services.generation_cancellation import GenerationCanceled, check_cancellation
from app.services.rag import material_http, retrieval

_WORKERS = 4
_POLL_SECONDS = 0.1
_search_pool = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="material-search")
_search_slots = BoundedSemaphore(_WORKERS)
_T = TypeVar("_T")


@dataclass(frozen=True)
class MaterialScope:
    """One document with the source versions pinned for this search."""

    bank_id: str
    document_id: str
    original_version: str | None = None
    simplified_version: str | None = None


@dataclass(frozen=True)
class MaterialHits:
    """Search result that distinguishes incomplete recall from a healthy miss."""

    version: str | None
    chunks: list[dict]
    incomplete: bool = False


def pin_material(
    bank_id: str, document_id: str, *, user_id: str | None = None,
) -> MaterialScope:
    """Resolve published versions, revalidating access when called for a user."""
    with SessionLocal() as db:
        if user_id is None:
            doc = db.get(Document, document_id)
            if doc is None or doc.bank_id != bank_id or doc.status == "deleting":
                return MaterialScope(bank_id, document_id)
        else:
            from app.services.generation import validate_resources

            doc = validate_resources(db, user_id, bank_id, document_id)

        def published(source: RetrievalSource, version: str | None) -> str | None:
            if version or doc.status != "ready":
                return version
            return retrieval.get_published_source_version(db, bank_id, document_id, source=source)

        return MaterialScope(
            bank_id, document_id,
            published("original", doc.original_version),
            published("simplified", doc.simplified_version),
        )


def search_pinned(
    scope: MaterialScope, query: str, *, source: RetrievalSource,
    cancel_check: Callable[[], None],
    allowed_chunk_ids: Collection[str] | None = None,
) -> MaterialHits:
    """Rank eligible chunks from the pinned version. An empty scope has no candidates."""
    cancel_check()
    version = scope.original_version if source == "original" else scope.simplified_version
    if version is None:
        return MaterialHits(None, [])
    search = retrieval.hybrid_retrieve
    if allowed_chunk_ids is not None:
        if not allowed_chunk_ids:
            return MaterialHits(version, [])
        search = partial(search, chunk_ids=allowed_chunk_ids)
    result = search(
        scope.bank_id, query, document_id=scope.document_id, source=source,
        source_version=version, cancel_check=cancel_check,
    )
    cancel_check()
    return MaterialHits(version, result["reranked"], result["recall_incomplete"])


async def run_bounded(
    operation: Callable[[Callable[[], None]], _T], *,
    timeout: float, cancel_check: Callable[[], None] | None,
) -> _T:
    """Share a deadline across admission and work in a bounded, cooperative worker pool."""
    deadline = monotonic() + timeout
    stop = Event()

    def check_worker() -> None:
        if stop.is_set():
            raise GenerationCanceled()
        if monotonic() >= deadline:
            raise TimeoutError
        check_cancellation(cancel_check)

    def work() -> _T:
        check_worker()
        with material_http.use_deadline(deadline, stop.is_set):
            result = operation(check_worker)
        check_worker()
        return result

    slots = _search_slots
    try:
        async with asyncio.timeout(timeout):
            while not slots.acquire(blocking=False):
                if cancel_check is not None:
                    await asyncio.to_thread(cancel_check)
                await asyncio.sleep(_POLL_SECONDS)
            try:
                worker = _search_pool.submit(copy_context().run, work)
            except BaseException:
                slots.release()
                raise
            worker.add_done_callback(lambda _: slots.release())
            pending = asyncio.wrap_future(worker)
            try:
                while cancel_check is not None and not pending.done():
                    done, _ = await asyncio.wait({pending}, timeout=_POLL_SECONDS)
                    if not done:
                        await asyncio.to_thread(cancel_check)
                return await pending
            finally:
                stop.set()
                pending.cancel()
    finally:
        stop.set()


def run_bounded_sync(
    operation: Callable[[Callable[[], None]], _T], *,
    timeout: float, cancel_check: Callable[[], None] | None,
) -> _T:
    """Use the same bounded workers and deadline when preparing synchronous agent input."""
    deadline = monotonic() + timeout
    stop = Event()

    def check() -> None:
        check_cancellation(cancel_check)
        if stop.is_set():
            raise GenerationCanceled()
        if monotonic() >= deadline:
            raise TimeoutError

    def work() -> _T:
        check()
        with material_http.use_deadline(deadline, stop.is_set):
            result = operation(check)
        check()
        return result

    while not _search_slots.acquire(timeout=_POLL_SECONDS):
        check()
    try:
        check()
        worker = _search_pool.submit(copy_context().run, work)
    except BaseException:
        _search_slots.release()
        raise
    worker.add_done_callback(lambda _: _search_slots.release())
    try:
        while True:
            check()
            try:
                return worker.result(timeout=min(_POLL_SECONDS, deadline - monotonic()))
            except TimeoutError:
                if worker.done():
                    return worker.result()
    finally:
        stop.set()
        worker.cancel()
