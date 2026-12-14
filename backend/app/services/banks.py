"""题库业务：编号生成、列表载荷、成员操作、删除清理。"""
from collections.abc import Callable
import json
import logging
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
from time import sleep
from typing import TypeVar

from sqlalchemy import func
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.config import BASE_DIR, settings
from app.errors import AppError
from app.models import Bank, BankMember, Document, Favorite, Question, User
from app.models.base import new_id
from app.models.deletion import DeletionOperation
from app.services.auth import assert_version
from app.services.rag import fts, vectorstore
from app.services.rag_runtime import RuntimeSnapshot, use_snapshot
from app.services.rag_settings import assert_mutations_allowed, precheck_mutations_allowed
from app.deps import normalize_bank_role, resolve_deletion_access

logger = logging.getLogger(__name__)
_DELETE_ATTEMPTS = 3
T = TypeVar("T")


def _authorize_purge(
    db: Session, bank_id: str, actor: tuple[str, int] | None, *,
    document_id: str | None = None,
) -> None:
    """在门禁写锁内按原认证版本重新授权，拒绝竞争期间撤销的访问权。"""
    if actor is None:
        return
    actor_id, version = actor
    assert_version(db, actor_id, version)
    current_user = db.get(User, actor_id, populate_existing=True)
    if current_user is None:
        raise AppError("SESSION_REVOKED", "认证状态已变更，请重新登录", 401)
    # 删除重试通过精确匹配的持久操作及保留的 creator_id 授权。
    db.get(Bank, bank_id, populate_existing=True)
    db.query(BankMember).filter_by(bank_id=bank_id, user_id=actor_id).populate_existing().all()
    resolve_deletion_access(db, current_user, bank_id, document_id=document_id)


def _sqlite_lock_code(exc: Exception) -> int | None:
    """只识别 SQLite 原生锁竞争码，包含 BUSY_SNAPSHOT 等扩展码。"""
    if not isinstance(exc, OperationalError) or not isinstance(exc.orig, sqlite3.Error):
        return None
    code = getattr(exc.orig, "sqlite_errorcode", None)
    if isinstance(code, int) and code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return code
    return None


def _delete_transaction(db: Session, action: Callable[[RuntimeSnapshot], T]) -> T:
    """各持久阶段共用重建门禁；仅对原生 SQLite 写锁有限重试。"""
    for attempt in range(_DELETE_ATTEMPTS):
        stage = "gate"
        try:
            snapshot = assert_mutations_allowed(db)
            stage = "sql"
            result = action(snapshot)
            stage = "commit"
            db.commit()
            return result
        except Exception as exc:
            db.rollback()
            code = _sqlite_lock_code(exc)
            logger.warning("Delete failure stage=%s type=%s code=%s",
                           stage, type(exc).__name__, code)
            if isinstance(exc, vectorstore.VectorStoreError):
                raise
            if code is not None:
                if attempt + 1 >= _DELETE_ATTEMPTS:
                    raise AppError("DATABASE_BUSY", "数据库繁忙，请稍后重试删除", 503) from exc
                sleep(0.05 * (attempt + 1))
                continue
            if isinstance(exc, SQLAlchemyError):
                raise AppError("DELETION_PENDING", "删除未完成，请稍后重试", 503) from exc
            if isinstance(exc, AppError):
                raise
            raise AppError("DELETION_PENDING", "删除未完成，请稍后重试", 503) from exc
    raise AppError("DATABASE_BUSY", "数据库繁忙，请稍后重试删除", 503)


CODE_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def generate_bank_code(db: Session) -> str:
    """10 位随机编号（TK 前缀 + 8 位随机字符），冲突时重试。"""
    while True:
        code = "TK" + "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
        if not db.query(Bank.id).filter(Bank.code == code).first():
            return code


def member_count(db: Session, bank_id: str) -> int:
    return (
        db.query(func.count(BankMember.id))
        .filter(BankMember.bank_id == bank_id, BankMember.status == "active")
        .scalar()
        or 0
    )


def bank_payload(db: Session, bank: Bank, user: User) -> dict:
    member = (
        db.query(BankMember)
        .filter(BankMember.bank_id == bank.id, BankMember.user_id == user.id, BankMember.status == "active")
        .one_or_none()
    )
    creator = db.get(User, bank.creator_id)
    from app.deps import BankAccess

    deleting = bank.status != "active"
    role = "creator" if deleting and bank.creator_id == user.id else (
        normalize_bank_role(member.role) if member else "readonly"
    )
    if role == "creator" and bank.creator_id != user.id:
        role = "readonly"
    access = BankAccess(bank=bank, member=member, user=user, my_role=role) if member else None
    return {
        "id": bank.id,
        "name": bank.name,
        "code": bank.code,
        "creator": {"id": creator.id, "display_name": creator.display_name} if creator else None,
        "member_count": member_count(db, bank.id),
        "capacity": bank.capacity,
        "status": "deleting" if deleting else "active",
        "stage": "删除未完成，请继续删除以清理剩余资料" if deleting else None,
        "error_message": None,
        "source": "owned" if role == "creator" else "joined",
        "quitted": member is None and not deleting,
        **(access.capabilities() if access and not deleting else {
            "my_role": "creator" if deleting else None,
            "can_upload_document": False, "can_download_document": False,
            "can_delete_document": False, "can_manage_members": False, "can_edit_bank": False,
            "can_transfer_bank": False,
            "can_delete_bank": deleting and bank.creator_id == user.id,
        }),
    }


def member_payload(m: BankMember, u: User, me_id: str, bank: Bank) -> dict:
    role = normalize_bank_role(m.role)
    if role == "creator" and bank.creator_id != m.user_id:
        role = "readonly"
    return {
        "id": m.id,
        "user": {"id": u.id, "display_name": u.display_name, "account": u.account},
        "role": role,
        "is_creator": role == "creator",
        "is_me": u.id == me_id,
        "joined_at": m.joined_at,
    }


def create_bank(db: Session, user: User, name: str, *, commit: bool = True) -> Bank:
    """创建题库及创建者成员；组合上传可在同一事务内一起提交。"""
    bank = Bank(id=new_id("bank"), name=name, code=generate_bank_code(db), creator_id=user.id, admin_level="super")
    db.add(bank)
    db.flush()
    db.add(BankMember(id=new_id("bm"), bank_id=bank.id, user_id=user.id, role="creator", status="active"))
    if commit:
        db.commit()
        db.refresh(bank)
    else:
        db.flush()
    return bank


def _checked_artifact(root: Path, path: Path) -> Path:
    """Check ownership without following aliases into another resource's files."""
    resolved_root = root.resolve()
    lexical_root = root if path.is_relative_to(root) else resolved_root
    relative = path.relative_to(lexical_root)
    expected = resolved_root / relative
    if not relative.parts or ".." in relative.parts or path.resolve() != expected:
        raise ValueError("invalid deletion artifact path")
    return expected


def _artifact_directory(root: Path, resource_id: str) -> Path:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", resource_id):
        raise ValueError("invalid deletion resource ID")
    directory = root / resource_id
    _checked_artifact(root, directory)
    return directory


def _upload_artifact(bank_dir: Path, value: str) -> Path:
    """Resolve legacy default upload paths against the configured storage root."""
    path = Path(value)
    legacy_root = Path("data/uploads")
    if not path.is_absolute() and path.is_relative_to(legacy_root):
        path = settings.upload_path() / path.relative_to(legacy_root)
    else:
        path = BASE_DIR / path
    return _checked_artifact(bank_dir, path)


def _document_paths(doc: Document) -> list[str]:
    """Capture upload artifacts before SQL removes the document row."""
    bank_dir = _artifact_directory(settings.upload_path(), doc.bank_id)
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", doc.id):
        raise ValueError("invalid document ID")
    simplified = bank_dir / f"{doc.id}_simplified.md"
    return [
        _upload_artifact(bank_dir, doc.storage_path).as_posix(),
        (bank_dir / f"{doc.id}.pdf").as_posix(), simplified.as_posix(),
        simplified.with_suffix(".manifest.json").as_posix(),
        *(path.as_posix() for path in bank_dir.glob(f"{doc.id}_src_*.md")),
    ]


def _deletion_record(operation: DeletionOperation) -> dict:
    """Normalize legacy path arrays and reject invalid recovery records."""
    try:
        value = json.loads(operation.paths_json)
    except json.JSONDecodeError as exc:
        raise AppError("DELETION_PENDING", "删除文件记录无效，请检查恢复任务", 503) from exc
    record = value if isinstance(value, dict) else {"paths": value}
    paths = record.get("paths")
    ocr_documents = record.get("ocr_documents", [])
    if not all(isinstance(items, list) and all(isinstance(item, str) for item in items)
               for items in (paths, ocr_documents)):
        raise AppError("DELETION_PENDING", "删除文件记录无效，请检查恢复任务", 503)
    return record


def _needs_vector_cleanup(operation: DeletionOperation) -> bool:
    if operation.status == "completed":
        return False
    return _deletion_record(operation).get("all_vectors_deleted") is not True


def _legacy_bank_ocr_documents(paths: list[str], bank_dir: Path) -> set[str]:
    """Recover OCR ownership for old bank records whose SQL rows are gone."""
    document_ids = set()
    for value in paths:
        path = _upload_artifact(bank_dir, value)
        match = re.fullmatch(r"(doc_[0-9a-f]{16})(?:_.*)?\.[^.]+", path.name)
        if match:
            document_ids.add(match[1])
    return document_ids


def pending_document_payloads(db: Session, bank_id: str) -> list[dict]:
    """资料行清除后仍向有权限的原列表提供继续 DELETE 的展示载荷。"""
    items = []
    operations = db.query(DeletionOperation).filter_by(
        bank_id=bank_id, resource_type="document", status="sql_deleted",
    ).order_by(DeletionOperation.created_at.desc()).all()
    for operation in operations:
        record = _deletion_record(operation)
        paths, payload = record["paths"], record.get("document")
        if not payload:
            # 旧记录没有名称元数据；使用已持久化的路径文件名，不回传本地路径。
            name = Path(paths[0]).name if paths else operation.resource_id
            payload = {
                "id": operation.resource_id, "bank_id": bank_id, "name": name,
                "format": Path(name).suffix.lstrip(".").upper(), "size_bytes": 0,
                "page_count": None, "is_scanned": False, "chunk_count": 0,
                "ocr_status": None, "created_at": operation.created_at,
            }
        items.append({**payload, "status": "deleting", "progress": 100,
                      "stage": "资料已移除，原件清理待重试", "error_message": None})
    return items


def _prepare_deletion(
    db: Session, resource_type: str, resource_id: str, bank_id: str,
    actor: tuple[str, int] | None,
) -> str:
    """先持久化意图与不可用状态，随后才允许不可逆的向量删除。"""
    try:
        precheck_mutations_allowed(db)
        existing = db.query(DeletionOperation).filter_by(
            resource_type=resource_type, resource_id=resource_id, bank_id=bank_id,
        ).populate_existing().one_or_none()
        # 文件清理重试不再依赖 Chroma；需要访问向量时冷启动仍在门禁外。
        if existing is None or _needs_vector_cleanup(existing):
            vectorstore.get_client()
    except Exception:
        db.rollback()
        raise

    def prepare(snapshot: RuntimeSnapshot) -> str:
        _authorize_purge(db, bank_id, actor,
                         document_id=resource_id if resource_type == "document" else None)
        existing = db.query(DeletionOperation).filter_by(
            resource_type=resource_type, resource_id=resource_id, bank_id=bank_id,
        ).populate_existing().one_or_none()
        if existing is not None:
            if (existing.status == "completed"
                    and _deletion_record(existing).get("all_artifacts_deleted") is not True):
                existing.status = "sql_deleted"
            return existing.id
        if resource_type == "bank":
            bank = db.get(Bank, bank_id, populate_existing=True)
            if bank is None or bank.status != "active":
                raise AppError("NOT_FOUND", "题库不存在", 404)
            docs = db.query(Document).filter_by(bank_id=bank_id).populate_existing().all()
        else:
            doc = db.get(Document, resource_id, populate_existing=True)
            if doc is None or doc.bank_id != bank_id:
                raise AppError("NOT_FOUND", "文档不存在", 404)
            docs = [doc]
        if any(doc.status not in ("ready", "failed", "deleting") for doc in docs):
            raise AppError("DOCUMENT_PROCESSING", "资料仍在入库，请等待完成后再删除", 409)
        if resource_type == "bank":
            bank.status = "deleting"
        paths = []
        for doc in docs:
            paths.extend(_document_paths(doc))
            doc.status = "deleting"
            doc.stage = "正在删除；完成前不可使用"
        record: dict = {"paths": sorted(set(paths)), "ocr_documents": sorted(doc.id for doc in docs)}
        if resource_type == "document":
            doc = docs[0]
            record["document"] = {
                "id": doc.id, "bank_id": doc.bank_id, "name": doc.name,
                "format": doc.format, "size_bytes": doc.size_bytes,
                "page_count": doc.page_count, "is_scanned": doc.is_scanned,
                "chunk_count": doc.chunk_count, "ocr_status": doc.ocr_status,
                "created_at": doc.created_at.isoformat(),
            }
        operation = DeletionOperation(
            id=new_id("del"), resource_type=resource_type, resource_id=resource_id,
            bank_id=bank_id, status="pending", generation=snapshot.generation,
            paths_json=json.dumps(record, ensure_ascii=False),
        )
        db.add(operation)
        return operation.id

    return _delete_transaction(db, prepare)


def _delete_material_sql(db: Session, operation: DeletionOperation) -> None:
    """清理资料 SQL；历史试卷快照、学生作答不在删除范围。"""
    from app.models import DocumentChunk, GenerationBatch

    bank_id, resource_id = operation.bank_id, operation.resource_id
    by_bank = operation.resource_type == "bank"
    q = db.query(Question).filter(
        Question.bank_id == bank_id if by_bank else Question.document_id == resource_id,
    )
    q_ids = [row.id for row in q.with_entities(Question.id).all()]
    if q_ids:
        db.query(Favorite).filter(Favorite.question_id.in_(q_ids)).delete(synchronize_session=False)
    q.delete(synchronize_session=False)
    batches = db.query(GenerationBatch).filter(
        GenerationBatch.bank_id == bank_id if by_bank
        else GenerationBatch.document_id == resource_id,
    )
    batches.delete(synchronize_session=False)
    if by_bank:
        fts.delete_bank(db, bank_id)
        db.query(DocumentChunk).filter_by(bank_id=bank_id).delete(synchronize_session=False)
        db.query(Document).filter_by(bank_id=bank_id).delete(synchronize_session=False)
        db.query(BankMember).filter_by(bank_id=bank_id).delete(synchronize_session=False)
        db.query(Bank).filter_by(id=bank_id).update({"status": "deleted"},
                                                  synchronize_session=False)
    else:
        fts.delete_document(db, resource_id)
        db.query(DocumentChunk).filter_by(document_id=resource_id).delete(synchronize_session=False)
        db.query(Document).filter_by(id=resource_id).delete(synchronize_session=False)


def resume_deletion(db: Session, operation_id: str) -> None:
    """在共用重建门禁内幂等推进删除；异常留下已提交阶段供重试或启动恢复。"""
    operation = db.get(DeletionOperation, operation_id, populate_existing=True)
    if operation is None or operation.status == "completed":
        return
    if _needs_vector_cleanup(operation):
        try:
            precheck_mutations_allowed(db)
            vectorstore.get_client()
        except Exception:
            db.rollback()
            raise

    def vectors(snapshot: RuntimeSnapshot) -> None:
        operation = db.get(DeletionOperation, operation_id, populate_existing=True)
        if operation is None or not _needs_vector_cleanup(operation):
            return
        # The recorded name also covers legacy nonstandard generation IDs.
        with use_snapshot(RuntimeSnapshot(snapshot.config, operation.generation)):
            if operation.resource_type == "bank":
                vectorstore.delete_bank_collection(operation.bank_id)
            else:
                vectorstore.delete_document_chunks(operation.bank_id, operation.resource_id)
        record = _deletion_record(operation)
        record["all_vectors_deleted"] = True
        operation.paths_json = json.dumps(record, ensure_ascii=False)
        if operation.status == "pending":
            operation.status = "vectors_deleted"

    def sql(snapshot: RuntimeSnapshot) -> None:
        operation = db.get(DeletionOperation, operation_id, populate_existing=True)
        if operation is None or operation.status != "vectors_deleted":
            return
        _delete_material_sql(db, operation)
        operation.status = "sql_deleted"

    def files(snapshot: RuntimeSnapshot) -> None:
        operation = db.get(DeletionOperation, operation_id, populate_existing=True)
        if operation is None or operation.status != "sql_deleted":
            return
        record = _deletion_record(operation)
        paths = set(record["paths"])
        bank_dir = _artifact_directory(settings.upload_path(), operation.bank_id)
        ocr_documents = {operation.resource_id}
        child_records: list[tuple[DeletionOperation, dict]] = []
        try:
            if operation.resource_type == "bank":
                ocr_documents = (
                    set(record["ocr_documents"]) if "ocr_documents" in record
                    else _legacy_bank_ocr_documents(record["paths"], bank_dir)
                )
                children = db.query(DeletionOperation).filter_by(
                    bank_id=operation.bank_id, resource_type="document",
                ).populate_existing().all()
                for child in children:
                    ocr_documents.add(child.resource_id)
                    child_record = _deletion_record(child)
                    if child.status != "completed":
                        paths.update(child_record["paths"])
                    child_records.append((child, child_record))
            uploads = [_upload_artifact(bank_dir, value) for value in sorted(paths)]
            ocr_root = settings.ocr_path()
            ocr_dirs = [_artifact_directory(ocr_root, doc_id) for doc_id in sorted(ocr_documents)]
            for path in uploads:
                path.unlink(missing_ok=True)
            for directory in ocr_dirs:
                directory = _checked_artifact(ocr_root, directory)
                try:
                    directory.lstat()
                except FileNotFoundError:
                    continue
                shutil.rmtree(directory)
        except (OSError, RuntimeError, ValueError) as exc:
            raise AppError("DELETION_PENDING", "资料已移除，原件清理待重试", 503) from exc
        for completed, completed_record in [(operation, record), *child_records]:
            completed_record.update(all_vectors_deleted=True, all_artifacts_deleted=True)
            completed.paths_json = json.dumps(completed_record, ensure_ascii=False)
            completed.status = "completed"

    _delete_transaction(db, vectors)
    _delete_transaction(db, sql)
    _delete_transaction(db, files)
    db.expire_all()


def recover_pending_deletions(db: Session | None = None) -> int:
    """启动或运维恢复入口；逐项失败隔离，返回本次完整完成的操作数量。"""
    if db is None:
        from app.db import SessionLocal

        with SessionLocal() as session:
            return recover_pending_deletions(session)
    operation_ids = [row.id for row in db.query(DeletionOperation.id).filter(
        DeletionOperation.status != "completed",
    ).order_by(DeletionOperation.created_at).all()]
    completed = 0
    for operation_id in operation_ids:
        try:
            resume_deletion(db, operation_id)
            completed += 1
        except (AppError, SQLAlchemyError, vectorstore.VectorStoreError) as exc:
            db.rollback()
            logger.warning("Deletion recovery deferred type=%s", type(exc).__name__)
    return completed


def purge_bank(db: Session, bank: Bank, *, actor: User | None = None) -> None:
    """同步删除题库；仅完整完成所有阶段后返回，失败可幂等恢复。"""
    bank_id = bank.id
    expected_actor = (actor.id, actor.auth_version) if actor is not None else None
    operation_id = _prepare_deletion(db, "bank", bank_id, bank_id, expected_actor)
    resume_deletion(db, operation_id)


def purge_document(db: Session, doc: Document, *, actor: User | None = None) -> None:
    """同步删除资料；先提交 deleting 状态，保留历史试卷和未清理原件。"""
    purge_document_by_id(db, doc.bank_id, doc.id, actor=actor)


def purge_document_by_id(
    db: Session, bank_id: str, doc_id: str, *, actor: User | None = None,
) -> None:
    """文档行删除后仍按原路径推进持久操作，完整清理成功才返回。"""
    expected_actor = (actor.id, actor.auth_version) if actor is not None else None
    operation_id = _prepare_deletion(db, "document", doc_id, bank_id, expected_actor)
    resume_deletion(db, operation_id)


def get_member_or_404(db: Session, bank_id: str, member_ref: str) -> tuple[BankMember, User]:
    """member_ref 可传 BankMember.id，也可传 user_id（v2 路径参数为 user_id）。"""
    m = (
        db.query(BankMember)
        .filter(
            BankMember.bank_id == bank_id,
            BankMember.status == "active",
            (BankMember.id == member_ref) | (BankMember.user_id == member_ref),
        )
        .one_or_none()
    )
    if m is None:
        raise AppError("NOT_FOUND", "成员不存在", status_code=404)
    u = db.get(User, m.user_id, populate_existing=True)
    if u is None:
        raise AppError("NOT_FOUND", "成员账号不存在", 404)
    return m, u
