"""试卷写入门禁与发布状态，在同一事务内保护历史作答。"""
from collections.abc import Iterable

from sqlalchemy import update
from sqlalchemy.engine import Row
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Paper, PaperAttempt, PaperPublication, StudySpace, User
from app.models.base import new_id, utcnow


def lock_paper(db: Session, paper_id: str, *, include_deleted: bool = False) -> Paper:
    """先取得写入权，再刷新已缓存实体；调用方负责提交或回滚。"""
    db.execute(
        update(Paper).where(Paper.id == paper_id).values(updated_at=Paper.updated_at),
        execution_options={"synchronize_session": False},
    )
    paper = db.get(Paper, paper_id, populate_existing=True)
    if paper is None or (paper.deleted and not include_deleted):
        raise AppError("PAPER_NOT_FOUND", "试卷不存在或已被删除", 404)
    return paper


def publications(db: Session, paper_id: str) -> list[Row[PaperPublication, StudySpace]]:
    """读取试卷的全部发布及对应空间，包括停止作答的发布。"""
    return (
        db.query(PaperPublication, StudySpace)
        .join(StudySpace, StudySpace.id == PaperPublication.space_id)
        .filter(PaperPublication.paper_id == paper_id)
        .all()
    )


def get_publication(db: Session, paper_id: str, space_id: str) -> PaperPublication:
    """读取指定试卷在指定空间的发布，缺失时报告领域错误。"""
    pub = (
        db.query(PaperPublication)
        .filter(PaperPublication.paper_id == paper_id, PaperPublication.space_id == space_id)
        .one_or_none()
    )
    if pub is None:
        raise AppError("PAPER_NOT_PUBLISHED", "试卷未发布到该空间", status_code=404)
    return pub


def set_publication_stopped(db: Session, pub: PaperPublication, stopped: bool) -> None:
    """在试卷写门禁内停止或恢复单个空间作答。"""
    lock_paper(db, pub.paper_id)
    db.refresh(pub)
    pub.stopped = stopped
    pub.stopped_at = utcnow() if stopped else None
    db.commit()


def validate_space_ids(db: Session, user: User, space_ids: list[str]) -> list[StudySpace]:
    """验证目标空间有效且归当前教师创建，保留输入顺序。"""
    if not space_ids:
        return []
    if user.role != "teacher":
        raise AppError("FORBIDDEN", "只有教师可以发布到学习空间", status_code=403)
    spaces = (
        db.query(StudySpace)
        .filter(StudySpace.id.in_(space_ids), StudySpace.status == "active")
        .all()
    )
    by_id = {s.id: s for s in spaces}
    for sid in space_ids:
        s = by_id.get(sid)
        if s is None:
            raise AppError("SPACE_NOT_FOUND", "学习空间不存在或已解散", status_code=404)
        if s.creator_id != user.id:
            raise AppError("FORBIDDEN", "只能发布到自己创建的学习空间", status_code=403)
    return [by_id[sid] for sid in space_ids]


def remove_stopped_publication(db: Session, paper: Paper, pub: PaperPublication) -> None:
    """在同一试卷锁下仅移除已停止且未产生作答的发布。"""
    db.refresh(pub)
    attempts = db.query(PaperAttempt.id).filter_by(paper_id=paper.id, space_id=pub.space_id)
    if attempts.first():
        raise AppError(
            "PAPER_HAS_ATTEMPTS",
            "该空间已有作答，不能移除发布；请停止作答或整卷删除以保留历史",
            status_code=409,
        )
    if not pub.stopped:
        raise AppError("PAPER_PUBLICATION_OPEN", "请先停止作答，才能移除发布", status_code=409)
    db.delete(pub)


def add_publications(db: Session, paper: Paper, space_ids: Iterable[str]) -> None:
    """将已校验的空间加入试卷发布，随调用方事务提交。"""
    db.add_all(
        PaperPublication(
            id=new_id("pub"), paper_id=paper.id, space_id=space_id, published_at=utcnow(),
        )
        for space_id in space_ids
    )


def sync_publications(db: Session, paper: Paper, user: User, space_ids: list[str]) -> None:
    """在试卷锁下按目标空间同步发布，撤下时保留已有作答的入口。"""
    desired = dict.fromkeys(space.id for space in validate_space_ids(db, user, space_ids))
    existing = {pub.space_id: pub for pub, _space in publications(db, paper.id)}
    for space_id, pub in existing.items():
        if space_id not in desired:
            remove_stopped_publication(db, paper, pub)
    add_publications(db, paper, (space_id for space_id in desired if space_id not in existing))
