"""Expectations per pipeline stage for the missing/stale-run check.

Changing a threshold or adding a stage is an edit to EXPECTATIONS below,
reviewed through a pull request. Nothing here is stored in Supabase.

The values are starting values. They cannot be derived from the repository
and must be adjusted after real runs, with the stage owner's approval.
"""

from dataclasses import dataclass
from datetime import timedelta
from zoneinfo import ZoneInfo

if __package__:
    from .pipeline_monitoring import SUPPORTED_MODES
else:
    from pipeline_monitoring import SUPPORTED_MODES

DEFAULT_TIMEZONE = "UTC"


@dataclass(frozen=True)
class Schedule:
    """Expected start times as local clock time plus an IANA zone name.

    times: "HH:MM" strings in the named zone.
    weekdays: None for every day, otherwise ints with Monday = 0.

    Daylight saving is handled by the zone, never by a fixed offset. A local
    time that does not exist (spring) or occurs twice (autumn) is resolved
    with fold=0 (see pipeline_health).
    """

    times: tuple[str, ...]
    timezone: str = DEFAULT_TIMEZONE
    weekdays: tuple[int, ...] | None = None

    def __post_init__(self):
        if not self.times:
            raise ValueError("Schedule needs at least one time.")
        for value in self.times:
            parse_clock_time(value)
        ZoneInfo(self.timezone)
        if self.weekdays is not None:
            if not self.weekdays or any(
                not isinstance(day, int) or not 0 <= day <= 6 for day in self.weekdays
            ):
                raise ValueError("weekdays must be ints 0-6, or None.")


@dataclass(frozen=True)
class StageExpectation:
    """What a stage is expected to do.

    schedule: None means the stage is manual or event-driven. It is then
        never reported as a missing run.
    grace: how late a scheduled start may be before it counts as missing.
    max_running: longest time a run may stay in status running.
    max_delivery_age: oldest accepted latest confirmed delivery
        (mode write, status success). None means no requirement.
    expected_mode: only runs in this mode count as the schedule having
        started. A read_only validation run never hides a missing write run.
    paused: planned pause. The stage is reported as paused, with no findings.
    """

    max_running: timedelta
    schedule: Schedule | None = None
    grace: timedelta = timedelta(0)
    max_delivery_age: timedelta | None = None
    expected_mode: str = "write"
    paused: bool = False

    def __post_init__(self):
        if self.max_running <= timedelta(0):
            raise ValueError("max_running must be positive.")
        if self.grace < timedelta(0):
            raise ValueError("grace must not be negative.")
        if self.max_delivery_age is not None and self.max_delivery_age <= timedelta(0):
            raise ValueError("max_delivery_age must be positive.")
        if self.expected_mode not in SUPPORTED_MODES:
            raise ValueError(f"Unsupported expected_mode: {self.expected_mode!r}")


def parse_clock_time(value):
    """Parse "HH:MM" into (hour, minute)."""
    try:
        hour_text, minute_text = value.split(":")
        hour, minute = int(hour_text), int(minute_text)
    except (ValueError, AttributeError) as error:
        raise ValueError(f"Invalid time {value!r}, expected HH:MM.") from error
    if len(hour_text) != 2 or len(minute_text) != 2:
        raise ValueError(f"Invalid time {value!r}, expected HH:MM.")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid time {value!r}, expected HH:MM.")
    return hour, minute


# Batch stages (collection, upload, grouping, ranking, labeling): max running
# 60 minutes, max delivery age 7 days. API stages (draft_generation,
# publishing, telegram): max running 10 minutes, no age requirement.
# Note: the stage "publishing" does not exist in public.pipeline_runs until a
# migration adds it to the stage CHECK constraint. Do not configure it here
# before that migration has been applied in the shared Supabase.
# Only ranking is configured so far. No stage has a schedule configured here.
# Whether n8n starts the stages manually or on a schedule is not verified from
# the repository.
EXPECTATIONS = {
    "ranking": StageExpectation(
        max_running=timedelta(minutes=60),
        max_delivery_age=timedelta(days=7),
    ),
}
