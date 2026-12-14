"""Shared question persistence, resource access and chat startup recovery."""
from collections import Counter
from datetime import datetime
import json
import logging

from sqlalchemy import case, inspect, or_
from sqlalchemy.exc import NoSuchTableError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.db import SessionLocal
from app.deps import resolve_bank_access
from app.errors import AppError
from app.models import Document, GenerationBatch, OpsRun, Question, User
from app.models.base import as_utc, new_id, utcnow
from app.models.chat import ChatRequest, ChatSession
from app.models.ops_run import RunEntrypoint, RunErrorCode, RunStatus
from app.schemas.api import ChapterDelivery
from app.schemas.question import (
    Difficulty, GenerateParams, QuestionType, normalize_difficulty, normalize_review_difficulty,
)
from app.schemas.question import Question as GeneratedQuestion
from app.services.generation_lifecycle import GenerationRun, rollback_business

logger = logging.getLogger("app.generation")


def require_material(session: ChatSession) -> tuple[str, str]:
    """Return the source pair required by generation, revision and QA."""
    if not session.bank_id or not session.document_id:
        raise AppError("DOCUMENT_REQUIRED", "出题和知识答疑需要先选择文档", 422)
    return session.bank_id, session.document_id


def validate_resources(db: Session, user_id: str, bank_id: str, document_id: str) -> Document:
    """从 SQL 重新验证账号、题库成员与 ready 文档。最终写入须先取得资料门禁。"""
    user = db.get(User, user_id, populate_existing=True)
    if user is None or user.status != "active":
        raise AppError("FORBIDDEN", "账号不可用", 403)
    db.expire_all()
    resolve_bank_access(db, user, bank_id)
    doc = db.get(Document, document_id, populate_existing=True)
    if doc is None or doc.bank_id != bank_id:
        raise AppError("DOCUMENT_NOT_FOUND", "文档不存在或已被删除", 404)
    if doc.status == "deleting" or not (
        doc.status == "ready" or doc.original_version or doc.simplified_version
    ):
        raise AppError("DOCUMENT_NOT_READY", "文档不可用，请重新上传", 400)
    return doc


def pin_sources(doc: Document, params: GenerateParams) -> None:
    """Bind an execution to the published versions available at its start."""
    original = doc.original_version
    simplified = doc.simplified_version
    if doc.status == "ready" and not original and not simplified and not doc.is_scanned:
        original = simplified = "legacy"
    version = original if params.source_mode == "original" else simplified or original
    if version is None:
        raise AppError("DOCUMENT_SOURCE_NOT_READY", "所选文档来源尚不可用", 400)
    params.source_version = version
    params.original_version = original
    params.simplified_version = simplified


def persist_batch(
    db: Session,
    user_id: str,
    bank_id: str | None,
    document_id: str | None,
    mode: str,
    params: GenerateParams,
    hyde_text: str | None,
    questions: list[GeneratedQuestion],
    *,
    commit: bool = True,
    run: GenerationRun | None = None,
    chapter_delivery: ChapterDelivery | None = None,
) -> GenerationBatch:
    """写入批次、题目及可选台账；commit=False 时由调用者一起提交。"""
    if (bank_id is None) != (document_id is None) or bank_id == "" or document_id == "":
        raise AppError("QUESTION_MATERIAL_PAIR", "题库和文档必须同时提供或同时为空", 422)
    if bank_id is None:
        owner = db.get(User, user_id, populate_existing=True)
        if owner is None or owner.status != "active":
            raise AppError("FORBIDDEN", "账号不可用", 403)
    batch = GenerationBatch(
        id=new_id("batch"),
        user_id=user_id,
        bank_id=bank_id,
        document_id=document_id,
        mode=mode,
        params_json=params.model_dump_json(),
        chapter_delivery_json=chapter_delivery.model_dump_json() if chapter_delivery else None,
        hyde_text=hyde_text,
        question_count=len(questions),
        status="done",
    )
    db.add(batch)
    db.flush()
    for q in questions:
        if not q.id or q.id.startswith("q-src-"):
            q.id = new_id("q")
        db.add(
            Question(
                id=q.id,
                batch_id=batch.id,
                bank_id=bank_id,
                document_id=document_id,
                type=q.type.value,
                score=q.score,
                difficulty=q.difficulty.value,
                difficulty_score=float(q.difficultyScore or 0),
                blueprint_json=json.dumps(q.blueprint, ensure_ascii=False) if q.blueprint else None,
                review_json=json.dumps(q.difficultyReview, ensure_ascii=False) if q.difficultyReview else None,
                stem=q.stem,
                options_json=json.dumps([o.model_dump() for o in q.options], ensure_ascii=False) if q.options else None,
                answer=q.answer,
                analysis=q.analysis,
                knowledge_point=q.knowledgePoint or None,
                source_mode=q.source_mode or params.source_mode,
                target_chapter_json=q.target_chapter.model_dump_json() if q.target_chapter else None,
                classification=q.classification,
                provenance_json=q.provenance.model_dump_json() if q.provenance else None,
                retrieval_chunk_ids=",".join(q.provenance.chunk_ids) if q.provenance else None,
                created_by=user_id,
            )
        )
    db.flush()
    if run is not None:
        run.complete_in_transaction(db, batch.id)
    if commit:
        try:
            db.commit()
        except BaseException:
            if run is not None:
                rollback_business(db)
                run.unknown()
            raise
        if run is not None:
            run.committed()
    return batch


def personal_question_access(user_id: str) -> ColumnElement[bool]:
    """Keep existing material access while restricting personal source rows to their creator."""
    return or_(
        Question.bank_id.is_not(None) & Question.document_id.is_not(None),
        Question.bank_id.is_(None) & Question.document_id.is_(None)
        & (Question.created_by == user_id),
    )


def question_to_api(
    row: Question,
    starred: bool = False,
    favorite_group_id: str | None = None,
    doc_name: str = "",
) -> dict:
    """DB 行 → API 载荷（snake_case，v2 5.7）。"""
    return {
        "id": row.id,
        "type": row.type,
        "score": row.score,
        "difficulty": normalize_difficulty(row.difficulty),
        "difficulty_score": round(float(row.difficulty_score or 0), 2),
        "difficulty_review": (
            normalize_review_difficulty(json.loads(row.review_json)) if row.review_json else None
        ),
        "classification": row.classification,
        "provenance": json.loads(row.provenance_json) if row.provenance_json else None,
        **({"source_mode": row.source_mode} if row.source_mode else {}),
        **({"target_chapter": json.loads(row.target_chapter_json)} if row.target_chapter_json else {}),
        "stem": row.stem,
        "options": json.loads(row.options_json) if row.options_json else [],
        "answer": row.answer,
        "analysis": row.analysis,
        "knowledge_point": row.knowledge_point or "",
        "starred": starred,
        "favorite_group_id": favorite_group_id,
        "doc_name": doc_name,
        "bank_id": row.bank_id,
        "document_id": row.document_id,
        "batch_id": row.batch_id,
        "created_at": row.created_at,
        "updated_at": as_utc(row.updated_at).isoformat().replace("+00:00", "Z"),
    }


def build_params_from_slots(slot_state: dict, bank_id: str, document_id: str) -> GenerateParams:
    """从对话槽位构造出题参数（对话路径持久化批次用）。"""
    from app.services.rag.slots import build_params as _from_slots

    params, _scope = _from_slots(slot_state or {}, bank_id, document_id)
    return params


class GenerationEvents(dict[tuple[QuestionType, Difficulty], Counter[str]]):
    """Record recoverable first-round failures by delivery group."""

    def record(self, kind: QuestionType, difficulty: Difficulty, reason: str) -> None:
        """Count a sanitized generation event."""
        self.setdefault((kind, difficulty), Counter())[reason] += 1


def _ops_recovery_schema_available(db: Session) -> bool:
    """只接受可执行中断状态恢复的台账结构，数据库读取错误继续向外传播。"""
    table = OpsRun.metadata.tables[OpsRun.__tablename__]
    inspector = inspect(db.connection())
    if not inspector.has_table(table.name, schema=table.schema):
        return False
    try:
        columns = {column["name"]: column for column in inspector.get_columns(
            table.name, schema=table.schema,
        )}
    except NoSuchTableError:
        return False
    for name, expected in (
        ("run_id", str), ("entrypoint", str), ("status", str), ("error_code", str),
        ("last_observed_at", datetime),
    ):
        column = columns.get(name)
        if column is None:
            return False
        try:
            if not issubclass(column["type"].python_type, expected):
                return False
        except (NotImplementedError, TypeError):
            return False
    for name, value in (
        ("status", RunStatus.UNKNOWN.value),
        ("error_code", RunErrorCode.EXECUTION_INTERRUPTED.value),
    ):
        length = getattr(columns[name]["type"], "length", None)
        if length is not None and length < len(value):
            return False
    return True


def recover_interrupted_chat() -> None:
    """单 worker 启动时标记中断，不重新调用模型，由用户显式重试。"""
    with SessionLocal() as db:
        if _ops_recovery_schema_available(db):
            observed_at = utcnow()
            db.query(OpsRun).filter(
                OpsRun.status.in_((RunStatus.ACCEPTED.value, RunStatus.RUNNING.value)),
                # 启动恢复仅适用于没有其他共享数据库执行实例的单 worker 部署。
                OpsRun.entrypoint == RunEntrypoint.CONVERSATION.value,
            ).update({
                "status": RunStatus.UNKNOWN.value,
                "error_code": RunErrorCode.EXECUTION_INTERRUPTED.value,
                "last_observed_at": case(
                    (OpsRun.last_observed_at > observed_at, OpsRun.last_observed_at),
                    else_=observed_at,
                ),
            }, synchronize_session=False)
        else:
            logger.warning("运维台账结构不可用，已跳过台账中断状态恢复")
        db.query(ChatSession).filter(ChatSession.run_status == "running").update({
            "run_status": "interrupted", "run_stage": "服务重启，请重新发送消息",
        }, synchronize_session=False)
        db.query(ChatRequest).filter(ChatRequest.execution_finished_at.is_(None)).update({
            "status": case(
                (ChatRequest.status == "running", "interrupted"), else_=ChatRequest.status,
            ),
            "execution_finished_at": utcnow(),
        }, synchronize_session=False)
        db.commit()
