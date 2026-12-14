"""Account-scoped data queries. Tools stage observations; only publish_results writes SQL."""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import Session

from app.deps import resolve_bank_access
from app.errors import AppError
from app.models import Bank, ChatSession, DataResult, DataResultPosition, User
from app.models.base import as_utc, new_id, utcnow
from app.services.rag.data_rows import collect_rows, filter_label

PAGE_DEFAULT = 50
PAGE_MAX = 200
RESULT_LIMIT = 1000
RESULT_TTL = timedelta(minutes=30)
_RECENT_LIMIT = 8
_STATE_KEY = "data_result_turn"


@dataclass
class _Snapshot:
    id: str
    session_id: str
    user_id: str
    task_id: str
    created_at: datetime
    expires_at: datetime
    payload: dict

    @classmethod
    def stored(cls, row: DataResult) -> _Snapshot:
        return cls(row.id, row.session_id, row.user_id, row.task_id, as_utc(row.created_at),
                   as_utc(row.expires_at), row.payload)


@dataclass
class _Turn:
    session_id: str
    user_id: str
    task_id: str | None = None
    new: dict[str, _Snapshot] = field(default_factory=dict)
    shown: dict[str, set[int]] = field(default_factory=dict)
    origins: dict[str, str] = field(default_factory=dict)


def _forbidden() -> AppError:
    return AppError("DATA_PERMISSION", "查询结果不属于当前账号、会话或发布任务", 403)


def _state(db: Session, session_id: str, user_id: str) -> _Turn:
    state = db.info.setdefault(_STATE_KEY, _Turn(session_id, user_id))
    if (state.session_id, state.user_id) != (session_id, user_id):
        raise _forbidden()
    return state


def bind_turn(db: Session, session_id: str, user_id: str, task_id: str) -> None:
    """Bind a dedicated reader to this publishing turn (including old-result-only turns)."""
    state = _state(db, session_id, user_id)
    if not task_id or len(task_id) > 64 or state.task_id not in (None, task_id):
        raise _forbidden()
    state.task_id = task_id


def _actor(db: Session, session_id: str, user_id: str) -> User:
    bank_id = db.scalar(select(ChatSession.bank_id).where(
        ChatSession.id == session_id, ChatSession.user_id == user_id,
    ))
    actor = db.get(User, user_id, populate_existing=True)
    if bank_id is None or actor is None or actor.status != "active":
        raise _forbidden()
    db.get(Bank, bank_id, populate_existing=True)
    resolve_bank_access(db, actor, bank_id)
    return actor


def _rows(db: Session, user: User, dsl: dict) -> list[dict]:
    return collect_rows(db, user, dsl["entity"], dsl, apply_limit=False)


def _stats(rows: list[dict], dsl: dict) -> dict:
    aggregate = dsl.get("aggregate", "none")
    if aggregate in ("none", "count"):
        return {"aggregate": aggregate, "count": len(rows),
                "value": len(rows) if aggregate == "count" else None}
    op, _, key = str(aggregate).partition(":")
    numeric = {"attempts": "score", "questions": "difficulty_score", "favorites": "difficulty_score"}
    if op not in ("avg", "max", "min") or numeric.get(dsl["entity"]) != key:
        raise AppError("DATA_AGGREGATE", "该类数据不支持指定的数值统计", 400)
    values = [value for row in rows if (value := row["raw"][key]) is not None and value >= 0]
    value = None
    if values:
        value = {"min": min, "max": max, "avg": lambda nums: sum(nums) / len(nums)}[op](values)
    return {"aggregate": aggregate, "count": len(values), "value": _json_value(value)}


def _decimal_json(value: object) -> int | str:
    if isinstance(value, Decimal) and value.is_finite():
        return int(value) if value == value.to_integral_value() else str(value)
    raise TypeError("无法编码该查询数值")


def _json_value(value: object):
    return json.loads(json.dumps(value, default=_decimal_json, allow_nan=False))


def _fingerprint(row: dict) -> str:
    content = [row["id"], row["version"], row["raw"], row["cells"], row.get("question_version"),
               row.get("expected_name")]
    encoded = json.dumps(content, sort_keys=True, default=_decimal_json, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _overflow(rows: list[dict]) -> str:
    # Historical totals include overflow rows too. Compare their cohort without storing details.
    return hashlib.sha256("".join(sorted(_fingerprint(r) for r in rows)).encode()).hexdigest()


def _changed() -> AppError:
    return AppError("DATA_RESULT_CHANGED", "查询时的记录或访问范围已变化，请重新查询", 409)


def _require_live(snap: _Snapshot) -> None:
    if snap.expires_at <= utcnow():
        raise AppError("DATA_RESULT_EXPIRED", "查询结果已过期，请重新查询", 410)


def _validate(
    db: Session, user: User, snap: _Snapshot, positions: list[int] | None = None,
) -> dict[str, dict]:
    _require_live(snap)
    data = snap.payload
    frozen = data["records"]
    records = frozen if positions is None else [frozen[n - 1] for n in positions]
    check_overflow = positions is None and data["overflow"] is not None
    rows = collect_rows(db, user, data["dsl"]["entity"], data["dsl"], apply_limit=False,
                        record_ids=None if check_overflow else [r["id"] for r in records])
    current = {r["id"]: r for r in rows}
    for record in records:
        row = current.get(record["id"])
        if row is None or _fingerprint(row) != record["fingerprint"]:
            raise _changed()
    if check_overflow:
        saved = {r["id"] for r in frozen}
        if _overflow([r for k, r in current.items() if k not in saved]) != data["overflow"]:
            raise _changed()
    return current


def _lookup(db: Session, state: _Turn, result_id: str) -> _Snapshot:
    if result_id in state.new:
        snap = state.new[result_id]
    else:
        row = db.scalar(select(DataResult).where(
            DataResult.id == result_id, DataResult.session_id == state.session_id,
            DataResult.user_id == state.user_id,
        ).execution_options(populate_existing=True))
        if row is None:
            raise AppError("DATA_RESULT_NOT_FOUND", "当前会话没有该查询结果", 404)
        snap = _Snapshot.stored(row)
    _require_live(snap)
    return snap


def _shown(db: Session, state: _Turn, snap: _Snapshot) -> set[int]:
    shown = state.shown.get(snap.id, set()).copy()
    if snap.id not in state.new:
        shown.update(db.scalars(select(DataResultPosition.position).where(
            DataResultPosition.result_id == snap.id,
        )))
    return shown


def _summary(snap: _Snapshot) -> dict:
    data = snap.payload
    entity = data["dsl"]["entity"]
    summary = {"result_id": snap.id, "entity": entity, "total": data["total"],
               "stats": deepcopy(data["stats"])}
    labels = [filter_label(entity, f) for f in data["dsl"].get("filters") or []]
    visible = [label for label in labels if label is not None]
    if None in labels:
        group = data.get("condition_group")
        visible.append("已筛选" if group is None else f"条件组{group}")
    if visible:
        summary["filter_label"] = "、".join(visible)
    return summary


def _metadata(snap: _Snapshot, shown: set[int]) -> dict:
    data = snap.payload
    stored = len(data["records"])
    return {
        **_summary(snap), "task_id": snap.task_id,
        "stored_count": stored, "truncated": stored < data["total"],
        "page_size": data["page_size"], "result_limit": RESULT_LIMIT,
        "shown_positions": sorted(shown),
        "created_at": snap.created_at.isoformat(), "expires_at": snap.expires_at.isoformat(),
    }


def _item(snap: _Snapshot, position: int) -> dict:
    record = snap.payload["records"][position - 1]
    entity = snap.payload["dsl"]["entity"]
    item = {"position": position, "id": record["id"], "entity": entity,
            "cells": deepcopy(record["cells"])}
    if entity in ("papers", "favorites"):
        item["version"] = record["version"]
    if entity == "papers":
        item["expected_name"] = record["cells"]["试卷"]
    return item


def _page(
    db: Session, state: _Turn, snap: _Snapshot, offset: int, include_details: bool | None,
) -> dict:
    data = snap.payload
    size = len(data["records"])
    if type(offset) is not int or offset < 0 or offset > size:
        raise AppError("DATA_OFFSET", "页偏移量超出快照明细范围", 400)
    state.origins[snap.id] = snap.task_id
    if include_details is None:
        include_details = data["stats"]["aggregate"] == "none"
    if not include_details:
        return _summary(snap)
    end = min(offset + data["page_size"], size)
    positions = range(offset + 1, end + 1)
    if positions:
        state.shown.setdefault(snap.id, set()).update(positions)
    return {**_metadata(snap, _shown(db, state, snap)), "offset": offset,
            "next_offset": end if end < size else None, "items": [_item(snap, n) for n in positions]}


def query(
    db: Session, user: User, session_id: str, task_id: str, dsl: dict,
    *, include_details: bool | None = None,
) -> dict:
    """Freeze an ordered result and its full-set statistics in the reader's memory."""
    actor = _actor(db, session_id, user.id)
    bind_turn(db, session_id, actor.id, task_id)
    if not isinstance(dsl.get("entity"), str) or dsl.get("action", "select") != "select":
        raise AppError("DATA_QUERY", "需要单实体只读查询", 400)
    page_size = dsl.get("limit", PAGE_DEFAULT)
    if type(page_size) is not int or not 1 <= page_size <= PAGE_MAX:
        raise AppError("DATA_QUERY", "分页大小须为 1 至 200", 400)
    rows = _rows(db, actor, dsl)
    state = _state(db, session_id, actor.id)
    now = utcnow()
    snap = _Snapshot(new_id("res"), session_id, actor.id, task_id, now, now + RESULT_TTL, {
        "dsl": _json_value(dsl), "total": len(rows), "stats": _stats(rows, dsl),
        "condition_group": len(state.new) + 1,
        "page_size": page_size, "records": [
            {"id": r["id"], "cells": _json_value(r["cells"]), "fingerprint": _fingerprint(r),
             "version": r["version"]}
            for r in rows[:RESULT_LIMIT]
        ],
        "overflow": _overflow(rows[RESULT_LIMIT:]) if len(rows) > RESULT_LIMIT else None,
    })
    state.new[snap.id] = snap
    return _page(db, state, snap, 0, include_details)


def read_page(
    db: Session, user: User, session_id: str, result_id: str, offset: int,
    *, include_details: bool | None = None,
) -> dict:
    """Revalidate and expose a page in the immutable original order."""
    actor = _actor(db, session_id, user.id)
    state = _state(db, session_id, actor.id)
    snap = _lookup(db, state, result_id)
    _validate(db, actor, snap)
    return _page(db, state, snap, offset, include_details)


def resolve_targets(
    db: Session, user: User, session_id: str, result_id: str, positions: list[int],
) -> list[dict]:
    """Resolve only explicitly displayed positions and preserve requested order."""
    actor = _actor(db, session_id, user.id)
    state = _state(db, session_id, actor.id)
    snap = _lookup(db, state, result_id)
    shown = _shown(db, state, snap)
    if (not positions or len(positions) > PAGE_MAX
            or any(type(p) is not int or p not in shown for p in positions)
            or len(set(positions)) != len(positions)):
        raise AppError("DATA_POSITION", "请选择已展示且不重复的序号（最多 200 条）", 400)
    current = _validate(db, actor, snap, positions)
    items = [_item(snap, n) for n in positions]
    if snap.payload["dsl"]["entity"] == "favorites":
        for item in items:
            item["expected_name"] = current[item["id"]]["expected_name"]
    return items


def recent_results(db: Session, user: User, session_id: str) -> list[dict]:
    """Return up to eight currently usable references without exposing another page."""
    actor = _actor(db, session_id, user.id)
    _state(db, session_id, actor.id)
    stored = db.scalars(select(DataResult).where(
        DataResult.user_id == actor.id, DataResult.session_id == session_id,
    ).order_by(DataResult.presented_at.desc(), DataResult.reply_order, DataResult.id).limit(_RECENT_LIMIT))
    rows = list(stored)
    result = []
    for row in rows:
        snap = _Snapshot.stored(row)
        try:
            _validate(db, actor, snap)
        except AppError as exc:
            if exc.code not in ("DATA_RESULT_CHANGED", "DATA_RESULT_EXPIRED", "DATA_PERMISSION"):
                raise
            continue
        published = set(db.scalars(select(DataResultPosition.position).where(
            DataResultPosition.result_id == snap.id,
        )))
        result.append({**_metadata(snap, published),
                       "latest_reply": row.presented_at == rows[0].presented_at,
                       "multiple_results_in_reply": sum(
                           other.presented_at == row.presented_at for other in rows
                       ) > 1,
                       "last_shown_positions": list(row.last_shown_positions)})
    return result


_NUMBER = r"[0-9零一二两三四五六七八九十百千]+"
_UNIT = r"(?:条|项|份|个|行|张|本|道|笔)"
_COUNT = re.compile(rf"({_NUMBER}){_UNIT}")
_SELECTOR = re.compile(
    rf"第(?P<ordinal>{_NUMBER}){_UNIT}|前(?P<prefix>{_NUMBER}){_UNIT}"
    rf"|最后(?P<suffix>{_NUMBER}){_UNIT}|(?:序号|编号)[为是:#]?(?P<label>{_NUMBER})"
)
_JOIN = re.compile(r"(?:以及|并且|还有|加上|和|及|与|跟|、|,)+")
_PRIOR = re.compile(r"刚才|刚刚|上次|上回|上轮|上页|上一(?:次|轮|页|条|个)|之前|先前|前面|上面|上述|前述|方才|已展示|已显示|已列出")
_DEICTIC = re.compile(rf"[这那](?:些|几|{_NUMBER})?{_UNIT}|[这那]些(?:结果|记录|试卷|收藏)")
_REFERENCE_ID = re.compile(r"(?<![A-Za-z0-9_])res_[A-Za-z0-9_]+")
_PAGE_REFERENCE = re.compile(
    rf"(?:首|第(?P<number>{_NUMBER})|(?:当前|本|这|那|上|下|前|后|最后)一?)页"
)
_PAGE_PAPER_NAME = re.compile(
    rf"\s*(?:中|里)?的?(?:第(?P<ordinal>{_NUMBER}){_UNIT}的?)?"
    r"\s*(?:名为|名称为|名字是|名称是|叫做|叫)\s*(?P<name>.+?)\s*的试卷[。！!]*\s*"
)
_PAGE_ACTION = re.compile(r"(?:请|帮我|把|将|整卷|删除|移除|取消收藏|清空|的|刚才|显示|展示|[，,])*")
_PAGE_RENAME = re.compile(
    r"(?:的?试卷)?(?:改名为|重命名为|更名为)(?P<title>[^,。!?;、]{1,128})[。!]?"
)
_PAGE_SUBJECT = re.compile(r"(?:的|试卷|组卷记录|记录|收藏|题目|结果|整卷|删除|移除|取消收藏|[。！!，,])*")
_WHOLE_PAGE = re.compile(
    r"(?:请|帮我|把|将|整卷|删除|移除|取消收藏|清空|全部|所有|都|的|中|里|上|"
    r"试卷|组卷记录|记录|收藏|题目|结果|[。！!，,])+"
)
_ATTACHMENT_ROW = re.compile(
    rf"(?:附件|名单|表格|文件)(?:里|内|中|上|的)*(?:第|前){_NUMBER}{_UNIT}"
)


def _ordinal_number(token: str) -> int:
    if token.isascii() and token.isdecimal():
        return int(token) if len(token) <= 4 else 0
    digits = "零一二三四五六七八九"
    total = digit = 0
    for char in token.replace("两", "二"):
        if char in digits:
            digit = digits.index(char)
        elif char in "十百千":
            total += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            digit = 0
        else:
            return 0
    return total + digit


def _reference_error() -> AppError:
    return AppError("DATA_DISPLAY_REFERENCE", "无法对应上次展示的记录，请核对结果和序号。", 409)


def resolve_display_reference(
    recent_catalog: list[dict], message: str, result_id: str | None, positions: list[int],
    *, read_targets: Callable[[list[int]], list[dict]] | None = None,
    proposed_names: list[str | None] | None = None,
) -> bool:
    """Validate a user's reference against committed displays; False permits ordinary matching."""
    text = "".join(unicodedata.normalize("NFKC", message).split())
    ids = _REFERENCE_ID.findall(text)
    text = re.sub(r"(?:刚才|刚刚|之前)(?:上传|发来|发送|提供)的?(?=附件|名单|文件)", "", text)
    text, attachment_rows = _ATTACHMENT_ROW.subn("", text)
    text = re.sub(rf"首({_UNIT})", r"第一\1", text)
    pages = list(_PAGE_REFERENCE.finditer(text))
    if pages and attachment_rows:
        raise _reference_error()
    prior = bool(_PRIOR.search(text) or pages)
    selectors = list(_SELECTOR.finditer(text))
    if not (ids or prior or _DEICTIC.search(text) or selectors):
        return False
    if not result_id or not positions or any(type(n) is not int for n in positions):
        raise _reference_error()
    if ids:
        matches = [r for r in recent_catalog if r["result_id"] == result_id]
        if set(ids) != {result_id} or len(matches) != 1:
            raise _reference_error()
    else:
        matches = [r for r in recent_catalog if r.get("latest_reply", True)]
        if (len(matches) != 1 or matches[0]["result_id"] != result_id
                or matches[0].get("multiple_results_in_reply")):
            raise _reference_error()
    entry = matches[0]
    shown = entry["last_shown_positions"]
    if pages:
        size = entry.get("page_size")
        stored = entry.get("stored_count")
        if (len(pages) != 1 or type(size) is not int or not 1 <= size <= PAGE_MAX
                or type(stored) is not int or stored < 1):
            raise _reference_error()
        page = pages[0]
        if not _PAGE_ACTION.fullmatch(_REFERENCE_ID.sub("", text[:page.start()])):
            raise _reference_error()
        if page[0] == "首页" or page["number"]:
            number = 1 if page[0] == "首页" else _ordinal_number(page["number"])
            start = (number - 1) * size
            if not 0 <= start < stored:
                raise _reference_error()
            shown = list(range(start + 1, min(start + size, stored) + 1))
        elif (page[0] not in {"当前页", "本页", "这页", "这一页"}
              or not shown or (shown[0] - 1) % size
              or shown != list(range(shown[0], min(shown[0] + size, stored + 1)))):
            raise _reference_error()
    if not shown or re.search(r"不要|除了|排除|以外|之外|倒数|到第|至第|任选|任意一|其中一|选一", text):
        raise _reference_error()

    # Enumerations and ranges without repeated units must not silently select a subset.
    if re.search(rf"{_NUMBER}(?:{_UNIT})?[、,和及与至到~-]{_NUMBER}", text):
        raise _reference_error()
    named = _PAGE_PAPER_NAME.fullmatch(message.partition("页")[2]) if pages else None
    if named:
        if named["ordinal"]:
            ordinal = _ordinal_number(named["ordinal"])
            if not 1 <= ordinal <= len(shown):
                raise _reference_error()
            shown = [shown[ordinal - 1]]
        if (read_targets is None or len(positions) != 1 or positions[0] not in shown
                or not set(shown).issubset(entry["shown_positions"])):
            raise _reference_error()
        wanted = [
            row["position"] for row in read_targets(shown)
            if row["entity"] == "papers" and row["expected_name"] == named["name"]
        ]
    elif selectors:
        start, end = selectors[0].start(), selectors[-1].end()
        if pages:
            page = pages[0]
            if not re.fullmatch(r"(?:中|里|上)?的?", text[page.end():start]):
                raise _reference_error()
            rename = _PAGE_RENAME.fullmatch(text[end:])
            if rename:
                raw_title = re.search(
                    r"(?:改\s*名|重\s*命\s*名|更\s*名)\s*为\s*(.+?)\s*[。！!]?\s*\Z", message,
                )
                if (len(selectors) != 1 or selectors[0].lastgroup != "ordinal"
                        or re.search(r"删除|移除|取消收藏|清空", text[:page.start()])
                        or not raw_title
                        or (proposed_names is not None and proposed_names != [raw_title[1]])):
                    raise _reference_error()
            elif not _PAGE_SUBJECT.fullmatch(_REFERENCE_ID.sub("", text[end:])):
                raise _reference_error()
        if not pages and re.search(r"(?<!改)名为|名称|名字是|叫做|叫", text):
            raise _reference_error()
        if (re.search(r"(?:以及|还有|和|与|或|跟|、|到|至)$", text[:start])
                or re.match(r"(?:以及|还有|和|与|或|跟|、|到|至|加上|及)", text[end:])):
            raise _reference_error()
        wanted = []
        for i, match in enumerate(selectors):
            if i and not _JOIN.fullmatch(text[selectors[i - 1].end():match.start()]):
                raise _reference_error()
            kind = match.lastgroup
            assert kind is not None
            number = _ordinal_number(match[kind])
            if kind == "label":
                if number not in (shown if prior else entry["shown_positions"]):
                    raise _reference_error()
                wanted.append(number)
            elif not 1 <= number <= len(shown):
                raise _reference_error()
            elif kind == "ordinal":
                wanted.append(shown[number - 1])
            elif kind == "prefix":
                wanted.extend(shown[:number])
            else:
                wanted.extend(shown[-number:])
        wanted = list(dict.fromkeys(wanted))
    else:
        if pages:
            remainder = text[:pages[0].start()] + text[pages[0].end():]
            remainder = _COUNT.sub("", _REFERENCE_ID.sub("", remainder), count=1)
            if remainder and not _WHOLE_PAGE.fullmatch(remainder):
                raise _reference_error()
        count_match = _COUNT.search(text)
        if count_match:
            if _ordinal_number(count_match[1]) != len(shown):
                raise _reference_error()
        elif not pages and len(shown) != 1 and not re.search(r"全部|所有|都|每一|逐项|这些|那些", text):
            raise _reference_error()
        wanted = shown
    if positions != wanted or (pages and not set(wanted).issubset(entry["shown_positions"])):
        raise _reference_error()
    return True


@dataclass
class ResultDrafts:
    """Opaque, detached handoff between the reader and the final transaction."""

    turn: _Turn
    displayed: dict[str, list[int]]
    presented_at: datetime


def take_drafts(db: Session, displayed: dict[str, list[int]] | None = None) -> ResultDrafts | None:
    """Keep only results and positions actually rendered in the final reply."""
    state: _Turn | None = db.info.get(_STATE_KEY)
    if not displayed:
        db.info.pop(_STATE_KEY, None)
        return None
    if state is None or state.task_id is None:
        raise _forbidden()
    for rid, positions in displayed.items():
        if rid not in state.origins or any(
            type(n) is not int or n not in state.shown.get(rid, set()) for n in positions
        ):
            raise AppError("DATA_POSITION", "最终回复引用了本轮未读的结果或序号", 400)
    chosen = _Turn(state.session_id, state.user_id, state.task_id,
                   {k: v for k, v in state.new.items() if k in displayed},
                   {k: set(v) for k, v in displayed.items()},
                   {k: state.origins[k] for k in displayed})
    db.info.pop(_STATE_KEY)
    return ResultDrafts(chosen, {k: list(dict.fromkeys(v)) for k, v in displayed.items()}, utcnow())


def publish_results(
    db: Session, session_id: str, user_id: str, task_id: str, drafts: ResultDrafts | None,
) -> None:
    """Write only in the caller's final transaction. The caller owns commit/rollback."""
    if drafts is None:
        return
    turn = drafts.turn
    if (turn.session_id, turn.user_id, turn.task_id) != (session_id, user_id, task_id):
        raise _forbidden()
    actor = _actor(db, session_id, user_id)
    for order, (rid, displayed) in enumerate(drafts.displayed.items()):
        snap = _lookup(db, turn, rid)
        if (snap.user_id, snap.session_id) != (user_id, session_id):
            raise _forbidden()
        if rid in turn.new and snap.task_id != task_id:
            raise _forbidden()
        if rid in turn.shown and turn.origins.get(rid) != snap.task_id:
            raise _forbidden()
        _validate(db, actor, snap)
        if rid in turn.new:
            inserted = db.scalar(insert(DataResult).values(
                id=snap.id, session_id=session_id, user_id=user_id, task_id=snap.task_id,
                created_at=snap.created_at, expires_at=snap.expires_at, payload=snap.payload,
                presented_at=drafts.presented_at, reply_order=order, last_shown_positions=displayed,
            ).on_conflict_do_nothing(index_elements=["id"]).returning(DataResult.id))
            if inserted is None:
                existing = db.get(DataResult, rid, populate_existing=True)
                if existing is None or _Snapshot.stored(existing) != snap:
                    raise _forbidden()
        db.execute(update(DataResult).where(
            DataResult.id == rid, DataResult.session_id == session_id, DataResult.user_id == user_id,
            DataResult.task_id == snap.task_id, DataResult.presented_at < drafts.presented_at,
        ).values(presented_at=drafts.presented_at, reply_order=order, last_shown_positions=displayed),
                   execution_options={"synchronize_session": False})
        positions = turn.shown.get(rid, set())
        if positions:
            db.execute(insert(DataResultPosition).on_conflict_do_nothing(),
                       [{"result_id": rid, "position": n} for n in sorted(positions)])
