"""按组卷记录、学习空间和历史入口读取试卷及统计。"""
import json
from datetime import datetime, timezone

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import (
    AttemptAnswer,
    Paper,
    PaperAttempt,
    PaperPublication,
    SpaceMember,
    StudySpace,
    User,
)
from app.services.paper_reminders import latest_urge_times
from app.services.paper_snapshots import (
    ordered_snapshots,
    paper_question_payload,
    visible_snapshots,
)
from app.services.paper_state import get_publication, publications


def _aware(dt: datetime) -> datetime:
    """SQLite 读回的 datetime 为 naive（实际是 UTC），统一补成 aware 便于比较。"""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _submitted_count(db: Session, paper_id: str, space_id: str | None = None) -> int:
    q = db.query(PaperAttempt.student_id).filter(
        PaperAttempt.paper_id == paper_id,
        PaperAttempt.status == "submitted",
    )
    if space_id:
        q = q.filter(PaperAttempt.space_id == space_id)
    return q.distinct().count()


def _student_counts(db: Session, space_ids: list[str]) -> dict[str, int]:
    if not space_ids:
        return {}
    return {
        space_id: count
        for space_id, count in (
            db.query(SpaceMember.space_id, func.count(SpaceMember.id))
            .filter(
                SpaceMember.space_id.in_(space_ids),
                SpaceMember.status == "active",
                SpaceMember.role == "member",
            )
            .group_by(SpaceMember.space_id)
        )
    }


def _exam_window(paper: Paper) -> dict[str, datetime | None] | None:
    if paper.exam_start is None and paper.exam_end is None:
        return None
    return {
        "start": _aware(paper.exam_start) if paper.exam_start is not None else None,
        "end": _aware(paper.exam_end) if paper.exam_end is not None else None,
    }


def _latest_attempt(
    db: Session,
    paper: Paper,
    student_id: str,
    space_id: str | None = None,
    *,
    submitted_only: bool = False,
) -> PaperAttempt | None:
    q = db.query(PaperAttempt).filter(
        PaperAttempt.paper_id == paper.id,
        PaperAttempt.student_id == student_id,
    )
    if space_id:
        q = q.filter(PaperAttempt.space_id == space_id)
    if submitted_only or paper.closed or paper.deleted:
        q = q.filter(PaperAttempt.status == "submitted")
    return q.order_by(PaperAttempt.started_at.desc()).first()


def paper_payload(
    db: Session,
    paper: Paper,
    viewer: User,
    include_questions: bool = True,
    space_id: str | None = None,
    include_history: bool = False,
) -> dict:
    """生成试卷详情，保留当前入口的作答状态和答案可见性。"""
    pubs = publications(db, paper.id)
    spaces = [
        {
            "space_id": space.id,
            "name": space.name,
            "stopped": bool(pub.stopped),
            "published_at": pub.published_at,
        }
        for pub, space in pubs
    ]
    latest = _latest_attempt(
        db, paper, viewer.id, space_id,
        submitted_only=any(pub.space_id == space_id and pub.stopped for pub, _space in pubs),
    ) if viewer.role == "student" else None
    submitted = bool(latest and latest.status == "submitted")
    active_space_ids = [space.id for _, space in pubs if space.status == "active"]

    data = {
        "id": paper.id,
        "name": paper.name,
        "owner_id": paper.owner_id,
        "created_at": paper.created_at,
        "updated_at": paper.updated_at,
        "question_count": paper.question_count,
        "total_score": paper.total_score,
        "status": paper.status,
        "closed": bool(paper.closed),
        "deleted": bool(paper.deleted),
        "saved_to_records": bool(paper.saved_to_records),
        "allow_review": bool(paper.allow_review),
        "allow_retake": bool(paper.allow_retake),
        "exam_window": _exam_window(paper),
        "spaces": spaces,
        "submitted_count": _submitted_count(db, paper.id, space_id),
        "student_count": sum(_student_counts(db, active_space_ids).values()),
        "answered": submitted,
        "modules_order": json.loads(paper.modules_order_json) if paper.modules_order_json else [],
    }
    if include_questions:
        rows = visible_snapshots(db, paper.id, include_history=include_history)
        # 他人试卷仅在交卷且允许复盘时下发答案，个人练习拥有者保留查看权限
        include_answer = viewer.id == paper.owner_id or (submitted and bool(paper.allow_review))
        data["questions"] = [
            {**paper_question_payload(row, include_answer),
             "no": row.order_no if include_history else index}
            for index, row in enumerate(rows, 1)
        ]
    return data


def list_papers(
    db: Session,
    user: User,
    include_drafts: bool = True,
    saved_only: bool = False,
    space_id: str | None = None,
    include_history: bool = False,
) -> list[dict]:
    """组卷记录严格按账号隔离：只返回当前用户自己创建的试卷。

    学生作答老师发布的试卷通过学习空间（space_papers）与作答接口进入，
    不混入学生的组卷记录列表。
    """
    query = db.query(Paper).filter(Paper.owner_id == user.id)
    if include_history:
        submitted = db.query(PaperAttempt.id).filter(
            PaperAttempt.paper_id == Paper.id, PaperAttempt.status == "submitted",
        )
        query = query.filter(or_(Paper.deleted.is_(False), submitted.exists()))
    else:
        query = query.filter(Paper.deleted.is_(False))
    if not include_drafts:
        query = query.filter(Paper.status == "published")
    if saved_only:
        saved = Paper.saved_to_records.is_(True)
        query = query.filter(or_(saved, Paper.deleted.is_(True)) if include_history else saved)
    if space_id:
        publication = db.query(PaperPublication.id).filter(
            PaperPublication.paper_id == Paper.id, PaperPublication.space_id == space_id,
        )
        query = query.filter(publication.exists())
    return [
        paper_payload(db, paper, user, include_questions=False, space_id=space_id)
        for paper in query.order_by(Paper.created_at.desc())
    ]


def space_papers(db: Session, space: StudySpace, viewer: User) -> list[dict]:
    """列出空间内发布，并按查看者的已交卷记录决定归档可见性。"""
    history = db.query(PaperAttempt.id).filter(
        PaperAttempt.paper_id == Paper.id,
        PaperAttempt.space_id == space.id,
        PaperAttempt.status == "submitted",
    )
    if viewer.role == "student":
        history = history.filter(PaperAttempt.student_id == viewer.id)
    rows = (
        db.query(PaperPublication, Paper)
        .join(Paper, Paper.id == PaperPublication.paper_id)
        .filter(
            PaperPublication.space_id == space.id,
            Paper.status == "published",
            or_(Paper.deleted.is_(False), history.exists()),
        )
        .order_by(PaperPublication.published_at.desc())
        .all()
    )
    if not rows:
        return []
    urge_map = latest_urge_times(db, space.id, [paper.id for _, paper in rows])
    student_count = _student_counts(db, [space.id]).get(space.id, 0)
    out = []
    for pub, paper in rows:
        latest = _latest_attempt(
            db, paper, viewer.id, space.id, submitted_only=pub.stopped,
        ) if viewer.role == "student" else None
        out.append(
            {
                "id": paper.id,
                "name": paper.name,
                "created_at": paper.created_at,
                "question_count": paper.question_count,
                "total_score": paper.total_score,
                "status": paper.status,
                "closed": bool(paper.closed),
                "deleted": bool(paper.deleted),
                "allow_review": bool(paper.allow_review),
                "allow_retake": bool(paper.allow_retake),
                "exam_window": _exam_window(paper),
                "stopped": bool(pub.stopped),
                "submitted_count": _submitted_count(db, paper.id, space.id),
                "student_count": student_count,
                "answered": bool(latest and latest.status == "submitted"),
                "last_urge_at": urge_map.get(paper.id),
            }
        )
    return out


def statistics(db: Session, paper: Paper, space_id: str) -> dict:
    """按空间汇总已交作答，逐题保留历史快照分母。"""
    space = db.get(StudySpace, space_id)
    if space is None or space.status != "active":
        raise AppError("SPACE_NOT_FOUND", "学习空间不存在或已解散", status_code=404)
    get_publication(db, paper.id, space_id)

    attempts = (
        db.query(PaperAttempt)
        .filter(
            PaperAttempt.paper_id == paper.id,
            PaperAttempt.space_id == space_id,
            PaperAttempt.status == "submitted",
        )
        .all()
    )
    submitted_students = {a.student_id for a in attempts}
    student_count = _student_counts(db, [space_id]).get(space_id, 0)

    questions = ordered_snapshots(db, paper.id)
    attempt_ids = [a.id for a in attempts]
    answer_rows = (
        db.query(AttemptAnswer)
        .filter(AttemptAnswer.attempt_id.in_(attempt_ids))
        .all()
        if attempt_ids
        else []
    )
    answers_by_pq: dict[str, list[AttemptAnswer]] = {}
    for a in answer_rows:
        answers_by_pq.setdefault(a.paper_question_id, []).append(a)

    # 旧作答缺失快照时包含全卷，显式空快照仍不包含任何题目。
    explicit_snapshots = [
        json.loads(attempt.question_ids_json) for attempt in attempts if attempt.question_ids_json
    ]
    legacy_attempt_count = len(attempts) - len(explicit_snapshots)

    result_questions = []
    for pq in questions:
        rows = answers_by_pq.get(pq.id, [])
        total = legacy_attempt_count + sum(pq.id in snapshot for snapshot in explicit_snapshots)
        if pq.removed and total == 0:
            continue
        average = round(sum(r.score for r in rows) / total, 2) if total else 0.0
        correct = sum(1 for r in rows if r.is_correct)
        item = {
            "paper_question_id": pq.id,
            "no": pq.order_no,
            "type": pq.type,
            "average_score": average,
            "correct_rate": round(correct / total, 2) if total else 0.0,
        }
        if pq.type in ("single", "multiple", "judge"):
            labels = [o["label"] for o in (json.loads(pq.options_json) if pq.options_json else [])]
            counts = {label: 0 for label in labels}
            for r in rows:
                picked = json.loads(r.choices_json) if r.choices_json else []
                for label in picked:
                    if label in counts:
                        counts[label] += 1
            item["option_counts"] = [{"label": label, "count": counts[label]} for label in labels]
        result_questions.append(item)

    return {
        "paper_id": paper.id,
        "space_id": space_id,
        "student_count": student_count,
        "submitted_count": len(submitted_students),
        "questions": result_questions,
    }
