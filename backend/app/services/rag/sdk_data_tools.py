"""Typed SDK tools for account-scoped data queries and immutable write previews."""

from typing import Literal

from pydantic import BaseModel, Field

from app.errors import AppError

Entity = Literal["favorites", "questions", "papers", "spaces", "attempts"]
_ALLOWED_FIELDS = {
    "favorites": {"type", "difficulty", "difficulty_score", "knowledge_point", "group"},
    "questions": {"type", "difficulty", "difficulty_score", "knowledge_point"},
    "papers": {"name", "status"}, "spaces": {"name"},
    "attempts": {"paper", "student", "status", "score"},
}


class DataFilter(BaseModel):
    """A comparison against a field supported by the selected entity."""

    field: str
    op: Literal["eq", "like", "gt", "lt", "ge", "le"]
    value: str | float


class Selection(BaseModel):
    """Filters, optional ordering and maximum detail or preview size."""

    filters: list[DataFilter] = Field(default_factory=list, max_length=16)
    order_by: str = "none"
    limit: int = Field(default=50, ge=1, le=200)

    def criteria(self, entity: Entity) -> dict:
        """Reject unrecognised fields before a preview can broaden its scope."""
        if any(item.field not in _ALLOWED_FIELDS[entity] for item in self.filters):
            raise AppError("DATA_FILTER", "该类数据不支持指定的筛选字段", 400)
        return self.model_dump()


class DataQuery(BaseModel):
    """Read one entity; numeric aggregates cover all matching rows."""

    entity: Entity
    selection: Selection
    aggregate: Literal["none", "count", "avg:score", "max:score", "min:score",
                       "avg:difficulty_score", "max:difficulty_score", "min:difficulty_score"] = "none"
    include_details: bool | None = Field(
        default=None, description="聚合默认只返回统计，普通查询默认列明细。用户明确要兼看明细时传 true。",
    )


Operation = Literal["remove_favorite", "remove_record", "delete_paper", "rename_paper"]


class ResultTarget(BaseModel):
    """A displayed row and the name change requested for that individual row."""

    position: int = Field(ge=1, le=1000)
    expected_name: str | None = Field(default=None, max_length=128)
    new_name: str | None = Field(default=None, max_length=128)
