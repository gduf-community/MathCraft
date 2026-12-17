"""MathCraft 后端入口。

启动：uv run uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
"""
import logging
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles
from sqlalchemy.exc import DBAPIError, IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from app.config import settings
from app.errors import AppError
from app.schemas.api import ChatMessageBody, ChatMessageMetadata
from app.schemas.auth import ErrorResponse
from app.services.rag import tokenizer  # 预热 jieba 词典
from app.services.rag.embeddings import EmbeddingError
from app.services.rag.vectorstore import VectorStoreError
from app.services import run_events

from app.api import (
    admin,
    admin_ops,
    admin_llm,
    admin_rag,
    admin_usage,
    attempts,
    auth,
    banks,
    chat,
    documents,
    export,
    favorites,
    generate,
    health,
    notifications,
    papers,
    questions,
    question_traces,
    spaces,
    urges,
    users,
)

logger = logging.getLogger(__name__)


def _recover_database_state() -> None:
    """Run synchronous SQL recovery outside the ASGI event loop."""
    from app.services.attempts import recover_interrupted_grading
    from app.services.banks import recover_pending_deletions
    from app.services.generation import recover_interrupted_chat
    from app.services.rag_settings import recover_interrupted_rebuild

    recover_interrupted_rebuild()
    recover_interrupted_chat()
    recover_interrupted_grading()
    recover_pending_deletions()


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    """Finish required recovery before serving requests and close active runs on exit."""
    # 确保 jieba 词典在服务启动时构建完成，避免首个请求卡顿
    tokenizer.tokenize("预热")
    # 收尾上次进程退出时中断的入库任务，避免文档永久停在「正在识别」
    from app.services.chat_attachments import recover_orphan_files
    from app.services.documents import recover_interrupted_ingestions

    try:
        await run_in_threadpool(_recover_database_state)
        try:
            await run_in_threadpool(recover_orphan_files)
        except (OSError, ValueError):
            logger.warning("Could not finish chat attachment cleanup")
    except SQLAlchemyError as exc:
        logger.error("Database startup recovery failed type=%s", type(exc).__name__)
        raise RuntimeError("Database startup recovery failed") from None

    try:
        await run_in_threadpool(recover_interrupted_ingestions)
    except SQLAlchemyError as exc:
        logger.warning("Could not recover interrupted ingestions type=%s", type(exc).__name__)
    run_events.configure()
    try:
        yield
    finally:
        from app.services.generation_lifecycle import mark_active_unknown

        await run_in_threadpool(mark_active_unknown)
        run_events.shutdown()


app = FastAPI(title="MathCraft Backend", version="0.2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router)
app.include_router(auth.router)
app.include_router(admin.router)
app.include_router(admin_ops.router)
app.include_router(admin_rag.router)
app.include_router(admin_llm.router)
app.include_router(admin_usage.router)
app.include_router(users.router)
app.include_router(banks.router)
app.include_router(documents.router)
app.include_router(generate.router)
app.include_router(questions.router)
app.include_router(question_traces.router)
app.include_router(favorites.router)
app.include_router(export.router)
app.include_router(chat.router)
app.include_router(spaces.router)
app.include_router(papers.router)
app.include_router(urges.router)
app.include_router(notifications.router)
app.include_router(attempts.router)

# 头像等本地媒体文件
app.mount("/media", StaticFiles(directory=str(settings.avatar_path())), name="media")


@app.exception_handler(AppError)
async def app_error_handler(_request: Request, exc: AppError):
    headers = {"Cache-Control": "no-store"}
    if exc.status_code == 429:
        headers["Retry-After"] = str(exc.extra.get("retry_after", 60))
    result = JSONResponse(status_code=exc.status_code, content={"detail": exc.to_detail()},
                          headers=headers)
    if _request.url.path == "/api/auth/refresh" and exc.status_code == 401:
        result.delete_cookie("mc_refresh", path="/api/auth", httponly=True,
                             secure=settings.app_env == "production", samesite="lax")
    return result


@app.exception_handler(VectorStoreError)
@app.exception_handler(EmbeddingError)
async def rag_service_error_handler(
    _request: Request, exc: VectorStoreError | EmbeddingError,
) -> JSONResponse:
    """统一处理未在入口转换的 RAG 故障，固定文案避免回显底层异常及凭据。"""
    if isinstance(exc, VectorStoreError):
        code = "VECTOR_STORE_UNAVAILABLE"
        message = str(exc)
    else:
        code = "EMBEDDING_UNAVAILABLE"
        message = "向量服务暂不可用，请稍后重试或联系管理员"
    return JSONResponse(
        status_code=503, content={"detail": {"code": code, "message": message}},
        headers={"Cache-Control": "no-store"},
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_request: Request, _exc: RequestValidationError):
    # 不回显 Pydantic input：请求体可能携带密码、验证码或人机 token。
    return JSONResponse(status_code=422, content={"detail": {
        "code": "VALIDATION_ERROR", "message": "请求字段格式错误或包含不允许的字段"}})


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(request: Request, exc: SQLAlchemyError) -> JSONResponse:
    """记录受限数据库诊断字段，响应中不暴露底层错误或请求参数。"""
    original = exc.orig if isinstance(exc, DBAPIError) else None
    sqlite_error = original if isinstance(original, sqlite3.Error) else None
    sqlite_code = getattr(sqlite_error, "sqlite_errorcode", None)
    logger.warning(
        "Database failure type=%s sqlite_code=%s",
        type(exc).__name__,
        sqlite_code if type(sqlite_code) is int else None,
    )
    route = request.scope.get("route")
    is_auth = isinstance(route, APIRoute) and route.path.startswith("/api/auth/")
    if isinstance(exc, IntegrityError):
        status_code = 409
        code = "AUTH_FAILED" if is_auth else "DATABASE_CONFLICT"
        message = "请求已处理或存在并发冲突，请重新操作"
    else:
        status_code = 503
        code = "AUTH_SERVICE_UNAVAILABLE" if is_auth else "DATABASE_UNAVAILABLE"
        message = "数据服务暂不可用，请稍后重试"
    return JSONResponse(
        status_code=status_code, content={"detail": {"code": code, "message": message}},
        headers={"Cache-Control": "no-store"},
    )


def custom_openapi() -> dict:
    """由当前路由生成契约，将自动 422 响应对齐全局脱敏处理器。"""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        description=app.description,
        routes=app.routes,
        tags=app.openapi_tags,
        servers=app.servers,
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    for model in (ErrorResponse, ChatMessageBody, ChatMessageMetadata):
        model_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        for name, definition in model_schema.pop("$defs", {}).items():
            components.setdefault(name, definition)
        components[model.__name__] = model_schema
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            if not isinstance(operation, dict):
                continue
            response = operation.get("responses", {}).get("422", {})
            content = response.get("content", {}).get("application/json", {})
            if content.get("schema") == {"$ref": "#/components/schemas/HTTPValidationError"}:
                content["schema"] = {"$ref": "#/components/schemas/ErrorResponse"}
    # 依赖用业务错误保留缺失来源/CSRF 的 403 与未登录的 401；
    # 对合法调用者而言这些输入仍为必需，不能因依赖默认值误标可选。
    for path in ("/api/auth/refresh", "/api/auth/logout"):
        operation = schema.get("paths", {}).get(path, {}).get("post", {})
        required = {("header", "Origin"), ("header", "X-CSRF-Token"), ("cookie", "mc_csrf")}
        if path.endswith("logout"):
            required.add(("header", "Authorization"))
        for parameter in operation.get("parameters", []):
            if (parameter.get("in"), parameter.get("name")) in required:
                parameter["required"] = True
                parameter["schema"].pop("anyOf", None)
                parameter["schema"]["type"] = "string"
    app.openapi_schema = schema
    return schema


app.openapi = custom_openapi
