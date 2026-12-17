"""平台级 LLM 凭据管理：学校自部署模型接入，API Key 静态加密存储（Fernet）。"""
from datetime import datetime, timezone
from time import perf_counter

import httpx
from fastapi import APIRouter, Depends
from openai import APIStatusError, APITimeoutError, OpenAI, OpenAIError
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import settings
from app.deps import get_db, require_admin
from app.errors import AppError
from app.models import User
from app.models.platform_llm import PlatformLlmSetting
from app.schemas.rag_settings import ServiceTestResult
from app.services import model_usage
from app.services.model_settings import normalize_deepseek_base_url
from app.services.rag.llm import LlmRuntime, invalidate_platform_cache, model_call_slot
from app.services.rag.model_logging import private_model_logs
from app.services.secure_store import MASK_PLACEHOLDER, decrypt_secret, encrypt_secret, mask_secret

router = APIRouter(prefix="/api/admin/llm-settings", tags=["admin"])


class LlmSettingsBody(BaseModel):
    base_url: str = Field(default="", max_length=255)
    model: str = Field(default="", max_length=120)
    display_name: str = Field(default="", max_length=120)
    # 传 MASK_PLACEHOLDER 表示保持原 key 不变；空串表示清除
    api_key: str = Field(default="", max_length=512)


class LlmTestBody(LlmSettingsBody):
    """省略地址或模型时沿用平台配置，显式空值使用部署默认值。"""


class LlmTestResult(ServiceTestResult):
    """上游返回的模型标识与单次请求耗时。"""

    model: str
    latency_ms: int


class LlmSettingsResult(BaseModel):
    base_url: str
    model: str
    display_name: str
    api_key_masked: str
    configured: bool
    updated_at: str | None = None


def _row(db: Session) -> PlatformLlmSetting:
    row = db.get(PlatformLlmSetting, 1)
    if row is None:
        row = PlatformLlmSetting(id=1)
        db.add(row)
        db.commit()
        db.refresh(row)
    return row


def _payload(row: PlatformLlmSetting) -> dict:
    configured = bool(row.encrypted_key)
    return {
        "base_url": row.base_url,
        "model": row.model,
        "display_name": row.display_name,
        "api_key_masked": mask_secret(decrypt_secret(row.encrypted_key)),
        "configured": configured,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _address(value: str) -> str:
    return normalize_deepseek_base_url(value or settings.deepseek_base_url) or ""


def _check_saved_address(row: PlatformLlmSetting, address: str) -> None:
    if address != _address(row.base_url):
        raise AppError("LLM_KEY_REQUIRED", "变更模型地址后请重新填写 API Key", 400)


@router.post("/test", response_model=LlmTestResult)
def test_llm_settings(
    body: LlmTestBody, user: User = Depends(require_admin), db: Session = Depends(get_db),
) -> LlmTestResult:
    """仅用平台凭据或本次输入发起一次探测，不保存配置。"""
    row = db.get(PlatformLlmSetting, 1)
    url = body.base_url.strip()
    model = body.model.strip()
    if row is not None:
        if "base_url" not in body.model_fields_set:
            url = row.base_url
        if "model" not in body.model_fields_set:
            model = row.model
    address = _address(url)
    key = body.api_key.strip()
    if not key or key == MASK_PLACEHOLDER:
        if row and row.encrypted_key:
            _check_saved_address(row, address)
            key = decrypt_secret(row.encrypted_key) or ""
        else:
            key = ""
    if not key:
        raise AppError("LLM_KEY_MISSING", "请填写平台 API Key", 400)
    runtime = LlmRuntime(key, address, model or settings.deepseek_model, "platform")
    return _probe(runtime, user.id)


def _failure(exc: Exception | None) -> tuple[str, str]:
    status = exc.status_code if isinstance(exc, APIStatusError) else None
    if status in (401, 403):
        return "LLM_AUTH_FAILED", "平台模型认证失败，请检查 API Key 和访问权限"
    if isinstance(exc, (APITimeoutError, httpx.TimeoutException, TimeoutError)) or status in (
        408, 504,
    ):
        return "LLM_TIMEOUT", "平台模型响应超时，请稍后重试"
    if status == 429:
        return "LLM_RATE_LIMITED", "平台模型请求受到限流，请稍后重试"
    if status == 404 or getattr(exc, "code", None) == "model_not_found":
        return "LLM_MODEL_NOT_FOUND", "模型不存在，请检查模型名称与服务地址"
    return "LLM_SERVICE_ERROR", "平台模型服务异常，请检查服务地址和可用状态"


def _probe(runtime: LlmRuntime, user_id: str) -> LlmTestResult:
    usage = None
    success = False
    model = runtime.model
    failure = _failure(None)
    with private_model_logs(), model_call_slot(), httpx.Client(
        follow_redirects=False, trust_env=False,
    ) as transport:
        client = OpenAI(
            api_key=runtime.api_key, base_url=runtime.base_url, http_client=transport,
            timeout=15.0, max_retries=0,
        )
        start = perf_counter()
        try:
            reply = client.chat.completions.create(
                model=runtime.model, messages=[{"role": "user", "content": "ping"}],
                max_tokens=8,
            )
            usage = getattr(reply, "usage", None)
            success = bool(reply.choices and reply.choices[0].message)
            reported = getattr(reply, "model", None)
            if isinstance(reported, str) and reported.strip() and runtime.api_key not in reported:
                model = reported.strip()
        except (OpenAIError, httpx.HTTPError, TimeoutError, ValueError, AttributeError, TypeError) as exc:
            failure = _failure(exc)
        finally:
            latency_ms = round((perf_counter() - start) * 1000)
            model_usage.record_usage(
                runtime, usage, success=success, scene="connection_test", user_id=user_id,
            )
    if not success:
        raise AppError(*failure, status_code=400, latency_ms=latency_ms, model=model)
    return LlmTestResult(
        message="连接测试通过，本次测试未保存配置", model=model, latency_ms=latency_ms,
    )


@router.get("", response_model=LlmSettingsResult)
def read_llm_settings(
    _user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """掩码返回平台模型配置，密钥明文不出库。"""
    return _payload(_row(db))


@router.put("", response_model=LlmSettingsResult)
def save_llm_settings(
    body: LlmSettingsBody,
    _user: User = Depends(require_admin), db: Session = Depends(get_db),
):
    """保存平台模型凭据：api_key 加密落库；传掩码占位符则保持原值。"""
    row = _row(db)
    if body.api_key == MASK_PLACEHOLDER:
        if not row.encrypted_key:
            raise AppError("LLM_KEY_MISSING", "尚无已保存的密钥，请填写新的 API Key", status_code=400)
        _check_saved_address(row, _address(body.base_url.strip()))
    elif body.api_key:
        row.encrypted_key = encrypt_secret(body.api_key.strip())
    elif body.api_key == "":
        row.encrypted_key = ""
    if body.base_url or body.model or body.display_name or body.api_key:
        row.base_url = body.base_url.strip()
        row.model = body.model.strip()
        row.display_name = body.display_name.strip()
    row.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(row)
    invalidate_platform_cache()
    return _payload(row)
