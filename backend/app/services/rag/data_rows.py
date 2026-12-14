"""Account-scoped entity projections shared by queries and legacy previews."""
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Favorite, FavoriteGroup, Paper, PaperAttempt, Question, SpaceMember
from app.models import StudySpace, User
from app.models.base import as_utc
from app.schemas.question import Difficulty, normalize_difficulty
from app.services.generation import personal_question_access


def target_version(row: Favorite | Paper) -> str:
    """Opaque write precondition for an existing favorite or paper."""
    if isinstance(row, Paper):
        return as_utc(row.updated_at).isoformat()
    fields = [row.id, row.user_id, row.group_id, row.question_id, as_utc(row.created_at).isoformat()]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


TYPE_LABELS = {"single": "单选", "multiple": "多选", "judge": "判断",
               "blank": "填空", "compute": "计算", "proof": "证明", "essay": "简答"}

_STATUS_LABELS = {
    "papers": {"draft": "草稿", "published": "已发布"},
    "attempts": {"answering": "作答中", "grading": "批改中", "submitted": "已交卷"},
}
_COMPARISONS = {"eq": "=", "lt": "<", "le": "≤", "gt": ">", "ge": "≥"}


def filter_label(entity: str, condition: dict) -> str | None:
    """Describe only domain enums and numeric comparisons; other filters need an opaque group."""
    field, value = condition["field"], condition["value"]
    op = condition.get("op") or "eq"
    numeric_field = {"attempts": "score", "favorites": "difficulty_score",
                     "questions": "difficulty_score"}.get(entity)
    if field == numeric_field and op in _COMPARISONS:
        number = _numeric_score(value)
        if number is not None:
            label = "得分" if field == "score" else "难度分"
            text = str(number)
            if "." in text and "E" not in text:
                text = text.rstrip("0").rstrip(".")
            return f"{label}{_COMPARISONS[op]}{text}"
    if not isinstance(value, str) or op not in ("eq", "like"):
        return None
    if field == "status":
        label = _STATUS_LABELS.get(entity, {}).get(value.lower())
    elif field == "type" and entity in ("questions", "favorites"):
        label = TYPE_LABELS.get(value.lower())
    elif field == "difficulty" and entity in ("questions", "favorites"):
        level = normalize_difficulty(value)
        label = f"{level}难度" if level in {d.value for d in Difficulty} else None
    else:
        return None
    return f"包含{label}" if label and op == "like" else label


def _stem_summary(stem: str, limit: int = 40) -> str:
    """题干摘要：完整公式替换为占位符，避免截断撕裂 LaTeX 定界符导致渲染错乱。"""
    text = re.sub(r"\$\$[\s\S]+?\$\$", "〔公式〕", stem)
    text = re.sub(r"\$[^$\n]+?\$", "〔公式〕", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def _match(value, op: str, expected) -> bool:
    """内存过滤：个人账号数据量小，取行后过滤，天然防注入。"""
    if value is None:
        return False
    if op == "eq":
        return str(value).lower() == str(expected).lower()
    if op == "like":
        return str(expected).lower() in str(value).lower()
    try:
        a, b = float(value), float(expected)
    except (TypeError, ValueError):
        return False
    return {"gt": a > b, "lt": a < b, "ge": a >= b, "le": a <= b}.get(op, False)


def _numeric_score(value: object) -> Decimal | None:
    """Compare stored scores and filter values at their decimal precision."""
    try:
        score = Decimal(str(value))
    except InvalidOperation:
        return None
    return score if score.is_finite() else None


def row_limit(dsl: dict) -> int:
    """Legacy query and preview item cap."""
    return min(max(int(dsl.get("limit") or 50), 1), 200)


def collect_rows(
    db: Session, user: User, entity: str, dsl: dict, *, apply_limit: bool = True,
    record_ids: list[str] | None = None,
) -> list[dict]:
    """取完整所属集合后过滤、排序；聚合保留全集，明细与写预览才限量。"""
    raw_filters = dsl.get("filters")
    if raw_filters is not None and not isinstance(raw_filters, list):
        raise AppError("DATA_FILTER", "无效筛选条件", 400)
    filters = raw_filters or []
    rows: list[dict] = []
    field_map: dict[str, str] = {}

    if entity == "favorites":
        q = (db.query(Favorite, Question, FavoriteGroup)
             .join(Question, Favorite.question_id == Question.id)
             .join(FavoriteGroup, Favorite.group_id == FavoriteGroup.id)
             .filter(Favorite.user_id == user.id, FavoriteGroup.user_id == user.id,
                     personal_question_access(user.id))
             .order_by(Favorite.created_at.desc(), Favorite.id).populate_existing())
        if record_ids is not None:
            q = q.filter(Favorite.id.in_(record_ids))
        for fav, question, group in q:
            difficulty = normalize_difficulty(question.difficulty)
            rows.append({
                "id": fav.id, "version": target_version(fav), "expected_name": question.stem,
                "question_version": as_utc(question.updated_at).isoformat(),
                "sort": question.difficulty_score,
                "raw": {"type": question.type, "difficulty": difficulty,
                        "knowledge_point": question.knowledge_point or "", "group": group.name,
                        "difficulty_score": question.difficulty_score},
                "cells": {"题目": _stem_summary(question.stem), "题型": TYPE_LABELS.get(question.type, question.type),
                          "难度": difficulty, "知识点": question.knowledge_point or "—",
                          "分组": group.name},
            })
        field_map = {"type": "type", "difficulty": "difficulty",
                     "knowledge_point": "knowledge_point", "group": "group",
                     "difficulty_score": "difficulty_score"}
    elif entity == "questions":
        q = (db.query(Question).filter(Question.created_by == user.id)
             .order_by(Question.created_at.desc(), Question.id).populate_existing())
        if record_ids is not None:
            q = q.filter(Question.id.in_(record_ids))
        for question in q:
            difficulty = normalize_difficulty(question.difficulty)
            rows.append({
                "id": question.id, "version": question.updated_at.isoformat(),
                "sort": question.difficulty_score,
                "raw": {"type": question.type, "difficulty": difficulty,
                        "knowledge_point": question.knowledge_point or "",
                        "difficulty_score": question.difficulty_score},
                "cells": {"题目": _stem_summary(question.stem), "题型": TYPE_LABELS.get(question.type, question.type),
                          "难度": difficulty, "难度分": round(question.difficulty_score, 2),
                          "知识点": question.knowledge_point or "—"},
            })
        field_map = {"type": "type", "difficulty": "difficulty", "knowledge_point": "knowledge_point",
                     "difficulty_score": "difficulty_score"}
    elif entity == "papers":
        q = (db.query(Paper).filter(Paper.owner_id == user.id, Paper.deleted.is_(False))
             .order_by(Paper.created_at.desc(), Paper.id).populate_existing())
        if record_ids is not None:
            q = q.filter(Paper.id.in_(record_ids))
        for paper in q:
            rows.append({
                "id": paper.id, "version": target_version(paper),
                "sort": paper.created_at,
                "raw": {"name": paper.name, "status": paper.status},
                "cells": {"试卷": paper.name, "状态": "已发布" if paper.status == "published" else "草稿",
                          "题数": paper.question_count, "总分": paper.total_score},
            })
        field_map = {"name": "name", "status": "status"}
    elif entity == "spaces":
        spaces = db.query(StudySpace).filter(StudySpace.status == "active")
        if user.role == "teacher":
            spaces = spaces.filter(StudySpace.creator_id == user.id)
        else:
            spaces = spaces.join(SpaceMember, SpaceMember.space_id == StudySpace.id).filter(
                SpaceMember.user_id == user.id, SpaceMember.status == "active",
            )
        if record_ids is not None:
            spaces = spaces.filter(StudySpace.id.in_(record_ids))
        for space in spaces.order_by(StudySpace.created_at.desc(), StudySpace.id).populate_existing():
            rows.append({
                "id": space.id, "version": space.updated_at.isoformat(),
                "sort": space.created_at,
                "raw": {"name": space.name},
                "cells": {"空间": space.name, "容量": space.capacity,
                          "状态": "正常" if space.status == "active" else space.status},
            })
        field_map = {"name": "name"}
    elif entity == "attempts":
        if user.role != "teacher":
            raise AppError("DATA_PERMISSION", "学生做题情况只有教师账号可以查看", status_code=403)
        q = (db.query(PaperAttempt, Paper, User)
             .join(Paper, PaperAttempt.paper_id == Paper.id)
             .join(User, PaperAttempt.student_id == User.id)
             .join(StudySpace, PaperAttempt.space_id == StudySpace.id)
             .filter(StudySpace.creator_id == user.id, StudySpace.status == "active",
                     Paper.deleted.is_(False))
             .order_by(PaperAttempt.started_at.desc(), PaperAttempt.id).populate_existing())
        if record_ids is not None:
            q = q.filter(PaperAttempt.id.in_(record_ids))
        for attempt, paper, student in q:
            rows.append({
                "id": attempt.id, "version": attempt.updated_at.isoformat(),
                "sort": attempt.score if attempt.score is not None else -1,
                "raw": {"paper": paper.name, "student": student.display_name,
                        "status": attempt.status, "score": attempt.score},
                "cells": {"学生": student.display_name, "试卷": paper.name,
                          "状态": _STATUS_LABELS["attempts"].get(attempt.status, "未知状态"),
                          "得分": attempt.score if attempt.score is not None else "—",
                          "总分": attempt.total_score},
            })
        field_map = {"paper": "paper", "student": "student", "status": "status", "score": "score"}
    else:
        raise AppError("DATA_ENTITY", "暂不支持查询这类数据", status_code=400)

    for f in filters:
        if not isinstance(f, dict):
            raise AppError("DATA_FILTER", "无效筛选条件", 400)
        raw_key = field_map.get(str(f.get("field")))
        if not raw_key:
            raise AppError("DATA_FILTER", "该类数据不支持指定的筛选字段", 400)
        op = str(f.get("op") or "eq")
        if op not in ("eq", "like", "gt", "lt", "ge", "le") or "value" not in f:
            raise AppError("DATA_FILTER", "无效比较条件", 400)
        expected = f["value"]
        if raw_key == "difficulty" and isinstance(expected, str):
            expected = normalize_difficulty(expected)
        if raw_key in {"score", "difficulty_score"} and op == "eq":
            score = _numeric_score(expected)
            if score is None:
                rows = []
            else:
                rows = [row for row in rows if _numeric_score(row["raw"][raw_key]) == score]
        else:
            rows = [r for r in rows if _match(r["raw"].get(raw_key), op, expected)]

    order_by = str(dsl.get("order_by") or "none")
    if order_by != "none":
        descending = order_by.startswith("-")
        field = order_by[1:] if descending else order_by
        key = field_map.get(field)
        if key is None:
            raise AppError("DATA_ORDER", "该类数据不支持指定的排序字段", status_code=400)
        rows.sort(key=lambda row: _num_or_str(row["raw"].get(key)), reverse=descending)
    return rows[:row_limit(dsl)] if apply_limit else rows


def _num_or_str(value: object) -> tuple[bool, int | float | Decimal | str]:
    return value is not None, value if isinstance(value, (int, float, Decimal)) else str(value or "")
