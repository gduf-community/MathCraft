"""个人资料、头像与按用户模型配置接口。"""
from datetime import datetime, timezone
from os import fsync
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from fastapi import APIRouter, Depends, Request, Response, UploadFile
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.auth_http import clear_refresh, refresh_belongs_to_user
from app.config import settings
from app.db import get_db
from app.deps import get_current_user
from app.errors import AppError
from app.models import EmailChange, User, UserModelSetting
from app.models.base import new_id
from app.schemas.auth import (
    CurrentPasswordBody, EmailBindingBody, EmailChangeBody, EmailCommitBody, ErrorResponse,
    ModelSettingsBody, ModelTestBody, UserNoBody,
)
from app.schemas.user import (
    AvatarUploadResult, DeepSeekTestResult, EmailChangeResult, MineruLimits, MineruTestResult,
    ModelSettingsResult, ModelSettingsSaved, UserPayload, UserUpdateBody,
)
from app.services import auth as auth_service
from app.services import auth_codes
from app.services.model_settings import (
    deepseek_model_label, get_effective_mineru_token, get_setting, mask, probe_deepseek,
    resolve_user_llm_runtime, user_payload, validate_deepseek_base_url,
)
from app.services.rag.llm import friendly_error
from app.services.rag_runtime import current_snapshot

router = APIRouter(prefix="/api/users/me", tags=["users"])

MINERU_LIMITS = MineruLimits(max_file_mb=200, max_pages=200)

AVATAR_TYPES = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}


@router.put("", response_model=UserPayload)
def update_profile(
    body: UserUpdateBody,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """普通资料不得修改认证标识；写入前再次校验版本。"""
    auth_service.assert_version(db, user.id, user.auth_version)
    if body.display_name is not None:
        user.display_name = body.display_name.strip()
    if "gender" in body.model_fields_set:
        user.gender = body.gender
    if "phone" in body.model_fields_set:
        user.phone = body.phone
    if body.school is not None:
        user.school = body.school.strip()
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("DUPLICATE_FIELD", "手机号或邮箱已被其他账号使用", status_code=409) from exc
    db.refresh(user)
    return user_payload(user)


@router.post("/avatar", responses={
    400: {"model": ErrorResponse},
    422: {"model": ErrorResponse, "description": "Unprocessable Content"},
    503: {"model": ErrorResponse},
})
async def upload_avatar(
    file: UploadFile,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AvatarUploadResult:
    """上传 PNG、JPG 或 WebP，文件就绪后发布头像地址。"""
    ext = AVATAR_TYPES.get((file.content_type or "").lower())
    if ext is None:
        raise AppError("UNSUPPORTED_FORMAT", "仅支持 PNG / JPG / WebP 图片", status_code=400)
    limit = settings.max_avatar_mb * 1024 * 1024
    content = await file.read(limit + 1)
    if not content:
        raise AppError("EMPTY_FILE", "文件内容为空", status_code=400)
    if len(content) > limit:
        raise AppError(
            "DOCUMENT_TOO_LARGE", f"头像不能超过 {settings.max_avatar_mb} MB", status_code=422,
        )

    auth_service.assert_version(db, user.id, user.auth_version)
    filename = f"avatar_{uuid4().hex}{ext}"
    avatar_url = f"/media/{filename}"
    user.avatar_url = avatar_url
    db.flush()
    try:
        directory = settings.avatar_path()
        with TemporaryDirectory(prefix=".avatar-", dir=directory) as staging:
            staged = Path(staging) / filename
            with staged.open("wb") as output:
                output.write(content)
                output.flush()
                fsync(output.fileno())
            staged.replace(directory / filename)
    except OSError:
        db.rollback()
        raise AppError("AVATAR_STORAGE_UNAVAILABLE", "头像暂时无法保存，请稍后重试", 503) from None

    # 提交结果不明时保留文件，避免数据库指向已删除的头像。
    db.commit()
    return AvatarUploadResult(avatar_url=avatar_url)


@router.get("/model-settings", response_model=ModelSettingsResult)
def read_model_settings(
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> ModelSettingsResult:
    """读取有效模型及脱敏个人配置。"""
    row = db.get(UserModelSetting, user.id)
    deepseek = resolve_user_llm_runtime(row)
    personal_key = row.deepseek_api_key if row else None
    personal_token = row.mineru_token if row else None
    retrieval = current_snapshot().config
    return ModelSettingsResult(
        deepseek_model=deepseek_model_label(deepseek),
        deepseek_model_id=deepseek.model,
        deepseek_key_configured=bool(personal_key),
        deepseek_key_masked=mask(personal_key),
        deepseek_base_url=(row.deepseek_base_url or "") if row else "",
        mineru_token_configured=bool(personal_token),
        mineru_token_masked=mask(personal_token),
        mineru_using_default=(
            not personal_token and bool(get_effective_mineru_token(db, user.id))
        ),
        mineru_limits=MINERU_LIMITS,
        embedding_configurable=False,
        rerank_configurable=False,
        embedding_model=retrieval.embedding_model,
        rerank_model=retrieval.rerank_model,
    )


@router.put("/model-settings", response_model=ModelSettingsSaved, responses={
    422: {"model": ErrorResponse, "description": "Unprocessable Content"},
})
def save_model_settings(
    body: ModelSettingsBody,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ModelSettingsSaved:
    """保存个人凭据与地址，省略或 null 保留原值。"""
    auth_service.assert_version(db, user.id, user.auth_version)
    row = get_setting(db, user.id)
    if body.deepseek_api_key is not None:
        row.deepseek_api_key = body.deepseek_api_key.strip() or None
    if body.deepseek_base_url is not None:
        row.deepseek_base_url = (
            validate_deepseek_base_url(body.deepseek_base_url)
            if body.deepseek_base_url.strip() else None
        )
    if body.mineru_token is not None:
        row.mineru_token = body.mineru_token.strip() or None
    db.commit()
    return ModelSettingsSaved(saved=True)


@router.post("/model-settings/test-deepseek", response_model=DeepSeekTestResult, responses={
    400: {"model": ErrorResponse},
    422: {"model": ErrorResponse, "description": "Unprocessable Content"},
})
def test_deepseek(
    body: ModelTestBody | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> DeepSeekTestResult:
    """测试本次解析的配置，草稿输入仅在本次探测生效。"""
    runtime = resolve_user_llm_runtime(
        db.get(UserModelSetting, user.id),
        draft_key=body.deepseek_api_key if body else None,
        draft_base_url=body.deepseek_base_url if body else None,
    )
    if not runtime.api_key:
        raise AppError(
            "DEEPSEEK_KEY_MISSING",
            "尚未配置 DeepSeek API Key，请到个人中心 → API 配置中填写",
            status_code=400,
        )
    db.rollback()
    try:
        reply = probe_deepseek(runtime)
    except Exception as exc:
        raise AppError("LLM_ERROR", friendly_error(exc), status_code=400) from None
    return DeepSeekTestResult(ok=True, model=deepseek_model_label(runtime), reply=reply)


@router.post(
    "/model-settings/test-mineru",
    response_model=MineruTestResult,
    summary="测试 MinerU 连接与鉴权（不验证文件解析）",
    responses={
        400: {"model": ErrorResponse},
        422: {"model": ErrorResponse, "description": "Unprocessable Content"},
    },
)
def test_mineru(
    body: ModelTestBody | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MineruTestResult:
    """只读验证 MinerU 配置的连接与鉴权；body 提供输入值时优先测试该值，不落库。

    严格校验 HTTP、JSON 与业务状态，仅将明确成功或官方找不到探测任务视为通过。
    """
    from app.services import mineru

    provided = (body.mineru_token or "").strip() if body else ""
    token = provided or get_effective_mineru_token(db, user.id)
    if not token:
        raise AppError("MINERU_TOKEN_MISSING", "请先填写 MinerU Token", status_code=400)
    ok, detail = mineru.ping_token(token)
    if not ok:
        raise AppError("LLM_ERROR", f"MinerU 连接测试失败：{detail}", status_code=400)
    return MineruTestResult(ok=True, limits=MINERU_LIMITS)


@router.put("/email-binding", status_code=204, response_model=None)
def bind_email(body: EmailBindingBody, request: Request, response: Response,
               user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """有效登录态及新邮箱 proof 校验后，在同一事务绑定邮箱并撤销全部会话。"""
    version = user.auth_version
    auth_service.require_email_binding(user)
    auth_service.assert_version(db, user.id, version)
    clear_cookie = refresh_belongs_to_user(request, db, user.id)
    auth_codes.verify(db, body.email, "email_bind", auth_service.email_binding(user, body.email),
                      body.challenge_id, body.code)
    auth_service.revoke_all(db, user, version)
    user.email = body.email
    user.email_normalized = body.email
    user.email_verified = True
    user.email_verified_at = datetime.now(timezone.utc)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("EMAIL_IN_USE", "邮箱已被使用", 409) from exc
    response.headers["Cache-Control"] = "no-store"
    if clear_cookie:
        clear_refresh(response)


@router.delete("/email", status_code=204, response_model=None)
def unbind_email(body: CurrentPasswordBody, request: Request, response: Response,
                 user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """校验当前密码后清空邮箱及验证标记，并原子撤销全部会话。"""
    version = user.auth_version
    if not auth_service.verify_password(body.current_password, user.password_hash):
        raise AppError("AUTH_FAILED", "当前密码不正确", 400)
    clear_cookie = refresh_belongs_to_user(request, db, user.id)
    auth_service.revoke_all(db, user, version)
    user.email = None
    user.email_normalized = None
    user.email_verified = False
    user.email_verified_at = None
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    if clear_cookie:
        clear_refresh(response)


@router.post("/email-change", status_code=201, response_model=EmailChangeResult)
def start_email_change(body: EmailChangeBody, user: User = Depends(get_current_user),
                       db: Session = Depends(get_db)):
    """建立十分钟双邮箱快照；后续发码由事务确定真实收件人。"""
    auth_service.assert_version(db, user.id, user.auth_version)
    if not auth_service.has_verified_email(user):
        raise AppError("AUTH_FAILED", "当前邮箱尚未完成验证", 400)
    if body.new_email == user.email_normalized:
        raise AppError("VALIDATION_ERROR", "新邮箱不能与当前邮箱相同", 400)
    if db.query(User).filter_by(email_normalized=body.new_email).first():
        raise AppError("EMAIL_IN_USE", "邮箱已被使用", 409)
    auth_service.cleanup_expired_records(db)
    change = EmailChange(id=new_id("ec"), user_id=user.id, old_email=user.email_normalized,
        new_email=body.new_email, auth_version=user.auth_version,
        expires_at=auth_service.now() + 600)
    db.add(change)
    db.commit()
    return {"change_id": change.id, "expires_in": 600}


@router.put("/email", status_code=204, response_model=None)
def commit_email_change(body: EmailCommitBody, request: Request, response: Response,
                        user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """双 proof、版本、邮箱写入和全部会话撤销位于同一事务。"""
    change = auth_service.get_change(db, user, body.change_id)
    version = user.auth_version
    auth_service.assert_version(db, user.id, version)
    clear_cookie = refresh_belongs_to_user(request, db, user.id)
    auth_codes.verify(db, change.old_email, "email_change_old",
        auth_service.change_binding(change, "email_change_old"), body.old_challenge_id, body.old_code)
    auth_codes.verify(db, change.new_email, "email_change_new",
        auth_service.change_binding(change, "email_change_new"), body.new_challenge_id, body.new_code)
    auth_service.revoke_all(db, user, version)
    user.email = change.new_email
    user.email_normalized = change.new_email
    user.email_verified = True
    user.email_verified_at = datetime.now(timezone.utc)
    change.status = "completed"
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("EMAIL_IN_USE", "邮箱已被使用", 409) from exc
    response.headers["Cache-Control"] = "no-store"
    if clear_cookie:
        clear_refresh(response)


@router.put("/user-no", response_model=UserPayload)
def change_user_no(body: UserNoBody, user: User = Depends(get_current_user),
                   db: Session = Depends(get_db)):
    """学工号增改删验证当前密码和原认证版本，保留用户身份归属。"""
    version = user.auth_version
    if not auth_service.verify_password(body.current_password, user.password_hash):
        raise AppError("AUTH_FAILED", "当前密码不正确", 400)
    auth_service.assert_version(db, user.id, version)
    user.user_no = body.user_no
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("USER_NO_IN_USE", "学工号已被使用", 409) from exc
    return user_payload(user)
