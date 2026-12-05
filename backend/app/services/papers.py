"""组卷事务与试卷服务的调用入口。"""
import json
from datetime import datetime

from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Paper, PaperAttempt, PaperPublication, User
from app.models.base import new_id, utcnow
from app.schemas.paper import PaperCreateBody, PaperPublishBody, PaperUpdateBody
from app.services.paper_queries import (
    list_papers as list_papers,
    paper_payload as paper_payload,
    space_papers as space_papers,
    statistics as statistics,
)
from app.services.paper_reminders import (
    clear_urge_badge as clear_urge_badge,
    mark_urge_read as mark_urge_read,
    remove_urge as remove_urge,
    urge_feed as urge_feed,
    urge_paper as urge_paper,
)
from app.services.paper_snapshots import (
    get_questions_for_owner,
    remove_question_snapshots,
    replace_question_snapshots,
    snapshot_rows,
    update_question_summary,
)
from app.services.paper_state import (
    add_publications,
    get_publication as get_publication,
    lock_paper,
    publications,
    remove_stopped_publication,
    set_publication_stopped as set_publication_stopped,
    sync_publications,
    validate_space_ids,
)


def validate_exam_window(start: datetime | None, end: datetime | None) -> None:
    """仅接受完整时间窗或同时省略起止时间。"""
    if (start is None) != (end is None):
        raise AppError("BAD_REQUEST", "请同时设置开始与结束时间，或都不设置", status_code=400)
    if start and end and end <= start:
        raise AppError("BAD_REQUEST", "结束时间必须晚于开始时间", status_code=400)


def create_paper(db: Session, user: User, body: PaperCreateBody) -> Paper:
    """保存卷内快照，并按请求创建发布记录。"""
    questions = get_questions_for_owner(db, user.id, body.questions)
    validate_exam_window(body.exam_start, body.exam_end)

    is_published = bool(body.is_published) and user.role == "teacher"
    space_ids = body.space_ids if is_published else []
    if user.role == "student":
        # 学生只能保存个人练习卷，不发布、不设置做题时间
        is_published = False
        space_ids = []
        body.exam_start = None
        body.exam_end = None
    if is_published and not space_ids:
        raise AppError("BAD_REQUEST", "发布时必须至少选择一个学习空间", status_code=400)
    spaces = validate_space_ids(db, user, space_ids)

    paper = Paper(
        id=new_id("paper"),
        name=body.name.strip(),
        owner_id=user.id,
        status="published" if is_published else "draft",
        saved_to_records=bool(body.save_to_records) if user.role == "teacher" else True,
        allow_review=bool(body.allow_review),
        allow_retake=bool(body.allow_retake),
        exam_start=body.exam_start,
        exam_end=body.exam_end,
        published_at=utcnow() if is_published else None,
    )
    update_question_summary(paper, questions, body.modules_order or None)
    db.add(paper)
    db.flush()
    db.add_all(snapshot_rows(paper.id, questions))
    add_publications(db, paper, (space.id for space in spaces))
    db.commit()
    db.refresh(paper)
    return paper


def update_paper(db: Session, paper: Paper, user: User, body: PaperUpdateBody) -> Paper:
    """在同一试卷事务中更新设置、题目及发布。"""
    paper = lock_paper(db, paper.id)
    if body.name is not None:
        paper.name = body.name.strip()

    if body.questions is not None:
        replace_question_snapshots(db, paper, user.id, body.questions, body.modules_order)
    elif body.modules_order is not None:
        paper.modules_order_json = json.dumps(
            [m.model_dump() for m in body.modules_order], ensure_ascii=False,
        )

    fields = body.model_fields_set
    if body.allow_review is not None:
        paper.allow_review = body.allow_review
    if body.allow_retake is not None:
        paper.allow_retake = body.allow_retake
    if user.role == "student":
        paper.exam_start = None
        paper.exam_end = None
    elif "exam_start" in fields or "exam_end" in fields:
        validate_exam_window(body.exam_start, body.exam_end)
        paper.exam_start = body.exam_start
        paper.exam_end = body.exam_end

    if body.space_ids is not None:
        if user.role != "teacher":
            raise AppError("FORBIDDEN", "学生不能发布到学习空间", status_code=403)
        sync_publications(db, paper, user, body.space_ids)
        paper.status = "published" if body.space_ids else "draft"
        if paper.status == "published":
            paper.published_at = paper.published_at or utcnow()

    if body.is_published is not None:
        if user.role != "teacher":
            raise AppError("FORBIDDEN", "学生不能发布试卷", status_code=403)
        if body.is_published:
            current = [pub.space_id for pub, _s in publications(db, paper.id)]
            if not current:
                raise AppError("BAD_REQUEST", "发布时必须至少选择一个学习空间", status_code=400)
            paper.status = "published"
            paper.published_at = paper.published_at or utcnow()
        else:
            sync_publications(db, paper, user, [])
            paper.status = "draft"

    db.commit()
    db.refresh(paper)
    return paper


def publish_paper(db: Session, paper: Paper, user: User, body: PaperPublishBody) -> Paper:
    """向尚未发布的目标空间追加发布。"""
    paper = lock_paper(db, paper.id)
    if user.role != "teacher":
        raise AppError("FORBIDDEN", "只有教师可以发布试卷", status_code=403)
    validate_exam_window(body.exam_start, body.exam_end)
    spaces = validate_space_ids(db, user, body.space_ids)
    existing = {pub.space_id for pub, _s in publications(db, paper.id)}
    dup = [s.id for s in spaces if s.id in existing]
    if dup:
        raise AppError("ALREADY_PUBLISHED", "该试卷已发布到所选空间", status_code=409)
    add_publications(db, paper, (space.id for space in spaces))
    if body.exam_start is not None:
        paper.exam_start = body.exam_start
        paper.exam_end = body.exam_end
    paper.status = "published"
    paper.published_at = paper.published_at or utcnow()
    db.commit()
    db.refresh(paper)
    return paper


def set_closed(db: Session, paper: Paper, closed: bool) -> Paper:
    """关闭只阻止新作答及交卷；历史复盘继续可用。"""
    paper = lock_paper(db, paper.id)
    paper.closed = closed
    db.commit()
    return paper


def delete_paper(
    db: Session, paper: Paper, mode: str = "record", *, commit: bool = True,
) -> None:
    """移除记录或关闭后的试卷，保留发布、题目、答案及历史统计。"""
    paper = lock_paper(db, paper.id)
    has_pub = db.query(PaperPublication.id).filter_by(paper_id=paper.id).first()
    if mode == "record" and paper.status == "published" and has_pub:
        paper.saved_to_records = False
    else:
        if not paper.closed:
            raise AppError("PAPER_NOT_CLOSED", "请先关闭试卷，才能删除", 409)
        if db.query(PaperPublication.id).filter_by(paper_id=paper.id, stopped=False).first():
            raise AppError("PAPER_PUBLICATION_OPEN", "请先停止所有学习空间中的作答", 409)
        if db.query(PaperAttempt.id).filter_by(paper_id=paper.id, status="grading").first():
            raise AppError("GRADING_BUSY", "试卷正在批卷，请稍后删除", 409)
        paper.deleted = True
        paper.saved_to_records = False
    if commit:
        db.commit()


def remove_publication(db: Session, paper: Paper, pub: PaperPublication) -> None:
    """停止且被移除空间没有该试卷作答时允许移除发布，否则保留该空间历史入口。"""
    paper = lock_paper(db, paper.id)
    remove_stopped_publication(db, paper, pub)
    db.flush()
    if not db.query(PaperPublication).filter(PaperPublication.paper_id == paper.id).first():
        paper.status = "draft"
    db.commit()


def remove_paper_questions(db: Session, paper: Paper, paper_question_ids: list[str]) -> Paper:
    """从关闭的试卷移除题目并保留历史快照。"""
    paper = lock_paper(db, paper.id)
    if not paper.closed:
        raise AppError("PAPER_NOT_CLOSED", "请先关闭试卷，才能删除题目", 409)
    if db.query(PaperAttempt).filter_by(paper_id=paper.id, status="grading").first():
        raise AppError("GRADING_BUSY", "试卷正在批卷，请稍后删除", 409)
    remove_question_snapshots(db, paper, paper_question_ids)
    db.commit()
    db.refresh(paper)
    return paper
