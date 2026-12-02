"""Monitoring of topic grouping (#72). Simulated responses only."""

import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import numpy as np
import pytest

import src.group_news as grouping

SECRET = "sb_secret_test123"
CONTENT = "Full article text that must not be monitored."


@pytest.fixture(autouse=True)
def fake_connection(monkeypatch):
    monkeypatch.setattr(grouping, "SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setattr(grouping, "SUPABASE_KEY", SECRET)

    def block_network(*args, **kwargs):
        pytest.fail("Unexpected network request")

    monkeypatch.setattr(grouping, "urlopen", block_network)
    monkeypatch.setattr(grouping, "print_groups", lambda groups: None)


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
def monitoring():
    return FakeMonitoring()


def article(news_id, **changes):
    item = {
        "id": news_id,
        "title": f"Title {news_id}",
        "link": f"https://example.com/news/{news_id}",
        "source": "TechCrunch",
        "published": "2026-11-30T10:00:00+00:00",
        "description": CONTENT,
    }
    item.update(changes)
    return item


def group(*news_ids):
    return {"articles": [article(news_id) for news_id in news_ids]}


class FakeModel:
    def encode(self, texts, **kwargs):
        vectors = np.zeros((len(texts), 3), dtype=np.float32)
        vectors[:, 0] = 1.0
        return vectors


@pytest.fixture
def workflow(monkeypatch):
    """Simulated input, model and grouping result."""
    state = {"articles": [article(1), article(2)], "groups": [group(1, 2)]}

    monkeypatch.setattr(grouping, "fetch_articles", lambda: state["articles"])
    monkeypatch.setattr(grouping, "SentenceTransformer", lambda name: FakeModel())
    monkeypatch.setattr(
        grouping, "build_groups", lambda articles, embeddings: state["groups"]
    )
    return state


def saves(monkeypatch, *answers):
    """Simulated save_topic_group answers: a body or an exception per group."""
    queue = list(answers)
    sent = []

    class FakeResponse:
        def __init__(self, body):
            self.body = body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.body

    def fake_urlopen(request, timeout):
        sent.append(json.loads(request.data)["p_news_ids"])
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return FakeResponse(answer)

    monkeypatch.setattr(grouping, "urlopen", fake_urlopen)
    return sent


def http_error(code):
    return HTTPError("https://example.supabase.co", code, "error", {}, None)


def run(monitoring, **options):
    return grouping.run_grouping(request=monitoring, **options)


def test_read_only_run_records_start_and_success(workflow, monitoring):
    result = run(monitoring)

    started = monitoring.started()
    assert started["stage"] == "grouping"
    assert started["mode"] == "read_only"
    assert started["status"] == "running"
    finished = monitoring.finished()
    assert finished["status"] == "success"
    assert finished["finished_at"]
    metrics = finished["metrics"]
    assert metrics["articles_read"] == 2
    assert metrics["articles_accepted"] == 2
    assert metrics["articles_embedded"] == 2
    assert metrics["embedding_failures"] == 0
    assert metrics["groups_produced"] == 1
    assert metrics["articles_in_groups"] == 2
    assert metrics["saves_attempted"] == 0
    assert metrics["duration_seconds"] >= 0
    assert result["status"] == "success"
    assert result["mode"] == "read_only"


def test_read_only_run_saves_no_groups(workflow, monitoring, monkeypatch):
    monkeypatch.setattr(
        grouping, "save_group", lambda group: pytest.fail("Saving needs --save")
    )

    run(monitoring)


def test_empty_input_is_no_data(workflow, monitoring):
    workflow["articles"] = []

    result = run(monitoring)

    assert result["status"] == "no_data"
    assert result["metrics"]["articles_read"] == 0
    assert result["details"]["run_error"] is None


def test_too_few_unique_articles_is_no_data(workflow, monitoring):
    workflow["articles"] = [article(1), article(2, link="https://example.com/news/1")]

    result = run(monitoring)

    assert result["status"] == "no_data"
    assert result["metrics"]["excluded_duplicate"] == 1
    assert result["metrics"]["articles_accepted"] == 1


def test_no_qualifying_groups_is_no_data_not_failure(workflow, monitoring):
    workflow["groups"] = []

    result = run(monitoring, save=True)

    assert result["status"] == "no_data"
    assert result["metrics"]["articles_embedded"] == 2
    assert result["metrics"]["groups_produced"] == 0
    assert result["metrics"]["saves_attempted"] == 0
    assert result["details"]["run_error"] is None


def test_exclusions_are_counted_with_reasons(workflow, monitoring):
    workflow["articles"] = [
        article(1),
        article(2),
        article(3, title="  "),
        article(4, link="https://www.example.com/news/1/?utm_source=x"),
    ]

    metrics = run(monitoring)["metrics"]

    assert metrics["articles_read"] == 4
    assert metrics["excluded_missing_title"] == 1
    assert metrics["excluded_duplicate"] == 1
    assert metrics["articles_excluded"] == 2
    assert metrics["articles_accepted"] == 2


def test_missing_titles_add_a_warning_but_keep_success(workflow, monitoring):
    workflow["articles"] = [article(1), article(2), article(3, title="")]

    result = run(monitoring)

    assert result["status"] == "success"
    assert result["details"]["warnings"] == ["1 articles without a title"]


def test_input_failure_is_failed(workflow, monitoring, monkeypatch):
    def broken_fetch():
        raise URLError("connection failed")

    monkeypatch.setattr(grouping, "fetch_articles", broken_fetch)

    result = run(monitoring)

    assert result["status"] == "failed"
    assert "Could not read articles" in result["details"]["run_error"]
    assert monitoring.finished()["status"] == "failed"


def test_embedding_failure_is_failed(workflow, monitoring, monkeypatch):
    class BrokenModel:
        def encode(self, texts, **kwargs):
            raise RuntimeError("out of memory")

    monkeypatch.setattr(grouping, "SentenceTransformer", lambda name: BrokenModel())

    result = run(monitoring, save=True)

    assert result["status"] == "failed"
    assert result["metrics"]["articles_embedded"] == 0
    assert result["metrics"]["embedding_failures"] == 2
    assert "Embedding failed" in result["details"]["run_error"]


def test_model_load_failure_is_failed(workflow, monitoring, monkeypatch):
    def no_model(name):
        raise OSError("model not found")

    monkeypatch.setattr(grouping, "SentenceTransformer", no_model)

    result = run(monitoring)

    assert result["status"] == "failed"
    assert result["metrics"]["embedding_failures"] == 2


def test_grouping_failure_is_failed(workflow, monitoring, monkeypatch):
    def broken_grouping(articles, embeddings):
        raise ValueError("bad matrix")

    monkeypatch.setattr(grouping, "build_groups", broken_grouping)

    result = run(monitoring)

    assert result["status"] == "failed"
    assert result["metrics"]["articles_embedded"] == 2
    assert "Grouping failed" in result["details"]["run_error"]


def test_all_saves_confirmed_is_success(workflow, monitoring, monkeypatch):
    workflow["groups"] = [group(1, 2), group(3, 4)]
    sent = saves(monkeypatch, b"11", b"12")

    result = run(monitoring, save=True)

    assert sent == [[1, 2], [3, 4]]
    assert result["status"] == "success"
    assert monitoring.started()["mode"] == "write"
    assert result["metrics"]["saves_attempted"] == 2
    assert result["metrics"]["saves_confirmed"] == 2
    assert result["details"]["confirmed_topic_ids"] == [11, 12]


def test_reused_topic_counts_as_confirmed_not_created(
    workflow, monitoring, monkeypatch
):
    saves(monkeypatch, b"7")

    result = run(monitoring, save=True)

    assert result["status"] == "success"
    assert result["metrics"]["saves_confirmed"] == 1
    assert not any("creat" in name or "reus" in name for name in result["metrics"])


def test_partial_save_keeps_confirmed_results(workflow, monitoring, monkeypatch):
    workflow["groups"] = [group(1, 2), group(3, 4), group(5, 6)]
    sent = saves(monkeypatch, b"11", http_error(403))

    result = run(monitoring, save=True)

    assert sent == [[1, 2], [3, 4]]
    assert result["status"] == "partial"
    metrics = result["metrics"]
    assert metrics["groups_produced"] == 3
    assert metrics["saves_attempted"] == 2
    assert metrics["saves_confirmed"] == 1
    assert metrics["saves_failed"] == 1
    assert metrics["saves_not_attempted"] == 1
    assert result["details"]["confirmed_topic_ids"] == [11]
    assert result["details"]["save_errors"] == [
        {
            "group": 2,
            "outcome": "failed",
            "error": result["details"]["save_errors"][0]["error"],
        }
    ]
    assert "Stopped at group 2/3" in result["details"]["run_error"]
    assert monitoring.finished()["details"]["confirmed_topic_ids"] == [11]


def test_all_saves_failing_is_failed(workflow, monitoring, monkeypatch):
    workflow["groups"] = [group(1, 2), group(3, 4)]
    saves(monkeypatch, http_error(401))

    result = run(monitoring, save=True)

    assert result["status"] == "failed"
    assert result["metrics"]["groups_produced"] == 2
    assert result["metrics"]["saves_confirmed"] == 0
    assert result["metrics"]["saves_failed"] == 1
    assert result["metrics"]["saves_not_attempted"] == 1


@pytest.mark.parametrize(
    "answer",
    [TimeoutError("timed out"), URLError("lost"), http_error(503), b"null", b"x"],
)
def test_uncertain_save_is_not_confirmed(workflow, monitoring, monkeypatch, answer):
    saves(monkeypatch, answer)

    result = run(monitoring, save=True)

    assert result["status"] == "failed"
    assert result["metrics"]["saves_attempted"] == 1
    assert result["metrics"]["saves_uncertain"] == 1
    assert result["metrics"]["saves_confirmed"] == 0
    assert result["metrics"]["saves_failed"] == 0
    assert result["details"]["save_errors"][0]["outcome"] == "uncertain"
    assert result["details"]["confirmed_topic_ids"] == []


def test_uncertain_save_after_confirmed_save_is_partial(
    workflow, monitoring, monkeypatch
):
    workflow["groups"] = [group(1, 2), group(3, 4)]
    saves(monkeypatch, b"11", TimeoutError("timed out"))

    result = run(monitoring, save=True)

    assert result["status"] == "partial"
    assert result["metrics"]["saves_uncertain"] == 1
    assert result["details"]["confirmed_topic_ids"] == [11]


def test_invalid_group_is_failed_without_request(workflow, monitoring, monkeypatch):
    workflow["groups"] = [{"articles": [article(1)]}]
    sent = saves(monkeypatch)

    result = run(monitoring, save=True)

    assert sent == []
    assert result["status"] == "failed"
    assert result["metrics"]["saves_attempted"] == 0
    assert result["metrics"]["saves_failed"] == 1


def test_monitoring_start_failure_reads_and_saves_nothing(workflow, monkeypatch):
    monkeypatch.setattr(
        grouping, "fetch_articles", lambda: pytest.fail("Nothing may be read")
    )

    with pytest.raises(grouping.PipelineMonitoringError):
        run(FakeMonitoring(fail_on="POST"), save=True)


def test_monitoring_finish_failure_is_reported(workflow, monkeypatch):
    saves(monkeypatch, b"11")
    monitoring = FakeMonitoring(fail_on="PATCH")

    result = run(monitoring, save=True)

    assert result["status"] == "success"
    assert result["details"]["confirmed_topic_ids"] == [11]
    assert "Could not finish grouping run" in result["monitoring_error"]


def test_correlation_id_is_reused(workflow, monitoring):
    correlation_id = "6f1f7a52-4d7d-4f4a-8d8a-0e8f6a1b2c3d"

    result = run(monitoring, correlation_id=correlation_id)

    assert monitoring.started()["correlation_id"] == correlation_id
    assert result["correlation_id"] == correlation_id
    assert result["run_id"] != correlation_id


def test_records_hold_no_vectors_content_or_key(workflow, monitoring, monkeypatch):
    saves(monkeypatch, b"11")

    run(monitoring, save=True)

    for method, url, payload in monitoring.calls:
        text = json.dumps(payload)
        assert CONTENT not in text
        assert "Title 1" not in text
        assert SECRET not in text
        assert SECRET not in url


def test_main_returns_zero_on_success(workflow, monkeypatch):
    monkeypatch.setattr(grouping, "request_json", FakeMonitoring())

    assert grouping.main([]) == 0


def test_main_stops_with_message_after_save_failure(workflow, monkeypatch):
    monkeypatch.setattr(grouping, "request_json", FakeMonitoring())
    workflow["groups"] = [group(1, 2)]
    saves(monkeypatch, http_error(500))

    with pytest.raises(SystemExit, match="Stopped at group 1/1"):
        grouping.main(["--save"])


def test_main_returns_one_on_monitoring_failure(workflow, monkeypatch):
    monkeypatch.setattr(grouping, "request_json", FakeMonitoring(fail_on="PATCH"))

    assert grouping.main([]) == 1


def test_main_returns_one_when_monitoring_cannot_start(workflow, monkeypatch):
    monkeypatch.setattr(grouping, "request_json", FakeMonitoring(fail_on="POST"))

    assert grouping.main([]) == 1


def test_main_returns_one_without_settings(workflow, monkeypatch):
    monkeypatch.setattr(grouping, "SUPABASE_KEY", "")

    assert grouping.main([]) == 1


def test_unexpected_error_finishes_run_as_failed_and_reraises(
    workflow, monitoring, monkeypatch
):
    def broken_dedup(articles):
        raise KeyError("title")

    monkeypatch.setattr(grouping, "deduplicate_articles", broken_dedup)

    with pytest.raises(KeyError):
        run(monitoring)

    finished = monitoring.finished()
    assert finished["status"] == "failed"
    assert "Unexpected error: KeyError" in finished["details"]["run_error"]
    assert finished["finished_at"]


def test_unexpected_error_after_confirmed_save_keeps_it(
    workflow, monitoring, monkeypatch
):
    workflow["groups"] = [group(1, 2), group(3, 4)]
    answers = [11]

    def save_then_break(group):
        if not answers:
            raise KeyError("articles")
        return answers.pop()

    monkeypatch.setattr(grouping, "save_group", save_then_break)

    with pytest.raises(KeyError):
        run(monitoring, save=True)

    finished = monitoring.finished()
    assert finished["status"] == "partial"
    assert finished["details"]["confirmed_topic_ids"] == [11]
    assert "Unexpected error: KeyError" in finished["details"]["run_error"]


def test_unexpected_error_in_print_groups_finishes_run(
    workflow, monitoring, monkeypatch
):
    def broken_print(groups):
        raise TypeError("bad group")

    monkeypatch.setattr(grouping, "print_groups", broken_print)

    with pytest.raises(TypeError):
        run(monitoring)

    assert monitoring.finished()["status"] == "failed"


def test_unexpected_error_is_reraised_even_if_finish_fails(workflow, monkeypatch):
    def broken_dedup(articles):
        raise KeyError("title")

    monkeypatch.setattr(grouping, "deduplicate_articles", broken_dedup)
    monitoring = FakeMonitoring(fail_on="PATCH")

    with pytest.raises(KeyError):
        run(monitoring)

    assert monitoring.calls[-1][0] == "PATCH"
