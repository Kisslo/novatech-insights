"""Find pipeline work that did not start, is stuck, or is too old.

Pure logic: rows from public.pipeline_runs, expectations and the current
time go in, findings come out. Nothing here reads a database, reads the
clock, or changes a row or a status. Marking a stuck run as failed is done
manually, after confirming that the process is gone.

Requirements on the caller (the CLI in a later PR):
- Fetch every run still in status running, regardless of age. Otherwise a
  run that got stuck ten days ago is invisible.
- Pass history_from, the start of the window the rows cover. If the window
  is shorter than a stage needs, the stage is reported as unavailable.

The check shows the current state, not an audit: a missed scheduled run
stops being reported once a later scheduled run starts.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

if __package__:
    from .pipeline_expectations import parse_clock_time
    from .pipeline_monitoring import SUPPORTED_MODES, SUPPORTED_STATUSES
else:
    from pipeline_expectations import parse_clock_time
    from pipeline_monitoring import SUPPORTED_MODES, SUPPORTED_STATUSES

UTC = timezone.utc

MISSING_RUN = "missing_run"
STUCK_RUN = "stuck_run"
STALE_DELIVERY = "stale_delivery"
ASSESSMENT_UNAVAILABLE = "assessment_unavailable"

STATE_ASSESSED = "assessed"
STATE_NOT_CONFIGURED = "not_configured"
STATE_PAUSED = "paused"
STATE_UNAVAILABLE = "unavailable"

# Longest gap between two scheduled times we need to look across.
_SCHEDULE_LOOKBACK_DAYS = 8


@dataclass(frozen=True)
class Finding:
    kind: str
    stage: str
    run_id: str | None
    evidence: dict
    threshold: dict

    def as_dict(self):
        return {
            "kind": self.kind,
            "stage": self.stage,
            "run_id": self.run_id,
            "evidence": self.evidence,
            "threshold": self.threshold,
        }


@dataclass(frozen=True)
class StageAssessment:
    stage: str
    state: str
    findings: tuple[Finding, ...] = field(default_factory=tuple)

    def as_dict(self):
        return {
            "stage": self.stage,
            "state": self.state,
            "findings": [finding.as_dict() for finding in self.findings],
        }


class _InvalidRow(ValueError):
    pass


def assess_pipeline(runs, expectations, now, *, history_from=None, stages=None):
    """Assess stages against their expectations.

    runs: list of dict rows from public.pipeline_runs (run_id, stage, mode,
        status, started_at, finished_at; correlation_id is not used), or
        None when the history could not be read.
    expectations: mapping stage name -> StageExpectation.
    now: timezone-aware current time. Always a parameter.
    history_from: timezone-aware start of the window that runs covers.
    stages: stage names to report. Default: configured stages plus every
        stage that appears in runs.

    Returns a list of StageAssessment sorted by stage name.
    """
    now = _require_aware(now, "now")
    if history_from is not None:
        history_from = _require_aware(history_from, "history_from")

    parsed, bad_stages, bad_all = _parse_runs(runs)

    names = set(expectations)
    if stages is not None:
        names |= set(stages)
    if parsed is not None:
        names |= {row["stage"] for row in parsed}
    result = []
    for stage in sorted(names):
        expectation = expectations.get(stage)
        if expectation is None:
            result.append(StageAssessment(stage, STATE_NOT_CONFIGURED))
        elif expectation.paused:
            result.append(StageAssessment(stage, STATE_PAUSED))
        elif parsed is None or bad_all or stage in bad_stages:
            reason = (
                "history could not be read"
                if parsed is None
                else "history contains rows that cannot be assessed"
            )
            result.append(_unavailable(stage, {"reason": reason}, {}))
        else:
            stage_rows = [row for row in parsed if row["stage"] == stage]
            result.append(
                _assess_stage(stage, expectation, stage_rows, now, history_from)
            )
    return result


def required_history_window(expectations):
    """Return how far back the history must reach for every active stage.

    The caller passes now - window as history_from. Stages that are paused
    need no history. A schedule needs the latest due occurrence, which is
    never older than the search window used below.
    """
    windows = [timedelta(0)]
    for expectation in expectations.values():
        if expectation.paused:
            continue
        if expectation.max_delivery_age is not None:
            windows.append(expectation.max_delivery_age + expectation.grace)
        if expectation.schedule is not None:
            windows.append(timedelta(days=_SCHEDULE_LOOKBACK_DAYS + 2))
    return max(windows)


def _assess_stage(stage, expectation, rows, now, history_from):
    last_due = None
    next_due = None
    if expectation.schedule is not None:
        last_due, next_due = _last_due_occurrence(
            expectation.schedule, expectation.grace, now
        )

    required_from = _required_history_start(expectation, now, last_due)
    if required_from is not None and (
        history_from is None or history_from > required_from
    ):
        return _unavailable(
            stage,
            {
                "reason": "history window is shorter than the stage needs",
                "history_from": _iso(history_from),
                "required_from": _iso(required_from),
            },
            {},
        )

    findings = []
    findings.extend(_missing_run(stage, expectation, rows, last_due, next_due, now))
    findings.extend(_stuck_runs(stage, expectation, rows, now))
    findings.extend(_stale_delivery(stage, expectation, rows, now))
    return StageAssessment(stage, STATE_ASSESSED, tuple(findings))


def _missing_run(stage, expectation, rows, last_due, next_due, now):
    if last_due is None:
        return []
    started = [
        row
        for row in rows
        if row["mode"] == expectation.expected_mode
        and last_due <= row["started_at"]
        and (next_due is None or row["started_at"] < next_due)
    ]
    if started:
        return []
    return [
        Finding(
            MISSING_RUN,
            stage,
            None,
            {
                "expected_at": _iso(last_due),
                "expected_mode": expectation.expected_mode,
                "now": _iso(now),
            },
            {"grace_seconds": expectation.grace.total_seconds()},
        )
    ]


def _stuck_runs(stage, expectation, rows, now):
    limit = expectation.max_running
    findings = []
    for row in rows:
        if row["status"] != "running":
            continue
        running_for = now - row["started_at"]
        if running_for > limit:
            findings.append(
                Finding(
                    STUCK_RUN,
                    stage,
                    row["run_id"],
                    {
                        "started_at": _iso(row["started_at"]),
                        "mode": row["mode"],
                        "running_seconds": running_for.total_seconds(),
                        "now": _iso(now),
                    },
                    {"max_running_seconds": limit.total_seconds()},
                )
            )
    return sorted(findings, key=lambda finding: finding.evidence["started_at"])


def _stale_delivery(stage, expectation, rows, now):
    limit = expectation.max_delivery_age
    if limit is None:
        return []
    deliveries = [
        row for row in rows if row["mode"] == "write" and row["status"] == "success"
    ]
    latest = max(deliveries, key=lambda row: row["finished_at"], default=None)
    if latest is not None and now - latest["finished_at"] <= limit:
        return []
    return [
        Finding(
            STALE_DELIVERY,
            stage,
            None if latest is None else latest["run_id"],
            {
                "last_delivery_finished_at": (
                    None if latest is None else _iso(latest["finished_at"])
                ),
                "now": _iso(now),
            },
            {"max_delivery_age_seconds": limit.total_seconds()},
        )
    ]


def _required_history_start(expectation, now, last_due):
    candidates = []
    if expectation.max_delivery_age is not None:
        candidates.append(now - (expectation.max_delivery_age + expectation.grace))
    if last_due is not None:
        candidates.append(last_due)
    return min(candidates) if candidates else None


def _last_due_occurrence(schedule, grace, now):
    """Return (latest due start, next start after it), both in UTC.

    An occurrence is due when now is later than occurrence + grace. Exactly
    on the boundary it is not yet due. Either value is None when none exists
    in the search window.
    """
    zone = ZoneInfo(schedule.timezone)
    local_today = now.astimezone(zone).date()
    occurrences = set()
    for offset in range(-_SCHEDULE_LOOKBACK_DAYS, _SCHEDULE_LOOKBACK_DAYS + 1):
        day = local_today + timedelta(days=offset)
        if schedule.weekdays is not None and day.weekday() not in schedule.weekdays:
            continue
        for value in schedule.times:
            hour, minute = parse_clock_time(value)
            # fold=0: a time that does not exist (spring) maps to the offset
            # before the change; a time that occurs twice (autumn) maps to
            # its first occurrence.
            local = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone)
            occurrences.add(local.astimezone(UTC))
    due = [moment for moment in occurrences if moment + grace < now]
    if not due:
        return None, None
    last_due = max(due)
    later = [moment for moment in occurrences if moment > last_due]
    return last_due, (min(later) if later else None)


def _parse_runs(runs):
    """Return (rows, stages with unusable rows, any unusable row w/o stage)."""
    if runs is None:
        return None, set(), False
    rows = []
    bad_stages = set()
    bad_all = False
    for raw in runs:
        try:
            rows.append(_parse_row(raw))
        except _InvalidRow:
            stage = raw.get("stage") if isinstance(raw, dict) else None
            if isinstance(stage, str):
                bad_stages.add(stage)
            else:
                bad_all = True
    return rows, bad_stages, bad_all


def _parse_row(raw):
    if not isinstance(raw, dict):
        raise _InvalidRow
    run_id, stage = raw.get("run_id"), raw.get("stage")
    if not run_id or not isinstance(stage, str) or not stage:
        raise _InvalidRow
    if raw.get("mode") not in SUPPORTED_MODES:
        raise _InvalidRow
    status = raw.get("status")
    if status not in SUPPORTED_STATUSES:
        raise _InvalidRow
    started_at = _parse_time(raw.get("started_at"))
    finished_raw = raw.get("finished_at")
    if status == "running":
        if finished_raw is not None:
            raise _InvalidRow
        finished_at = None
    else:
        finished_at = _parse_time(finished_raw)
    return {
        "run_id": str(run_id),
        "stage": stage,
        "mode": raw["mode"],
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
    }


def _parse_time(value):
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as error:
            raise _InvalidRow from error
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise _InvalidRow
    return value.astimezone(UTC)


def _unavailable(stage, evidence, threshold):
    return StageAssessment(
        stage,
        STATE_UNAVAILABLE,
        (Finding(ASSESSMENT_UNAVAILABLE, stage, None, evidence, threshold),),
    )


def _require_aware(value, name):
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime.")
    return value.astimezone(UTC)


def _iso(value):
    return None if value is None else value.astimezone(UTC).isoformat()
