"""Regression tests for the accepted timing denominator and observation boundaries."""

import pytest

from tools.question_timing import summarize


def attempt(name, requested, delivered, start, end, *, waits=(), outcome="completed"):
    return {"attempt": name, "requested": requested, "delivered": delivered,
            "submitted_s": start, "visible_s": end, "human_waits": waits, "outcome": outcome,
            "stages_s": {"model": 1, "review": 2}}


def test_failed_work_and_overlapping_attempts_keep_distinct_denominators():
    samples = [
        attempt("one", 1, 1, 0, 80, waits=[(10, 40)]),
        attempt("retry", 1, 0, 100, 110, outcome="failed"),
        attempt("partial", 5, 2, 200, 310, waits=[(210, 230), (250, 260)]),
        attempt("batch", 3, 1, 215, 245, outcome="canceled"),
    ]
    report = summarize({"evidence": "real_client", "samples": samples})
    one, batch = report["single"], report["batch"]
    assert one["active_s"] == 60 and one["human_s"] == 30
    assert one["s_per_delivered"] == 60 and one["mean_request_s"] == 30
    assert one["zero_delivery"] == one["shortfall"] == one["failures"] == 1
    assert one["result"] == "pass" and one["failure_rate"] == 0.5
    assert batch["requested"] == 8 and batch["shortfall"] == 5
    assert batch["s_per_delivered"] == 110 / 3
    assert batch["active_wall_s"] == 95  # concurrent work during another user's prompt
    assert batch["delivered_per_active_min"] == 180 / 95
    assert batch["zero_delivery"] == 0 and batch["failures"] == 1
    assert batch["stages_s"] == {"model": 2, "review": 4, "retrieval": None, "persistence": None}


def test_zero_deliveries_and_missing_group_never_pass():
    report = summarize({"evidence": "isolated_http", "samples": [
        attempt("none", 4, 0, 3, 9), attempt("late", 4, 0, 10, 30, outcome="timeout"),
    ]})
    assert report["single"] is None
    group = report["batch"]
    assert group["result"] == "zero_delivery_fail" and group["s_per_delivered"] is None
    assert group["active_s"] == 26 and group["delivered_per_active_min"] == 0
    assert group["shortfall"] == 8 and group["zero_delivery"] == 2 and group["failures"] == 1


@pytest.mark.parametrize("offline", ["isolated_http", "isolated_browser"])
def test_synthetic_measurements_cannot_claim_sla_and_no_rounding_at_threshold(offline):
    samples = [attempt("slow", 1, 1, 0, 60.0001)]
    assert summarize({"evidence": "real_client", "samples": samples})["single"]["result"] == "fail"
    samples[0]["visible_s"] = 1
    assert summarize({"evidence": offline, "samples": samples})["single"]["result"] == (
        "application_baseline_only"
    )


@pytest.mark.parametrize("change", [
    {"human_waits": [(2, 7), (6, 9)]}, {"human_waits": [(0, 11)]},
    {"visible_s": 0}, {"submitted_s": float("nan")}, {"delivered": 3},
])
def test_reject_inconsistent_clock_or_counts(change):
    sample = attempt("a", 2, 1, 1, 10) | change
    with pytest.raises(ValueError):
        summarize({"evidence": "real_client", "samples": [sample]})


def test_reject_duplicate_attempt_to_prevent_double_counting():
    sample = attempt("same", 1, 1, 0, 1)
    with pytest.raises(ValueError, match="duplicate"):
        summarize({"evidence": "real_client", "samples": [sample, sample]})
