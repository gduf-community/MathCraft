"""试卷催交、学生通知与已读状态。"""
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Paper, PaperUrge, SpaceMember, StudySpace, UrgeReadState, User
from app.models.base import new_id, utcnow
from app.services.paper_state import get_publication, lock_paper

URGE_COOLDOWN = timedelta(hours=24)


def _aware(dt: datetime) -> datetime:
    """SQLite 读回的 datetime 为 naive（实际是 UTC），统一补成 aware 便于比较。"""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def latest_urge_times(db: Session, space_id: str, paper_ids: list[str]) -> dict[str, datetime]:
    """读取空间列表中各试卷的最近催交时间。"""
    if not paper_ids:
        return {}
    return {
        paper_id: last
        for paper_id, last in (
            db.query(PaperUrge.paper_id, func.max(PaperUrge.created_at))
            .filter(PaperUrge.space_id == space_id, PaperUrge.paper_id.in_(paper_ids))
            .group_by(PaperUrge.paper_id)
        )
    }


def urge_paper(db: Session, paper: Paper, space: StudySpace, teacher: User) -> dict:
    """统一写门禁内检查可作答状态及同一发布的 24 小时催交冷却。"""
    paper = lock_paper(db, paper.id)
    pub = get_publication(db, paper.id, space.id)
    db.refresh(pub)
    if paper.closed:
        raise AppError("PAPER_CLOSED", "该试卷已关闭，不能催交", status_code=403)
    if pub.stopped:
        raise AppError("PAPER_STOPPED", "本空间已停止作答，不能催交", status_code=403)
    last = (
        db.query(PaperUrge)
        .filter(PaperUrge.paper_id == paper.id, PaperUrge.space_id == space.id)
        .order_by(PaperUrge.created_at.desc())
        .first()
    )
    now = utcnow()
    if last is not None and now - _aware(last.created_at) < URGE_COOLDOWN:
        remaining = URGE_COOLDOWN - (now - _aware(last.created_at))
        hours = int(remaining.total_seconds() // 3600) + 1
        raise AppError(
            "URGE_COOLDOWN",
            f"已催交过，请等待约 {hours} 小时后再次催交",
            status_code=409,
        )
    db.add(PaperUrge(
        id=new_id("urge"), paper_id=paper.id, space_id=space.id, teacher_id=teacher.id,
    ))
    db.commit()
    return {"ok": True}


def urge_feed(db: Session, student: User) -> dict:
    """学生的催交通知列表（最早在前）与未读角标数。"""
    rows = (
        db.query(PaperUrge, Paper, StudySpace, User)
        .join(Paper, Paper.id == PaperUrge.paper_id)
        .join(StudySpace, StudySpace.id == PaperUrge.space_id)
        .join(User, User.id == PaperUrge.teacher_id)
        .join(
            SpaceMember,
            (SpaceMember.space_id == PaperUrge.space_id)
            & (SpaceMember.user_id == student.id)
            & (SpaceMember.status == "active"),
        )
        .filter(
            StudySpace.status == "active", Paper.status == "published", Paper.deleted.is_(False),
        )
        .order_by(PaperUrge.created_at.asc())
        .all()
    )
    state = db.get(UrgeReadState, student.id)
    cleared = _aware(state.cleared_at) if state and state.cleared_at else None
    read_ids = _read_ids(state)
    items = []
    unread = 0
    for urge, paper, space, teacher in rows:
        created = _aware(urge.created_at)
        if (cleared is None or created > cleared) and urge.id not in read_ids:
            unread += 1
        items.append(
            {
                "id": urge.id,
                "paper_id": paper.id,
                "paper_name": paper.name,
                "space_id": space.id,
                "space_name": space.name,
                "teacher_name": teacher.display_name,
                "created_at": created,
                "exam_end": _aware(paper.exam_end) if paper.exam_end is not None else None,
            }
        )
    return {"unread_count": unread, "items": items}


def _read_ids(state: UrgeReadState | None) -> set[str]:
    if state is None or not state.read_ids:
        return set()
    try:
        return set(json.loads(state.read_ids))
    except (ValueError, TypeError):
        return set()


def mark_urge_read(db: Session, student: User, urge_id: str) -> None:
    """单条催交标记已读：从角标中消除该条。"""
    state = db.get(UrgeReadState, student.id)
    if state is None:
        # cleared_at 用纪元起点，保证不把历史催交整体判为已读，仅 read_ids 生效
        state = UrgeReadState(
            user_id=student.id, cleared_at=datetime(1970, 1, 1, tzinfo=timezone.utc),
        )
        db.add(state)
    ids = _read_ids(state)
    ids.add(urge_id)
    state.read_ids = json.dumps(sorted(ids))
    db.commit()


def remove_urge(db: Session, user: User, urge_id: str) -> None:
    """删除单条催交记录：创建教师或该空间在读学生可删。"""
    urge = db.get(PaperUrge, urge_id)
    if urge is None:
        raise AppError("NOT_FOUND", "通知不存在或已被删除", status_code=404)
    allowed = urge.teacher_id == user.id
    if not allowed and user.role == "student":
        allowed = (
            db.query(SpaceMember.id)
            .filter(
                SpaceMember.space_id == urge.space_id,
                SpaceMember.user_id == user.id,
                SpaceMember.status == "active",
            )
            .first()
            is not None
        )
    if not allowed:
        raise AppError("FORBIDDEN", "无权删除该通知", status_code=403)
    db.delete(urge)
    db.commit()


def clear_urge_badge(db: Session, student: User) -> None:
    """清除催交红点：之后的催交才计入角标。"""
    state = db.get(UrgeReadState, student.id)
    if state is None:
        state = UrgeReadState(user_id=student.id)
        db.add(state)
    state.cleared_at = utcnow()
    state.read_ids = None
    db.commit()
