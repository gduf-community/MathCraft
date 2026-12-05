"""进程存活、核心依赖就绪及兼容诊断。"""
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import Lock
from uuid import uuid4

from fastapi import APIRouter, Response, status
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app import local_secrets
from app.db import engine
from app.services import cache

router = APIRouter(prefix="/api", tags=["health"])

_embed_cache: dict = {"ts": 0.0, "ok": False, "dim": 0}
_rerank_cache: dict = {"ts": 0.0, "ok": False}
_PROBE_TTL = 60.0
_READINESS_TIMEOUT = 2.0
_REDIS_PROBE_TTL = 10
_readiness_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="readiness")


class _ReadinessProbe:
    """Bound the wait and reuse an in-flight probe instead of queuing more work."""

    def __init__(self, check: Callable[[], str]) -> None:
        self._check = check
        self._lock = Lock()
        self._pending: Future[str] | None = None

    def run(self) -> str:
        with self._lock:
            if self._pending is None or self._pending.done():
                self._pending = _readiness_workers.submit(self._check)
            pending = self._pending
        try:
            return pending.result(timeout=_READINESS_TIMEOUT)
        except TimeoutError:
            return "fail"


def _check_db() -> str:
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return "ok"
    except SQLAlchemyError:
        return "fail"


def _check_redis() -> str:
    try:
        return "ok" if cache.get_redis().ping() else "fail"
    except (RedisError, ValueError):
        return "fail"


def _check_redis_writable() -> str:
    try:
        redis = cache.get_redis()
        if not redis.ping():
            return "fail"
        key = f"health:readiness:{uuid4().hex}"
        with redis.pipeline(transaction=True) as probe:
            probe.set(key, "1", ex=_REDIS_PROBE_TTL)
            probe.delete(key)
            written, deleted = probe.execute()
        return "ok" if written and deleted == 1 else "fail"
    except (RedisError, ValueError):
        return "fail"


def _check_embedding() -> str:
    now = time.monotonic()
    if now - _embed_cache["ts"] < _PROBE_TTL:
        return f"ok({_embed_cache['dim']}d)" if _embed_cache["ok"] else "fail"
    try:
        from app.services.rag import embeddings

        dim = len(embeddings.embed_one("健康检查"))
        _embed_cache.update(ts=now, ok=True, dim=dim)
        return f"ok({dim}d)"
    except Exception:
        _embed_cache.update(ts=now, ok=False)
        return "fail"


def _check_rerank() -> str:
    now = time.monotonic()
    if now - _rerank_cache["ts"] < _PROBE_TTL:
        return "ok" if _rerank_cache["ok"] else "fail"
    try:
        from app.services.rag import rerank

        rerank.rerank("健康检查", ["健康检查"], top_n=1)
        _rerank_cache.update(ts=now, ok=True)
        return "ok"
    except Exception:
        _rerank_cache.update(ts=now, ok=False)
        return "fail"


def _check_chroma() -> str:
    try:
        from app.services.rag import vectorstore

        vectorstore.get_client().heartbeat()
        return "ok"
    except Exception:
        return "fail"


def _check_chroma_storage() -> str:
    try:
        from app.services.rag import vectorstore

        vectorstore.get_client().count_collections()
        return "ok"
    except Exception:
        return "fail"


_redis_readiness = _ReadinessProbe(_check_redis_writable)
_chroma_readiness = _ReadinessProbe(_check_chroma_storage)


@router.get("/health/live")
async def liveness(response: Response) -> dict[str, str]:
    """Check that the application can answer an HTTP request."""
    response.headers["Cache-Control"] = "no-store"
    return {"status": "ok"}


@router.get("/health/ready", responses={503: {"description": "核心依赖不可用"}})
def readiness(response: Response) -> dict[str, str]:
    """Check the storage dependencies required by the core API and RAG."""
    database = _check_db()
    redis = _redis_readiness.run()
    chroma = _chroma_readiness.run()
    ready = database == redis == chroma == "ok"
    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    response.headers["Cache-Control"] = "no-store"
    return {
        "status": "ready" if ready else "not_ready",
        "database": database, "redis": redis, "chroma": chroma,
    }


@router.get("/health")
def health(response: Response) -> dict[str, str | bool]:
    """Keep the legacy diagnostics payload and HTTP 200 for existing callers."""
    response.headers["Cache-Control"] = "no-store"
    return {
        "database": _check_db(),
        "redis": _check_redis(),
        "siliconflow_embedding": _check_embedding(),
        "siliconflow_rerank": _check_rerank(),
        "mineru_default_token": bool(local_secrets.MINERU_DEFAULT_TOKEN),
        "chroma": _check_chroma(),
    }
