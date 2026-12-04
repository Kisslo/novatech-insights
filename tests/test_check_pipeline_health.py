import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

import check_pipeline_health as cli
from pipeline_expectations import StageExpectation
from pipeline_health import required_history_window

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=UTC)
URL = "https://example.supabase.co"
KEY = "test-key-not-a-secret"


def run_row(run_id, *, status="success", mode="write", stage="ranking", hours_ago=1):
    started = NOW - timedelta(hours=hours_ago)
    return {
        "run_id": run_id,
        "correlation_id": None,
        "stage": stage,
        "mode": mode,
        "status": status,
        "started_at": started.isoformat(),
        "finished_at": (
            None
            if status == "running"
            else (started + timedelta(minutes=5)).isoformat()
        ),
    }


class FakeSupabase:
    """Answers GET requests for pipeline_runs from a list, page by page.

    cap: the most rows the fake server returns per request, whatever limit
    was asked for (like a server-side row limit).
    """

    def __init__(self, rows, fail=None, answer=None, cap=None):
        self.rows = rows
        self.fail = fail
        self.answer = answer
        self.cap = cap
        self.urls = []
        self.kwargs = []

    def __call__(self, url, key, **kwargs):
        self.urls.append((url, key))
        self.kwargs.append(kwargs)
        if self.fail:
            raise self.fail
        if self.answer is not None:
            return self.answer
        query = parse_qs(urlparse(url).query)
        offset, limit = int(query["offset"][0]), int(query["limit"][0])
        if self.cap is not None:
            limit = min(limit, self.cap)
        return self.rows[offset : offset + limit]


def check(rows, **kwargs):
    return cli.run_check(
        url=URL, key=KEY, now=NOW, request=FakeSupabase(rows), **kwargs
    )


def ranking_stage(report):
    return next(item for item in report["stages"] if item["stage"] == "ranking")


# --- reading the history ---


def test_request_asks_for_window_and_all_running_runs():
    fake = FakeSupabase([])
    cli.run_check(url=URL + "/", key=KEY, now=NOW, request=fake)
    url, key = fake.urls[0]
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    assert parsed.path == "/rest/v1/pipeline_runs"
    assert url.startswith(URL + "/rest")
    assert key == KEY
    since = (NOW - timedelta(days=7)).isoformat()
    assert query["or"] == [f"(started_at.gte.{since},status.eq.running)"]
    assert query["select"] == [cli.COLUMNS]


def test_all_pages_are_read(monkeypatch):
    monkeypatch.setattr(cli, "PAGE_SIZE", 2)
    rows = [run_row(f"r{i}", hours_ago=i + 1) for i in range(5)]
    fake = FakeSupabase(rows)
    result = cli.fetch_pipeline_runs(
        fake, url=URL, key=KEY, history_from=NOW - timedelta(days=1)
    )
    assert [row["run_id"] for row in result] == [f"r{i}" for i in range(5)]
    assert len(fake.urls) == 4


def test_exact_page_boundary_reads_one_more_page(monkeypatch):
    monkeypatch.setattr(cli, "PAGE_SIZE", 2)
    rows = [run_row(f"r{i}", hours_ago=i + 1) for i in range(4)]
    fake = FakeSupabase(rows)
    result = cli.fetch_pipeline_runs(
        fake, url=URL, key=KEY, history_from=NOW - timedelta(days=1)
    )
    assert len(result) == 4
    assert len(fake.urls) == 3


def test_server_row_cap_below_page_size_does_not_lose_rows(monkeypatch):
    monkeypatch.setattr(cli, "PAGE_SIZE", 5)
    rows = [run_row(f"r{i}", hours_ago=i + 1) for i in range(7)]
    fake = FakeSupabase(rows, cap=2)
    result = cli.fetch_pipeline_runs(
        fake, url=URL, key=KEY, history_from=NOW - timedelta(days=1)
    )
    assert [row["run_id"] for row in result] == [f"r{i}" for i in range(7)]


def test_too_many_rows_is_a_read_error_not_a_partial_history(monkeypatch):
    monkeypatch.setattr(cli, "PAGE_SIZE", 1)
    monkeypatch.setattr(cli, "MAX_PAGES", 3)
    rows = [run_row(f"r{i}") for i in range(10)]
    with pytest.raises(cli.HistoryReadError, match="more than"):
        cli.fetch_pipeline_runs(FakeSupabase(rows), url=URL, key=KEY, history_from=NOW)


@pytest.mark.parametrize(
    "fake",
    [
        FakeSupabase([], fail=cli.HistoryReadError("down")),
        FakeSupabase([], fail=RuntimeError("boom")),
        FakeSupabase([], answer={"message": "not a list"}),
    ],
)
def test_unreadable_history_gives_unavailable_never_ok(fake):
    report = cli.run_check(url=URL, key=KEY, now=NOW, request=fake)
    assert report["ok"] is False
    assert report["read_error"]
    stage = ranking_stage(report)
    assert stage["state"] == "unavailable"
    assert stage["findings"][0]["kind"] == "assessment_unavailable"


# --- report content ---


def test_healthy_history_is_ok():
    report = check([run_row("r1", hours_ago=2)])
    assert report["ok"] is True
    assert report["finding_count"] == 0
    assert report["read_error"] is None
    assert ranking_stage(report)["state"] == "assessed"


def test_all_supported_stages_are_reported():
    report = check([])
    stages = {item["stage"]: item["state"] for item in report["stages"]}
    assert stages["collection"] == "not_configured"
    assert stages["telegram"] == "not_configured"
    assert stages["ranking"] == "assessed"


def test_old_stuck_run_is_found_even_if_outside_window():
    rows = [
        run_row("good", hours_ago=2),
        run_row("stuck", status="running", hours_ago=24 * 10),
    ]
    report = check(rows)
    findings = ranking_stage(report)["findings"]
    assert [item["kind"] for item in findings] == ["stuck_run"]
    assert findings[0]["run_id"] == "stuck"
    assert report["ok"] is False


def test_stale_delivery_is_found():
    report = check([run_row("old", hours_ago=24 * 8)])
    kinds = [item["kind"] for item in ranking_stage(report)["findings"]]
    assert kinds == ["stale_delivery"]


def test_readable_report_lists_findings_and_not_the_key():
    rows = [run_row("stuck", status="running", hours_ago=3)]
    text = cli.format_report(check(rows))
    assert "ranking: 2 finding(s)" in text
    assert "stuck run stuck (write): running for 180 min" in text
    assert "limit 60 min" in text
    assert "stale delivery: last confirmed delivery none in the window" in text
    assert "collection: not configured" in text
    assert text.endswith("Result: 2 finding(s) need attention")
    assert KEY not in text


def test_readable_report_ok():
    text = cli.format_report(check([run_row("r1", hours_ago=2)]))
    assert "ranking: OK" in text
    assert text.endswith("Result: OK")


def test_readable_report_shows_read_error():
    fake = FakeSupabase([], fail=cli.HistoryReadError("down"))
    report = cli.run_check(url=URL, key=KEY, now=NOW, request=fake)
    text = cli.format_report(report)
    assert "History could not be read: down" in text
    assert "assessment unavailable" in text


# --- history window ---


def test_window_follows_the_expectations():
    window = required_history_window(
        {
            "ranking": StageExpectation(
                max_running=timedelta(minutes=60),
                max_delivery_age=timedelta(days=7),
                grace=timedelta(minutes=15),
            )
        }
    )
    assert window == timedelta(days=7, minutes=15)


def test_paused_stage_needs_no_window():
    window = required_history_window(
        {
            "ranking": StageExpectation(
                max_running=timedelta(minutes=60),
                max_delivery_age=timedelta(days=7),
                paused=True,
            )
        }
    )
    assert window == timedelta(0)


def test_run_check_uses_a_window_that_the_logic_accepts():
    # Grace on a stage must not make the history window too short.
    expectations = {
        "ranking": StageExpectation(
            max_running=timedelta(minutes=60),
            max_delivery_age=timedelta(days=7),
            grace=timedelta(minutes=15),
        )
    }
    report = cli.run_check(
        url=URL, key=KEY, now=NOW, request=FakeSupabase([]), expectations=expectations
    )
    assert ranking_stage(report)["state"] == "assessed"


# --- command line ---


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(cli, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("SUPABASE_URL", URL)
    monkeypatch.setenv("SUPABASE_KEY", KEY)


def test_exit_code_0_when_ok(env, capsys):
    code = cli.main([], request=FakeSupabase([run_row("r1")]), now=NOW)
    assert code == 0
    assert "Result: OK" in capsys.readouterr().out


def test_exit_code_1_with_findings(env, capsys):
    rows = [run_row("stuck", status="running", hours_ago=3)]
    assert cli.main([], request=FakeSupabase(rows), now=NOW) == 1


def test_exit_code_1_when_history_is_unreadable(env, capsys):
    fake = FakeSupabase([], fail=cli.HistoryReadError("down"))
    assert cli.main([], request=fake, now=NOW) == 1


def test_exit_code_1_without_configuration(env, monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_KEY", "")
    assert cli.main([], request=FakeSupabase([]), now=NOW) == 1
    assert "Assessment not possible" in capsys.readouterr().err


def test_json_output_is_machine_readable(env, capsys):
    rows = [run_row("stuck", status="running", hours_ago=3)]
    code = cli.main(["--json"], request=FakeSupabase(rows), now=NOW)
    report = json.loads(capsys.readouterr().out)
    assert code == 1
    assert report["ok"] is False
    assert report["checked_at"] == NOW.isoformat()
    assert KEY not in json.dumps(report)


def test_check_never_writes(env):
    fake = FakeSupabase([run_row("r1")])
    cli.main([], request=fake, now=NOW)
    # Only plain GET calls: no method and no payload were ever passed.
    assert fake.urls
    assert all(kwargs == {} for kwargs in fake.kwargs)


def test_schedule_needs_a_window_reaching_the_checked_occurrence():
    from pipeline_expectations import Schedule

    window = required_history_window(
        {
            "ranking": StageExpectation(
                max_running=timedelta(minutes=60),
                schedule=Schedule(times=("03:00",)),
            )
        }
    )
    assert window >= timedelta(days=8)
