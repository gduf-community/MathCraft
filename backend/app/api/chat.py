"""对话出题：SQL 保存完整会话与运行状态，取消和最终提交按 run_id 隔离。"""
import json
import logging
import re
from collections.abc import AsyncGenerator, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError
from redis.exceptions import RedisError
from sqlalchemy import case, func, or_, select, update
from sqlalchemy.orm import Query, Session, aliased
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.db import SessionLocal, get_db
from app.deps import get_current_user, get_token, require_teacher, resolve_bank_access
from app.errors import AppError
from app.evaluation.capture import capture_delivery, capture_enabled
from app.evaluation.question_trace import active_question_trace, trace_stage
from app.models import (
    Bank, ChatAttachment, ChatMessage, ChatRequest, ChatSession, Document, Favorite, OpsRun, User,
)
from app.models.base import new_id, utcnow
from app.models.ops_run import RunEntrypoint, RunErrorCode, RunStatus
from app.models.question import Question as SavedQuestion
from app.schemas.model_diagnostic import RunDiagnostics
from app.schemas.api import (
    ChatApprovalReceipt, ChatAttachmentResponse, ChatConfirmBody, ChatConfirmResponse,
    ChatHistoryMessageResponse, ChatMessageBody,
    ChatMessageMetadata, ChatMessageResponse, ChatMode, ChatOperationPreview, ChatQuestionRevision,
    ChatQuestionRevisionCreateBody, ChatQuestionRevisionSessionResponse,
    ChatQuestionRevisionVersionBody, ChatRequestError, ChatRequestResponse, ChatRetryableRequest,
    ChatSavedQuestion, ChatSessionCreateBody, ChatSessionDetailResponse, ChatSessionListResponse,
    QuestionPlanAllocationSummary, QuestionPlanSummary,
)
from app.schemas.auth import ErrorResponse
from app.schemas.question import GenerateParams, OptionItem, Question, QuestionPlan
from app.services import auth, cache, chat_attachments, chat_question_revision
from app.services import generation, question_turn, rag_settings
from app.services.question_trace_store import claim_trace
from app.services.generation import persist_batch
from app.services.generation_cancellation import run_checked
from app.services.generation_lifecycle import (
    GenerationRun, conversation_turn, error_code, rollback_business,
)
from app.services.model_settings import get_effective_deepseek_key, get_effective_mineru_token
from app.services.ops_runs import RunConflictError
from app.services.run_events import (
    bind_run_id, mark_run_error, record_question_delivery, trace_run,
)
from app.services.rag import chat_flow, question_revision
from app.services.rag.chat_attachment_context import (
    AttachmentContext, declines_all_attachments, resolve_attachment_context, select_turn_files,
)
from app.services.rag.chat_flow import ChatCanceled
from app.services.rag import data_approvals
from app.services.rag.conversation_context import ConversationContextManager
from app.services.rag.data_agent import decide_operation
from app.services.rag.intent import detect_intent
from app.services.rag.llm import LLMError, friendly_error, observe_failure
from app.services.rag.memory import answer_casually
from app.services.rag.modes import DEFAULT_MODE, MODES, mode_label, product_mode
from app.services.rag.pdf_context import PdfEvidence
from app.services.rag.skills import ChatContext, get_skill, run_creative, run_generate
from app.services.rag.slots import normalize_difficulty_slots

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/chat", tags=["chat"])
LEGACY_APPROVAL_SCAN_LIMIT = 32
_SHORTAGE_CHOICE_TEXT = {
    "original_only": "只交付可用原题",
    "fill_with_variants": "同意用变式题补齐缺额",
}
_MODE_SUGGESTION = "pending_mode_suggestion"
WELCOME = "你好，我是出题助手。告诉我出题范围和取材要求，也可指定题型、数量与难度；其余由我结合材料安排。"


@dataclass
class _TurnState:
    """本轮工作副本；仅成功提交时发布到 SQL 会话。"""

    slots: dict
    mode: str
    auth_version: int
    sid: str
    attachment_only: bool = False
    selected_files: tuple[str, ...] = ()
    preserve_session_state: bool = False
    mode_suggestion: "_ModeSuggestion | None" = None
    continuing_mode_suggestion: bool = False
    conversation_context: ConversationContextManager | None = None


class _ModeSuggestion(BaseModel):
    """The target and frozen input of one published suggestion."""

    id: UUID
    mode: ChatMode
    message_id: str
    body: ChatMessageMetadata


class _GenerationPlan(BaseModel):
    """Server-validated plan checkpoint for the same accepted request."""

    bank_id: str
    document_id: str
    plan: QuestionPlan
    task_action: Literal["continue", "new"] | None = None


class _AttachmentTurnInput(BaseModel):
    """已收录附件的执行参数与受理时的槽位。"""

    body: ChatMessageMetadata
    slot_state: dict[str, object]
    session_mode: str | None
    include_history: bool = True
    mode_suggestion_id: UUID | None = None
    preserve_session_state: bool = False
    # Read-only compatibility for already frozen requests; never dispatched to an executor.
    chapter_plan: dict[str, object] | None = None
    generation_plan: _GenerationPlan | None = None
    pdf_evidence: list[PdfEvidence] = Field(default_factory=list, max_length=16)


def _normalize_stored_mode(mode: str | None) -> str:
    return mode if mode is not None and mode in MODES else DEFAULT_MODE


def _turn_mode(session: ChatSession, body: ChatMessageMetadata | None) -> str:
    if session.question_revision_json is not None:
        return DEFAULT_MODE
    if body is not None and "mode" in body.model_fields_set:
        return body.mode
    return _normalize_stored_mode(session.mode)


def _has_files(db: Session, session: ChatSession) -> bool:
    return db.scalar(select(ChatAttachment.id).where(
        ChatAttachment.session_id == session.id,
    ).limit(1)) is not None


def _private_messages():
    return or_(ChatMessage.mode == "data", ChatMessage.attachment_only.is_(True))


def _validate_turn(db: Session, session: ChatSession, mode: str) -> Document | None:
    if not session.bank_id or (mode == "data" and session.question_revision_json is None):
        return None
    return generation.validate_resources(db, session.user_id, *generation.require_material(session))


def _history_document(db: Session, session: ChatSession) -> Document | None:
    if session.bank_id is None:
        return None
    try:
        return _validate_turn(db, session, DEFAULT_MODE)
    except AppError as exc:
        if (session.mode == "data" or _has_files(db, session)) and (exc.status_code in (403, 404, 409)
                                       or exc.code == "DOCUMENT_NOT_READY"):
            return None
        raise


@router.get("/sessions", response_model=ChatSessionListResponse)
def list_sessions(
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> ChatSessionListResponse:
    """列出当前账号的数据会话及仍有资料访问权的普通会话。"""
    rows = db.query(ChatSession).filter(ChatSession.user_id == user.id).order_by(
        ChatSession.last_message_at.desc(), ChatSession.id,
    ).limit(100).all()
    items = []
    for session in rows:
        try:
            if chat_question_revision.read_state(db, session, user, history=True) is None:
                doc = _history_document(db, session)
            else:
                doc = db.get(Document, session.document_id) if session.document_id else None
        except AppError as exc:
            if exc.status_code in (403, 404, 409) or exc.code == "DOCUMENT_NOT_READY":
                continue
            raise
        first_query = db.query(ChatMessage).filter(
            ChatMessage.session_id == session.id, ChatMessage.role == "user",
        )
        if doc is None and session.bank_id:
            first_query = first_query.filter(_private_messages())
        first = first_query.order_by(
            ChatMessage.created_at, ChatMessage.id,
        ).first()
        title = (first.content if first else "").strip().replace("\n", " ")[:24]
        items.append({
            "session_id": session.id, "title": title or (doc.name if doc else "未命名对话"),
            "bank_id": session.bank_id if doc or session.mode == "data" else None,
            "document_id": session.document_id if doc or session.mode == "data" else None,
            "document_name": doc.name if doc else None,
            "last_message_at": session.last_message_at, "created_at": session.created_at,
            "mode": _normalize_stored_mode(session.mode),
        })
    return ChatSessionListResponse.model_validate({"items": items})


def _slot_key(session_id: str) -> str:
    return cache.PREFIX_CHAT_SESSION.format(session_id=session_id)


def _progress_key(session_id: str) -> str:
    return f"chat:progress:{session_id}"


def _get_session(session_id: str, user: User, db: Session) -> ChatSession:
    return _get_owned_session(session_id, user.id, db)


def _get_owned_session(session_id: str, user_id: str, db: Session) -> ChatSession:
    s = db.get(ChatSession, session_id, populate_existing=True)
    if s is None or s.user_id != user_id:
        raise AppError("CHAT_SESSION_NOT_FOUND", "对话不存在", status_code=404)
    return s


def _current_run(db: Session, session_id: str, run_id: str) -> Query[ChatSession]:
    return db.query(ChatSession).filter(
        ChatSession.id == session_id, ChatSession.run_id == run_id,
        ChatSession.run_status == "running",
        or_(ChatSession.canceled_run_id.is_(None), ChatSession.canceled_run_id != run_id),
    )


def _is_canceled(session_id: str, run_id: str) -> bool:
    """每次读取独立 SQL 快照，旧 run 永远不能因新 run 开始而恢复有效。"""
    with SessionLocal() as db:
        return _current_run(db, session_id, run_id).first() is None


def _write_progress(session_id: str, run_id: str, percent: int, stage: str) -> None:
    """进度先提交 SQL，Redis 失败不影响出题或取消。"""
    with SessionLocal() as db:
        changed = _current_run(db, session_id, run_id).update({
            "run_progress": min(99, max(0, percent)), "run_stage": stage,
        }, synchronize_session=False)
        db.commit()
        if not changed:
            raise ChatCanceled
    try:
        r = cache.get_redis()
        r.hset(_progress_key(session_id), mapping={
            "run_id": run_id, "percent": int(percent), "stage": stage,
        })
        r.expire(_progress_key(session_id), 1800)
    except RedisError:
        pass  # SQL 已保存，轮询只读取 SQL。


def _begin_run(
    db: Session, session_id: str, user_id: str, *, auth_version: int | None = None,
    sid: str | None = None, request_id: str | None = None, revision_version: int | None = None,
    retry_of: str | None = None, body: ChatMessageMetadata | None = None,
) -> ChatSession | ChatRequest:
    """短事务串行化开始/取消/最终提交；提交后才允许执行模型。"""
    if auth_version is None:
        user = db.get(User, user_id)
        auth_version = user.auth_version if user else -1
    db.rollback()
    auth.assert_version(db, user_id, auth_version, sid=sid)
    db.execute(update(ChatSession).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
    ).values(run_status=ChatSession.run_status))
    s = db.get(ChatSession, session_id, populate_existing=True)
    if s is None or s.user_id != user_id:
        raise AppError("CHAT_SESSION_NOT_FOUND", "对话不存在", 404)
    if request_id is not None:
        previous = db.get(ChatRequest, (session_id, request_id), populate_existing=True)
        if previous is not None:
            db.commit()
            return previous
    unfinished = db.scalar(select(ChatRequest.request_id).where(
        ChatRequest.session_id == session_id, ChatRequest.execution_finished_at.is_(None),
    ).limit(1))
    if s.run_status == "running" or unfinished is not None:
        db.rollback()
        raise AppError("CHAT_BUSY", "本对话已有进行中的请求，请等待完成或暂停后重试", 409)
    if body is not None:
        _check_original_shortage_confirmation(db, s, body)
    if s.question_revision_json is not None:
        revision = chat_question_revision.RevisionState.model_validate_json(s.question_revision_json)
        chat_question_revision.require_version(revision, revision_version)
    retry_source = _retry_source(db, s, retry_of) if retry_of else None
    retry_input = _retry_input(retry_source, s) if retry_source is not None else None
    if retry_input is not None and retry_input.body.original_shortage_confirmation is not None:
        _check_original_shortage_confirmation(db, s, retry_input.body)
    effective_body = retry_input.body if retry_input else body
    if request_id is None and not _has_files(db, s):
        _validate_turn(db, s, _turn_mode(s, effective_body))
    s.run_id = new_id("run")
    s.run_status = "running"
    s.run_progress = 0
    s.run_stage = "正在准备"
    if request_id is not None:
        db.add(ChatRequest(
            session_id=session_id, request_id=request_id, run_id=s.run_id, status="running",
            retry_of=retry_of, user_message_id=retry_source.user_message_id if retry_source else None,
            input_json=retry_input.model_dump_json() if retry_input else None,
        ))
    db.commit()
    return s


def _retry_source(db: Session, session: ChatSession, request_id: str) -> ChatRequest:
    session_id = session.id
    source = db.get(ChatRequest, (session_id, request_id))
    if source is None:
        raise AppError("CHAT_REQUEST_NOT_FOUND", "对话请求不存在", 404)
    used = db.scalar(select(ChatRequest.request_id).where(
        ChatRequest.session_id == session_id, ChatRequest.retry_of == request_id,
    ).limit(1))
    if (not source.user_message_id or not source.input_json or used is not None
            or source.execution_finished_at is None
            or source.status not in ("failed", "interrupted", "canceled")):
        raise AppError("CHAT_RETRY_UNAVAILABLE", "此请求当前无法重试", 409)
    slots = _read_slots(session)
    if not _can_retry_frozen_input(
        source.input_json, session, slots, _current_mode_suggestion(db, session, slots),
    ):
        raise AppError("CHAT_RETRY_UNAVAILABLE", "此请求当前无法重试", 409)
    return source


def _can_retry_frozen_input(
    input_json: str, session: ChatSession, slots: dict, active_suggestion: _ModeSuggestion | None,
) -> bool:
    frozen = _AttachmentTurnInput.model_validate_json(input_json)
    if frozen.body.original_shortage_confirmation is not None:
        return _matches_original_shortage(session, slots, frozen.body)
    return frozen.mode_suggestion_id is None or (
        active_suggestion is not None and frozen.mode_suggestion_id == active_suggestion.id
    )


def _retry_input(source: ChatRequest, session: ChatSession) -> _AttachmentTurnInput:
    assert source.input_json is not None and source.execution_finished_at is not None
    frozen = _AttachmentTurnInput.model_validate_json(source.input_json)
    if (frozen.body.original_shortage_confirmation is None and frozen.mode_suggestion_id is None
            and session.last_message_at is not None
            and session.last_message_at > source.execution_finished_at):
        frozen.preserve_session_state = True
    return frozen


def _transition_chat_ledger(
    db: Session, session_id: str, user_id: str, run_id: str, status: RunStatus,
    *, code: RunErrorCode | None = None, diagnostic: RunDiagnostics | None = None,
) -> None:
    """在会话事务中写入开始或无批次失败，保留台账的并发比较。"""
    row = db.get(OpsRun, run_id, populate_existing=True)
    if (row is None or row.entrypoint != RunEntrypoint.CONVERSATION
            or row.owner_user_id != user_id or row.session_id != session_id):
        raise RunConflictError("运行与会话或账号不一致")
    if status == RunStatus.RUNNING and row.status == RunStatus.RUNNING:
        return
    if status == RunStatus.RUNNING:
        allowed = {RunStatus.ACCEPTED, RunStatus.UNKNOWN}
    elif status == RunStatus.FAILED and code is not None:
        allowed = {RunStatus.ACCEPTED, RunStatus.RUNNING, RunStatus.UNKNOWN}
    else:
        raise ValueError("不支持的会话运行状态")
    if row.status not in allowed:
        raise RunConflictError("已确认停止的运行不能再次变更")
    observed_at = max(utcnow(), row.last_observed_at)
    values: dict[str, object] = {"status": status.value, "last_observed_at": observed_at}
    if status == RunStatus.RUNNING:
        values.update(started_at=row.started_at or observed_at, error_code=None)
    else:
        assert code is not None
        values.update(
            finished_at=observed_at, delivered_count=0, error_code=code.value,
            model_diagnostic=diagnostic.model_dump(exclude_none=True) if diagnostic else None,
        )
    changed = db.execute(update(OpsRun).where(
        OpsRun.run_id == run_id, OpsRun.owner_user_id == user_id,
        OpsRun.session_id == session_id, OpsRun.status == row.status,
        OpsRun.last_observed_at == row.last_observed_at,
        # 状态和时间可能回到旧值，仍须核对其余可变事实。
        OpsRun.started_at.is_not_distinct_from(row.started_at),
        OpsRun.finished_at.is_not_distinct_from(row.finished_at),
        OpsRun.batch_id.is_not_distinct_from(row.batch_id),
        OpsRun.delivered_count.is_not_distinct_from(row.delivered_count),
        OpsRun.error_code.is_not_distinct_from(row.error_code),
    ).values(**values).returning(OpsRun.run_id).execution_options(synchronize_session=False))
    if changed.scalar_one_or_none() is None:
        raise RunConflictError("运行观察发生并发冲突，请回滚后重新读取")


def _user_message_text(body: ChatMessageMetadata) -> str:
    """Render the same user action for accepted checkpoints and final publication."""
    if body.original_shortage_confirmation is not None:
        return _SHORTAGE_CHOICE_TEXT[body.original_shortage_confirmation.choice]
    if body.source_clarification_id:
        assert body.source_mode is not None
        return {
            "original": "取教材原题", "variant_data": "改数据",
            "variant_context": "换背景", "new": "全新命题",
        }[body.source_mode]
    return body.message


def _begin_generation(
    session_id: str, user_id: str, run_id: str, run: GenerationRun, params: GenerateParams,
    *, auth_version: int, sid: str, task_action: Literal["continue", "new"] | None = None,
    frozen_input: _AttachmentTurnInput | None = None,
    message_text: str | None = None,
) -> str | None:
    """受理和开始分别持久化，均与删除、取消按会话行串行化。"""
    with SessionLocal() as db:
        auth.assert_version(db, user_id, auth_version, sid=sid)
        changed = _current_run(db, session_id, run_id).filter(ChatSession.user_id == user_id).update(
            {"run_status": ChatSession.run_status}, synchronize_session=False,
        )
        if not changed:
            raise ChatCanceled
        run.run_id = run_id
        run.accept(params, db=db)
        request = db.scalar(select(ChatRequest).where(
            ChatRequest.session_id == session_id, ChatRequest.run_id == run_id,
        ))
        if request is not None and params.question_plan is not None:
            frozen = (_AttachmentTurnInput.model_validate_json(request.input_json)
                      if request.input_json else frozen_input)
            if frozen is None:
                raise ValueError("受理计划缺少原始请求检查点")
            frozen.generation_plan = _GenerationPlan(
                bank_id=params.kb_id, document_id=params.doc_id, plan=params.question_plan,
                task_action=task_action,
            )
            request.input_json = frozen.model_dump_json()
            if request.user_message_id is None:
                request.user_message_id = new_id("msg")
                content = message_text if message_text is not None else _user_message_text(frozen.body)
                db.add(ChatMessage(
                    id=request.user_message_id, session_id=session_id, role="user",
                    content=content,
                    context_included=not frozen.body.switch_only,
                ))
        message_id = request.user_message_id if request is not None else None
        db.commit()
    run.register_accepted()
    with SessionLocal() as db:
        auth.assert_version(db, user_id, auth_version, sid=sid)
        changed = _current_run(db, session_id, run_id).filter(ChatSession.user_id == user_id).update(
            {"run_status": ChatSession.run_status}, synchronize_session=False,
        )
        if not changed:
            raise ChatCanceled
        _transition_chat_ledger(db, session_id, user_id, run_id, RunStatus.RUNNING)
        db.commit()
    return message_id


def _end_failed_run(
    session_id: str, run_id: str, error: AppError | None = None,
) -> None:
    """工作事务和执行权释放后，记录该运行的退出及未发布结果的终态。"""
    with SessionLocal() as db:
        changed = _current_run(db, session_id, run_id).update({
            "run_status": "failed", "run_stage": "请求未完成，请重试",
        }, synchronize_session=False)
        request = db.scalar(select(ChatRequest).where(ChatRequest.run_id == run_id))
        if request is not None:
            if request.status == "running":
                request.status = "failed" if changed else "canceled"
            if error is not None and request.status == "failed":
                request.error_json = json.dumps({
                    "code": error.code, "message": error.message, "status_code": error.status_code,
                }, ensure_ascii=False)
            elif (request.status == "failed" and request.user_message_id is not None
                  and request.error_json is None):
                request.error_json = ChatRequestError(
                    code="CHAT_EXECUTION_FAILED", message="处理消息失败，请重试",
                ).model_dump_json()
            request.execution_finished_at = utcnow()
        db.commit()


def _paused_response(session: ChatSession | None) -> ChatMessageResponse:
    return ChatMessageResponse.model_validate({
        "reply": chat_flow.PAUSED_REPLY, "questions": [], "done": False, "batch_id": None,
        "slot_state": normalize_difficulty_slots(_public_slots(json.loads(session.slot_state_json or "{}")))
        if session else {},
        "kind": "reply", "mode": _normalize_stored_mode(session.mode if session else None),
        "mode_changed": False, "suggested_template": None, "confirm": None,
    })


def _paused_turn(
    db: Session, session: ChatSession | None, request: ChatRequest | None,
) -> ChatMessageResponse:
    response = (
        ChatMessageResponse.model_validate_json(request.result_json)
        if request is not None and request.status == "canceled" and request.result_json
        else _paused_response(None if request is not None else session)
    )
    if request is not None and request.user_message_id is not None:
        response.user_message = _stored_user_message(db, request.session_id, request.user_message_id)
    return response


def _saved_questions(
    db: Session, s: ChatSession, batch_id: str,
) -> list[ChatSavedQuestion]:
    rows = db.execute(
        select(SavedQuestion, Document.name, Favorite)
        .select_from(SavedQuestion)
        .outerjoin(Bank, Bank.id == SavedQuestion.bank_id)
        .outerjoin(Document, (Document.id == SavedQuestion.document_id)
              & (Document.bank_id == Bank.id))
        .outerjoin(Favorite, (Favorite.question_id == SavedQuestion.id)
                   & (Favorite.user_id == s.user_id))
        .where(
            SavedQuestion.batch_id == batch_id, SavedQuestion.created_by == s.user_id,
            or_(
                SavedQuestion.bank_id.is_(None) & SavedQuestion.document_id.is_(None),
                (SavedQuestion.bank_id == s.bank_id) & (SavedQuestion.document_id == s.document_id)
                & (Bank.status == "active") & (Document.status != "deleting"),
            ),
        )
        .order_by(SavedQuestion.created_at, SavedQuestion.id)
    )
    return [
        ChatSavedQuestion.model_validate(generation.question_to_api(
            question, starred=favorite is not None,
            favorite_group_id=favorite.group_id if favorite is not None else None,
            doc_name=doc_name or "会话附件",
        ))
        for question, doc_name, favorite in rows
    ]


def _attachment_metadata(
    db: Session, session_id: str, message_id: str | None = None,
) -> dict[str, list[ChatAttachmentResponse]]:
    stmt = select(
        ChatAttachment.message_id, ChatAttachment.id, ChatAttachment.filename,
        ChatAttachment.kind, ChatAttachment.mime_type, ChatAttachment.size_bytes,
        ChatAttachment.truncated,
    ).where(ChatAttachment.session_id == session_id)
    if message_id is not None:
        stmt = stmt.where(ChatAttachment.message_id == message_id)
    grouped: dict[str, list[ChatAttachmentResponse]] = {}
    for row in db.execute(stmt.order_by(ChatAttachment.position)):
        grouped.setdefault(row.message_id, []).append(ChatAttachmentResponse(
            id=row.id, filename=row.filename, kind=row.kind, mime_type=row.mime_type,
            size_bytes=row.size_bytes, truncated=row.truncated,
            download_url=f"/api/chat/sessions/{session_id}/attachments/{row.id}",
        ))
    return grouped


def _history_message(
    message: ChatMessage, attachments: list[ChatAttachmentResponse],
) -> ChatHistoryMessageResponse:
    return ChatHistoryMessageResponse.model_validate({
        "id": message.id, "role": message.role, "text": message.content,
        "batch_id": message.batch_id, "created_at": message.created_at,
        "attachments": attachments,
        "mode": "data" if message.mode == "data" else None,
        "data_receipt": message.data_receipt_json,
        "chapter_delivery": json.loads(message.chapter_delivery_json)
        if message.chapter_delivery_json else None,
        "original_shortage": json.loads(message.original_shortage_json).get("shortage")
        if message.original_shortage_json else None,
        "revision": ChatQuestionRevision.model_validate_json(message.question_revision_json)
        if message.question_revision_json is not None else None,
    })


def _stored_user_message(
    db: Session, session_id: str, message_id: str,
) -> ChatHistoryMessageResponse | None:
    message = db.get(ChatMessage, message_id)
    if message is None or message.session_id != session_id or message.role != "user":
        return None
    return _history_message(message, _attachment_metadata(db, session_id, message_id).get(
        message_id, [],
    ))


def _check_message_access(db: Session, s: ChatSession, user: User, message_id: str) -> None:
    message = db.get(ChatMessage, message_id)
    if s.bank_id and (message is None or message.session_id != s.id
                      or (message.mode != "data" and not message.attachment_only)):
        resolve_bank_access(db, user, generation.require_material(s)[0])


def _request_response(
    db: Session, s: ChatSession, user: User, request: ChatRequest,
) -> ChatRequestResponse:
    result = (
        ChatMessageResponse.model_validate_json(request.result_json)
        if request.status != "canceled" and request.result_json is not None else None
    )
    if result is not None:
        if (s.bank_id and result.mode != "data"
                and chat_question_revision.read_state(db, s, user, history=True) is None
                and not db.scalar(select(ChatMessage.id).where(
                    ChatMessage.session_id == s.id, ChatMessage.id == request.user_message_id,
                    ChatMessage.attachment_only.is_(True),
                ))):
            resolve_bank_access(db, user, generation.require_material(s)[0])
        if result.confirm:
            result.confirm = data_approvals.pending_preview(db, result.confirm.id, s.id, user.id)
        result.slot_state = normalize_difficulty_slots(result.slot_state)
        if request.batch_id is not None:
            result.questions = list(_saved_questions(db, s, request.batch_id))
    response = ChatRequestResponse(
        status=request.status, execution_finished=request.execution_finished_at is not None,
        batch_id=request.batch_id, result=result,
    )
    if request.user_message_id is not None:
        _check_message_access(db, s, user, request.user_message_id)
        response.user_message = _stored_user_message(db, s.id, request.user_message_id)
    if request.error_json:
        response.error = ChatRequestError.model_validate_json(request.error_json)
    return response


def _replay_request(
    db: Session, s: ChatSession, user: User, request: ChatRequest,
) -> ChatMessageResponse:
    if request.status == "canceled":
        if request.user_message_id is not None:
            _check_message_access(db, s, user, request.user_message_id)
        return _paused_turn(db, s, request)
    if request.status in ("done", "failed") and request.result_json is not None:
        result = _request_response(db, s, user, request).result
        assert result is not None
        return result
    if request.status == "running":
        raise AppError("CHAT_BUSY", "本轮请求正在处理，请查询处理状态", 409)
    if request.error_json:
        error = json.loads(request.error_json)
        raise AppError(error["code"], error["message"], error.get("status_code", 409))
    raise AppError("CHAT_REQUEST_FINISHED", "本轮请求已结束，请使用新的请求标识重试", 409)


@router.post("/sessions", status_code=201)
def create_session(
    body: ChatSessionCreateBody,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """数据管理和独立附件会话可省略教材，提交时复核实际材料。"""
    if body.bank_id is not None and body.document_id is not None:
        generation.validate_resources(db, user.id, body.bank_id, body.document_id)
    s = ChatSession(
        id=new_id("chat"), user_id=user.id, bank_id=body.bank_id,
        document_id=body.document_id, slot_state_json="{}", mode=body.mode,
    )
    db.add(s)
    db.commit()
    return {"session_id": s.id, "bank_id": s.bank_id, "document_id": s.document_id,
            "welcome": WELCOME}


@router.post(
    "/sessions/question-revision", status_code=201,
    response_model=ChatQuestionRevisionSessionResponse,
)
def create_question_revision_session(
    body: ChatQuestionRevisionCreateBody,
    user: User = Depends(require_teacher),
    db: Session = Depends(get_db),
) -> ChatQuestionRevisionSessionResponse:
    """从有权编辑的原题创建独立的修订会话。"""
    user_id, auth_version = user.id, user.auth_version
    db.rollback()
    auth.assert_version(db, user_id, auth_version)
    target = chat_question_revision.resolve_target(db, user, body.question_id)
    state = chat_question_revision.snapshot_original(db, target, 0)
    session = ChatSession(
        id=new_id("chat"), user_id=user_id, bank_id=target.bank_id,
        document_id=target.document_id, slot_state_json="{}",
        question_revision_json=state.model_dump_json(), last_message_at=utcnow(),
    )
    db.add(session)
    response = ChatQuestionRevisionSessionResponse(
        session_id=session.id, bank_id=target.bank_id, document_id=target.document_id,
        welcome="告诉我你想怎样修改这道题。",
    )
    db.commit()
    return response


def _retryable_requests(
    db: Session, session: ChatSession, slots: dict, suggestion: _ModeSuggestion | None,
) -> list[ChatRetryableRequest]:
    successor = aliased(ChatRequest)
    has_retry = select(successor.request_id).where(
        successor.session_id == ChatRequest.session_id,
        successor.retry_of == ChatRequest.request_id,
    ).exists()
    rows = db.execute(select(
        ChatRequest.user_message_id, ChatRequest.request_id, ChatRequest.status,
        ChatRequest.error_json, ChatRequest.input_json,
    ).where(
        ChatRequest.session_id == session.id, ChatRequest.user_message_id.is_not(None),
        ChatRequest.input_json.is_not(None), ChatRequest.execution_finished_at.is_not(None),
        ChatRequest.status.in_(("failed", "interrupted", "canceled")), ~has_retry,
    ).order_by(ChatRequest.execution_finished_at))
    notices = {
        "interrupted": "服务重启中断了此消息的处理，可以重试。",
        "canceled": "已暂停处理，可以重试。",
        "failed": "此消息处理失败，可以重试。",
    }
    latest: dict[str, ChatRetryableRequest] = {}
    for row in rows:
        if not _can_retry_frozen_input(row.input_json, session, slots, suggestion):
            continue
        error = ChatRequestError.model_validate_json(row.error_json) if row.error_json else None
        latest[row.user_message_id] = ChatRetryableRequest(
            user_message_id=row.user_message_id, request_id=UUID(row.request_id),
            message=error.message if error else notices[row.status],
        )
    return list(latest.values())


def _pending_confirmation(db: Session, session: ChatSession) -> ChatOperationPreview | None:
    pending = data_approvals.latest_pending(db, session.id, session.user_id)
    if pending:
        return pending
    cutoff = utcnow() - timedelta(seconds=data_approvals.CONFIRM_TTL_SECONDS)
    preview_json = func.json_extract(ChatRequest.result_json, "$.confirm")
    candidates = select(preview_json).where(
        ChatRequest.session_id == session.id, ChatRequest.status == "done",
        ChatRequest.execution_finished_at > cutoff,
        preview_json.is_not(None),
    ).order_by(ChatRequest.execution_finished_at.desc(), ChatRequest.request_id.desc())
    for raw in db.scalars(candidates.limit(LEGACY_APPROVAL_SCAN_LIMIT)):
        try:
            confirm = ChatOperationPreview.model_validate_json(raw)
        except ValidationError:
            continue
        pending = data_approvals.pending_preview(db, confirm.id, session.id, session.user_id)
        if pending:
            return pending
    return None


def _read_slots(session: ChatSession) -> dict:
    slots = json.loads(session.slot_state_json or "{}")
    if slots.get("source_clarification_pending") and not slots.get("source_clarification_id"):
        slots["source_clarification_id"] = str(uuid5(NAMESPACE_URL, f"mathcraft:chat-source:{session.id}"))
    return slots


def _check_original_shortage_confirmation(
    db: Session, session: ChatSession, body: ChatMessageMetadata,
) -> None:
    confirmation = body.original_shortage_confirmation
    mode = _normalize_stored_mode(session.mode)
    requested_mode = body.mode if "mode" in body.model_fields_set else mode
    in_generation = product_mode(mode) == product_mode(requested_mode) == "generate"
    if confirmation is None and (
        not in_generation or body.switch_only or not chat_flow.is_legacy_shortage_reply(body.message)
    ):
        return
    slots = _read_slots(session)
    pending = slots.get("original_shortage_pending")
    if confirmation is None:
        if isinstance(pending, dict) and slots.get("original_shortage_message_id"):
            raise AppError(
                "CHAT_ORIGINAL_SHORTAGE_REQUIRED", "请刷新页面，再在当前原题缺额卡片中确认", 409,
            )
        return
    if _matches_original_shortage(session, slots, body):
        card = db.get(ChatMessage, confirmation.message_id)
        if (card is not None and card.session_id == session.id and card.role == "assistant"
                and card.original_shortage_json):
            return
    raise AppError("CHAT_ORIGINAL_SHORTAGE_STALE", "原题缺额卡片已更新，请重新查看会话", 409)


def _matches_original_shortage(session: ChatSession, slots: dict, body: ChatMessageMetadata) -> bool:
    confirmation = body.original_shortage_confirmation
    mode = _normalize_stored_mode(session.mode)
    requested_mode = body.mode if "mode" in body.model_fields_set else mode
    pending = slots.get("original_shortage_pending")
    return (
        confirmation is not None and session.question_revision_json is None
        and product_mode(mode) == product_mode(requested_mode) == "generate"
        and isinstance(pending, dict) and confirmation.choice in pending.get("choices", ())
        and slots.get("original_shortage_message_id") == confirmation.message_id
    )


def _mode_suggestion(slots: dict) -> _ModeSuggestion | None:
    if data := slots.get(_MODE_SUGGESTION):
        return _ModeSuggestion.model_validate(data)
    return None


def _public_slots(slots: dict) -> dict:
    return {key: value for key, value in slots.items()
            if key not in (
                _MODE_SUGGESTION, "source_conflict_message", "pending_question_batch",
                "question_requirements", "question_plan", "question_progress", "_planning_context",
                "legacy_chapter_plan", "_selected_files", "_attachment_only",
                "_pdf_evidence",
            )}


def _public_question_plan(slots: dict) -> QuestionPlanSummary | None:
    """Project persisted quotas without exposing material or candidate evidence."""
    raw = slots.get("question_plan")
    if not isinstance(raw, dict) or not isinstance(raw.get("allocations"), list):
        return None
    try:
        allocations = [QuestionPlanAllocationSummary.model_validate(item)
                       for item in raw["allocations"]]
        return QuestionPlanSummary(
            total_count=sum(item.count for item in allocations),
            reason=raw.get("reason", ""), allocations=allocations,
        )
    except ValidationError:
        return None


def _current_mode_suggestion(
    db: Session, session: ChatSession, slots: dict,
) -> _ModeSuggestion | None:
    current = _mode_suggestion(slots)
    if current is not None:
        return current
    message_id = session.pending_user_message_id
    if message_id is None and session.pending_message is None:
        return None
    receipt = db.execute(select(
        ChatRequest.request_id, ChatRequest.result_json, ChatRequest.input_json,
    ).where(
        ChatRequest.session_id == session.id, ChatRequest.status == "done",
        ChatRequest.user_message_id == message_id, ChatRequest.result_json.is_not(None),
    ).order_by(ChatRequest.execution_finished_at.desc(), ChatRequest.request_id).limit(1)).first()
    if receipt is None:
        return None
    result = ChatMessageResponse.model_validate_json(receipt.result_json)
    if result.kind != "mode_mismatch" or result.suggested_template in (None, "none"):
        return None
    if message_id is None:
        recent = list(db.scalars(select(ChatMessage).where(
            ChatMessage.session_id == session.id,
        ).order_by(ChatMessage.created_at.desc(),
                   case((ChatMessage.role == "assistant", 1), else_=0).desc(),
                   ChatMessage.id.desc()).limit(2)))
        if (len(recent) != 2 or recent[0].role != "assistant" or recent[0].content != result.reply
                or recent[1].role != "user" or recent[1].content != session.pending_message):
            return None
        message_id = recent[1].id
        frozen_body = ChatMessageMetadata(
            message=recent[1].content, images=json.loads(session.pending_images_json or "[]"),
        )
    elif receipt.input_json is None:
        return None
    else:
        frozen_body = _AttachmentTurnInput.model_validate_json(receipt.input_json).body
    return _ModeSuggestion(
        id=uuid5(NAMESPACE_URL, f"mathcraft:mode-suggestion:{session.id}:{receipt.request_id}"),
        mode=result.suggested_template, message_id=message_id, body=frozen_body,
    )

@router.get("/sessions/{session_id}", response_model=ChatSessionDetailResponse)
def get_session(
    session_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    s = _get_session(session_id, user, db)
    restricted = False
    revision = None
    message_order = (
        ChatMessage.created_at, case((ChatMessage.role == "user", 0), else_=1), ChatMessage.id,
    )
    if s.question_revision_json is not None:
        rows = db.execute(
            select(ChatSession, ChatMessage)
            .outerjoin(ChatMessage, ChatMessage.session_id == ChatSession.id)
            .where(ChatSession.id == session_id, ChatSession.user_id == user.id)
            .order_by(*message_order)
            .execution_options(populate_existing=True)
        ).all()
        if not rows:
            raise AppError("CHAT_SESSION_NOT_FOUND", "对话不存在", 404)
        s = rows[0][0]
        messages = [message for _, message in rows if message is not None]
        # 冻结同一条 SQL 语句中的会话与消息，后续权限查询不会刷新历史行。
        for message in messages:
            db.expunge(message)
        revision = chat_question_revision.read_state(db, s, user, history=True)
    else:
        query = db.query(ChatMessage).filter(ChatMessage.session_id == s.id)
        restricted = bool(s.bank_id and _history_document(db, s) is None)
        if restricted:
            query = query.filter(_private_messages())
        messages = query.order_by(*message_order).all()
    attachments = _attachment_metadata(db, s.id)
    mode = _normalize_stored_mode(s.mode)
    slots = _read_slots(s)
    if restricted and not slots.get("_attachment_only"):
        slots = {}
    shortage = slots.get("original_shortage_pending")
    suggestion = _current_mode_suggestion(db, s, slots)
    return {
        "session_id": s.id, "bank_id": None if restricted and mode != "data" else s.bank_id,
        "document_id": None if restricted and mode != "data" else s.document_id,
        "mode": mode,
        "question_plan": _public_question_plan(slots),
        "original_shortage": shortage if product_mode(mode) == "generate" and isinstance(shortage, dict) else None,
        "pending_original_shortage_message_id": slots.get("original_shortage_message_id")
        if product_mode(mode) == "generate" and shortage else None,
        "revision": revision.preview if revision is not None else None,
        "messages": [
            _history_message(m, attachments.get(m.id, [])) for m in messages
        ],
        "retryable_requests": _retryable_requests(db, s, slots, suggestion),
        "pending_confirmation": _pending_confirmation(db, s),
        "pending_mode_switch": suggestion.mode if suggestion else None,
        "mode_suggestion_id": suggestion.id if suggestion else None,
        "pending_source_clarification": chat_flow.pending_source_clarification(slots)
        if product_mode(mode) == "generate" else None,
    }


@dataclass(frozen=True)
class _MessageInput:
    body: ChatMessageMetadata
    user_id: str
    auth_version: int
    sid: str
    files: tuple[UploadFile, ...] = ()


class _MultipartTooLarge(MultiPartException):
    """请求在 multipart 解析期间超出传输上限。"""


_MULTIPART_PAYLOAD_LIMIT = 16 * 1024 * 1024
_MULTIPART_LIMIT = 25 * 1024 * 1024 + _MULTIPART_PAYLOAD_LIMIT + 64 * 1024
_MESSAGE_REQUEST_BODY = {
    "required": True,
    "description": (
        "取材追问可只提交 request_id、source_clarification_id 和 source_mode。"
        "接受模式建议时提供 request_id、switch_only、目标 mode 和 mode_suggestion_id。"
    ),
    "content": {
        "application/json": {"schema": {"$ref": "#/components/schemas/ChatMessageBody"}},
        "multipart/form-data": {
            "schema": {
                "type": "object", "required": ["payload", "files"],
                "properties": {
                    "payload": {
                        "type": "string",
                        "description": "JSON 消息参数。必须提供 request_id，图片使用 files 字段。",
                        "contentMediaType": "application/json",
                        "contentSchema": {"$ref": "#/components/schemas/ChatMessageMetadata"},
                    },
                    "files": {
                        "type": "array", "minItems": 1, "maxItems": 4,
                        "items": {"type": "string", "format": "binary"},
                    },
                },
            },
        },
    },
}


async def _bounded_multipart(request: Request) -> AsyncGenerator[bytes, None]:
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MULTIPART_LIMIT:
            raise _MultipartTooLarge("附件请求过大")
        yield chunk


def _decode_message(
    payload: str | bytes, model: type[ChatMessageMetadata],
) -> ChatMessageMetadata:
    try:
        return model.model_validate_json(payload)
    except ValidationError as exc:
        raise AppError("VALIDATION_ERROR", "消息参数格式错误", 422) from exc


async def _message_input(
    request: Request, session_id: str,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
    token: str = Depends(get_token),
) -> AsyncGenerator[_MessageInput, None]:
    # 上传前的 rollback 会使 ORM 用户对象过期，后续刷新不能替换认证时的版本。
    user_id, auth_version = user.id, user.auth_version
    sid = auth.decode_access(token)["sid"]
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type in ("", "application/json"):
        body = _decode_message(await request.body(), ChatMessageBody)
        if body.retry_of and (not body.request_id or body.switch_only or body.images
                              or body.message.strip()):
            raise AppError("VALIDATION_ERROR", "重试需要新的 request_id 和原请求标识", 422)
        yield _MessageInput(body, user_id, auth_version, sid)
        return
    if media_type != "multipart/form-data":
        raise AppError("UNSUPPORTED_MEDIA_TYPE", "消息需要 JSON 或 multipart/form-data", 415)
    await run_in_threadpool(_get_owned_session, session_id, user_id, db)
    await run_in_threadpool(db.rollback)
    parser = MultiPartParser(
        request.headers, _bounded_multipart(request),
        max_files=4, max_fields=1, max_part_size=_MULTIPART_PAYLOAD_LIMIT,
    )
    try:
        form = await parser.parse()
    except _MultipartTooLarge as exc:
        raise AppError("CHAT_ATTACHMENT_TOO_LARGE", "附件请求过大", 413) from exc
    except MultiPartException as exc:
        raise AppError("CHAT_ATTACHMENT_INVALID", "附件上传格式错误或超过 4 个文件", 422) from exc
    try:
        payload = form.get("payload")
        uploads = form.getlist("files")
        files = tuple(item for item in uploads if isinstance(item, UploadFile))
        if (not isinstance(payload, str) or not files or len(uploads) != len(files)
                or len(form.multi_items()) != len(files) + 1):
            raise AppError("VALIDATION_ERROR", "请提供消息参数和有效附件", 422)
        body = _decode_message(payload, ChatMessageMetadata)
        if (not body.request_id or body.images or body.switch_only or body.retry_of
                or body.source_clarification_id or body.mode_suggestion_id
                or body.original_shortage_confirmation):
            raise AppError("VALIDATION_ERROR", "上传附件需要 request_id 和原始文件", 422)
        yield _MessageInput(body, user_id, auth_version, sid, files)
    finally:
        await form.close()


@router.post(
    "/sessions/{session_id}/messages", response_model=ChatMessageResponse,
    summary="发送对话消息、确认取材或缺额、接受模式建议",
    response_model_exclude_unset=True,
    openapi_extra={"requestBody": _MESSAGE_REQUEST_BODY},
    responses={
        409: {"model": ErrorResponse, "description": "请求进行中、会话繁忙或待确认事项已更新"},
        413: {"model": ErrorResponse, "description": "附件体积超出限制"},
        415: {"model": ErrorResponse, "description": "请求内容类型不可用"},
        422: {"model": ErrorResponse, "description": "请求参数或附件无法读取"},
    },
)
@trace_run("conversation")
def send_message(
    session_id: str,
    incoming: _MessageInput = Depends(_message_input),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChatMessageResponse:
    """发送消息、确认取材或缺额、接受模式建议。"""
    body = incoming.body
    if body.images and body.request_id is None and not body.switch_only:
        body = body.model_copy(update={"request_id": uuid4()})
    user_id, auth_version = incoming.user_id, incoming.auth_version
    s = _get_owned_session(session_id, user_id, db)
    request_id = str(body.request_id) if body.request_id is not None else None
    if request_id is not None:
        previous = db.get(ChatRequest, (session_id, request_id))
        if previous is not None:
            auth.assert_version(db, user_id, auth_version, sid=incoming.sid)
            return _replay_request(db, s, user, previous)
    revision = chat_question_revision.read_state(db, s, user)
    if revision is not None:
        if incoming.files or body.retry_of:
            raise AppError("CHAT_REVISION_INVALID", "请在普通对话中发送文档附件", 422)
        if (request_id is None or body.revision_version is None or body.switch_only
                or not body.message.strip()):
            raise AppError("CHAT_REVISION_INVALID", "请提交修改指令、请求标识和草稿版本", 422)
    elif body.revision_version is not None:
        raise AppError("CHAT_REVISION_INVALID", "此会话未绑定待修改的题目", 422)
    if (not s.bank_id and not revision and _turn_mode(s, body) != "data"
            and not incoming.files and not body.images and not _has_files(db, s)):
        raise AppError("DOCUMENT_REQUIRED", "请添加附件或选择知识库文档", 422)
    run_id = None
    request_error = None
    try:
        with conversation_turn(session_id):
            api_key = _message_api_key(db, s, user_id, _turn_mode(s, body)) if request_id is None else None
            interrupted_stage = s.run_stage if s.run_status == "interrupted" else ""
            claim = _begin_run(
                db, session_id, user_id, auth_version=auth_version, request_id=request_id,
                sid=incoming.sid, revision_version=body.revision_version,
                retry_of=str(body.retry_of) if body.retry_of else None, body=body,
            )
            if isinstance(claim, ChatRequest):
                return _replay_request(db, s, user, claim)
            run_id = claim.run_id
            assert run_id is not None
            bind_run_id(run_id)
            return _send_message(
                session_id, body, db, claim, user_id, run_id, interrupted_stage, api_key,
                auth_version=auth_version, sid=incoming.sid, files=incoming.files,
            )
    except AppError as exc:
        if (incoming.files or body.images or body.retry_of or body.source_clarification_id
                or body.mode_suggestion_id or body.original_shortage_confirmation):
            request_error = exc
        raise
    except chat_attachments.AttachmentError as exc:
        request_error = AppError(exc.code, exc.message, 422)
        raise request_error from exc
    finally:
        if run_id is not None:
            db.rollback()
            _end_failed_run(session_id, run_id, request_error)


def _message_api_key(db: Session, s: ChatSession, user_id: str, mode: str) -> str:
    if not _has_files(db, s):
        _validate_turn(db, s, mode)
    api_key = get_effective_deepseek_key(db, user_id)
    if not api_key:
        raise AppError(
            "DEEPSEEK_KEY_MISSING", "尚未配置 DeepSeek API Key，请到个人中心 → API 配置中填写", 400,
        )
    return api_key


def _lock_turn(
    db: Session, session_id: str, user_id: str, auth_version: int, run_id: str, stage: str,
    sid: str, mode: str,
) -> ChatSession:
    db.rollback()
    auth.assert_version(db, user_id, auth_version, sid=sid)
    rag_settings.assert_mutations_allowed(db)
    changed = _current_run(db, session_id, run_id).filter(ChatSession.user_id == user_id).update(
        {"run_stage": stage}, synchronize_session=False,
    )
    if not changed:
        raise ChatCanceled
    session = db.get(ChatSession, session_id, populate_existing=True)
    if session is None:
        raise ChatCanceled
    if mode != "attachment":
        _validate_turn(db, session, mode)
    return session


def _save_attachment_message(
    db: Session, session_id: str, user_id: str, auth_version: int, run_id: str,
    body: ChatMessageMetadata, files: Sequence[UploadFile | chat_attachments.AttachmentInput],
    mineru_token: str, sid: str, mode: str,
) -> tuple[str, _AttachmentTurnInput]:
    def check_canceled() -> None:
        if _is_canceled(session_id, run_id):
            raise ChatCanceled

        with SessionLocal() as reader:
            auth.assert_session(reader, user_id, auth_version, sid)

    message_id = new_id("msg")
    _write_progress(session_id, run_id, 1, "正在提取附件")
    with chat_attachments.prepare_attachments(files, mineru_token, check_canceled) as prepared:
        session = _lock_turn(db, session_id, user_id, auth_version, run_id, "正在收录附件", sid, "attachment")
        request = db.get(ChatRequest, (session_id, str(body.request_id)))
        if request is None or request.run_id != run_id:
            raise ChatCanceled
        db.add(ChatMessage(id=message_id, session_id=session_id, role="user", content=body.message,
                           mode="data" if mode == "data" else None))
        frozen = _freeze_attachment_input(body, session)
        request.user_message_id = message_id
        request.input_json = frozen.model_dump_json()
        session.last_message_at = utcnow()
        db.flush()
        promoted = chat_attachments.promote_attachments(prepared, session.id, message_id)
        try:
            db.add_all(promoted)
            db.commit()
        except BaseException:
            db.rollback()
            # 提交结果不明时保留已绑定的原件。
            with SessionLocal() as reader:
                if reader.get(ChatMessage, message_id) is None:
                    chat_attachments.cleanup_attachments(promoted)
            raise
    return message_id, frozen


def _freeze_attachment_input(
    body: ChatMessageMetadata, session: ChatSession, *, include_history: bool = True,
    suggestion_id: UUID | None = None,
) -> _AttachmentTurnInput:
    return _AttachmentTurnInput(
        body=body.model_copy(update={
            "images": body.images if suggestion_id is not None else [],
            "retry_of": None, "request_id": None, "switch_only": False,
            "mode_suggestion_id": None, "source_clarification_id": None,
            "mode": body.mode if "mode" in body.model_fields_set else _normalize_stored_mode(session.mode),
        }),
        slot_state=_read_slots(session), session_mode=session.mode,
        include_history=include_history, mode_suggestion_id=suggestion_id,
    )


def _saved_attachment_input(
    db: Session, session_id: str, message_id: str, body: ChatMessageMetadata,
    request_id: UUID | None,
) -> tuple[ChatMessageMetadata, tuple[str, ...]]:
    try:
        images = chat_attachments.load_named_message_images(db, session_id, message_id)
    except FileNotFoundError as exc:
        raise AppError("CHAT_ATTACHMENT_NOT_FOUND", "原始附件文件不存在", 404) from exc
    restored = body.model_copy(update={
        "images": [url for _, url in images] or body.images, "request_id": request_id,
    })
    return restored, tuple(filename for filename, _ in images)


def _send_message(
    session_id: str, body: ChatMessageMetadata, db: Session, s: ChatSession,
    user_id: str, run_id: str, interrupted_stage: str, api_key: str | None,
    *, auth_version: int, sid: str, files: Sequence[UploadFile] = (),
) -> ChatMessageResponse:
    """持有会话执行权直至当前消息确认停止或完成。"""
    mode = _turn_mode(s, body)
    if body.retry_of:
        retry = db.get(ChatRequest, (session_id, str(body.request_id)))
        assert retry is not None and retry.input_json
        mode = _turn_mode(s, _AttachmentTurnInput.model_validate_json(retry.input_json).body)
    source = (None, None) if mode == "data" else (s.bank_id, s.document_id)
    run = GenerationRun(
        RunEntrypoint.CONVERSATION, user_id, *source, session_id=session_id,
    )
    with run.observe(db):
        try:
            if _is_canceled(session_id, run_id):
                raise ChatCanceled
            if api_key is None:
                api_key = _message_api_key(db, s, user_id, "data" if files or body.images else mode)
            message_id = None
            saved_input = None
            image_filenames: tuple[str, ...] = ()
            is_retry = body.retry_of is not None
            request_id = body.request_id
            legacy_images = (
                chat_attachments.legacy_image_inputs(body.images)
                if not body.switch_only and body.revision_version is None else []
            )
            originals = files or legacy_images
            if originals:
                token = get_effective_mineru_token(db, user_id) if files else ""
                db.rollback()
                message_id, saved_input = _save_attachment_message(
                    db, session_id, user_id, auth_version, run_id, body, originals, token, sid, mode,
                )
            elif body.retry_of:
                request = db.get(ChatRequest, (session_id, str(request_id)))
                assert request is not None and request.user_message_id and request.input_json
                message_id = request.user_message_id
                saved_input = _AttachmentTurnInput.model_validate_json(request.input_json)
            if message_id is not None and saved_input is not None:
                body, image_filenames = _saved_attachment_input(
                    db, session_id, message_id, saved_input.body, request_id,
                )
            return _run_message(
                db, s, body, api_key, run_id, run=run, user_id=user_id, auth_version=auth_version,
                sid=sid, image_filenames=image_filenames,
                interrupted_stage=interrupted_stage, user_message_id=message_id,
                reuse_attachments=bool(saved_input and not originals
                                       and body.original_shortage_confirmation is None),
                use_selected_mode_if_blank=bool(files),
                retry_input=saved_input if is_retry else None,
            )
        except ChatCanceled:
            db.rollback()
            try:
                run.cancel()
            except RunConflictError:
                # 删除会话可能刚将旧快照改为 unknown；重读后确认取消。
                run.cancel()
            saved = (
                db.get(ChatRequest, (session_id, str(body.request_id))) if body.request_id else None
            )
            return _paused_turn(db, db.get(ChatSession, session_id, populate_existing=True), saved)


def _resume_message(
    db: Session, session_id: str, user_id: str, auth_version: int, run_id: str,
    body: ChatMessageMetadata, suggestion: _ModeSuggestion, sid: str,
) -> tuple[ChatMessageMetadata, tuple[str, ...]]:
    session = _lock_turn(db, session_id, user_id, auth_version, run_id, "正在恢复原消息", sid, "attachment")
    resumed = suggestion.body.model_copy(update={"mode": body.mode})
    if body.request_id is not None:
        request = db.get(ChatRequest, (session_id, str(body.request_id)))
        if request is None or request.run_id != run_id:
            raise ChatCanceled
        request.user_message_id = suggestion.message_id
        request.input_json = _freeze_attachment_input(
            resumed, session, include_history=False, suggestion_id=suggestion.id,
        ).model_dump_json()
    db.commit()
    return _saved_attachment_input(db, session_id, suggestion.message_id, resumed, body.request_id)

def _run_message(
    db: Session, s: ChatSession, body: ChatMessageMetadata, api_key: str, run_id: str,
    *, run: GenerationRun, user_id: str, auth_version: int, sid: str, interrupted_stage: str = "",
    user_message_id: str | None = None,
    reuse_attachments: bool = False, use_selected_mode_if_blank: bool = False,
    retry_input: _AttachmentTurnInput | None = None,
    image_filenames: tuple[str, ...] = (),
) -> ChatMessageResponse:
    session_id, bank_id, document_id = s.id, s.bank_id, s.document_id
    auth.assert_session(db, user_id, auth_version, sid)
    user = db.get(User, user_id, populate_existing=True)
    if user is None or user.auth_version != auth_version or user.status != "active":
        raise AppError("SESSION_REVOKED", "认证状态已变更，请重新登录", 401)
    base_mode = retry_input.session_mode if retry_input is not None else s.mode
    stored_slots = _read_slots(s)
    slots = dict(retry_input.slot_state) if retry_input is not None else dict(stored_slots)
    slots.pop(_MODE_SUGGESTION, None)
    stored_files = slots.get("_selected_files")
    previous_files = tuple(item for item in stored_files if isinstance(item, str)) if isinstance(
        stored_files, list,
    ) else ()
    state = _TurnState(
        slots=normalize_difficulty_slots(slots), mode=_normalize_stored_mode(base_mode),
        auth_version=auth_version, sid=sid,
        preserve_session_state=retry_input.preserve_session_state if retry_input else False,
    )
    if s.question_revision_json is not None:
        return _run_question_revision(db, user, s, body, state, api_key, run_id, user_id)

    requested_mode = body.mode if "mode" in body.model_fields_set else state.mode
    doc = None
    if requested_mode != "data" and s.bank_id:
        doc = _history_document(db, s)
        db.refresh(s)
        db.refresh(user)
    doc_name = doc.name if doc else ""
    has_original = doc is not None and doc.original_version is not None
    qa_source = "original" if doc and has_original and not doc.simplified_version else "simplified"
    suggestion = _current_mode_suggestion(db, s, stored_slots) if body.switch_only else None
    legacy_message = (
        s.pending_message if body.switch_only and body.mode_suggestion_id is None
        and suggestion is None and s.pending_user_message_id is None else None
    )
    legacy_images = json.loads(s.pending_images_json or "[]") if legacy_message is not None else []
    if suggestion is not None and product_mode(suggestion.mode) != product_mode(requested_mode):
        suggestion = None
    if body.mode_suggestion_id is not None and (
        suggestion is None or body.mode_suggestion_id != suggestion.id
    ):
        raise AppError("CHAT_MODE_SUGGESTION_STALE", "模式建议已更新，请重新查看会话", 409)
    state.continuing_mode_suggestion = suggestion is not None or legacy_message is not None or (
        retry_input is not None and retry_input.mode_suggestion_id is not None
    )
    source_selection = body.source_clarification_id is not None
    if source_selection:
        pending_source = chat_flow.pending_source_clarification(state.slots)
        if (product_mode(state.mode) != "generate" or product_mode(requested_mode) != "generate"
                or pending_source is None or body.source_clarification_id != pending_source.id
                or body.source_mode not in pending_source.choices):
            raise AppError("CHAT_SOURCE_CLARIFICATION_STALE", "取材追问已更新，请重新查看会话", 409)
    mode_changed = product_mode(requested_mode) != product_mode(state.mode)
    state.mode = requested_mode
    if mode_changed:
        state.slots = {}

    def base_result(**overrides) -> dict:
        out = {"reply": "", "questions": [], "done": False, "slot_state": state.slots,
               "kind": "reply", "mode": state.mode, "mode_changed": mode_changed,
               "confirm": None, "batch_id": None}
        out.update(overrides)
        return out

    # 技能只消费已加载的标量快照；脱离 Session 后 rollback 不会使属性访问重新借连接。
    # 运行状态在 _begin_run 中已提交，本段尚未添加业务写入。
    db.expunge(s)
    db.expunge(user)
    db.rollback()
    switch_prefix = ""
    if suggestion is not None:
        body, image_filenames = _resume_message(
            db, session_id, user_id, state.auth_version, run_id,
            body.model_copy(update={"mode": requested_mode}), suggestion, state.sid,
        )
        user_message_id, reuse_attachments = suggestion.message_id, True
        use_selected_mode_if_blank = True
    elif legacy_message is not None:
        body = body.model_copy(update={
            "message": legacy_message, "images": legacy_images, "switch_only": False,
        })
    elif body.switch_only:
        if state.mode != "data" and doc is None and not _has_files(db, s):
            raise AppError("DOCUMENT_REQUIRED", "请添加可用附件或选择有权访问的教材", 422)
        if state.mode != "data" and _has_files(db, s) and (
            slots.get("_attachment_only") or doc is None
        ):
            state.attachment_only = True
            if slots.get("_attachment_only"):
                state.selected_files = previous_files
            else:
                state.slots = {}
        result = base_result(
            reply=(f"已切换到「{mode_label(state.mode)}」模式。"
                   + (f"{interrupted_stage}；请重新发送需求文字和图片。"
                      if interrupted_stage else "请继续。")),
            done=True, mode_changed=mode_changed,
        )
        return _commit_turn(db, session_id, user_id, bank_id, document_id, run_id, body,
                            state, result)
    if suggestion is not None or legacy_message is not None:
        switch_prefix = f"已切换到「{mode_label(state.mode)}」模式，接着处理你刚才的需求。\n\n"

    def check_canceled() -> None:
        if _is_canceled(session_id, run_id):
            raise ChatCanceled

    wants_files = state.mode == "data"
    current_files = False
    if state.mode != "data":
        has_files = _has_files(db, s)
        current_files = bool(user_message_id and db.scalar(select(ChatAttachment.id).where(
            ChatAttachment.session_id == s.id, ChatAttachment.message_id == user_message_id,
        ).limit(1)))
        text = body.message
        book = r"(?:教材|知识库|所选文档|选中.{0,2}文档)"
        exclusive = r"(?:只|仅)(?:使用|用|按|根据|参考|依据|看|从|基于)?"
        files_only = bool(re.search(
            exclusive + r"(?:本轮|本次|我)?(?:附件|上传|截图|图片)|(?:不用|不要|忽略|排除|不参考|不使用).{0,3}" + book, text,
        ))
        excludes_screenshot = chat_flow.screenshot_reference(
            text, current_images=bool(body.images),
        ) == "exclude"
        book_only = declines_all_attachments(text) or bool(re.search(exclusive + book, text))
        if excludes_screenshot and not current_files and not re.search(r"附件|文档|上传", text):
            book_only = True
        wants_book = not files_only and bool(re.search(book, text))
        explicit_files = bool(re.search(
            r"附件|上传|截图|\.(?:pdf|docx|markdown|md|png|webp|jpe?g)(?![a-z0-9])", text, re.I,
        ))
        if doc and not current_files and previous_files and re.search(
            r"(?:不要用|不用|忽略|排除)\s*附件", text,
        ):
            remaining, _ = select_turn_files(
                session_id, user_id, user_message_id, text, previous_files,
                include_history=True, exclude_images=excludes_screenshot,
            )
            if not remaining:
                book_only = True
        changed_scope = bool(re.search(r"改考|改为考|换成考", text))
        wants_files = not book_only and (
            current_files or bool(body.images) or files_only or explicit_files
            or (not wants_book and (doc is None or (bool(previous_files) and not changed_scope)))
        )
        if wants_files and not has_files and (files_only or explicit_files):
            raise AppError("DOCUMENT_REQUIRED", "请先添加指定的附件", 422)
        if (not current_files and not explicit_files and not files_only
                and slots.get("_selected_files") and not slots.get("_attachment_only") and doc):
            wants_book = True
        state.attachment_only = has_files and wants_files and not wants_book
        if not state.attachment_only and not doc:
            raise AppError("DOCUMENT_REQUIRED", "请添加可用附件或选择有权访问的教材", 422)
        if state.attachment_only:
            doc_name, has_original, qa_source = "会话附件", False, "simplified"
            if bank_id and not slots.get("_attachment_only"):
                state.slots = {key: value for key, value in state.slots.items()
                               if key in ("types", "difficulty", "count")}
            s.bank_id = s.document_id = None
        elif slots.get("_attachment_only"):
            state.slots = {key: value for key, value in state.slots.items()
                           if key in ("types", "difficulty", "count", "question_requirements",
                                      "scope", "source_mode", "allowed_sources")}
        if not wants_files:
            body = body.model_copy(update={"images": []})
    data_only = state.attachment_only and bank_id is not None
    if state.mode == "data" and bank_id is not None:
        with SessionLocal() as reader:
            data_only = _history_document(reader, s) is None

    def check_context_access() -> None:
        with SessionLocal() as reader:
            try:
                auth.assert_version(reader, user_id, state.auth_version, sid=state.sid)
                if bank_id is not None and not data_only:
                    assert document_id
                    generation.validate_resources(reader, user_id, bank_id, document_id)
            except AppError as exc:
                if exc.status_code == 401:
                    raise
                raise ChatCanceled from exc

    _write_progress(session_id, run_id, 1, "正在准备")
    confirmation = body.original_shortage_confirmation
    shortage_choice = confirmation.choice if confirmation is not None else None
    prior_shortage = None
    if confirmation is not None:
        card = db.get(ChatMessage, confirmation.message_id)
        if card is None or not card.original_shortage_json:
            raise ChatCanceled
        prior_shortage = json.loads(card.original_shortage_json)
        db.rollback()
    state.conversation_context = ConversationContextManager(
        db, s, user_message_id=user_message_id, is_retry=retry_input is not None,
        data_only=data_only, attachment_only=state.attachment_only,
        cancel_check=check_canceled, check_access=check_context_access,
    )
    history = state.conversation_context.prepare(api_key, body.message)
    confirms_parent = product_mode(state.mode) == "generate" and chat_flow.confirms_knowledge_only(
        state.slots, body.message, body.source_mode,
    )
    repeats_source = product_mode(state.mode) == "generate" and chat_flow.repeats_source_prompt(
        state.slots, body.message, body.source_mode,
    )
    detected = (
        run_checked(
            check_canceled, detect_intent, body.message, state.mode,
            api_key=api_key, cancel_check=check_canceled, history=history, doc_name=doc_name,
        )
        if not (shortage_choice or confirms_parent or source_selection
                or state.continuing_mode_suggestion or repeats_source)
        and (body.message.strip() or not (use_selected_mode_if_blank or reuse_attachments))
        else {"intent": state.mode, "confidence": "high"}
    )
    history = state.conversation_context.prepare(api_key, body.message)
    suggested = product_mode(detected["intent"])
    cross_mode = suggested in MODES and suggested != product_mode(state.mode)
    if cross_mode and detected["confidence"] == "high":
        state.mode_suggestion = _ModeSuggestion.model_validate({
            "id": uuid4(), "mode": suggested, "message_id": user_message_id or new_id("msg"),
            "body": body.model_copy(update={"images": [], "request_id": None, "retry_of": None}),
        })
        result = base_result(
            reply=(f"当前处于「{mode_label(state.mode)}」模式，而你的需求看起来是「{mode_label(suggested)}」"
                   f"（{detected.get('reason', '')}）。请点击输入框上方的分段控制器切换到"
                   f"「{mode_label(suggested)}」，切换后我会自动接续处理。"),
            kind="mode_mismatch", suggested_template=suggested,
        )
        return _commit_turn(db, session_id, user_id, bank_id, document_id, run_id, body,
                            state, result, user_message_id=user_message_id)
    if cross_mode and detected.get("need_confirm"):
        result = base_result(
            reply=(f"你的需求不太确定，可能属于「{mode_label(suggested)}」"
                   f"（{detected.get('reason', '')}）。如果是，请点上方分段控制器切换到"
                   f"「{mode_label(suggested)}」；否则请补充说明，"
                   f"我会继续按「{mode_label(state.mode)}」模式处理。"),
            kind="mode_confirm", suggested_template=suggested,
        )
        return _commit_turn(db, session_id, user_id, bank_id, document_id, run_id, body,
                            state, result, user_message_id=user_message_id)

    exclude_images = chat_flow.screenshot_reference(
        body.message, current_images=bool(body.images),
    ) == "exclude"
    if (product_mode(state.mode) == "generate"
            and chat_flow.screenshot_reference(body.message) == "exclude"):
        for field in ("image_note", "image_exercise", "screenshot_scope"):
            state.slots.pop(field, None)
        current_reference = chat_flow.screenshot_reference(
            body.message, current_images=bool(body.images),
        )
        if current_reference == "exclude":
            body = body.model_copy(update={"images": []})
            image_filenames = ()
    hyde_text = None
    include_history = retry_input.include_history if retry_input else not reuse_attachments
    attachment_context = AttachmentContext()
    allowed_ids = None
    if wants_files and state.mode != "data":
        allowed_ids, selected_images = select_turn_files(
            session_id, user_id, user_message_id, body.message, previous_files,
            include_history=include_history, exclude_images=exclude_images,
        )
        state.selected_files = tuple(sorted(allowed_ids or ()))
        reuse_transcript = (
            not current_files and state.mode in ("generate", "creative")
            and state.slots.get("image_exercise") and set(previous_files) == allowed_ids
        )
        if (selected_images or body.images) and not reuse_transcript:
            try:
                images = [
                    pair for mid in dict.fromkeys(mid for mid, _ in selected_images)
                    for pair in chat_attachments.load_named_message_images(
                        db, session_id, mid, {key for _, key in selected_images},
                    )
                ]
            except FileNotFoundError as exc:
                raise AppError("CHAT_ATTACHMENT_NOT_FOUND", "原始图片不存在", 404) from exc
            image_filenames = tuple(name for name, _ in images)
            body = body.model_copy(update={"images": [url for _, url in images]})
    if wants_files:
        attachment_context = resolve_attachment_context(
            session_id, user_id, user_message_id, body.message, api_key, check_canceled,
            include_history=include_history,
            prefer_history=state.mode != "data" and not current_files,
            allowed_ids=allowed_ids,
            slot_state=state.slots if include_history and state.mode in ("generate", "creative")
            else None,
        )
        if (state.mode != "data" and not attachment_context.text and not body.images
                and not state.slots.get("image_exercise")):
            return _commit_turn(
                db, session_id, user_id, bank_id, document_id, run_id, body, state,
                base_result(reply="没有读到指定的附件材料，请重新上传、补充材料或调整范围。"),
                user_message_id=user_message_id, run=run,
            )
    if not (source_selection or confirms_parent or state.continuing_mode_suggestion
            or repeats_source or attachment_context.fresh_text or user_message_id) and (
        detected.get("intent") == "smalltalk" or (
            not attachment_context.text and detected.get("intent") == "unknown"
            and detected.get("confidence") in ("low", "mid")
        )
    ):
        reply = detected.get("reply") or run_checked(
            check_canceled, answer_casually, state.mode, doc_name, history, body.message,
            api_key, cancel_check=check_canceled,
        )
        return _commit_turn(
            db, session_id, user_id, bank_id, document_id, run_id, body, state,
            base_result(reply=switch_prefix + reply, done=detected.get("intent") != "unknown"), run=run,
        )

    if product_mode(state.mode) == "generate":
        state.slots = question_turn.migrate_legacy_question_state(
            state.slots, retry_input.chapter_plan if retry_input else None,
        )

    checkpoint = retry_input.generation_plan if retry_input is not None else None
    if checkpoint is not None:
        if (checkpoint.bank_id, checkpoint.document_id) != (s.bank_id or "", s.document_id or ""):
            raise AppError("CHAT_RETRY_PLAN_STALE", "已保存计划不属于当前教材", 409)
        state.slots["question_plan"] = checkpoint.plan.model_dump(mode="json")
        state.slots["question_requirements"] = checkpoint.plan.requirements.model_dump(mode="json")
    task_action: Literal["continue", "new"] | None = checkpoint.task_action if checkpoint else None
    checkpoint_message = False

    def plan_ready(payload: dict) -> None:
        nonlocal task_action
        action = payload.get("task_action")
        task_action = "new" if action == "new" else "continue" if action == "continue" else None

    def execute_generation(current: ChatContext) -> dict:
        if checkpoint is None:
            return get_skill(state.mode).run(current)
        payload = {
            "question_plan": checkpoint.plan.model_dump(mode="json"),
            "_canonical_requirements": checkpoint.plan.requirements.model_dump(mode="json"),
            "task_action": checkpoint.task_action,
        }
        execute = run_creative if state.mode == "creative" else run_generate
        return execute(replace(current, extracted_slots=payload))

    last_progress = 0

    def progress(percent: int, stage: str) -> None:
        nonlocal last_progress
        last_progress = max(last_progress, min(99, max(0, percent)))
        _write_progress(session_id, run_id, last_progress, stage)

    def begin_generation(params: GenerateParams) -> None:
        nonlocal user_message_id, checkpoint_message
        if prior_shortage is not None:
            params.source_version = prior_shortage.get("source_version")
            params.original_version = params.source_version
            params.simplified_version = prior_shortage.get("simplified_version")
        elif not state.attachment_only and params.original_version is None:
            with SessionLocal() as reader:
                assert bank_id and document_id
                doc = generation.validate_resources(reader, user_id, bank_id, document_id)
                generation.pin_sources(doc, params)
        # 会话的每轮消息有 run_id，台账只在真正决定出题时受理。
        saved_message_id = _begin_generation(
            session_id, user_id, run_id, run, params, auth_version=state.auth_version,
            sid=state.sid, task_action=task_action,
            frozen_input=_freeze_attachment_input(body, s),
            message_text=_user_message_text(body),
        )
        if saved_message_id is not None:
            checkpoint_message = (
                user_message_id is None and not body.switch_only
                and body.source_clarification_id is None and state.mode_suggestion is None
                and body.original_shortage_confirmation is None
            )
            user_message_id = saved_message_id

    def save_pdf_evidence(items: list[dict]) -> None:
        with SessionLocal() as writer:
            auth.assert_version(writer, user_id, state.auth_version, sid=state.sid)
            current = _current_run(writer, session_id, run_id).filter(
                ChatSession.user_id == user_id,
            ).update({"run_status": ChatSession.run_status}, synchronize_session=False)
            if not current:
                raise ChatCanceled()
            request = writer.scalar(select(ChatRequest).where(
                ChatRequest.session_id == session_id, ChatRequest.run_id == run_id,
            ))
            if request is not None:
                frozen = (_AttachmentTurnInput.model_validate_json(request.input_json)
                          if request.input_json else _freeze_attachment_input(body, s))
                frozen.pdf_evidence = [PdfEvidence.model_validate(item) for item in items]
                request.input_json = frozen.model_dump_json()
            writer.commit()

    db.rollback()
    ctx = ChatContext(
        db=db, user=user, session=s, doc_name=doc_name, message=body.message,
        history=history, slot_state=state.slots, existing_stems=body.existing_stems,
        existing_questions=body.existing_questions,
        api_key=api_key, hyde_text=hyde_text, images=body.images,
        image_filenames=image_filenames,
        progress_cb=progress, cancel_check=lambda: _is_canceled(session_id, run_id),
        on_generate=begin_generation,
        on_plan=plan_ready,
        attachment_context=attachment_context,
        source_mode=body.source_mode, source_selection=source_selection,
        screenshot_message_id=user_message_id,
        task_id=run_id, check_access=check_context_access,
        shortage_choice=shortage_choice, qa_source=qa_source, has_original=has_original,
        pdf_evidence=([item.model_dump(mode="json") for item in retry_input.pdf_evidence]
                      if retry_input else state.slots.get("_pdf_evidence", [])),
        on_pdf_evidence=save_pdf_evidence,
        restoring_pdf_evidence=retry_input is not None,
    )
    generating = product_mode(state.mode) == "generate"
    trace_id = None
    if generating:
        try:
            trace_id = claim_trace(user_id, session_id, run_id)
        except RedisError:
            logger.warning("question_trace_claim_unavailable")
    trace_context = active_question_trace(trace_id, user_id) if trace_id else nullcontext(None)
    with trace_context as trace:
        if generating:
            prepared = question_turn.prepare_question_turn(
                ctx, state.mode, execute=execute_generation, cancel_check=check_canceled,
                review_progress=lambda _percent, stage: progress(last_progress, stage),
                keep_slots_on_failure=confirms_parent or source_selection,
                prior_shortage=prior_shortage,
            )
            result = base_result(
                reply=prepared.reply, slot_state=prepared.slots, done=prepared.done,
                original_shortage=prepared.shortage, approved_originals=prepared.approved_originals,
                delivery_status=prepared.delivery_status, delivery_reason=prepared.delivery_reason,
                chapter_delivery=prepared.chapter_delivery,
            )
            params, questions, groups = prepared.params, prepared.questions, prepared.groups
            failure_code = prepared.failure_code
        else:
            params, questions, groups = None, [], []
            failure_code = None
            try:
                result = base_result(**get_skill(state.mode).run(ctx))
            except LLMError as exc:
                observe_failure(exc, "chat", terminal=True)
                failure_code = error_code(exc)
                result = base_result(reply=friendly_error(exc))
            if result.get("generation_error") is not None:
                failure_code = RunErrorCode(result["generation_error"])
        if switch_prefix:
            result["reply"] = switch_prefix + (result["reply"] or "")
        capture_sample = capture_enabled()
        candidate_ids = [q.id for q in questions] if trace or capture_sample else None
        with trace_stage("delivery.commit") as delivery:
            response = _commit_turn(
                db, session_id, user_id, bank_id, document_id, run_id, body, state, result,
                params=params, hyde_text=hyde_text, questions=questions, run=run,
                failure_code=failure_code, user_message_id=user_message_id,
                checkpoint_message=checkpoint_message,
            )
            if trace is not None:
                delivery.update(
                    delivery_status=response.delivery_status, delivery_reason=response.delivery_reason,
                    batch_id=response.batch_id, delivered=len(response.questions),
                )
                if response.error or response.delivery_status == "failed":
                    trace.finish("failed")
                if response.error:
                    delivery["error_code"] = response.error.code
                if response.batch_id and candidate_ids is not None:
                    for candidate_id, question in zip(candidate_ids, questions):
                        with trace_stage("delivery.question", candidate_id=candidate_id,
                                         question_id=question.id):
                            pass
        record_question_delivery(groups)
        if candidate_ids is not None and response.batch_id is not None and capture_sample:
            capture_delivery(candidate_ids, questions, groups=groups)
        return response


def _run_question_revision(
    db: Session, user: User, session: ChatSession, body: ChatMessageMetadata,
    turn: _TurnState, api_key: str, run_id: str, user_id: str,
) -> ChatMessageResponse:
    revision = chat_question_revision.read_state(db, session, user)
    assert revision is not None
    chat_question_revision.require_version(revision, body.revision_version)
    session_id = session.id
    bank_id, document_id = session.bank_id, session.document_id
    previous = revision.preview.question
    base = Question.model_construct(
        id=previous.id, type=previous.type, score=previous.score, difficulty=previous.difficulty,
        stem=previous.stem, options=[OptionItem.model_validate(item) for item in previous.options],
        answer=previous.answer, analysis=previous.analysis, knowledgePoint=previous.knowledge_point,
    )
    db.rollback()

    def check_canceled() -> None:
        if _is_canceled(session_id, run_id):
            raise ChatCanceled

    _write_progress(session_id, run_id, 20, "正在修改并验收题目")
    candidate, reason = question_revision.revise_question(
        db, base=base, instruction=body.message, user_id=user_id, bank_id=bank_id or "",
        document_id=document_id or "", api_key=api_key, cancel_check=check_canceled, images=body.images,
    )
    check_canceled()
    result = {
        "reply": "修改通过审核，可以继续修改或保存到原题。" if candidate is not None
        else f"本轮修改未通过审核（{reason}），已保留上一份预览。",
        "slot_state": turn.slots, "questions": [], "done": True,
    }
    return _commit_turn(
        db, session_id, user_id, bank_id, document_id, run_id, body, turn, result,
        revision_candidate=candidate,
    )


def _commit_turn(
    db: Session, session_id: str, user_id: str, bank_id: str | None, document_id: str | None,
    run_id: str, body: ChatMessageMetadata, state: _TurnState, result: dict, *,
    params: GenerateParams | None = None, hyde_text: str | None = None,
    questions: list[Question] | None = None, run: GenerationRun | None = None,
    failure_code: RunErrorCode | None = None, user_message_id: str | None = None,
    revision_candidate: Question | None = None,
    checkpoint_message: bool = False,
) -> ChatMessageResponse:
    """所有模型已完成后，锁内重新验证 run 和资源，单次提交整轮结果。"""
    s = _lock_turn(db, session_id, user_id, state.auth_version, run_id, "正在保存", state.sid,
                   "attachment" if state.attachment_only else state.mode)
    if s.bank_id != bank_id or s.document_id != document_id:
        raise ChatCanceled
    failed = failure_code is not None and failure_code != RunErrorCode.NEED_CONFIRM
    if "delivery_status" not in result:
        result["delivery_status"] = (
            "failed" if failed else "complete" if result.get("done") else "waiting_input"
        )
    if "delivery_reason" not in result:
        result["delivery_reason"] = (
            failure_code.value if failure_code is not None else
            "completed" if result.get("done") else
            "approval_required" if result.get("confirm") else
            "mode_confirmation_required" if result.get("kind") in ("mode_mismatch", "mode_confirm")
            else "clarification_required"
        )
    if failed:
        result["done"] = False
    if state.conversation_context is not None and failure_code is None:
        state.conversation_context.publish(s)
    if state.mode == "data" and failure_code is None:
        from app.services.rag import data_results

        data_results.publish_results(db, session_id, user_id, run_id,
                                     db.info.pop("publish_data_results", None))
    if result.get("confirm"):
        result["confirm"] = data_approvals.publish_preview(
            db, result["confirm"]["id"], session_id, user_id,
        ).model_dump()
    preview = None
    if body.revision_version is not None:
        user = db.get(User, user_id)
        assert user is not None
        revision = chat_question_revision.read_state(db, s, user)
        assert revision is not None
        chat_question_revision.require_version(revision, body.revision_version)
        if revision_candidate is not None:
            revision = chat_question_revision.advance(revision, revision_candidate)
            s.question_revision_json = revision.model_dump_json()
            preview = revision.preview
    batch_id = None
    chapter_delivery = result.get("chapter_delivery")
    if params is not None and (questions or (chapter_delivery and failure_code is None)):
        batch_id = persist_batch(
            db, user_id, None if state.attachment_only else bank_id,
            None if state.attachment_only else document_id, "chat", params, hyde_text,
            questions or [], commit=False,
            run=run if run is not None and run.run_id is not None else None,
            chapter_delivery=chapter_delivery,
        ).id
        result["questions"] = [question.model_dump() for question in (questions or [])]
        if params.question_plan is not None:
            result["slot_state"]["question_plan"] = params.question_plan.model_dump(mode="json")
            question_turn.record_published_questions(result["slot_state"], questions or [])
    shortage_confirmation = body.original_shortage_confirmation
    failed_shortage = (
        shortage_confirmation is not None and shortage_confirmation.choice == "fill_with_variants"
        and failure_code == RunErrorCode.MODEL_ERROR and batch_id is None
    )
    failed_text_generation = (
        user_message_id is None and body.request_id is not None
        and not body.switch_only and body.source_clarification_id is None
        and not state.continuing_mode_suggestion and body.original_shortage_confirmation is None
        and product_mode(state.mode) == "generate" and failure_code == RunErrorCode.MODEL_ERROR
        and batch_id is None
    )
    retryable_failure = failed_text_generation or failed_shortage or (
        user_message_id is not None and failure_code is not None
        and failure_code != RunErrorCode.NEED_CONFIRM and batch_id is None
    )
    frozen_input = _freeze_attachment_input(body, s) if failed_text_generation else None
    saved_message_id = user_message_id
    parent_message_id = user_message_id
    if user_message_id and state.attachment_only:
        db.query(ChatMessage).filter_by(id=user_message_id, session_id=session_id).update(
            {"attachment_only": True},
        )
    if user_message_id is None:
        content = _user_message_text(body)
        message_id = state.mode_suggestion.message_id if state.mode_suggestion else new_id("msg")
        parent_message_id = message_id
        db.add(ChatMessage(
            id=message_id, session_id=session_id, role="user", content=content,
            mode="data" if state.mode == "data" else None,
            attachment_only=state.attachment_only, context_included=not body.switch_only,
        ))
        if (state.attachment_only or failed_text_generation or body.source_clarification_id or state.mode_suggestion
                or body.original_shortage_confirmation):
            db.flush()
            saved_message_id = message_id
    if checkpoint_message and not retryable_failure and not state.attachment_only:
        saved_message_id = None
    shortage = result.get("original_shortage")
    assistant_message_id = None
    if not retryable_failure:
        assistant_message_id = new_id("msg")
        shortage_json = None
        if shortage is not None:
            source_params = params or generation.build_params_from_slots(
                result["slot_state"], "" if state.attachment_only else s.bank_id or "",
                "" if state.attachment_only else s.document_id or "",
            )
            shortage_json = json.dumps({
                "shortage": shortage.model_dump(mode="json"),
                "approved": [q.model_dump(mode="json") for q in result.get("approved_originals", [])],
                "source_version": source_params.source_version,
                "simplified_version": source_params.simplified_version,
            })
            result["slot_state"]["original_shortage_message_id"] = assistant_message_id
        if not result["slot_state"].get("original_shortage_pending"):
            result["slot_state"].pop("original_shortage_message_id", None)
        db.add(ChatMessage(id=assistant_message_id, session_id=session_id, role="assistant",
                           content=result["reply"], batch_id=batch_id,
                           attachment_only=state.attachment_only,
                           mode="data" if state.mode == "data" else None,
                           context_reply_to_id=parent_message_id,
                           context_included=not body.switch_only,
                           original_shortage_json=shortage_json,
                           chapter_delivery_json=result["chapter_delivery"].model_dump_json()
                           if result.get("chapter_delivery") else None,
                           question_revision_json=preview.model_dump_json() if preview else None))
    preserve_session_state = failed_shortage or state.preserve_session_state or (
        state.continuing_mode_suggestion and retryable_failure
    )
    if not preserve_session_state:
        stored_slots = dict(result["slot_state"])
        if state.selected_files:
            stored_slots["_selected_files"] = state.selected_files
        else:
            stored_slots.pop("_selected_files", None)
        if state.attachment_only:
            stored_slots["_attachment_only"] = True
        else:
            stored_slots.pop("_attachment_only", None)
        if state.mode_suggestion:
            stored_slots[_MODE_SUGGESTION] = state.mode_suggestion.model_dump(mode="json")
        s.slot_state_json = json.dumps(stored_slots, ensure_ascii=False)
        s.mode = state.mode
        s.pending_message = None
        s.pending_images_json = "[]"
        s.pending_user_message_id = None
    s.last_message_at = utcnow()
    s.run_status = "failed" if failed else "done"
    s.run_progress, s.run_stage = (0, "请求未完成，请重试") if failed else (100, "")
    stored_slots = _read_slots(s)
    suggestion = _current_mode_suggestion(db, s, stored_slots)
    response = ChatMessageResponse.model_validate({
        "reply": result["reply"], "slot_state": _public_slots(stored_slots),
        "question_plan": _public_question_plan(stored_slots),
        "questions": result["questions"], "done": result["done"] and not failed_shortage,
        "delivery_status": result["delivery_status"], "delivery_reason": result["delivery_reason"],
        "batch_id": batch_id,
        "kind": result.get("kind", "reply"), "mode": _normalize_stored_mode(s.mode),
        "mode_changed": not preserve_session_state and result.get("mode_changed", False),
        "suggested_template": suggestion.mode if suggestion and result.get("kind") == "mode_mismatch"
        else result.get("suggested_template"), "confirm": result.get("confirm"),
        "revision": preview,
        "original_shortage": shortage.model_dump(mode="json") if shortage is not None else None,
        "chapter_delivery": result.get("chapter_delivery"),
        "assistant_message_id": assistant_message_id,
        "mode_suggestion_id": suggestion.id if suggestion else None,
        "pending_source_clarification": chat_flow.pending_source_clarification(stored_slots)
        if product_mode(_normalize_stored_mode(s.mode)) == "generate" else None,
    })
    if saved_message_id is not None:
        response.user_message = _stored_user_message(db, session_id, saved_message_id)
    if failed and failure_code is not None:
        diagnostic = run.diagnostic if run and failure_code == RunErrorCode.MODEL_ERROR else None
        response.error = ChatRequestError(
            code=failure_code.value, message=response.reply,
            model_error_kind=diagnostic.terminal.kind if diagnostic and diagnostic.terminal else None,
        )
    if body.request_id is not None:
        request = db.get(ChatRequest, (session_id, str(body.request_id)))
        assert request is not None and request.run_id == run_id and request.status == "running"
        request.status = "failed" if failed else "done"
        request.batch_id = batch_id
        request.user_message_id = saved_message_id
        if failed_shortage and request.input_json is None:
            frozen_input = _freeze_attachment_input(body, s)
        if frozen_input is not None:
            if request.input_json is None:
                request.input_json = frozen_input.model_dump_json()
        request.error_json = response.error.model_dump_json() if response.error else None
        request.result_json = response.model_copy(update={"questions": []}).model_dump_json(
            exclude_unset=True,
        )
        if batch_id is not None:
            response.questions = list(_saved_questions(db, s, batch_id))
    if batch_id is None and run is not None and run.run_id is not None:
        _transition_chat_ledger(
            db, session_id, user_id, run_id, RunStatus.FAILED,
            code=failure_code or RunErrorCode.NO_PERSISTABLE_QUESTIONS, diagnostic=run.diagnostic,
        )
    # 将确定的写入错误与 commit 结果不明区分；所有写入仍在同一事务中。
    db.flush()
    try:
        db.commit()
    except BaseException:
        if run is not None and run.run_id is not None:
            rollback_business(db)
            with SessionLocal() as reader:
                row = reader.get(OpsRun, run_id)
                failure_committed = (
                    batch_id is None and row is not None and row.owner_user_id == user_id
                    and row.session_id == session_id and row.status == RunStatus.FAILED
                )
            if failure_committed:
                run.committed()
            else:
                run.unknown()
        raise
    if run is not None and run.run_id is not None:
        run.committed()
        if batch_id is None:
            mark_run_error(run_id, failure_code or RunErrorCode.NO_PERSISTABLE_QUESTIONS)
    elif failed and failure_code is not None:
        mark_run_error(run_id, failure_code)
    return response


def _finish_question_revision(
    db: Session, session_id: str, user: User, version: int, *, save: bool,
) -> ChatQuestionRevision:
    user_id, auth_version = user.id, user.auth_version
    db.rollback()
    auth.assert_version(db, user_id, auth_version)
    rag_settings.assert_mutations_allowed(db)
    db.execute(update(ChatSession).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
    ).values(run_status=ChatSession.run_status))
    session = _get_session(session_id, user, db)
    if session.question_revision_json is None:
        raise AppError("CHAT_REVISION_NOT_FOUND", "此会话未绑定待修改的题目", 404)
    unfinished = db.scalar(select(ChatRequest.request_id).where(
        ChatRequest.session_id == session_id, ChatRequest.execution_finished_at.is_(None),
    ).limit(1))
    if session.run_status == "running" or unfinished is not None:
        raise AppError("CHAT_BUSY", "请等待当前修改完成或暂停", 409)
    state = chat_question_revision.RevisionState.model_validate_json(session.question_revision_json)
    target = chat_question_revision.resolve_target(db, user, state.preview.question.id, session)
    chat_question_revision.require_version(state, version)
    if save:
        chat_question_revision.save_original(db, state, target)
        db.flush()
    state = chat_question_revision.snapshot_original(db, target, version + 1)
    session.question_revision_json = state.model_dump_json()
    db.commit()
    return state.preview


@router.post(
    "/sessions/{session_id}/question-revision/save", response_model=ChatQuestionRevision,
    responses={409: {"model": ErrorResponse, "description": "原题或草稿版本已变化、题目重复，或当前轮次未结束"}},
)
def save_question_revision(
    session_id: str, body: ChatQuestionRevisionVersionBody,
    user: User = Depends(require_teacher), db: Session = Depends(get_db),
) -> ChatQuestionRevision:
    """将教师确认的有效草稿写回原题。"""
    return _finish_question_revision(db, session_id, user, body.version, save=True)


@router.post(
    "/sessions/{session_id}/question-revision/discard", response_model=ChatQuestionRevision,
    responses={409: {"model": ErrorResponse, "description": "草稿版本已变化或当前轮次未结束"}},
)
def discard_question_revision(
    session_id: str, body: ChatQuestionRevisionVersionBody,
    user: User = Depends(require_teacher), db: Session = Depends(get_db),
) -> ChatQuestionRevision:
    """放弃未保存的草稿，并重新读取当前原题。"""
    return _finish_question_revision(db, session_id, user, body.version, save=False)


@router.get("/sessions/{session_id}/confirm/{confirm_id}", response_model=ChatApprovalReceipt)
def read_operation_receipt(
    session_id: str, confirm_id: str,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> ChatApprovalReceipt:
    """只读恢复原审批状态及任务回执，不重放写操作。"""
    _get_session(session_id, user, db)
    return ChatApprovalReceipt.model_validate(
        data_approvals.read_receipt(db, user, session_id, confirm_id),
    )


@router.post("/sessions/{session_id}/confirm", response_model=ChatConfirmResponse)
def confirm_operation(
    session_id: str,
    body: ChatConfirmBody,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """数据管理高危操作确认：接受执行，拒绝取消。"""
    user_id, auth_version = user.id, user.auth_version
    _get_session(session_id, user, db)
    db.rollback()
    try:
        auth.assert_version(db, user_id, auth_version)
        s = _get_session(session_id, user, db)
        receipt = data_approvals.committed_receipt(db, body.confirm_id, s.id, user_id)
        if receipt is not None:
            return receipt
        rag_settings.assert_mutations_allowed(db)
        return decide_operation(db, user, body.confirm_id, body.accepted, session_id=s.id)
    except BaseException:
        db.rollback()
        raise


@router.get("/sessions/{session_id}/progress")
def read_generation_progress(
    session_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """SQL 进度在 Redis 丢失、过期或不可用时仍可完整读取。"""
    s = _get_session(session_id, user, db)
    if s.mode != "data" and s.bank_id:
        _history_document(db, s)
    active = s.run_status == "running"
    return {"active": active, "percent": s.run_progress if active else 0,
            "stage": s.run_stage if active or s.run_status == "interrupted" else ""}


@router.get("/sessions/{session_id}/requests/{request_id}", response_model_exclude_unset=True)
def read_chat_request(
    session_id: str,
    request_id: UUID,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ChatRequestResponse:
    """读取属于本会话的指定轮次及其已提交回复。"""
    s = _get_session(session_id, user, db)
    request = db.get(ChatRequest, (session_id, str(request_id)))
    if request is None:
        raise AppError("CHAT_REQUEST_NOT_FOUND", "对话请求不存在", 404)
    return _request_response(db, s, user, request)


def _cancel_active_run(
    db: Session, session_id: str, user_id: str, run_id: str | None,
) -> None:
    changed = db.execute(update(ChatSession).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
        ChatSession.run_status == "running", ChatSession.run_id == run_id,
    ).values(canceled_run_id=run_id, run_status="canceled",
             run_progress=0, run_stage="已收到暂停请求").returning(ChatSession.id))
    if changed.scalar_one_or_none() is not None and run_id is not None:
        session = db.get(ChatSession, session_id, populate_existing=True)
        db.execute(update(ChatRequest).where(
            ChatRequest.session_id == session_id, ChatRequest.run_id == run_id,
            ChatRequest.status == "running",
        ).values(status="canceled", result_json=_paused_response(session).model_dump_json(
            exclude_unset=True,
        )))


@router.post("/sessions/{session_id}/cancel", status_code=202, response_model_exclude_unset=True)
def cancel_generation(
    session_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: UUID | None = None,
) -> ChatRequestResponse | dict[str, bool]:
    """原子绑定当前运行的取消事实；与开始和最终提交使用同一 SQL 行锁。"""
    s = _get_session(session_id, user, db)
    target_run_id = s.run_id
    user_id, auth_version = user.id, user.auth_version
    db.rollback()
    if request_id is None:
        _cancel_active_run(db, session_id, user_id, target_run_id)
        db.commit()
        return {"canceled": True}
    auth.assert_version(db, user_id, auth_version)
    db.execute(update(ChatSession).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
    ).values(run_status=ChatSession.run_status))
    s = _get_session(session_id, user, db)
    request = db.get(ChatRequest, (session_id, str(request_id)), populate_existing=True)
    if request is None:
        request = ChatRequest(
            session_id=session_id, request_id=str(request_id), status="canceled",
            execution_finished_at=utcnow(),
            result_json=_paused_response(s).model_dump_json(exclude_unset=True),
        )
        db.add(request)
    elif request.status == "running":
        _cancel_active_run(db, session_id, user_id, request.run_id)
    db.commit()
    return _request_response(db, s, user, request)


@router.get(
    "/sessions/{session_id}/attachments/{attachment_id}", response_class=FileResponse,
    responses={
        200: {
            "description": "原始附件文件",
            "content": {"application/octet-stream": {
                "schema": {"type": "string", "format": "binary"},
            }},
        },
        404: {"model": ErrorResponse, "description": "附件不存在或不可访问"},
    },
)
def download_attachment(
    session_id: str, attachment_id: str,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> FileResponse:
    """下载当前会话所属账号的附件原件。"""
    _get_session(session_id, user, db)
    attachment = db.execute(select(ChatAttachment).where(
        ChatAttachment.id == attachment_id, ChatAttachment.session_id == session_id,
    )).scalar_one_or_none()
    if attachment is None:
        raise AppError("CHAT_ATTACHMENT_NOT_FOUND", "附件不存在", 404)
    path = chat_attachments.open_path(attachment.session_id, attachment.id)
    if not path.is_file():
        raise AppError("CHAT_ATTACHMENT_NOT_FOUND", "原始附件文件不存在", 404)
    return FileResponse(path, media_type="application/octet-stream", filename=attachment.filename,
                        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.delete("/sessions/{session_id}", status_code=204)
def delete_session(
    session_id: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _get_session(session_id, user, db)
    user_id = user.id
    db.rollback()
    db.execute(update(ChatSession).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
    ).values(run_status="canceled"))
    s = _get_session(session_id, user, db)
    observed_at = utcnow()
    db.execute(update(OpsRun).where(
        OpsRun.entrypoint == RunEntrypoint.CONVERSATION,
        OpsRun.session_id == session_id, OpsRun.owner_user_id == user_id,
        OpsRun.status.in_((RunStatus.ACCEPTED, RunStatus.RUNNING)),
    ).values(
        status=RunStatus.UNKNOWN.value, error_code=RunErrorCode.OUTCOME_UNKNOWN.value,
        last_observed_at=case(
            (OpsRun.last_observed_at > observed_at, OpsRun.last_observed_at),
            else_=observed_at,
        ),
    ).execution_options(synchronize_session=False))
    storage_session_id = s.id
    db.query(ChatMessage).filter(ChatMessage.session_id == session_id).delete()
    db.delete(s)
    db.commit()
    try:
        chat_attachments.remove_session_files(storage_session_id)
    except (OSError, ValueError):
        logger.warning("Could not remove chat attachment directory for %s", session_id)
    try:
        cache.get_redis().delete(_slot_key(session_id), _progress_key(session_id))
    except RedisError:
        pass
    return None
