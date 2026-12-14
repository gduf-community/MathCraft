"""User-facing references must survive new SDK queries and reordered page displays."""
import pytest

from app.errors import AppError
from app.services.rag.data_results import resolve_display_reference


def entry(result_id, shown, last, latest=True):
    return {"result_id": result_id, "shown_positions": shown,
            "last_shown_positions": last, "latest_reply": latest}


CATALOG = [entry("res_new", [1, 2, 4], [4, 2]), entry("res_old", [1], [1], False)]


@pytest.mark.parametrize(("message", "rid", "positions"), [
    ("删除刚才查到的第一条", "res_new", [4]),
    ("按附件第二行，把刚才显示的首条改名", "res_new", [4]),
    ("把刚才两条按名单逐项改名", "res_new", [4, 2]),
    ("上次显示的前两条", "res_new", [4, 2]),
    ("移除编号 １", "res_new", [1]),
    ("删除 res_old 的第一条", "res_old", [1]),
])
def test_reference_requires_exact_snapshot_and_order(message, rid, positions):
    assert resolve_display_reference(CATALOG, message, rid, positions)
    for wrong_id, wrong_positions in [("res_internal", positions), (rid, [999]), (None, [])]:
        with pytest.raises(AppError) as exc:
            resolve_display_reference(CATALOG, message, wrong_id, wrong_positions)
        assert exc.value.code == "DATA_DISPLAY_REFERENCE"


@pytest.mark.parametrize(("catalog", "message", "rid", "positions"), [
    (CATALOG, "刚才第一条", "res_new", [1]),
    (CATALOG, "刚才第一条", "res_old", [1]),
    (CATALOG, "刚才第3条", "res_new", [4]),
    (CATALOG, "刚才列的编号1", "res_new", [1]),
    (CATALOG, "刚才两条", "res_new", [2, 4]),
    (CATALOG, "刚才那条", "res_new", [4]),
    (CATALOG[1:], "刚才第一条", "res_old", [1]),
    ([], "第一条", "res_internal", [1]),
    ([entry("res_new", [1], [])], "第一条", "res_new", [1]),
    ([{**CATALOG[0], "multiple_results_in_reply": True}], "第一条", "res_new", [4]),
])
def test_missing_ambiguous_or_stale_reference_requires_clarification(catalog, message, rid, positions):
    with pytest.raises(AppError) as exc:
        resolve_display_reference(catalog, message, rid, positions)
    assert exc.value.code == "DATA_DISPLAY_REFERENCE"


@pytest.mark.parametrize("message", ["按附件名单把两份试卷逐项改名", "匹配刚才上传的附件第一行",
                                      "把我的期中卷改名为复习卷"])
def test_new_attachment_matching_and_named_selections_do_not_require_prior_display(message):
    assert resolve_display_reference(CATALOG, message, "res_internal", [1]) is False


def test_combined_reference_requires_both_ends_in_display_order():
    catalog = [entry("res_page", [2, 4, 7], [4, 7, 2])]
    message = "刚才第一条和最后一条都改名"
    assert resolve_display_reference(catalog, message, "res_page", [4, 2])
    for wrong in ([4], [2], [2, 4], [4, 7, 2]):
        with pytest.raises(AppError) as exc:
            resolve_display_reference(catalog, message, "res_page", wrong)
        assert exc.value.code == "DATA_DISPLAY_REFERENCE"
    assert resolve_display_reference(catalog, "刚才最后一条和第一条", "res_page", [2, 4])


def test_page_delete_requires_the_published_page_not_a_new_selection():
    page = {**entry("res_page", [1, 2, 3, 4], [3, 4]), "page_size": 2, "stored_count": 5}
    assert resolve_display_reference([page], "删除这一页", "res_page", [3, 4])
    assert resolve_display_reference([page], "删除本页第一条", "res_page", [3])
    for message, rid, positions in [
        ("删除这一页", None, []), ("删除当前页", "res_page", [1, 2]),
        ("删除上一页全部", "res_page", [3, 4]), ("删除下一页第一条", "res_page", [3]),
        ("删除第1页第一条", "res_page", [3]), ("删除第3页第一条", "res_page", [5]),
        ("删除第1页第三条", "res_page", [3]), ("删除第0页第一条", "res_page", [1]),
    ]:
        with pytest.raises(AppError) as exc:
            resolve_display_reference([page], message, rid, positions)
        assert exc.value.code == "DATA_DISPLAY_REFERENCE"
    combined = {**page, "last_shown_positions": [1, 2, 3, 4]}
    with pytest.raises(AppError):
        resolve_display_reference([combined], "删除本页全部", "res_page", [1, 2, 3, 4])


def test_numbered_page_uses_snapshot_offsets_and_only_previously_shown_targets():
    page = {**entry("res_page", [2, 3, 4, 5], [3, 4]), "page_size": 2, "stored_count": 5}
    for message, wanted in [
        ("删除第1页第2条", [2]), ("删除第二页第一条", [3]), ("删除第３页第１条", [5]),
        ("删除第二页", [3, 4]), ("删除首页第二条", [2]),
    ]:
        assert resolve_display_reference([page], message, "res_page", wanted)
        with pytest.raises(AppError):
            resolve_display_reference([page], message, None, [])
    for message, wrong in [
        ("删除首页第二条", [4]), ("删除首页第一条", [1]),
        ("删除第1页", [1, 2]), ("删除第1页第1条", [1]), ("删除第3页第2条", [6]),
        ("删除第4页第1条", [7]), ("删除第1页第2条和第2页第1条", [2, 3]),
    ]:
        with pytest.raises(AppError):
            resolve_display_reference([page], message, "res_page", wrong)


def test_named_page_delete_requires_one_exact_match_and_never_expands_to_whole_page():
    page = {**entry("res_page", [1, 2], [1, 2]), "page_size": 2, "stored_count": 2}
    rows = [{"position": n, "expected_name": name, "entity": "papers"}
            for n, name in enumerate(["A卷", "B卷"], 1)]

    def resolve(message, positions):
        return resolve_display_reference(
            [page], message, "res_page", positions,
            read_targets=lambda indices: [rows[n - 1] for n in indices],
        )

    message = "删除本页名为A卷的试卷"
    assert resolve(message, [1])
    assert resolve("删除本页第一条名为A卷的试卷", [1])
    assert resolve("删除首页第2条名称为B卷的试卷", [2])
    assert resolve("删除本页全部试卷", [1, 2])
    for text, wrong in [
        (message, [1, 2]), (message, [2]), ("删除本页名为C卷的试卷", [1]),
        ("删除本页名为A 卷的试卷", [1]),
        ("删除本页名称包含A的试卷", [1, 2]), ("删除本页的A卷", [1, 2]),
        ("删除本页第一条名为B卷的试卷", [1]), ("删除本页第一条名为B卷的试卷", [2]),
        ("删除本页第一条名为B卷的试卷", [1, 2]),
        ("删除本页第二条名称包含A的试卷", [2]), ("删除本页已发布的第一条", [1]),
        ("删除本页前两条名为A卷的试卷", [1, 2]), ("删除本页第三条名为A卷的试卷", [1]),
        ("删除本页名为A卷的第二条", [2]), ("删除第一条名为B卷的试卷", [1]),
        ("删除本页两条中的一条", [1, 2]), ("按附件第一行删除本页第一条", [1]),
    ]:
        with pytest.raises(AppError) as exc:
            resolve(text, wrong)
        assert exc.value.code == "DATA_DISPLAY_REFERENCE"
    rows[1]["expected_name"] = "A卷"
    with pytest.raises(AppError):
        resolve(message, [1])


@pytest.mark.parametrize("message", [
    "刚才第一条和剩下的某一条都改名",
    "刚才某一条和最后一条都改名",
    "刚才第一条或最后一条改名",
    "刚才第一条和最后一条任选一条改名",
])
def test_ambiguous_combination_rejects_preview(message):
    for positions in ([4], [2], [4, 2]):
        with pytest.raises(AppError) as exc:
            resolve_display_reference(CATALOG, message, "res_new", positions)
        assert exc.value.code == "DATA_DISPLAY_REFERENCE"
