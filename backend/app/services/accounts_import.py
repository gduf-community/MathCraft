"""受限的 UTF-8 CSV 和单工作表 XLSX 账号模板读取。"""
import csv
import re
from io import BytesIO, StringIO
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, ZipFile
from zlib import error as ZlibError

from fastapi import UploadFile
from pydantic import ValidationError
from sqlalchemy.orm import Session

from app.errors import AppError
from app.schemas.admin import (
    ACCOUNT_BATCH_LIMIT, AccountPreview, AccountPreviewRow, BatchAccountItem,
)
from app.services.accounts import conflicts

COLUMNS = ("account", "display_name", "role")
LABELS = ("账号", "姓名", "角色")
MAX_BYTES = 512 * 1024
XML_LIMIT = 2 * 1024 * 1024
NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _invalid() -> AppError:
    return AppError("INVALID_TEMPLATE", "请使用 UTF-8 CSV 或单表 XLSX，按模板填写纯文本", 422)


def _xml(archive: ZipFile, path: str) -> ET.Element:
    data = archive.read(path)
    if b"\x00" in data or b"<!" in data:
        raise _invalid()
    return ET.fromstring(data.decode("utf-8-sig"))


def _xlsx(data: bytes) -> list[list[str]]:
    with ZipFile(BytesIO(data)) as archive:
        entries = archive.infolist()
        names = set(archive.namelist())
        if (len(entries) > 64 or len(entries) != len(names)
                or sum(e.file_size for e in entries) > XML_LIMIT
                or any(e.flag_bits & 1 or e.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                       or e.filename.lower().endswith(".bin") for e in entries)):
            raise _invalid()
        sheet = "xl/worksheets/sheet1.xml"
        if {n for n in names if re.fullmatch(r"xl/worksheets/[^/]+\.xml", n)} != {sheet}:
            raise _invalid()
        if len(_xml(archive, "xl/workbook.xml").findall(f"{NS}sheets/{NS}sheet")) != 1:
            raise _invalid()
        strings = []
        if "xl/sharedStrings.xml" in names:
            strings = [
                "".join(t.text or "" for t in s.iter(f"{NS}t"))
                for s in _xml(archive, "xl/sharedStrings.xml").findall(f"{NS}si")
            ]
            if any(len(value) > 256 for value in strings):
                raise _invalid()
        rows = []
        for row in _xml(archive, sheet).iter(f"{NS}row"):
            index = int(row.get("r", "0"))
            if not len(rows) < index <= ACCOUNT_BATCH_LIMIT + 1:
                raise _invalid()
            while len(rows) < index:
                rows.append([""] * len(COLUMNS))
            seen = set()
            for cell in row.findall(f"{NS}c"):
                ref = cell.get("r", "")
                if (not re.fullmatch(f"[A-C]{index}", ref) or ref in seen
                        or cell.find(f"{NS}f") is not None):
                    raise _invalid()
                seen.add(ref)
                value = cell.findtext(f"{NS}v", "")
                kind = cell.get("t", "n")
                if kind == "s":
                    if not value.isdecimal():
                        raise _invalid()
                    value = strings[int(value)]
                elif kind == "inlineStr":
                    value = "".join(t.text or "" for t in cell.iter(f"{NS}t"))
                elif kind != "n" or (value and not value.isdecimal()):
                    raise _invalid()
                rows[-1][ord(ref[0]) - ord("A")] = value
        return rows


def read_template(file: UploadFile) -> list[list[str]]:
    """限制上传读取量、解压规模及行列数，拒绝公式和非模板格式。"""
    data = file.file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise AppError("FILE_TOO_LARGE", "文件不得超过 512 KiB", 413)
    name = (file.filename or "").lower()
    try:
        if name.endswith(".csv"):
            if b"\x00" in data:
                raise _invalid()
            rows = []
            for row in csv.reader(StringIO(data.decode("utf-8-sig"), newline=""), strict=True):
                if len(rows) > ACCOUNT_BATCH_LIMIT or any(v.lstrip().startswith("=") for v in row):
                    raise _invalid()
                rows.append(row)
        elif name.endswith(".xlsx"):
            rows = _xlsx(data)
        else:
            raise _invalid()
    except (ValueError, csv.Error, BadZipFile, ET.ParseError, KeyError, IndexError,
            EOFError, ZlibError, NotImplementedError, OverflowError) as exc:
        raise _invalid() from exc
    if len(rows) < 2 or tuple(rows[0]) not in (COLUMNS, LABELS):
        raise _invalid()
    return rows[1:]


def inspect_rows(db: Session, rows: list[list[str]]) -> AccountPreview:
    """沿用单条开户校验，预检响应不包含原始输入或密码。"""
    items = []
    names = []
    for number, values in enumerate(rows, 2):
        item = AccountPreviewRow(row=number, errors=[])
        items.append(item)
        if len(values) != len(COLUMNS):
            item.errors.append("列数错误")
            continue
        try:
            fields = dict(zip(COLUMNS, values, strict=True))
            role = fields["role"].strip()
            fields["role"] = {"教师": "teacher", "学生": "student"}.get(role, role)
            body = BatchAccountItem.model_validate(fields)
        except ValidationError as exc:
            for error in exc.errors(include_input=False):
                item.errors.append(LABELS[COLUMNS.index(str(error["loc"][0]))] + "格式错误")
            continue
        names.append(body.account)
        item.account, item.display_name, item.role = body.account, body.display_name, body.role
    errors = conflicts(db, names)
    for item in items:
        if item.account is not None and item.account in errors:
            item.errors.append(errors[item.account])
    invalid = sum(bool(item.errors) for item in items)
    return AccountPreview(
        items=items, total=len(items), valid=len(items) - invalid, invalid=invalid,
    )
