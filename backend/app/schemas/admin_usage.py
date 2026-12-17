"""管理员模型用量与人民币单价契约。"""

from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator,
)
from typing_extensions import Self

from app.schemas.ops import UtcTimestamp

Source = Literal["personal", "platform", "deployment"]
ModelName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
UnitPrice = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=8, allow_inf_nan=False)]


class UsageFilters(BaseModel):
    """按创建时间筛选，区间左闭右开，省略端点表示该侧不限。"""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)
    from_: AwareDatetime | None = Field(None, alias="from")
    to: AwareDatetime | None = None
    user_id: str | None = Field(None, min_length=1, max_length=40)
    source: Source | None = None
    model: ModelName | None = None
    scene: str | None = Field(None, min_length=1, max_length=80)
    success: bool | None = None

    @field_validator("from_", "to")
    @classmethod
    def normalize_time(cls, value: datetime | None) -> datetime | None:
        """校验日期在 UTC 可表示范围内。"""
        if value is not None:
            try:
                return value.astimezone(timezone.utc)
            except (ValueError, OverflowError) as exc:
                raise ValueError("invalid timestamp") from exc
        return value

    @model_validator(mode="after")
    def check_window(self) -> Self:
        """拒绝空区间与倒置区间。"""
        if self.from_ is not None and self.to is not None and self.from_ >= self.to:
            raise ValueError("from must precede to")
        return self


class UsagePage(UsageFilters):
    """按时间和记录 ID 倒序分页。"""

    limit: int = Field(50, ge=1, le=200)
    offset: int = Field(0, ge=0, le=2_147_483_647)


class UsageAmounts(BaseModel):
    """未知用量及未计价费用保留为空。"""

    input_tokens: int | None
    output_tokens: int | None
    cached_tokens: int | None
    total_tokens: int | None
    cost_cny: Decimal | None


class UsageSummary(UsageAmounts):
    """仅累计有快照的费用，单独统计缺失量。"""

    calls: int
    success_calls: int
    failed_calls: int
    unknown_token_calls: int
    unpriced_calls: int


class DailyUsage(UsageSummary):
    """UTC 自然日统计。"""

    day: date


class ModelSummary(UsageSummary):
    """按模型名汇总。"""

    model: str


class UserInfo(BaseModel):
    """系统调用及已删除用户也保留分组。"""

    user_id: str | None
    account: str | None
    display_name: str | None


class UserSummary(UsageSummary, UserInfo):
    """按用户汇总。"""


class UsageRecord(UsageAmounts, UserInfo):
    """单次调用及当时适用的价格。"""

    id: str
    created_at: UtcTimestamp
    source: Source
    model: str
    scene: str
    success: bool
    input_price: Decimal | None
    output_price: Decimal | None
    cached_price: Decimal | None


class UsageRecords(BaseModel):
    """符合条件的总条数与当前页。"""

    total: int
    items: list[UsageRecord]


class PriceWrite(BaseModel):
    """每百万 token 的人民币单价。"""

    model_config = ConfigDict(extra="forbid")
    model: ModelName
    input_price: UnitPrice
    output_price: UnitPrice
    cached_price: UnitPrice | None = None


class PriceRead(PriceWrite):
    """当前单价及最后修改时间。"""

    model_config = ConfigDict(from_attributes=True)
    updated_at: UtcTimestamp
