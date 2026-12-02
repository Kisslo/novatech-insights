"""Monitoring of the news upload (#71). Simulated responses only."""

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest

from src import store_news

RECENT = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
OLD = (datetime.now(UTC) - timedelta(days=30)).isoformat(timespec="seconds")
SECRET = "test-secret-key"


def row(index, **changes):
    article = {
        "title": f"Title {index}",
        "link": f"https://example.com/news/{index}",
        "source": "TechCrunch",
        "published": RECENT,
        "subject": "",
        "description": "Full article text that must not be monitored.",
    }
    article.update(changes)
    return article


@pytest.fixture
def news_csv(tmp_path, monkeypatch):
    path = tmp_path / "news.csv"
    monkeypatch.setattr(store_news, "CSV_FILE", path)

    def write(rows):
        with path.open("w", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=store_news.FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        return path

    return write


class FakeMonitoring:
    """Records pipeline_runs requests and can fail on POST or PATCH."""

    def __init__(self, fail_on=None):
        self.calls = []
        self.fail_on = fail_on

    def __call__(self, url, key, *, method="GET", payload=None):
        self.calls.append((method, url, payload))
        if method == self.fail_on:
            raise RuntimeError("supabase is down")
        if method == "POST":
            return [{"run_id": payload["run_id"]}]
        run_id = parse_qs(urlparse(url).query)["run_id"][0].removeprefix("eq.")
        return [{"run_id": run_id}]

    def started(self):
        method, url, payload = self.calls[0]
        assert method == "POST"
        return payload

    def finished(self):
        method, url, payload = self.calls[-1]
        assert method == "PATCH"
        assert "status=eq.running" in url
        return payload


@pytest.fixture
def uploads(monkeypatch):
    """Simulated answers from the news table, one per batch."""
    answers = []
    sent = []

    def fake_urlopen(request, timeout):
        sent.append(json.loads(request.data.decode("utf-8")))
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bytes):
            return io.BytesIO(answer)
        return io.BytesIO(json.dumps(answer).encode("utf-8"))

    monkeypatch.setattr(store_news, "urlopen", fake_urlopen)
    return answers, sent


def saved_ids(count):
    return [{"id": index} for index in range(count)]


def run(monitoring, upload=True):
    return store_news.run_upload(
        url="https://example.test/",
        key=SECRET,
        upload=upload,
        request=monitoring,
    )


def http_error(code):
    return store_news.HTTPError("https://example.test", code, "Error", None, None)


def test_run_is_created_with_upload_stage_and_mode(news_csv, uploads):
    news_csv([row(1)])
    uploads[0].append(saved_ids(1))
    monitoring = FakeMonitoring()

    result = run(monitoring)

    started = monitoring.started()
    assert started["stage"] == "upload"
    assert started["mode"] == "write"
    assert started["status"] == "running"
    assert started["run_id"] == result["run_id"]
    finished = monitoring.finished()
    assert finished["finished_at"]
    assert finished["metrics"]["duration_seconds"] >= 0


def test_successful_upload_counts_confirmed_inserts(news_csv, uploads):
    news_csv([row(index) for index in range(150)])
    uploads[0].extend([saved_ids(100), saved_ids(50)])
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "success"
    metrics = monitoring.finished()["metrics"]
    assert metrics["rows_read"] == 150
    assert metrics["articles_accepted"] == 150
    assert metrics["batches_total"] == 2
    assert metrics["batches_confirmed"] == 2
    assert metrics["inserts_confirmed"] == 150
    assert metrics["existing_skipped"] == 0
    assert metrics["writes_failed"] == 0
    assert metrics["writes_uncertain"] == 0


def test_all_duplicates_is_success_with_zero_inserts(news_csv, uploads):
    news_csv([row(1), row(2)])
    uploads[0].append([])
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "success"
    metrics = monitoring.finished()["metrics"]
    assert metrics["inserts_confirmed"] == 0
    assert metrics["existing_skipped"] == 2


def test_empty_valid_input_is_no_data_and_makes_no_write(news_csv, uploads):
    news_csv([])
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "no_data"
    assert uploads[1] == []


def test_all_invalid_input_is_failed_with_reasons(news_csv, uploads):
    news_csv(
        [
            row(1, title=""),
            row(2, published="not a date"),
            row(3, published="2026-11-20T12:00:00"),
            row(4, published=OLD),
        ]
    )
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "failed"
    assert uploads[1] == []
    metrics = monitoring.finished()["metrics"]
    assert metrics["articles_rejected"] == 4
    assert metrics["rejected_missing_fields"] == 1
    assert metrics["rejected_invalid_date"] == 1
    assert metrics["rejected_missing_timezone"] == 1
    assert metrics["rejected_outside_window"] == 1


def test_rejected_rows_with_confirmed_inserts_is_partial(news_csv, uploads):
    news_csv([row(1), row(2, link="")])
    uploads[0].append(saved_ids(1))
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "partial"
    assert monitoring.finished()["metrics"]["inserts_confirmed"] == 1


@pytest.mark.parametrize("problem", ["missing", "columns"])
def test_read_failure_is_failed_and_makes_no_write(
    news_csv, uploads, tmp_path, problem
):
    path = news_csv([row(1)])
    if problem == "missing":
        path.unlink()
    else:
        path.write_text("title,link\nA,https://example.com\n", encoding="utf-8")
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "failed"
    assert uploads[1] == []
    finished = monitoring.finished()
    assert finished["status"] == "failed"
    assert "Could not read news.csv" in finished["details"]["run_error"]


def test_refused_later_batch_keeps_earlier_batch_as_partial(news_csv, uploads):
    news_csv([row(index) for index in range(250)])
    uploads[0].extend([saved_ids(100), http_error(400)])
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "partial"
    assert len(uploads[1]) == 2
    finished = monitoring.finished()
    metrics = finished["metrics"]
    assert metrics["batches_confirmed"] == 1
    assert metrics["inserts_confirmed"] == 100
    assert metrics["writes_failed"] == 100
    assert metrics["writes_uncertain"] == 0
    assert metrics["writes_not_attempted"] == 50
    assert finished["details"]["batch_errors"] == [
        {"batch": 2, "articles": 100, "outcome": "failed", "error": "HTTP 400"}
    ]
    assert "Earlier batches may already be saved" in finished["details"]["run_error"]


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (TimeoutError("timed out"), "TimeoutError"),
        (store_news.URLError("reset"), "URLError"),
        (http_error(503), "HTTP 503"),
        (b"not json", "Unreadable response"),
        ({"id": 1}, "Unexpected response"),
    ],
)
def test_uncertain_first_batch_is_failed_without_claiming_writes(
    news_csv, uploads, answer, error
):
    news_csv([row(1), row(2)])
    uploads[0].append(answer)
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "failed"
    finished = monitoring.finished()
    metrics = finished["metrics"]
    assert metrics["inserts_confirmed"] == 0
    assert metrics["existing_skipped"] == 0
    assert metrics["writes_uncertain"] == 2
    assert metrics["writes_failed"] == 0
    assert finished["details"]["batch_errors"][0]["outcome"] == "uncertain"
    assert finished["details"]["batch_errors"][0]["error"] == error


def test_uncertain_later_batch_is_partial(news_csv, uploads):
    news_csv([row(index) for index in range(150)])
    uploads[0].extend([saved_ids(90), TimeoutError("timed out")])
    monitoring = FakeMonitoring()

    result = run(monitoring)

    assert result["status"] == "partial"
    metrics = monitoring.finished()["metrics"]
    assert metrics["inserts_confirmed"] == 90
    assert metrics["existing_skipped"] == 10
    assert metrics["writes_uncertain"] == 50


def test_validation_only_makes_no_writes(news_csv, uploads, capsys):
    news_csv([row(1), row(2, title="")])
    monitoring = FakeMonitoring()

    result = run(monitoring, upload=False)

    assert uploads[1] == []
    assert result["mode"] == "read_only"
    assert result["status"] == "partial"
    started = monitoring.started()
    assert started["mode"] == "read_only"
    metrics = monitoring.finished()["metrics"]
    assert metrics["articles_accepted"] == 1
    assert metrics["inserts_confirmed"] == 0
    assert "Validation only. Nothing uploaded or changed." in capsys.readouterr().out


def test_monitoring_start_failure_stops_before_reading_or_writing(
    news_csv, uploads, monkeypatch
):
    news_csv([row(1)])

    def must_not_read(*args, **kwargs):
        pytest.fail("The CSV must not be read")

    monkeypatch.setattr(store_news, "load_articles", must_not_read)

    with pytest.raises(store_news.PipelineMonitoringError):
        run(FakeMonitoring(fail_on="POST"))

    assert uploads[1] == []


def test_monitoring_finish_failure_is_reported(news_csv, uploads, capsys):
    news_csv([row(1)])
    uploads[0].append(saved_ids(1))

    result = run(FakeMonitoring(fail_on="PATCH"))

    assert result["status"] == "success"
    assert "Could not finish upload run" in result["monitoring_error"]
    assert "Upload monitoring error" in capsys.readouterr().err


def test_monitoring_never_stores_credentials_or_article_content(news_csv, uploads):
    news_csv([row(1)])
    uploads[0].append(http_error(400))
    monitoring = FakeMonitoring()

    run(monitoring)

    stored = json.dumps([payload for _, _, payload in monitoring.calls])
    assert SECRET not in stored
    assert "Full article text" not in stored
    assert "Title 1" not in stored


def test_supabase_settings_are_required():
    with pytest.raises(ValueError, match="SUPABASE_URL and SUPABASE_KEY"):
        store_news.run_upload(url="", key="", request=FakeMonitoring())


@pytest.mark.parametrize(
    ("status", "run_error", "monitoring_error", "exit_code"),
    [
        ("success", None, None, 0),
        ("no_data", None, None, 0),
        ("partial", None, None, 0),
        ("partial", "Upload stopped: HTTP 400.", None, 1),
        ("failed", "Could not read news.csv", None, 1),
        ("success", None, "could not finish", 1),
    ],
)
def test_main_exit_code(monkeypatch, status, run_error, monitoring_error, exit_code):
    monkeypatch.setattr(store_news, "load_dotenv", lambda path: None)
    monkeypatch.setattr(
        store_news,
        "run_upload",
        lambda **kwargs: {
            "status": status,
            "details": {"run_error": run_error},
            "monitoring_error": monitoring_error,
        },
    )

    assert store_news.main([]) == exit_code


def test_main_returns_1_when_monitoring_cannot_start(monkeypatch):
    def fail(**kwargs):
        raise store_news.PipelineMonitoringError("no run")

    monkeypatch.setattr(store_news, "load_dotenv", lambda path: None)
    monkeypatch.setattr(store_news, "run_upload", fail)

    assert store_news.main([]) == 1
