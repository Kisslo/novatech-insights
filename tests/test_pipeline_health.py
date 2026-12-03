import copy
import json
from datetime import datetime, timedelta, timezone

import pytest

import pipeline_health as health
from pipeline_expectations import EXPECTATIONS, Schedule, StageExpectation

UTC = timezone.utc
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
EARLY = datetime(2026, 1, 1, tzinfo=UTC)
MIN = timedelta(minutes=1)


def at(*args):
    return datetime(*args, tzinfo=UTC)


def row(run_id, *, stage="ranking", mode="write", status="success", start, end=None):
    if status != "running" and end is None:
        end = start + timedelta(minutes=5)
    return {
        "run_id": run_id,
        "correlation_id": None,
        "stage": stage,
        "mode": mode,
        "status": status,
        "started_at": start,
        "finished_at": None if status == "running" else end,
    }


def check(rows, expectation, now=NOW, history_from=EARLY, stage="ranking"):
    result = health.assess_pipeline(
        rows, {stage: expectation}, now, history_from=history_from
    )
    return {item.stage: item for item in result}[stage]


def kinds(assessment):
    return [finding.kind for finding in assessment.findings]


def scheduled(times=("03:00",), grace=timedelta(minutes=15), **kwargs):
    return StageExpectation(
        max_running=timedelta(minutes=60),
        schedule=Schedule(times=times, timezone="Europe/Stockholm"),
        grace=grace,
        **kwargs,
    )


MANUAL = StageExpectation(max_running=timedelta(minutes=60))


# --- schedule boundaries and grace period (03:00 Stockholm = 02:00 UTC) ---


def previous_day_run():
    return row("r0", start=at(2026, 11, 19, 2, 0))


def test_missing_run_not_reported_exactly_on_grace_boundary():
    now = at(2026, 11, 20, 2, 15)
    result = check([previous_day_run()], scheduled(), now=now)
    assert result.state == health.STATE_ASSESSED
    assert result.findings == ()


def test_missing_run_reported_just_after_grace_boundary():
    now = at(2026, 11, 20, 2, 15) + timedelta(seconds=1)
    result = check([previous_day_run()], scheduled(), now=now)
    assert kinds(result) == [health.MISSING_RUN]
    finding = result.findings[0]
    assert finding.evidence["expected_at"] == "2026-11-20T02:00:00+00:00"
    assert finding.threshold == {"grace_seconds": 900.0}
    assert finding.run_id is None


def test_within_grace_period_is_not_missing():
    now = at(2026, 11, 20, 2, 10)
    assert check([previous_day_run()], scheduled(), now=now).findings == ()


def test_run_started_in_window_satisfies_schedule():
    rows = [previous_day_run(), row("r1", start=at(2026, 11, 20, 2, 3))]
    now = at(2026, 11, 20, 5, 0)
    assert check(rows, scheduled(), now=now).findings == ()


def test_before_next_occurrence_yesterdays_run_is_the_one_checked():
    now = at(2026, 11, 20, 1, 0)
    assert check([previous_day_run()], scheduled(), now=now).findings == ()


def test_run_before_the_scheduled_time_does_not_count():
    rows = [previous_day_run(), row("r1", start=at(2026, 11, 20, 1, 59))]
    now = at(2026, 11, 20, 5, 0)
    assert kinds(check(rows, scheduled(), now=now)) == [health.MISSING_RUN]


def test_read_only_run_does_not_hide_missing_write_run():
    rows = [
        previous_day_run(),
        row("r1", mode="read_only", start=at(2026, 11, 20, 2, 1)),
    ]
    now = at(2026, 11, 20, 5, 0)
    assert kinds(check(rows, scheduled(), now=now)) == [health.MISSING_RUN]


def test_expected_mode_can_be_read_only():
    rows = [
        row("r0", mode="read_only", start=at(2026, 11, 19, 2, 0)),
        row("r1", mode="read_only", start=at(2026, 11, 20, 2, 1)),
    ]
    now = at(2026, 11, 20, 5, 0)
    expectation = scheduled(expected_mode="read_only")
    assert check(rows, expectation, now=now).findings == ()


def test_run_of_any_status_counts_as_started():
    rows = [
        previous_day_run(),
        row("r1", status="failed", start=at(2026, 11, 20, 2, 1)),
    ]
    now = at(2026, 11, 20, 5, 0)
    assert check(rows, scheduled(), now=now).findings == ()


def test_weekday_schedule_skips_other_days():
    # 2026-11-20 is a Friday (4). Only Monday (0) is scheduled.
    expectation = StageExpectation(
        max_running=timedelta(minutes=60),
        schedule=Schedule(times=("03:00",), timezone="Europe/Stockholm", weekdays=(0,)),
        grace=timedelta(minutes=15),
    )
    rows = [row("r0", start=at(2026, 11, 16, 2, 0))]
    assert check(rows, expectation, now=at(2026, 11, 20, 12, 0)).findings == ()


def test_manual_stage_without_schedule_is_never_missing():
    result = check([], MANUAL, now=NOW)
    assert result.state == health.STATE_ASSESSED
    assert result.findings == ()


# --- daylight saving, schedule 02:30 Europe/Stockholm ---


def dst_expectation():
    return scheduled(times=("02:30",), grace=timedelta(0))


def test_spring_forward_nonexistent_time_uses_offset_before_change():
    # 2026-03-29 02:30 does not exist. fold=0 -> +01:00 -> 01:30 UTC.
    rows = [row("r0", start=at(2026, 3, 28, 1, 30))]
    before = check(rows, dst_expectation(), now=at(2026, 3, 29, 1, 29))
    after = check(rows, dst_expectation(), now=at(2026, 3, 29, 1, 31))
    assert before.findings == ()
    assert kinds(after) == [health.MISSING_RUN]
    assert after.findings[0].evidence["expected_at"] == "2026-03-29T01:30:00+00:00"


def test_autumn_ambiguous_time_uses_first_occurrence():
    # 2026-10-25 02:30 occurs twice. First (+02:00) is 00:30 UTC.
    rows = [row("r0", start=at(2026, 10, 24, 0, 30))]
    result = check(rows, dst_expectation(), now=at(2026, 10, 25, 0, 31))
    assert kinds(result) == [health.MISSING_RUN]
    assert result.findings[0].evidence["expected_at"] == "2026-10-25T00:30:00+00:00"


def test_autumn_window_is_25_hours_long():
    rows = [row("r0", start=at(2026, 10, 25, 0, 30))]
    # Next occurrence is 2026-10-26 02:30 CET = 01:30 UTC.
    assert check(rows, dst_expectation(), now=at(2026, 10, 26, 1, 0)).findings == ()
    result = check(rows, dst_expectation(), now=at(2026, 10, 26, 1, 31))
    assert kinds(result) == [health.MISSING_RUN]


def test_summer_time_uses_plus_two():
    # 2026-07-10 03:00 CEST = 01:00 UTC.
    expectation = scheduled(grace=timedelta(0))
    rows = [row("r0", start=at(2026, 7, 9, 1, 0))]
    result = check(rows, expectation, now=at(2026, 7, 10, 1, 1))
    assert result.findings[0].evidence["expected_at"] == "2026-07-10T01:00:00+00:00"


# --- paused, unconfigured ---


def test_paused_stage_reports_no_findings():
    rows = [row("r1", status="running", start=NOW - timedelta(hours=5))]
    result = check(rows, StageExpectation(max_running=60 * MIN, paused=True))
    assert result.state == health.STATE_PAUSED
    assert result.findings == ()


def test_unconfigured_stage_is_not_configured_never_healthy():
    rows = [row("r1", stage="grouping", start=NOW - timedelta(hours=1))]
    result = health.assess_pipeline(rows, {}, NOW, history_from=EARLY)
    assert [(item.stage, item.state) for item in result] == [
        ("grouping", health.STATE_NOT_CONFIGURED)
    ]
    assert result[0].findings == ()


def test_stages_argument_reports_stages_without_rows():
    result = health.assess_pipeline(
        [], {}, NOW, history_from=EARLY, stages=["telegram", "ranking"]
    )
    assert [(item.stage, item.state) for item in result] == [
        ("ranking", health.STATE_NOT_CONFIGURED),
        ("telegram", health.STATE_NOT_CONFIGURED),
    ]


# --- stuck runs ---


def test_run_stuck_in_running_is_reported():
    rows = [row("r1", status="running", start=NOW - timedelta(minutes=61))]
    result = check(rows, MANUAL)
    assert kinds(result) == [health.STUCK_RUN]
    finding = result.findings[0]
    assert finding.run_id == "r1"
    assert finding.threshold == {"max_running_seconds": 3600.0}
    assert finding.evidence["running_seconds"] == 3660.0


def test_run_exactly_at_max_running_is_not_stuck():
    rows = [row("r1", status="running", start=NOW - timedelta(minutes=60))]
    assert check(rows, MANUAL).findings == ()


def test_read_only_run_stuck_in_running_is_reported():
    rows = [
        row("r1", mode="read_only", status="running", start=NOW - timedelta(hours=3))
    ]
    assert kinds(check(rows, MANUAL)) == [health.STUCK_RUN]


def test_stuck_run_found_even_when_older_than_history_window():
    rows = [row("r1", status="running", start=NOW - timedelta(days=10))]
    result = check(rows, MANUAL, history_from=NOW - timedelta(hours=1))
    assert kinds(result) == [health.STUCK_RUN]


def test_overlapping_runs_are_assessed_separately():
    rows = [
        row("old", status="running", start=NOW - timedelta(hours=3)),
        row("new", status="running", start=NOW - timedelta(minutes=5)),
    ]
    result = check(rows, MANUAL)
    assert [finding.run_id for finding in result.findings] == ["old"]


def test_later_success_does_not_hide_earlier_stuck_run():
    rows = [
        row("old", status="running", start=NOW - timedelta(hours=3)),
        row("new", start=NOW - timedelta(hours=1)),
    ]
    assert kinds(check(rows, MANUAL)) == [health.STUCK_RUN]


# --- delivery age ---

WEEK = timedelta(days=7)


def aging(grace=timedelta(0)):
    return StageExpectation(max_running=60 * MIN, max_delivery_age=WEEK, grace=grace)


def test_delivery_just_inside_limit_is_fine():
    rows = [row("r1", start=NOW - WEEK - 5 * MIN, end=NOW - WEEK)]
    assert check(rows, aging()).findings == ()


def test_delivery_too_old_is_reported():
    end = NOW - WEEK - timedelta(seconds=1)
    rows = [row("r1", start=end - 5 * MIN, end=end)]
    result = check(rows, aging())
    assert kinds(result) == [health.STALE_DELIVERY]
    finding = result.findings[0]
    assert finding.run_id == "r1"
    assert finding.threshold == {"max_delivery_age_seconds": 604800.0}
    assert finding.evidence["last_delivery_finished_at"] == end.isoformat()


def test_read_only_success_is_not_a_delivery():
    old = NOW - timedelta(days=10)
    rows = [
        row("old", start=old - 5 * MIN, end=old),
        row("check", mode="read_only", start=NOW - 10 * MIN),
    ]
    result = check(rows, aging())
    assert kinds(result) == [health.STALE_DELIVERY]
    assert result.findings[0].run_id == "old"


@pytest.mark.parametrize("status", ["partial", "failed", "no_data"])
def test_only_success_counts_as_delivery(status):
    rows = [row("r1", status=status, start=NOW - 10 * MIN)]
    assert kinds(check(rows, aging())) == [health.STALE_DELIVERY]


def test_no_delivery_in_covered_window_is_stale():
    result = check([], aging())
    assert kinds(result) == [health.STALE_DELIVERY]
    assert result.findings[0].run_id is None
    assert result.findings[0].evidence["last_delivery_finished_at"] is None


def test_latest_delivery_is_used():
    rows = [
        row("old", start=NOW - timedelta(days=20)),
        row("new", start=NOW - timedelta(days=1)),
    ]
    assert check(rows, aging()).findings == ()


# --- assessment unavailable ---


def test_unreadable_history_is_unavailable_never_healthy():
    result = check(None, MANUAL)
    assert result.state == health.STATE_UNAVAILABLE
    assert kinds(result) == [health.ASSESSMENT_UNAVAILABLE]
    assert result.findings[0].evidence["reason"] == "history could not be read"


def test_unreadable_history_does_not_change_paused_or_unconfigured():
    result = health.assess_pipeline(
        None,
        {"ranking": StageExpectation(max_running=60 * MIN, paused=True)},
        NOW,
        history_from=EARLY,
        stages=["telegram"],
    )
    assert {item.stage: item.state for item in result} == {
        "ranking": health.STATE_PAUSED,
        "telegram": health.STATE_NOT_CONFIGURED,
    }


def test_row_with_invalid_time_makes_its_stage_unavailable():
    rows = [row("r1", start=NOW - 10 * MIN)]
    rows[0]["started_at"] = "not a time"
    assert check(rows, MANUAL).state == health.STATE_UNAVAILABLE


def test_row_without_timezone_makes_stage_unavailable():
    rows = [row("r1", start=NOW - 10 * MIN)]
    rows[0]["started_at"] = datetime(2026, 11, 20, 11, 0)
    assert check(rows, MANUAL).state == health.STATE_UNAVAILABLE


def test_finished_run_without_finished_at_is_incomplete():
    rows = [row("r1", start=NOW - 10 * MIN)]
    rows[0]["finished_at"] = None
    assert check(rows, MANUAL).state == health.STATE_UNAVAILABLE


def test_row_without_stage_makes_every_configured_stage_unavailable():
    rows = [{"run_id": "x"}]
    assert check(rows, MANUAL).state == health.STATE_UNAVAILABLE


def test_row_for_other_stage_does_not_make_stage_unavailable():
    bad = row("r1", stage="grouping", start=NOW - 10 * MIN)
    bad["status"] = "weird"
    assert check([bad], MANUAL).state == health.STATE_ASSESSED


def test_window_shorter_than_delivery_age_plus_grace_is_unavailable():
    needed = NOW - (WEEK + timedelta(minutes=15))
    ok = check([], aging(timedelta(minutes=15)), history_from=needed)
    short = check(
        [],
        aging(timedelta(minutes=15)),
        history_from=needed + timedelta(seconds=1),
    )
    assert kinds(ok) == [health.STALE_DELIVERY]
    assert short.state == health.STATE_UNAVAILABLE
    assert short.findings[0].evidence["required_from"] == needed.isoformat()


def test_unknown_history_window_is_unavailable_when_window_is_needed():
    assert check([], aging(), history_from=None).state == health.STATE_UNAVAILABLE


def test_window_must_reach_back_to_the_checked_schedule_occurrence():
    now = at(2026, 11, 20, 5, 0)
    short = check([], scheduled(), now=now, history_from=at(2026, 11, 20, 2, 30))
    assert short.state == health.STATE_UNAVAILABLE


def test_stuck_check_works_without_known_history_window():
    rows = [row("r1", status="running", start=NOW - timedelta(hours=3))]
    result = check(rows, MANUAL, history_from=None)
    assert kinds(result) == [health.STUCK_RUN]


# --- misc ---


def test_input_is_not_modified():
    rows = [
        row("a", status="running", start=NOW - timedelta(hours=3)),
        row("b", start=NOW - timedelta(days=9)),
    ]
    snapshot = copy.deepcopy(rows)
    expectations = {"ranking": aging()}
    expectations_snapshot = copy.deepcopy(expectations)
    health.assess_pipeline(rows, expectations, NOW, history_from=EARLY)
    assert rows == snapshot
    assert expectations == expectations_snapshot


def test_string_timestamps_from_supabase_are_accepted():
    rows = [row("r1", status="running", start=NOW - timedelta(hours=3))]
    rows[0]["started_at"] = "2026-11-20T09:00:00Z"
    assert kinds(check(rows, MANUAL)) == [health.STUCK_RUN]


def test_naive_now_is_rejected():
    with pytest.raises(ValueError, match="now must be a timezone-aware"):
        health.assess_pipeline([], {}, datetime(2026, 11, 20), history_from=EARLY)


def test_findings_serialize_to_json():
    rows = [row("r1", status="running", start=NOW - timedelta(hours=3))]
    result = check(rows, aging())
    json.dumps(result.as_dict())


def test_default_schedule_timezone_is_utc():
    assert Schedule(times=("03:00",)).timezone == "UTC"


def test_ranking_is_the_only_configured_stage_and_has_no_schedule():
    assert list(EXPECTATIONS) == ["ranking"]
    ranking = EXPECTATIONS["ranking"]
    assert ranking.schedule is None
    assert ranking.max_running == timedelta(minutes=60)
    assert ranking.max_delivery_age == timedelta(days=7)
    assert ranking.expected_mode == "write"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"max_running": timedelta(0)},
        {"max_running": MIN, "grace": -MIN},
        {"max_running": MIN, "max_delivery_age": timedelta(0)},
        {"max_running": MIN, "expected_mode": "dry"},
    ],
)
def test_invalid_expectations_are_rejected(kwargs):
    with pytest.raises(ValueError):
        StageExpectation(**kwargs)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"times": ()},
        {"times": ("3:00",)},
        {"times": ("25:00",)},
        {"times": ("03:00",), "timezone": "Not/AZone"},
        {"times": ("03:00",), "weekdays": (7,)},
        {"times": ("03:00",), "weekdays": ()},
    ],
)
def test_invalid_schedules_are_rejected(kwargs):
    with pytest.raises((ValueError, KeyError)):
        Schedule(**kwargs)
