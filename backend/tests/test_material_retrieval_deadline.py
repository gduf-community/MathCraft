"""Exercise the bounded material worker through the embedding and rerank HTTP seams."""

import asyncio
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import socket
from threading import BoundedSemaphore, Event, Lock

import httpx
import pytest

from app.services.generation_cancellation import GenerationCanceled
from app.services.rag import embeddings, material_retrieval, rerank, retrieval
from app.services.rag_runtime import RuntimeConfig, RuntimeSnapshot, use_snapshot

_EMBED_ONE = embeddings.embed_one
_EMBED_TEXTS = embeddings.embed_texts
_RERANK = rerank.rerank
_SNAPSHOT = RuntimeSnapshot(RuntimeConfig(
    embedding_base_url="https://rag.invalid", embedding_api_key="fake-embedding-key",
    rerank_base_url="https://rag.invalid", rerank_api_key="fake-rerank-key",
))
_SCOPE = material_retrieval.MaterialScope("bank", "doc", simplified_version="test-version")


def _reply(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/embeddings":
        return httpx.Response(200, json={"data": [{"index": 0, "embedding": [1.0]}]})
    return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})


def _retrieve(query: str, check: Callable[[], None]) -> material_retrieval.MaterialHits:
    return material_retrieval.search_pinned(
        _SCOPE, query, source="simplified", cancel_check=check,
    )


@pytest.fixture
def real_recall(monkeypatch):
    monkeypatch.setattr(embeddings, "embed_one", _EMBED_ONE)
    monkeypatch.setattr(embeddings, "embed_texts", _EMBED_TEXTS)
    monkeypatch.setattr(rerank, "rerank", _RERANK)
    monkeypatch.setattr(retrieval, "dense_search", lambda *a, **kw: [])
    monkeypatch.setattr(retrieval.fts, "search", lambda *a, **kw: [("hit", 1.0)])
    monkeypatch.setattr(retrieval, "_fetch_chunks", lambda *a, **kw: {
        "hit": {"chunk_id": "hit", "text": "切线斜率"},
    })
    with use_snapshot(_SNAPSHOT):
        yield


def _replace_http(monkeypatch, sync_handler, async_handler):
    client, async_client = httpx.Client, httpx.AsyncClient
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(
        **kw, transport=httpx.MockTransport(sync_handler),
    ))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: async_client(
        **kw, transport=httpx.MockTransport(async_handler),
    ))

    def post(url, *, timeout, **kwargs):
        with client(timeout=timeout, transport=httpx.MockTransport(sync_handler)) as session:
            return session.post(url, **kwargs)

    monkeypatch.setattr(httpx, "post", post)


@pytest.mark.asyncio
@pytest.mark.parametrize("synchronous", [False, True], ids=["async", "sync"])
@pytest.mark.parametrize("endpoint", ["/embeddings", "/rerank"])
@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_interrupted_http_requests_free_all_four_search_slots(
    monkeypatch, real_recall, endpoint, interrupt, synchronous,
):
    entered, release, reclaimed, canceled = Event(), Event(), Event(), Event()
    transitions: Counter[str] = Counter()
    lock = Lock()

    def stall(request: httpx.Request) -> bool:
        if request.url.path != endpoint or b'"slow"' not in request.content:
            return False
        with lock:
            transitions["started"] += 1
            if transitions["started"] == 4:
                entered.set()
        return True

    def record_exit() -> None:
        with lock:
            transitions["exited"] += 1
            if transitions["exited"] == 4:
                reclaimed.set()

    def sync_response(request: httpx.Request) -> httpx.Response:
        if stall(request):
            try:
                release.wait(5)
            finally:
                record_exit()
        return _reply(request)

    async def async_response(request: httpx.Request) -> httpx.Response:
        if stall(request):
            try:
                await asyncio.Event().wait()
            finally:
                record_exit()
        return _reply(request)

    def check_canceled() -> None:
        if canceled.is_set():
            raise GenerationCanceled()

    async def slow_recall() -> material_retrieval.MaterialHits:
        timeout = 5.0 if interrupt == "cancel" else 0.8
        operation = partial(_retrieve, "slow")
        if synchronous:
            return await asyncio.to_thread(
                material_retrieval.run_bounded_sync, operation,
                timeout=timeout, cancel_check=check_canceled,
            )
        return await material_retrieval.run_bounded(
            operation, timeout=timeout, cancel_check=check_canceled,
        )

    _replace_http(monkeypatch, sync_response, async_response)
    with ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(material_retrieval, "_search_pool", pool)
        monkeypatch.setattr(material_retrieval, "_search_slots", BoundedSemaphore(4))
        slow = [asyncio.create_task(slow_recall()) for _ in range(4)]
        try:
            assert await asyncio.to_thread(entered.wait, 2), transitions
            if interrupt == "cancel":
                canceled.set()
            outcomes = await asyncio.gather(*slow, return_exceptions=True)
            error = GenerationCanceled if interrupt == "cancel" else TimeoutError
            assert all(isinstance(result, error) for result in outcomes)
            fast = await material_retrieval.run_bounded(
                lambda check: _retrieve("fast", check), timeout=0.8, cancel_check=None,
            )
            assert fast.chunks[0]["text"] == "切线斜率"
            assert await asyncio.to_thread(reclaimed.wait, 0.8), transitions
        finally:
            release.set()
            await asyncio.gather(*slow, return_exceptions=True)


@pytest.mark.asyncio
async def test_followup_recall_uses_remaining_http_budget(monkeypatch, real_recall):
    seen: list[tuple[str, float]] = []

    def sync_response(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Bounded recall used synchronous HTTP for {request.url.path}")

    async def async_response(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.extensions["timeout"]["read"]))
        if json.loads(request.content).get("input") == ["first"]:
            await asyncio.sleep(0.15)
            return httpx.Response(503)
        return _reply(request)

    def recall_twice(check: Callable[[], None]) -> material_retrieval.MaterialHits:
        initial = _retrieve("first", check)
        assert initial.incomplete and initial.chunks
        return _retrieve("second", check)

    _replace_http(monkeypatch, sync_response, async_response)
    result = await material_retrieval.run_bounded(recall_twice, timeout=2, cancel_check=None)
    assert not result.incomplete
    assert [path for path, _ in seen] == ["/embeddings", "/rerank"] * 2
    first, first_rerank, second, second_rerank = (read for _, read in seen)
    assert 0 < second_rerank <= second <= first_rerank < first - 0.1 < 2


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_blocked_dns_releases_material_slots_without_spawning_more_resolvers(
    monkeypatch, real_recall, interrupt,
):
    started, release, canceled, waiting_for_dns = Event(), Event(), Event(), Event()
    resolver_calls = 0
    lock = Lock()

    def resolve(host: str | bytes, *_args: object, **_kwargs: object) -> list:
        nonlocal resolver_calls
        assert host in ("rag.invalid", b"rag.invalid")
        with lock:
            resolver_calls += 1
            if resolver_calls == 4:
                started.set()
        release.wait(8)
        raise socket.gaierror(socket.EAI_NONAME, "test DNS response")

    def check_canceled() -> None:
        if canceled.is_set():
            raise GenerationCanceled()

    def recall_with_busy_resolvers(check: Callable[[], None]) -> material_retrieval.MaterialHits:
        waiting_for_dns.set()
        return _retrieve("still blocked", check)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(httpx, "AsyncClient", partial(
        httpx.AsyncClient, trust_env=False, verify=False,
    ))
    with ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(material_retrieval, "_search_pool", pool)
        monkeypatch.setattr(material_retrieval, "_search_slots", BoundedSemaphore(4))
        slow = [asyncio.create_task(material_retrieval.run_bounded(
            lambda check: _retrieve("blocked DNS", check),
            timeout=1.5 if interrupt == "timeout" else 4.0, cancel_check=check_canceled,
        )) for _ in range(4)]
        try:
            assert await asyncio.to_thread(started.wait, 3), resolver_calls
            if interrupt == "cancel":
                canceled.set()
            expected = TimeoutError if interrupt == "timeout" else GenerationCanceled
            assert all(isinstance(outcome, expected) for outcome in
                       await asyncio.gather(*slow, return_exceptions=True))

            assert await material_retrieval.run_bounded(
                lambda check: "worker available", timeout=0.8, cancel_check=None,
            ) == "worker available"
            with pytest.raises(TimeoutError):
                await material_retrieval.run_bounded(
                    recall_with_busy_resolvers, timeout=0.5, cancel_check=None,
                )
            assert waiting_for_dns.is_set()
            with lock:
                assert resolver_calls == 4

            release.set()
            recovered = await material_retrieval.run_bounded(
                lambda check: _retrieve("DNS returned", check), timeout=1.5, cancel_check=None,
            )
            assert recovered.incomplete and recovered.chunks[0]["text"] == "切线斜率"
            assert resolver_calls == 6
        finally:
            release.set()
            await asyncio.gather(*slow, return_exceptions=True)
