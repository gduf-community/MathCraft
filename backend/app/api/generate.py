"""Read delivered question batches for the workbench."""
import json

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user
from app.errors import AppError
from app.models import Favorite, GenerationBatch, Question, User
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
    return _batch_payload(db, batch, document.name)


@router.get("/batches/{batch_id}", responses={200: {"model": LatestGenerationBatch}})
def saved_batch(
    batch_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db),
) -> dict:
    """Read one owned batch and its surviving questions in a single question query."""
    batch = db.query(GenerationBatch).filter_by(id=batch_id, user_id=user.id, status="done").first()
    if batch is None:
        raise AppError("BATCH_NOT_FOUND", "找不到出题批次", 404)
    document = generation.validate_resources(db, user.id, batch.bank_id, batch.document_id)
    return _batch_payload(db, batch, document.name)


def _batch_payload(db: Session, batch: GenerationBatch, document_name: str) -> dict:
    rows = db.query(Question).filter(Question.batch_id == batch.id).order_by(
        Question.created_at, Question.id,
    ).all()
    groups = {
        favorite.question_id: favorite.group_id
        for favorite in db.query(Favorite).filter(
            Favorite.user_id == batch.user_id, Favorite.question_id.in_([row.id for row in rows]),
        )
    }
    return {
        "batch_id": batch.id,
        **({"chapter_delivery": json.loads(batch.chapter_delivery_json)}
           if batch.chapter_delivery_json else {}),
        "questions": [
            generation.question_to_api(
                row, doc_name=document_name, starred=row.id in groups,
                favorite_group_id=groups.get(row.id),
            ) for row in rows
        ],
    }
