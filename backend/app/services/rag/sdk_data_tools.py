"""Typed SDK tools for account-scoped data queries and immutable write previews."""

from typing import Literal

from agents import function_tool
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
                       "avg:difficulty_score", "max:difficulty_score", "min:difficulty_score"]


@function_tool(failure_error_function=None)
async def query_data(queries: list[DataQuery]) -> dict:
    """查询本人收藏、自出题、试卷、空间，或教师所辖空间的学生作答。可合并至多三项统计。"""
    if not 1 <= len(queries) <= 3:
        raise AppError("DATA_QUERY", "每次可查询一至三类数据", 400)
    parts = [{"entity": q.entity, "aggregate": q.aggregate, **q.selection.criteria(q.entity)}
             for q in queries]
    return parts[0] if len(parts) == 1 else {"entities": parts}


@function_tool(failure_error_function=None)
async def preview_data_change(
    operation: Literal["remove_favorite", "remove_record", "delete_paper", "rename_paper"],
    selection: Selection, new_name: str | None,
) -> dict:
    """按用户明确的写入意图预览取消收藏、移出记录、整卷删除或试卷改名，等待人工审批。"""
    entity = "favorites" if operation == "remove_favorite" else "papers"
    return {**selection.criteria(entity), "entity": entity,
            "action": "update" if operation == "rename_paper" else "delete",
            "mode": "paper" if operation == "delete_paper" else "record", "set_name": new_name}
