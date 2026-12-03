"""Check pipeline_runs for missing, stuck and stale pipeline work.

Read-only. Reads public.pipeline_runs, compares it with the expectations in
pipeline_expectations.py and prints the findings. It never changes a row or a
status. A stuck run is marked failed manually (see docs/pipeline-monitoring.md).

Usage:
    python src/check_pipeline_health.py            readable report
    python src/check_pipeline_health.py --json     machine-readable report

Needs SUPABASE_URL and SUPABASE_KEY (read access to pipeline_runs), taken
from the environment or .env, like the other scripts.

Exit codes:
    0  every configured stage was assessed and there are no findings
       (stages that are not configured or paused do not count as findings)
    1  there are findings, or the assessment could not be made (unreadable
       history, missing configuration, incomplete history)
"""

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen

from dotenv import load_dotenv

if __package__:
    from .pipeline_expectations import EXPECTATIONS
    from .pipeline_health import (
        ASSESSMENT_UNAVAILABLE,
        MISSING_RUN,
        STALE_DELIVERY,
        STUCK_RUN,
        assess_pipeline,
        required_history_window,
    )
    from .pipeline_monitoring import SUPPORTED_STAGES, build_supabase_request
else:
    from pipeline_expectations import EXPECTATIONS
    from pipeline_health import (
        ASSESSMENT_UNAVAILABLE,
        MISSING_RUN,
        STALE_DELIVERY,
        STUCK_RUN,
        assess_pipeline,
        required_history_window,
    )
    from pipeline_monitoring import SUPPORTED_STAGES, build_supabase_request

ROOT = Path(__file__).resolve().parent.parent
COLUMNS = "run_id,correlation_id,stage,mode,status,started_at,finished_at"
PAGE_SIZE = 100
MAX_PAGES = 200
MIN_WINDOW = timedelta(days=1)


class HistoryReadError(RuntimeError):
    """Raised when the run history cannot be read completely."""


def request_json(url, key, *, method="GET", payload=None):
    request = build_supabase_request(url, key, method=method, payload=payload)
    try:
        with urlopen(request, timeout=60) as response:
            return json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, OSError, json.JSONDecodeError) as error:
        raise HistoryReadError(f"Supabase request failed: {error}") from error


def fetch_pipeline_runs(request, *, url, key, history_from):
    """Read runs started since history_from, plus every run still running.

    Runs in status running are read regardless of age, otherwise a run that
    got stuck long ago would be invisible. The next page starts after the rows
    already read, and reading stops only at an empty page, so a server that
    returns fewer rows than asked for never makes the history look complete
    too early. Any failure, a non-list answer or a history that needs more
    than MAX_PAGES requests raises HistoryReadError, so the caller never
    treats a partial history as complete.
    """
    since = history_from.astimezone(UTC).isoformat()
    rows = []
    for _ in range(MAX_PAGES):
        query = urlencode(
            {
                "select": COLUMNS,
                "or": f"(started_at.gte.{since},status.eq.running)",
                "order": "started_at.desc,run_id.asc",
                "limit": PAGE_SIZE,
                "offset": len(rows),
            }
        )
        try:
            batch = request(f"{url}/rest/v1/pipeline_runs?{query}", key)
        except HistoryReadError:
            raise
        except Exception as error:
            raise HistoryReadError(f"Could not read pipeline_runs: {error}") from error
        if not isinstance(batch, list):
            raise HistoryReadError("Supabase returned a non-list for pipeline_runs.")
        if not batch:
            return rows
        rows.extend(batch)
    raise HistoryReadError(
        f"pipeline_runs needs more than {MAX_PAGES} requests to read in the window."
    )


def run_check(
    *,
    url,
    key,
    now=None,
    request=request_json,
    expectations=EXPECTATIONS,
    stages=SUPPORTED_STAGES,
):
    """Read the history and assess it. Returns a report dict."""
    if not url or not key:
        raise ValueError("SUPABASE_URL and SUPABASE_KEY are required.")
    url = url.rstrip("/")
    now = now or datetime.now(UTC)
    window = max(required_history_window(expectations), MIN_WINDOW)
    history_from = now - window

    read_error = None
    try:
        runs = fetch_pipeline_runs(request, url=url, key=key, history_from=history_from)
    except HistoryReadError as error:
        runs = None
        read_error = str(error)

    assessments = assess_pipeline(
        runs, expectations, now, history_from=history_from, stages=stages
    )
    finding_count = sum(len(item.findings) for item in assessments)
    return {
        "checked_at": now.astimezone(UTC).isoformat(),
        "history_from": history_from.astimezone(UTC).isoformat(),
        "read_error": read_error,
        "ok": finding_count == 0 and read_error is None,
        "finding_count": finding_count,
        "stages": [item.as_dict() for item in assessments],
    }


def _minutes(seconds):
    return f"{seconds / 60:.0f} min"


def describe_finding(finding):
    kind, evidence, threshold = (
        finding["kind"],
        finding["evidence"],
        finding["threshold"],
    )
    if kind == STUCK_RUN:
        return (
            f"stuck run {finding['run_id']} ({evidence['mode']}): running for "
            f"{_minutes(evidence['running_seconds'])} since {evidence['started_at']}, "
            f"limit {_minutes(threshold['max_running_seconds'])}"
        )
    if kind == MISSING_RUN:
        return (
            f"missing run: no {evidence['expected_mode']} run started since "
            f"{evidence['expected_at']}, grace "
            f"{_minutes(threshold['grace_seconds'])}"
        )
    if kind == STALE_DELIVERY:
        last = evidence["last_delivery_finished_at"] or "none in the window"
        days = threshold["max_delivery_age_seconds"] / 86400
        return f"stale delivery: last confirmed delivery {last}, limit {days:g} days"
    if kind == ASSESSMENT_UNAVAILABLE:
        details = ", ".join(f"{name}={value}" for name, value in evidence.items())
        return f"assessment unavailable: {details}"
    return f"{kind}: {evidence}"


def format_report(report):
    lines = [
        f"Pipeline health check at {report['checked_at']}",
        f"History window from {report['history_from']}",
    ]
    if report["read_error"]:
        lines.append(f"History could not be read: {report['read_error']}")
    for stage in report["stages"]:
        if stage["state"] == "not_configured":
            lines.append(f"{stage['stage']}: not configured")
        elif stage["state"] == "paused":
            lines.append(f"{stage['stage']}: paused")
        elif not stage["findings"]:
            lines.append(f"{stage['stage']}: OK")
        else:
            lines.append(f"{stage['stage']}: {len(stage['findings'])} finding(s)")
            lines.extend(f"  - {describe_finding(f)}" for f in stage["findings"])
    lines.append(
        "Result: OK"
        if report["ok"]
        else f"Result: {report['finding_count']} finding(s) need attention"
    )
    return "\n".join(lines)


def main(argv=None, *, request=request_json, now=None):
    parser = argparse.ArgumentParser(
        description="Check pipeline_runs for missing, stuck and stale runs."
    )
    parser.add_argument("--json", action="store_true", help="Print the report as JSON.")
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env")
    try:
        report = run_check(
            url=os.getenv("SUPABASE_URL", "").strip(),
            key=os.getenv("SUPABASE_KEY", "").strip(),
            now=now,
            request=request,
        )
    except ValueError as error:
        print(f"Assessment not possible: {error}", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
