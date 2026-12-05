"""Read delivered question batches for the workbench."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.errors import AppError
from app.models import GenerationBatch, Question, User
from app.schemas.api import LatestGenerationBatch
from app.services import generation

router = APIRouter(prefix="/api/generate", tags=["generate"])


@router.get("/batches/latest", responses={200: {"model": LatestGenerationBatch}})
def latest_batch(
    bank_id: str = "",
    document_id: str = "",
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """恢复最近批次前重检当前资源权限；失效资料不再恢复题目。"""
    q = db.query(GenerationBatch).filter(
        GenerationBatch.user_id == user.id, GenerationBatch.status == "done"
    )
    if bank_id:
        q = q.filter(GenerationBatch.bank_id == bank_id)
    if document_id:
        q = q.filter(GenerationBatch.document_id == document_id)
    batch = q.order_by(GenerationBatch.created_at.desc()).first()
    if batch is None:
        return {"batch_id": None, "questions": []}
    try:
        document = generation.validate_resources(db, user.id, batch.bank_id, batch.document_id)
    except AppError:
        return {"batch_id": None, "questions": []}
    rows = db.query(Question).filter(Question.batch_id == batch.id).order_by(Question.created_at).all()
    return {
        "batch_id": batch.id,
        "questions": [
            generation.question_to_api(r, doc_name=document.name) for r in rows
        ],
    }
