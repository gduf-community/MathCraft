"""Authenticated reservation and retrieval of question-generation traces."""

from fastapi import APIRouter, Depends, Path, Response
from redis.exceptions import RedisError
from sqlalchemy.orm import Session

from app.api.chat import _get_session
from app.db import get_db
from app.deps import get_current_user
from app.errors import AppError
from app.models import User
from app.schemas.auth import ErrorResponse
from app.schemas.question_trace import QuestionTraceResponse
from app.services import question_trace_store

router = APIRouter(prefix="/api", tags=["question-traces"])


@router.post(
    "/chat/sessions/{session_id}/question-traces", operation_id="arm_question_trace",
    response_model=QuestionTraceResponse, summary="预约采集下一次出题轨迹",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
               429: {"model": ErrorResponse},
               503: {"model": ErrorResponse}},
)
def arm_question_trace(
    response: Response, session_id: str = Path(min_length=1, max_length=128),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict:
    """Reserve a trace after checking the caller owns the session."""
    _get_session(session_id, user, db)
    response.headers["Cache-Control"] = "no-store"
    from app.evaluation.question_trace import deepeval_available

    if not deepeval_available():
        raise AppError("QUESTION_TRACE_DEPENDENCY_UNAVAILABLE",
                       "出题轨迹不可用，请安装后端 eval 可选依赖", 503)
    try:
        return question_trace_store.arm_trace(user.id, session_id)
    except question_trace_store.TraceLimitExceeded as exc:
        raise AppError("QUESTION_TRACE_LIMIT", "出题轨迹数量已达上限，请稍后重试", 429) from exc
    except RedisError as exc:
        raise AppError("QUESTION_TRACE_UNAVAILABLE", "出题轨迹服务暂不可用，请稍后重试", 503) from exc


@router.get(
    "/question-traces/{trace_id}", operation_id="get_question_trace",
    response_model=QuestionTraceResponse, summary="读取本人出题轨迹",
    responses={401: {"model": ErrorResponse}, 404: {"model": ErrorResponse},
               503: {"model": ErrorResponse}},
)
def get_question_trace(
    response: Response, trace_id: str = Path(min_length=1, max_length=128),
    user: User = Depends(get_current_user),
) -> dict:
    """Retrieve only a trace belonging to the authenticated user."""
    response.headers["Cache-Control"] = "no-store"
    try:
        trace = question_trace_store.get_trace(user.id, trace_id)
    except RedisError as exc:
        raise AppError("QUESTION_TRACE_UNAVAILABLE", "出题轨迹服务暂不可用，请稍后重试", 503) from exc
    if trace is None:
        raise AppError("QUESTION_TRACE_NOT_FOUND", "出题轨迹不存在或已过期", 404)
    return trace
