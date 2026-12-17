"""按用户的模型配置：DeepSeek 密钥与 MinerU Token 的读取、掩码与生效值。"""
from dataclasses import replace
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app import local_secrets
from app.config import settings
from app.errors import AppError
from app.models import User, UserModelSetting
from app.services.auth import has_verified_email
from app.services.rag import llm
from app.services.rag.llm import LlmRuntime, ResolvedApiKey, resolve_llm_runtime
from app.services.rag.model_logging import private_model_logs


def get_setting(db: Session, user_id: str) -> UserModelSetting:
    """在调用者事务内获取或创建设置，不释放认证版本锁。"""
    row = db.get(UserModelSetting, user_id)
    if row is None:
        row = UserModelSetting(user_id=user_id)
        db.add(row)
        db.flush()
    return row


def resolve_user_llm_runtime(
    row: UserModelSetting | None,
    *,
    draft_key: str | None = None,
    draft_base_url: str | None = None,
) -> LlmRuntime:
    """解析个人、平台及部署配置，连接测试可覆盖个人输入而不保存。"""
    personal_key = (draft_key or "").strip() or (
        row.deepseek_api_key if row else None
    )
    if draft_base_url is not None:
        base_url = normalize_deepseek_base_url(draft_base_url)
        if base_url and not personal_key:
            raise AppError(
                "DEEPSEEK_KEY_MISSING",
                "测试个人 DeepSeek Base URL 需要提供或保存个人 API Key",
                400,
            )
    else:
        base_url = getattr(row, "deepseek_base_url", None) if row else None

    runtime = resolve_llm_runtime(personal_key)
    return replace(runtime, base_url=base_url) if personal_key and base_url else runtime


def get_effective_llm_runtime(db: Session, user_id: str) -> LlmRuntime:
    """读取个人配置并一次解析完整运行快照，不提交或释放调用者事务。"""
    return resolve_user_llm_runtime(db.get(UserModelSetting, user_id))


def deepseek_model_label(runtime: LlmRuntime) -> str:
    """仅为部署配置的模型标识使用部署显示名。"""
    if runtime.model == settings.deepseek_model:
        return settings.deepseek_display_name
    return runtime.model


def get_effective_deepseek_key(db: Session, user_id: str) -> str:
    """兼容旧调用链的字符串参数，完整凭据及来源仅附于内存对象。"""
    return ResolvedApiKey(get_effective_llm_runtime(db, user_id))


def require_deepseek_key(db: Session, user_id: str) -> str:
    """保留旧调用方的必需凭据语义，同时复用完整运行时解析。"""
    key = get_effective_deepseek_key(db, user_id)
    if not key:
        raise AppError(
            "DEEPSEEK_KEY_MISSING",
            "尚未配置 DeepSeek API Key，请到个人中心 → API 配置中填写",
            400,
        )
    return key


def normalize_deepseek_base_url(value: str) -> str | None:
    """空白表示使用平台地址，其余输入须为不含凭据的有效地址。"""
    if not value.strip():
        return None
    normalized = value.strip().rstrip("/")
    try:
        parts = urlsplit(normalized)
        _ = parts.port
    except ValueError as exc:
        raise AppError("INVALID_MODEL_BASE_URL", "DeepSeek Base URL 的地址格式无效", 422) from exc
    if (parts.scheme not in ("http", "https") or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.query or parts.fragment or any(char.isspace() for char in normalized)):
        raise AppError(
            "INVALID_MODEL_BASE_URL",
            "DeepSeek Base URL 必须是完整的 HTTP(S) 地址，不能包含账号、密码、查询参数或片段",
            422,
        )
    return normalized


def get_effective_mineru_token(db: Session, user_id: str) -> str:
    row = db.get(UserModelSetting, user_id)
    if row and row.mineru_token:
        return row.mineru_token
    return local_secrets.MINERU_DEFAULT_TOKEN


def probe_deepseek(runtime: LlmRuntime) -> str:
    """对指定快照发送探测请求，鉴权失败时保留该结果。"""
    with private_model_logs():
        create = llm.get_client(runtime=runtime).chat.completions.create
        with llm.model_call_slot():
            reply = llm.tracked_completion(
                runtime, lambda: create(
                    model=runtime.model,
                    messages=[{"role": "user", "content": "ping"}],
                    temperature=0.0,
                    max_tokens=8,
                ), scene="user_test",
            )
    return (reply.choices[0].message.content or "")[:32]


def mask(secret: str | None) -> str | None:
    if not secret:
        return None
    if len(secret) <= 8:
        return "****"
    return f"{secret[:3]}****{secret[-4:]}"


def user_payload(user: User) -> dict:
    return {
        "id": user.id,
        "account": user.account,
        "role": user.role,
        "identity": {"teacher": "教师", "student": "学生", "admin": "管理员"}[user.role],
        "display_name": user.display_name,
        "gender": user.gender,
        "phone": user.phone,
        "email": user.email,
        "email_verified": has_verified_email(user),
        "user_no": user.user_no,
        "school": user.school,
        "avatar_url": user.avatar_url,
        "password_change_recommended": getattr(user, "password_change_recommended", False),
    }
