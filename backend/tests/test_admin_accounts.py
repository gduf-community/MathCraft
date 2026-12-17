"""管理员批处理、分页和模板的接口回归。"""
from io import BytesIO
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from openpyxl import Workbook

from app.db import SessionLocal
from app.models import User, UserModelSetting
from app.services import auth as auth_service
from app.services.auth import hash_password, verify_password

BASE = "/api/admin/accounts"
HEADER = "账号,姓名,角色\r\n".encode()
PASSWORD = "test-only-password"


@pytest.fixture()
def administrator(db, client, auth):
    db.add(User(
        id="admin-test", account="manager", password_hash=hash_password(PASSWORD),
        role="admin", identity="管理员", display_name="管理员", status="active",
    ))
    db.commit()
    return auth("manager", "admin", PASSWORD)


def _item(name, role="student"):
    return dict(account=name, display_name="同名", role=role)


def test_create_and_page(client, administrator, db):
    items = [_item("new-a"), _item("new-b"), _item("new-c", "teacher")]
    response = client.post(BASE + "/batch-create", headers=administrator, json={"items": items})
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    passwords = {item["id"]: item["initial_password"] for item in response.json()}
    assert len(set(passwords.values())) == len(items)
    ids = [item["id"] for item in response.json()]
    assert db.query(UserModelSetting).filter(UserModelSetting.user_id.in_(ids)).count() == 3
    assert all(u.password_change_recommended and verify_password(passwords[u.id], u.password_hash)
               for u in db.query(User).filter(User.id.in_(ids)))
    assert "initial_password" not in client.get(BASE, headers=administrator).text
    params = dict(role="student", query="同名", status="active")
    original = client.get(BASE, params=params, headers=administrator).json()
    assert {row["id"] for row in original} == set(ids[:2])
    for page in (1, 2, 3):
        result = client.get(BASE + "/page", headers=administrator,
                            params=dict(params, page=page, page_size=1))
        assert result.json() == dict(total=2, items=original[page-1:page], page=page, page_size=1)
    assert client.get(BASE + "/page?page_size=100", headers=administrator).status_code == 200
    assert client.get(BASE + "/page?page_size=101", headers=administrator).status_code == 422


def test_create_atomic_validation(client, administrator, db):
    for other, code in [(_item(" fresh "), 409), (_item("teacher"), 409),
                        (_item("b", "admin"), 422), (dict(_item("b"), password=PASSWORD), 422)]:
        result = client.post(BASE + "/batch-create", headers=administrator,
                             json={"items": [_item("fresh"), other]})
        assert result.status_code == code
        assert PASSWORD not in result.text
        assert "initial_password" not in result.text
    assert not db.query(User).filter_by(account="fresh").first()


def test_revocation_during_hashing_discards_credentials(client, administrator, db, monkeypatch):
    generated = []

    def revoke_during_hash(password):
        generated.append(password)
        with SessionLocal() as session:
            actor = session.get(User, "admin-test")
            actor.auth_version += 1
            session.commit()
        return hash_password(password)

    monkeypatch.setattr(auth_service, "hash_password", revoke_during_hash)
    result = client.post(BASE + "/batch-create", headers=administrator,
                         json={"items": [_item("revoked")]})
    assert result.status_code == 401
    assert generated and generated[0] not in result.text
    assert not db.query(User).filter_by(account="revoked").first()


def test_status_all_or_none_and_revocation(client, administrator, db, teacher):
    other = db.query(User).filter_by(account="student").one().id
    uid = db.query(User).filter_by(account="teacher").one().id

    def change(ids, status="disabled"):
        return client.post(BASE + "/batch-status", headers=administrator,
                           json=dict(user_ids=ids, status=status))

    manager = client.post(BASE, headers=administrator,
                          json=dict(_item("manager2", "admin"), password=PASSWORD)).json()["id"]
    assert change([uid, manager]).status_code == 403
    assert change([uid, "missing"]).status_code == 404
    assert change([uid, uid]).status_code == 422
    assert client.get(BASE, headers=teacher).status_code == 403
    assert change([uid, other]).status_code == 200
    assert change([uid, manager], "active").status_code == 403
    assert db.get(User, uid).status == "disabled"
    assert client.get(BASE, headers=teacher).status_code == 401
    version = db.get(User, uid).auth_version
    assert change([uid, other]).status_code == 200
    assert change([uid, other], "active").status_code == 200
    db.expire_all()
    assert db.get(User, uid).auth_version == version
    assert client.get(BASE, headers=teacher).status_code == 401


def test_template_preview_and_recheck(client, administrator, db):
    template = client.get(BASE + "/template", headers=administrator)
    assert template.content.decode("utf-8-sig") == HEADER.decode()
    good = template.content + "alice,A,教师\r\n".encode()
    bad = good + b"alice,B,student\nteacher,C,teacher\nwrong,D,admin\n"

    def upload(content, path="/import/preview"):
        return client.post(BASE + path, headers=administrator, files={"file": ("a.csv", content)})

    result = upload(bad)
    assert result.json()["invalid"] == 4
    assert [r["row"] for r in result.json()["items"]] == [2, 3, 4, 5]
    assert "password" not in result.text
    assert upload(b"account,display_name,role,password\na,b,student,secret").status_code == 422
    preview = upload(good).json()
    assert preview["valid"] == 1
    assert not db.query(User).filter_by(account="alice").first()
    row = preview["items"][0]
    item = {key: row[key] for key in ("account", "display_name", "role")}
    assert item["role"] == "teacher"
    assert client.post(BASE + "/batch-create", headers=administrator,
                       json={"items": [item]}).status_code == 201
    assert upload(good).json()["invalid"] == 1


def test_excel_and_file_limits(client, administrator):
    def preview(name, content):
        return client.post(BASE + "/import/preview", headers=administrator,
                           files={"file": (name, content)})

    book = Workbook()
    book.active.append(HEADER.decode().strip().split(","))
    book.active.append(["001", "小王", "student"])
    out = BytesIO()
    book.save(out)
    assert preview("a.xlsx", out.getvalue()).json()["items"][0]["account"] == "001"
    book.active["B2"] = "=1+2"
    out = BytesIO()
    book.save(out)
    assert preview("a.xlsx", out.getvalue()).status_code == 422
    out = BytesIO()
    book.active["B2"] = "小王"
    book.save(out)
    with ZipFile(out, "a", ZIP_DEFLATED) as archive:
        archive.writestr("large.xml", b"A" * (3 * 1024 * 1024))
    assert preview("a.xlsx", out.getvalue()).status_code == 422
    assert preview("a.csv", b"x" * 524289).status_code == 413
    full = HEADER + b"".join(f"a{i},B,student\n".encode() for i in range(500))
    assert preview("a.csv", full).json()["valid"] == 500
    assert preview("a.csv", full + b"a,B,student\n").status_code == 422
    assert preview("a.xlsx", b"broken").status_code == 422
    assert preview("a.xls", HEADER).status_code == 422


def test_reject_non_admin(client, student):
    for path in ("/page", "/template"):
        assert client.get(BASE + path, headers=student).status_code == 403
    assert client.post(BASE + "/import/preview", headers=student,
                       files={"file": ("a.csv", HEADER)}).status_code == 403
    assert client.post(BASE + "/batch-create", headers=student,
                       json={"items": [_item("a")]}).status_code == 403
    assert client.post(BASE + "/batch-status", headers=student,
                       json=dict(user_ids=["a"], status="active")).status_code == 403
