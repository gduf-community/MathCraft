"""单个和批量账号写入共享同一管理员锁与事务边界。"""
import secrets
from collections import Counter
from collections.abc import Sequence

from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Query, Session

from app.errors import AppError
from app.models import User, UserModelSetting
from app.models.base import new_id
from app.schemas.admin import AccountCreateBody, BatchAccountItem, CreatedAccount
from app.services import auth

ROLE_LABELS = {"admin": "管理员", "teacher": "教师", "student": "学生"}


def filtered(db: Session, query: str, role: str | None, status: str | None) -> Query[User]:
    """列表和分页共用筛选条件及稳定排序。"""
    result = db.query(User)
    if query.strip():
        text = f"%{query.strip()}%"
        result = result.filter(User.account.ilike(text) | User.display_name.ilike(text))
    if role:
        result = result.filter(User.role == role)
    if status:
        result = result.filter(User.status == status)
    return result.order_by(User.created_at.desc(), User.id.desc())


def lock_admin_write(db: Session, admin: User) -> None:
    """以无值变更更新串行化管理员写入，获得锁后复核发起者版本。"""
    actor_id, version = admin.id, admin.auth_version
    db.execute(
        update(User).where(User.role == "admin").values(
            auth_version=User.auth_version, updated_at=User.updated_at,
        ), execution_options={"synchronize_session": False},
    )
    auth.assert_version(db, actor_id, version)
    if db.query(User.role).filter(User.id == actor_id).scalar() != "admin":
        raise AppError("FORBIDDEN", "仅管理员可操作", 403)


def conflicts(db: Session, names: Sequence[str]) -> dict[str, str]:
    """一次查询检查已有账号，同时标出批内全部重复项。"""
    errors = {name: "批内账号重复" for name, count in Counter(names).items() if count > 1}
    for (name,) in db.query(User.account).filter(User.account.in_(names)):
        errors[name] = "登录账号已存在"
    return errors


def batch_create(db: Session, admin: User, items: list[BatchAccountItem]) -> list[CreatedAccount]:
    """每人独立生成随机密码；事务成功前不构造凭据响应。"""
    bodies = [
        AccountCreateBody(**item.model_dump(), password=secrets.token_urlsafe(18))
        for item in items
    ]
    users = create(db, admin, bodies)
    return [
        CreatedAccount(**item.model_dump(), id=user.id, initial_password=body.password)
        for item, user, body in zip(items, users, bodies, strict=True)
    ]


def create(db: Session, admin: User, items: Sequence[AccountCreateBody]) -> list[User]:
    """在锁外完成耗时哈希，锁内重新核对唯一性并同时创建个人设置。"""
    names = [item.account for item in items]
    if conflicts(db, names):
        raise AppError("ACCOUNT_EXISTS", "登录账号已存在或批内重复", 409)
    users = [
        User(
            id=new_id("u"), account=item.account, password_hash=auth.hash_password(item.password),
            role=item.role, identity=ROLE_LABELS[item.role], display_name=item.display_name,
            status="active", password_change_recommended=True,
        )
        for item in items
    ]
    lock_admin_write(db, admin)
    try:
        if conflicts(db, names):
            raise AppError("ACCOUNT_EXISTS", "登录账号已存在", 409)
        db.add_all(users)
        db.flush()
        db.add_all(UserModelSetting(user_id=user.id) for user in users)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError("ACCOUNT_EXISTS", "登录账号已存在", 409) from exc
    return users


def set_status(
    db: Session, admin: User, ids: list[str], status: str, *, batch: bool = False,
) -> list[User]:
    """锁定完整目标集，验证剩余管理员，并在禁用时撤销全部设备会话。"""
    lock_admin_write(db, admin)
    targets = {
        user.id: user for user in db.query(User).filter(User.id.in_(ids))
        .populate_existing().with_for_update()
    }
    if len(targets) != len(ids):
        raise AppError("NOT_FOUND", "账号不存在", 404)
    users = [targets[key] for key in ids]
    if batch and any(user.role not in ("teacher", "student") for user in users):
        raise AppError("BATCH_ROLE_FORBIDDEN", "批量操作仅限教师和学生", 403)
    if status == "disabled" and any(u.role == "admin" and u.status == "active" for u in users):
        remaining = db.query(User.id).filter(
            User.role == "admin", User.status == "active", User.id.notin_(ids),
        ).with_for_update().first()
        if remaining is None:
            raise AppError("LAST_ADMIN", "不能禁用最后一个可用管理员", 409)
    for user in users:
        if status == "disabled" and user.status == "active":
            auth.revoke_all(db, user, user.auth_version)
        user.status = status
    db.commit()
    return users
