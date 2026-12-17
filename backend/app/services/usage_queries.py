"""管理员用量查询与当前单价维护。"""

from datetime import datetime, timezone

from sqlalchemy import and_, case, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.models import User
from app.models.model_usage import ModelPrice, ModelUsage as Usage
from app.schemas.admin_usage import (
    DailyUsage, ModelSummary, PriceRead, PriceWrite, UsageFilters, UsagePage,
    UsageRecord, UsageRecords, UsageSummary, UserSummary,
)


def _filters(query: UsageFilters) -> list[ColumnElement[bool]]:
    conditions: list[ColumnElement[bool]] = []
    if query.from_ is not None:
        conditions.append(Usage.created_at >= query.from_.astimezone(timezone.utc))
    if query.to is not None:
        conditions.append(Usage.created_at < query.to.astimezone(timezone.utc))
    for column, value in (
        (Usage.user_id, query.user_id), (Usage.source, query.source),
        (Usage.model, query.model), (Usage.scene, query.scene), (Usage.success, query.success),
    ):
        if value is not None:
            conditions.append(column == value)
    return conditions


_billable = Usage.source != "personal"
_cost = case((_billable, Usage.cost_cny)).label("cost_cny")
_calls = func.count().label("calls")
_metrics = (
    _calls,
    func.count().filter(Usage.success.is_(True)).label("success_calls"),
    func.count().filter(Usage.success.is_(False)).label("failed_calls"),
    func.count().filter(Usage.total_tokens.is_(None)).label("unknown_token_calls"),
    func.count().filter(and_(_billable, Usage.cost_cny.is_(None))).label("unpriced_calls"),
    func.sum(Usage.input_tokens).label("input_tokens"),
    func.sum(Usage.output_tokens).label("output_tokens"),
    func.sum(Usage.cached_tokens).label("cached_tokens"),
    func.sum(Usage.total_tokens).label("total_tokens"),
    func.sum(_cost).label("cost_cny"),
)
_user = (Usage.user_id, User.account, User.display_name)


def overview(db: Session, query: UsageFilters) -> UsageSummary:
    """汇总匹配的调用，不按当前定价回算。"""
    stmt = select(*_metrics).where(*_filters(query))
    return UsageSummary.model_validate(db.execute(stmt).mappings().one())


def trends(db: Session, query: UsageFilters) -> list[DailyUsage]:
    """仅返回有调用的 UTC 日期。"""
    timestamp = Usage.created_at
    if db.get_bind().dialect.name == "postgresql":
        day = func.date(func.timezone("UTC", timestamp))
    else:
        day = func.date(timestamp)
    stmt = (
        select(day.label("day"), *_metrics)
        .where(*_filters(query)).group_by(day).order_by(day)
    )
    return [DailyUsage.model_validate(row) for row in db.execute(stmt).mappings()]


def models(db: Session, query: UsageFilters) -> list[ModelSummary]:
    """按模型名归并不同来源的调用。"""
    stmt = (
        select(Usage.model, *_metrics).where(*_filters(query))
        .group_by(Usage.model).order_by(_calls.desc(), Usage.model)
    )
    return [ModelSummary.model_validate(row) for row in db.execute(stmt).mappings()]


def users(db: Session, query: UsageFilters) -> list[UserSummary]:
    """左连接账号，保留无用户归属的记录。"""
    stmt = (
        select(*_user, *_metrics).select_from(Usage)
        .outerjoin(User, User.id == Usage.user_id).where(*_filters(query))
        .group_by(*_user).order_by(_calls.desc(), Usage.user_id)
    )
    return [UserSummary.model_validate(row) for row in db.execute(stmt).mappings()]


def records(db: Session, query: UsagePage) -> UsageRecords:
    """仅投影可展示字段，个人来源屏蔽所有金额。"""
    filters = _filters(query)
    total = db.scalar(select(func.count()).select_from(Usage).where(*filters))
    stmt = (
        select(
            Usage.id, Usage.created_at, *_user, Usage.source, Usage.model, Usage.scene,
            Usage.success, Usage.input_tokens, Usage.output_tokens, Usage.cached_tokens,
            Usage.total_tokens, _cost,
            case((_billable, Usage.input_price)).label("input_price"),
            case((_billable, Usage.output_price)).label("output_price"),
            case((_billable, Usage.cached_price)).label("cached_price"),
        )
        .select_from(Usage).outerjoin(User, User.id == Usage.user_id)
        .where(*filters).order_by(Usage.created_at.desc(), Usage.id.desc())
        .offset(query.offset).limit(query.limit)
    )
    items = [UsageRecord.model_validate(row) for row in db.execute(stmt).mappings()]
    return UsageRecords(total=total or 0, items=items)


def prices(db: Session) -> list[PriceRead]:
    """按模型名称列出已配置的价格。"""
    rows = db.scalars(select(ModelPrice).order_by(ModelPrice.model))
    return [PriceRead.model_validate(row) for row in rows]


def save_price(db: Session, body: PriceWrite) -> PriceRead:
    """按模型主键原子写入当前单价，不修改历史快照。"""
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    values = body.model_dump(exclude={"model"})
    values["updated_at"] = datetime.now(timezone.utc)
    stmt = insert(ModelPrice).values(model=body.model, **values)
    stmt = stmt.on_conflict_do_update(index_elements=[ModelPrice.model], set_=values)
    row = db.scalars(stmt.returning(ModelPrice), execution_options={"populate_existing": True}).one()
    result = PriceRead.model_validate(row)
    db.commit()
    return result
