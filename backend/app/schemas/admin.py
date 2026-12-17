"""管理员账号与平台信息契约。"""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.services.auth import validate_password

ACCOUNT_PATTERN = r"^[A-Za-z0-9_.-]+$"
ACCOUNT_BATCH_LIMIT = 500


class AccountFields(BaseModel):
    """单条与批量开户共用姓名、账号规范。"""

    account: str = Field(min_length=1, max_length=64, pattern=ACCOUNT_PATTERN)
    display_name: str = Field(min_length=1, max_length=64)

    @field_validator("account", mode="before")
    @classmethod
    def strip_account(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("display_name", mode="before")
    @classmethod
    def strip_display_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class AccountCreateBody(AccountFields):
    """管理员手动创建单个账号。"""

    role: Literal["admin", "teacher", "student"]
    password: str = Field(min_length=8, max_length=64, repr=False)
    _password = field_validator("password")(validate_password)


class BatchAccountItem(AccountFields, extra="forbid"):
    """批量开户及模板仅允许师生三列。"""

    role: Literal["teacher", "student"]


class CreatedAccount(BatchAccountItem):
    """仅在成功开户响应中发放一次的凭据。"""

    id: str
    initial_password: str = Field(repr=False)


class AccountDisplayNameBody(BaseModel):
    display_name: str = Field(min_length=1, max_length=64)

    @field_validator("display_name", mode="before")
    @classmethod
    def strip_display_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class AccountPasswordBody(BaseModel):
    password: str = Field(min_length=8, max_length=64)
    _password = field_validator("password")(validate_password)


class AccountListItem(BaseModel):
    id: str
    account: str
    display_name: str
    role: str
    identity: str
    status: str
    created_at: datetime
    password_change_recommended: bool


class AccountPage(BaseModel):
    """筛选后的账号分页。"""

    items: list[AccountListItem]
    total: int
    page: int
    page_size: int


class AccountBatchCreate(BaseModel, extra="forbid"):
    """一次提交的开户清单。"""

    items: list[BatchAccountItem] = Field(min_length=1, max_length=ACCOUNT_BATCH_LIMIT)


class AccountBatchStatus(BaseModel, extra="forbid"):
    """同一批账号的目标状态。"""

    user_ids: list[str] = Field(min_length=1, max_length=ACCOUNT_BATCH_LIMIT)
    status: Literal["active", "disabled"]

    @field_validator("user_ids")
    @classmethod
    def validate_ids(cls, ids: list[str]) -> list[str]:
        """拒绝空、重复和超长标识。"""
        if len(set(ids)) != len(ids) or any(not i.strip() or len(i) > 64 for i in ids):
            raise ValueError("账号标识无效或重复")
        return ids


class AccountPreviewRow(BaseModel):
    """只返回通过字段校验的公开信息及错误。"""

    row: int
    account: str | None = None
    display_name: str | None = None
    role: str | None = None
    errors: list[str]


class AccountPreview(BaseModel):
    """模板预检结果。"""

    items: list[AccountPreviewRow]
    total: int
    valid: int
    invalid: int


class PersistedBatchItem(BaseModel):
    """已持久化批次；当前模型没有完成时间，不从创建时间推导。"""

    id: str
    type: str
    status: str
    created_at: datetime
    completed_at: None = None


class PlatformOverview(BaseModel):
    admin_contact: str
    accounts: dict[str, int]
    resources: dict[str, int]
    task_status_counts: dict[str, int]
    task_scope: Literal["persisted_generation_batches"]
    task_total: int
    recent_task_limit: Literal[50]
    tasks: list[PersistedBatchItem]
