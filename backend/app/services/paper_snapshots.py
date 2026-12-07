"""题目快照写入、移除、历史选择与汇总。"""
import json
from collections.abc import Sequence

from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import Paper, PaperAttempt, PaperQuestion, Question
from app.models.base import new_id
from app.schemas.paper import PaperModuleBody
from app.schemas.question import normalize_difficulty

TYPE_ORDER = ("single", "multiple", "judge", "blank", "compute", "proof", "essay")


def compute_modules(questions: Sequence[Question | PaperQuestion]) -> list[dict]:
    """按固定题型顺序汇总当前卷内题目。"""
    grouped: dict[str, dict] = {}
    for q in questions:
        m = grouped.setdefault(q.type, {"type": q.type, "count": 0, "total_score": 0})
        m["count"] += 1
        m["total_score"] += q.score
    return [grouped[t] for t in TYPE_ORDER if t in grouped]


def snapshot_rows(paper_id: str, questions: list[Question]) -> list[PaperQuestion]:
    """按请求顺序复制题库内容，并为卷内题目生成独立 ID。"""
    rows = []
    for i, q in enumerate(questions, 1):
        rows.append(
            PaperQuestion(
                id=new_id("pq"),
                paper_id=paper_id,
                source_question_id=q.id,
                order_no=i,
                module_type=q.type,
                type=q.type,
                score=q.score,
                difficulty=normalize_difficulty(q.difficulty),
                difficulty_score=q.difficulty_score,
                classification=q.classification,
                provenance_json=q.provenance_json,
                stem=q.stem,
                options_json=q.options_json,
                answer=q.answer,
                analysis=q.analysis,
                knowledge_point=q.knowledge_point,
            )
        )
    return rows


def get_questions_for_owner(db: Session, owner_id: str, question_ids: list[str]) -> list[Question]:
    """按请求顺序返回归属当前用户的题库题目。"""
    rows = (
        db.query(Question)
        .filter(Question.id.in_(question_ids), Question.created_by == owner_id)
        .all()
    )
    by_id = {q.id: q for q in rows}
    missing = [qid for qid in question_ids if qid not in by_id]
    if missing:
        raise AppError(
            "QUESTION_NOT_FOUND",
            f"有 {len(missing)} 道题目不存在或不属于当前用户",
            status_code=404,
        )
    # 保留请求顺序
    return [by_id[qid] for qid in question_ids]


def paper_question_payload(pq: PaperQuestion, include_answer: bool = True) -> dict:
    """生成卷内题目响应，仅按调用方授权附带答案。"""
    payload = {
        "id": pq.id,
        "paper_question_id": pq.id,
        "source_question_id": pq.source_question_id,
        "no": pq.order_no,
        "type": pq.type,
        "score": pq.score,
        "difficulty": normalize_difficulty(pq.difficulty),
        "classification": pq.classification,
        "provenance": json.loads(pq.provenance_json) if pq.provenance_json else None,
        "stem": pq.stem,
        "options": json.loads(pq.options_json) if pq.options_json else [],
        "knowledge_point": pq.knowledge_point or "",
    }
    if include_answer:
        payload["answer"] = pq.answer
        payload["analysis"] = pq.analysis
    return payload


def update_question_summary(
    paper: Paper,
    questions: Sequence[Question | PaperQuestion],
    modules: list[PaperModuleBody] | None = None,
) -> None:
    """同步题量、总分和题型汇总，保留显式传入的题型配置。"""
    paper.question_count = len(questions)
    paper.total_score = sum(question.score for question in questions)
    module_rows = (
        compute_modules(questions)
        if modules is None
        else [module.model_dump() for module in modules]
    )
    paper.modules_order_json = json.dumps(module_rows, ensure_ascii=False)


def replace_question_snapshots(
    db: Session,
    paper: Paper,
    owner_id: str,
    question_ids: list[str],
    modules: list[PaperModuleBody] | None,
) -> None:
    """在已锁定的试卷中整体换题，仅允许尚无作答的试卷。"""
    if db.query(PaperAttempt).filter_by(paper_id=paper.id).first():
        raise AppError("FORBIDDEN", "已有学生作答，不能整体替换题目", status_code=409)
    questions = get_questions_for_owner(db, owner_id, question_ids)
    db.query(PaperQuestion).filter_by(paper_id=paper.id).delete(synchronize_session=False)
    db.add_all(snapshot_rows(paper.id, questions))
    update_question_summary(paper, questions, modules)


def ordered_snapshots(db: Session, paper_id: str) -> list[PaperQuestion]:
    """读取按原题号排列的全部快照，供历史详情和统计筛选。"""
    return (
        db.query(PaperQuestion)
        .filter_by(paper_id=paper_id)
        .order_by(PaperQuestion.order_no)
        .all()
    )


def visible_snapshots(db: Session, paper_id: str, *, include_history: bool) -> list[PaperQuestion]:
    """历史详情保留曾被作答引用的已移除题目。"""
    rows = ordered_snapshots(db, paper_id)
    if not include_history:
        return [row for row in rows if not row.removed]
    historical_ids = {
        question_id
        for (question_ids_json,) in db.query(PaperAttempt.question_ids_json).filter_by(
            paper_id=paper_id,
        )
        for question_id in json.loads(question_ids_json or "[]")
    }
    return [row for row in rows if not row.removed or row.id in historical_ids]


def remove_question_snapshots(db: Session, paper: Paper, question_ids: list[str]) -> None:
    """在已锁定的试卷中标记移除并更新汇总，保留原题号、答案和作答引用。"""
    active = db.query(PaperQuestion).filter_by(paper_id=paper.id, removed=False)
    rows = active.filter(PaperQuestion.id.in_(question_ids)).all()
    if not rows:
        raise AppError("NOT_FOUND", "题目不在该试卷中", status_code=404)
    for row in rows:
        row.removed = True
    db.flush()
    update_question_summary(paper, active.order_by(PaperQuestion.order_no).all())
