"""单题修订快照、访问校验与保存。"""

import json
from datetime import datetime

from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.errors import AppError
from app.models import ChatSession, Favorite, User
from app.models.base import as_utc, utcnow
from app.models.question import Question as SavedQuestion
from app.schemas.api import ChatQuestionRevision, ChatSavedQuestion
from app.schemas.question import OptionItem, Question
from app.services import generation
from app.services.rag.original_source import is_source_edit
from app.services.question_dedup import has_exact_saved_duplicate, question_key


class RevisionState(BaseModel):
    """会话中的可发布草稿和原题并发令牌。"""

    original_updated_at: datetime
    preview: ChatQuestionRevision


def resolve_target(
    db: Session, user: User, question_id: str, session: ChatSession | None = None,
) -> SavedQuestion:
    """限制为仍能访问来源的教师本人题目，并复核会话来源。"""
    if user.role != "teacher":
        raise AppError("FORBIDDEN", "该操作仅教师可用", 403)
    question = db.get(SavedQuestion, question_id, populate_existing=True)
    if question is None:
        raise AppError("QUESTION_NOT_FOUND", "题目不存在或已被删除", 404)
    if question.created_by != user.id:
        raise AppError("FORBIDDEN", "只能操作自己生成的题目", 403)
    if session and (question.bank_id != session.bank_id or question.document_id != session.document_id):
        raise AppError("QUESTION_NOT_FOUND", "题目已不属于此对话的来源", 404)
    if question.bank_id and question.document_id:
        generation.validate_resources(db, user.id, question.bank_id, question.document_id)
    return question


def snapshot_original(db: Session, question: SavedQuestion, version: int) -> RevisionState:
    """以原题为基准创建或刷新修订会话。"""
    document = generation.validate_resources(
        db, question.created_by, question.bank_id, question.document_id,
    ) if question.bank_id and question.document_id else None
    favorite = db.query(Favorite).filter_by(
        user_id=question.created_by, question_id=question.id,
    ).first()
    snapshot = ChatSavedQuestion.model_validate(generation.question_to_api(
        question, starred=favorite is not None,
        favorite_group_id=favorite.group_id if favorite else None, doc_name=document.name if document else "会话附件",
    ))
    return RevisionState(
        original_updated_at=as_utc(question.updated_at),
        preview=ChatQuestionRevision(version=version, has_draft=False, question=snapshot),
    )


def read_state(
    db: Session, session: ChatSession, user: User, *, history: bool = False,
) -> RevisionState | None:
    """复核访问权限。原题删除后，历史快照仍可由当前题库成员读取。"""
    if session.question_revision_json is None:
        return None
    state = RevisionState.model_validate_json(session.question_revision_json)
    try:
        resolve_target(db, user, state.preview.question.id, session)
    except AppError as error:
        if not history or error.code != "QUESTION_NOT_FOUND":
            raise
        if db.get(SavedQuestion, state.preview.question.id) is not None:
            raise
        if session.bank_id:
            generation.validate_resources(db, user.id, *generation.require_material(session))
    return state


def require_version(state: RevisionState, version: int | None) -> None:
    """检查请求是否基于当前草稿。"""
    if version != state.preview.version:
        raise AppError("CHAT_REVISION_CONFLICT", "草稿已更新，请重新打开当前会话", 409)


def advance(state: RevisionState, candidate: Question) -> RevisionState:
    """从已通过独立验收的完整成品生成下一份草稿。"""
    preview = state.preview
    previous = preview.question
    classification = previous.classification
    if classification == "original" and is_source_edit(
        previous.type, previous.stem, previous.options,
        candidate.type, candidate.stem, candidate.options,
    ):
        classification = "variant"
    question = previous.model_copy(update={
        "classification": classification,
        "stem": candidate.stem,
        "options": (
            preview.question.options
            if candidate.options == [OptionItem.model_validate(item) for item in preview.question.options]
            else [option.model_dump() for option in candidate.options]
        ),
        "answer": candidate.answer,
        "analysis": candidate.analysis,
        "difficulty_score": round(candidate.difficultyScore, 2),
        "difficulty_review": candidate.difficultyReview or None,
    })
    return RevisionState(
        original_updated_at=state.original_updated_at,
        preview=ChatQuestionRevision(version=preview.version + 1, has_draft=True, question=question),
    )


def save_original(db: Session, state: RevisionState, original: SavedQuestion) -> None:
    """在资料写入门禁内发布当前候选，并拒绝覆盖更新过的原题。"""
    if not state.preview.has_draft:
        raise AppError("CHAT_REVISION_NO_DRAFT", "当前没有待保存的草稿", 409)
    if state.original_updated_at != as_utc(original.updated_at):
        raise AppError("CHAT_REVISION_ORIGINAL_CHANGED", "原题已更新，草稿已保留", 409)
    draft = state.preview.question
    old_options = json.loads(original.options_json or "[]")
    options_json = json.dumps(draft.options, ensure_ascii=False) if draft.options else None
    if original.stem != draft.stem or old_options != draft.options:
        previous = Question(type=draft.type, stem=original.stem, options=old_options)
        candidate = Question.model_validate({
            "id": original.id, "type": draft.type, "stem": draft.stem, "options": draft.options,
        })
        if question_key(candidate) != question_key(previous) and has_exact_saved_duplicate(
            db, candidate, original.created_by, original.bank_id or "",
        ):
            raise AppError("CHAT_REVISION_DUPLICATE", "题库中已有相同题目，草稿已保留", 409)
        original.blueprint_json = None
    original.classification = draft.classification
    original.stem = draft.stem
    original.options_json = options_json
    original.answer = draft.answer
    original.analysis = draft.analysis
    original.difficulty_score = draft.difficulty_score
    original.review_json = (
        json.dumps(draft.difficulty_review, ensure_ascii=False) if draft.difficulty_review else None
    )
    original.updated_at = utcnow()
