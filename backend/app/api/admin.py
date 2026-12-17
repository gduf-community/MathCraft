"""平台管理员账号管理与平台信息接口。"""
from fastapi import APIRouter, Depends, Query, Response, UploadFile
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.deps import require_admin
from app.errors import AppError
from app.models import Bank, Document, GenerationBatch, Paper, User
from app.schemas.admin import (
    AccountBatchCreate, AccountBatchStatus, AccountPage, AccountPreview,
    CreatedAccount,
    AccountCreateBody, AccountDisplayNameBody, AccountListItem, AccountPasswordBody, PlatformOverview,
)
from app.services import accounts, accounts_import
from app.services import auth as auth_service

router = APIRouter(prefix="/api/admin", tags=["admin"])


def _get_account(db: Session, user_id: str) -> User:
    user = (db.query(User).filter(User.id == user_id).populate_existing()
            .with_for_update().one_or_none())
    if user is None:
        raise AppError("NOT_FOUND", "账号不存在", status_code=404)
    return user


@router.get("/accounts", response_model=list[AccountListItem])
def list_accounts(
    query: str = Query(default=""),
    role: str | None = Query(default=None, pattern="^(admin|teacher|student)$"),
    status: str | None = Query(default=None, pattern="^(active|disabled)$"),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return accounts.filtered(db, query, role, status).all()


@router.get("/accounts/page", response_model=AccountPage)
def page_accounts(
    page: int = Query(default=1, ge=1, le=2_147_483_647),
    page_size: int = Query(default=20, ge=1, le=100),
    query: str = Query(default=""),
    role: str | None = Query(default=None, pattern="^(admin|teacher|student)$"),
    status: str | None = Query(default=None, pattern="^(active|disabled)$"),
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
) -> AccountPage:
    """按原列表条件分页，返回筛选后的总数。"""
    result = accounts.filtered(db, query, role, status)
    total = result.order_by(None).count()
    users = result.offset((page - 1) * page_size).limit(page_size).all()
    return AccountPage(
        items=[AccountListItem.model_validate(user, from_attributes=True) for user in users],
        total=total, page=page, page_size=page_size,
    )


@router.post("/accounts", status_code=201, response_model=AccountListItem)
def create_account(
    body: AccountCreateBody,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return accounts.create(db, _admin, [body])[0]


@router.post("/accounts/batch-create", status_code=201, response_model=list[CreatedAccount])
def batch_create(
    body: AccountBatchCreate, response: Response,
    admin: User = Depends(require_admin), db: Session = Depends(get_db),
) -> list[CreatedAccount]:
    """原子创建师生账号，仅提交成功后返回一次初始密码。"""
    response.headers["Cache-Control"] = "no-store"
    return accounts.batch_create(db, admin, body.items)


@router.post("/accounts/batch-status", response_model=list[AccountListItem])
def batch_status(
    body: AccountBatchStatus, admin: User = Depends(require_admin), db: Session = Depends(get_db),
) -> list[User]:
    """统一启用或禁用选中账号。"""
    return accounts.set_status(db, admin, body.user_ids, body.status, batch=True)


@router.get(
    "/accounts/template", response_class=Response,
    responses={200: {
        "description": "UTF-8 CSV 账号导入模板",
        "content": {"text/csv": {"schema": {"type": "string", "format": "binary"}}},
    }},
)
def account_template(_admin: User = Depends(require_admin)) -> Response:
    """下载带 UTF-8 BOM 的空白 CSV 模板。"""
    return Response(
        content=(",".join(accounts_import.LABELS) + "\r\n").encode("utf-8-sig"),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="accounts.csv"'},
    )


@router.post("/accounts/import/preview", response_model=AccountPreview)
def preview_accounts(
    file: UploadFile, _admin: User = Depends(require_admin), db: Session = Depends(get_db),
) -> AccountPreview:
    """只读预检，报告每行字段错误及账号冲突。"""
    return accounts_import.inspect_rows(db, accounts_import.read_template(file))


@router.patch("/accounts/{user_id}", response_model=AccountListItem)
def update_account(
    user_id: str,
    body: AccountDisplayNameBody,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    accounts.lock_admin_write(db, _admin)
    user = _get_account(db, user_id)
    user.display_name = body.display_name.strip()
    db.commit()
    db.refresh(user)
    return user


@router.post("/accounts/{user_id}/reset-password", status_code=204)
def reset_password(
    user_id: str,
    body: AccountPasswordBody,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    accounts.lock_admin_write(db, _admin)
    user = _get_account(db, user_id)
    auth_service.revoke_all(db, user, user.auth_version, allow_disabled=True)
    user.password_hash = auth_service.hash_password(body.password)
    user.password_change_recommended = True
    db.commit()
    return None


@router.post("/accounts/{user_id}/disable", status_code=204)
def disable_account(
    user_id: str,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    accounts.set_status(db, _admin, [user_id], "disabled")
    return None


@router.post("/accounts/{user_id}/restore", status_code=204)
def restore_account(
    user_id: str,
    _admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    accounts.set_status(db, _admin, [user_id], "active")
    return None


@router.get("/overview", response_model=PlatformOverview)
def overview(_admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    account_rows = db.query(User.role, User.status, func.count(User.id)).group_by(User.role, User.status).all()
    accounts = {f"{role}_{status}": count for role, status, count in account_rows}
    resources = {
        "banks": db.query(Bank).filter(Bank.status == "active").count(),
        "documents": db.query(Document).count(),
        "papers": db.query(Paper).count(),
    }
    task_rows = (db.query(GenerationBatch)
                 .order_by(GenerationBatch.created_at.desc(), GenerationBatch.id.desc())
                 .limit(50).all())
    status_counts = dict(db.query(
        GenerationBatch.status, func.count(GenerationBatch.id),
    ).group_by(GenerationBatch.status).all())
    tasks = [
        {
            "id": row.id,
            "type": row.mode,
            "status": row.status,
            "created_at": row.created_at,
            "completed_at": None,
        }
        for row in task_rows
    ]
    return {
        "admin_contact": settings.admin_contact,
        "accounts": accounts,
        "resources": resources,
        "task_status_counts": dict(status_counts),
        "task_scope": "persisted_generation_batches",
        "task_total": sum(status_counts.values()),
        "recent_task_limit": 50,
        "tasks": tasks,
    }
