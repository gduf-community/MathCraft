"""个人资料及个人模型配置请求与响应模型。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class UserUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    gender: str | None = Field(default=None, pattern="^(男|女)$",
                              description="省略保留原值，null 清除性别")
    phone: str | None = Field(
        default=None, pattern="^1\\d{10}$", description="省略保留原值，null 清除手机号",
    )
    school: str | None = Field(default=None, max_length=128)

    @field_validator("display_name")
    @classmethod
    def nonempty_name(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("显示名称不能为空")
        return value.strip() if value is not None else None


class UserPayload(BaseModel):
    """真实公开用户字段；历史与未填写的资料允许 null，角色严格限定。"""

    id: str
    account: str
    role: Literal["teacher", "student", "admin"]
    identity: Literal["教师", "学生", "管理员"]
    display_name: str
    gender: str | None
    phone: str | None
    email: str | None
    email_verified: bool
    user_no: str | None
    school: str | None
    avatar_url: str | None
    password_change_recommended: bool = False


class EmailChangeResult(BaseModel):
    """双邮箱验证事务的标识与有效期。"""

    change_id: str
    expires_in: int


class AvatarUploadResult(BaseModel):
    """已发布头像的访问地址。"""

    avatar_url: str


class MineruLimits(BaseModel):
    """个人配置页展示的单次 MinerU 探测和上传限制。"""

    max_file_mb: int
    max_pages: int


class ModelSettingsResult(BaseModel):
    """有效模型与脱敏个人配置。"""

    deepseek_model: str
    deepseek_model_id: str
    deepseek_key_configured: bool
    deepseek_key_masked: str | None
    deepseek_base_url: str
    mineru_token_configured: bool
    mineru_token_masked: str | None
    mineru_using_default: bool
    mineru_limits: MineruLimits
    embedding_configurable: Literal[False]
    rerank_configurable: Literal[False]
    embedding_model: str
    rerank_model: str


class ModelSettingsSaved(BaseModel):
    """个人模型配置保存结果。"""

    saved: Literal[True]


class DeepSeekTestResult(BaseModel):
    """连接验证成功后返回已探测模型的显示名及截断回复。"""

    ok: Literal[True]
    model: str
    reply: str


class MineruTestResult(BaseModel):
    """连接和鉴权成功后返回 MinerU 限制。"""

    ok: Literal[True]
    limits: MineruLimits
