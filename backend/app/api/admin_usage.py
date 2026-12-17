"""管理员模型用量统计与定价接口。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import require_admin
from app.schemas.admin_usage import (
    DailyUsage, ModelSummary, PriceRead, PriceWrite, UsageFilters, UsagePage,
    UsageRecords, UsageSummary, UserSummary,
)
from app.services import usage_queries


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/admin/usage", tags=["admin-usage"],
    dependencies=[Depends(require_admin), Depends(_no_store)],
)

Database = Annotated[Session, Depends(get_db)]
Filters = Annotated[UsageFilters, Query()]


@router.get("/overview")
def overview(query: Filters, db: Database) -> UsageSummary:
    """查询模型调用、用量与费用总计。"""
    return usage_queries.overview(db, query)


@router.get("/trends")
def trends(query: Filters, db: Database) -> list[DailyUsage]:
    """按 UTC 日期升序查询每日用量。"""
    return usage_queries.trends(db, query)


@router.get("/models")
def models(query: Filters, db: Database) -> list[ModelSummary]:
    """按模型名称统计用量。"""
    return usage_queries.models(db, query)


@router.get("/users")
def users(query: Filters, db: Database) -> list[UserSummary]:
    """按用户统计用量。"""
    return usage_queries.users(db, query)


@router.get("/records")
def records(query: Annotated[UsagePage, Query()], db: Database) -> UsageRecords:
    """分页查询调用明细与历史计价快照。"""
    return usage_queries.records(db, query)


@router.get("/prices")
def prices(db: Database) -> list[PriceRead]:
    """查询当前模型价格。"""
    return usage_queries.prices(db)


@router.put("/prices")
def save_price(body: PriceWrite, db: Database) -> PriceRead:
    """按模型名称新增或替换每百万 token 的人民币单价。"""
    return usage_queries.save_price(db, body)
