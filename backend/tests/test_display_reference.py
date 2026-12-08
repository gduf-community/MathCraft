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
