"""Monitoring of topic labelling (#74). Supabase and Claude are always simulated."""

import http.client
import io
import json
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pytest

import src.label_topics as labeling
from content_tools import ClaudeError

SECRET = "sb_secret_test123"
CONTENT = "Article description that must not be monitored."
GOOD_REPLY = (
    '{"label": "Ny AI-vägledning", '
    '"why_relevant_sv": "Viktigt för småföretag.", "llm_relevance": 4}'
)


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


def overview_row(topic_id, labelled=False):
    row = {"id": topic_id, "score": 1 - topic_id / 100, "article_count": 1}
    row["source_count"] = 1
    if labelled:
        row.update(label="Sparad", why_relevant_sv="Sparad text.", llm_relevance=3)
    return row


def article_row(topic_id, **changes):
    row = {
        "topic_id": topic_id,
        "news_id": topic_id * 10,
        "title": f"Title {topic_id}",
        "source": "Source",
        "link": f"https://example.com/{topic_id}",
        "description": CONTENT,
        "rank_in_topic": 1,
    }
    row.update(changes)
    return row


def updated_row(request):
    topic_id = int(parse_qs(urlparse(request.full_url).query)["id"][0][3:])
    return [{"id": topic_id}]


class Scenario:
    """Simulated Supabase data, Claude replies and pipeline_runs."""

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch = monkeypatch
        self.overview = [overview_row(1), overview_row(2)]
        self.articles = [article_row(1), article_row(2)]
        self.saves = []  # one answer per PATCH: a row list, a function or an error
        self.replies = [GOOD_REPLY] * 10
        self.requests = []
        self.monitoring = FakeMonitoring()
        self.claude_calls = 0
        monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co/")
        monkeypatch.setenv("SUPABASE_KEY", SECRET)
        monkeypatch.setenv("CONTENT_WRITER_MODEL", "claude-sonnet-5-5")
        monkeypatch.delenv("TOPICS_OVERVIEW_VIEW", raising=False)
        monkeypatch.delenv("TOPICS_ARTICLES_VIEW", raising=False)
        monkeypatch.delenv("TOPICS_TABLE", raising=False)
        monkeypatch.setattr(labeling, "load_dotenv", lambda: None)
        monkeypatch.setattr(labeling, "OUTPUT_DIR", tmp_path)
        monkeypatch.setattr(labeling, "urlopen", self.urlopen)
        monkeypatch.setattr(labeling, "call_claude", self.claude)

    def urlopen(self, request, timeout):
        self.requests.append(request)
        name = urlparse(request.full_url).path.rsplit("/", 1)[-1]
        if name == "topic_overview":
            offset = int(parse_qs(urlparse(request.full_url).query)["offset"][0])
            answer = self.overview if offset == 0 else []
        elif name == "topic_top_articles":
            answer = self.articles
        elif name == "topics":
            answer = self.saves.pop(0) if self.saves else updated_row
            if callable(answer):
                answer = answer(request)
        else:
            pytest.fail(f"Unexpected request to {name}")
        if isinstance(answer, BaseException):
            raise answer
        return io.BytesIO(json.dumps(answer).encode("utf-8"))

    def claude(self, model, system_prompt, prompt, effort, max_tokens):
        self.claude_calls += 1
        answer = self.replies.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer, 300, 100

    def run(self, *argv):
        self.monkeypatch.setattr(labeling, "monitoring_request", self.monitoring)
        labeling.main(["--source", "supabase", "--top", "2", *argv])
        return self.monitoring.finished()


@pytest.fixture
def scenario(monkeypatch, tmp_path):
    return Scenario(monkeypatch, tmp_path)


def test_generation_run_records_start_and_success(scenario):
    finished = scenario.run()

    started = scenario.monitoring.started()
    assert started["stage"] == "labeling"
    assert started["mode"] == "read_only"
    assert started["status"] == "running"
    assert started["details"]["run_kind"] == "generate"
    assert finished["status"] == "success"
    metrics = finished["metrics"]
    assert metrics["topics_selected"] == 2
    assert metrics["topics_to_label"] == 2
    assert metrics["labels_generated"] == 2
    assert metrics["labels_reused"] == 0
    assert metrics["saves_confirmed"] == 0
    assert metrics["output_file_written"] is True
    assert metrics["input_tokens"] == 600
    assert metrics["output_tokens"] == 200
    assert metrics["estimated_cost_usd"] > 0
    assert metrics["usage_cost_usd"] > 0
    assert metrics["estimated_cost_usd"] != metrics["usage_cost_usd"]
    assert finished["details"]["generated_topic_ids"] == [1, 2]
    assert finished["details"]["output_file"].startswith("top2_")


def test_generation_run_writes_nothing_to_topics(scenario):
    scenario.run()

    assert not [r for r in scenario.requests if r.get_method() == "PATCH"]


def test_save_run_is_write_mode_and_counts_confirmed_saves(scenario):
    finished = scenario.run("--save")

    assert scenario.monitoring.started()["mode"] == "write"
    assert finished["details"]["run_kind"] == "save"
    assert finished["status"] == "success"
    assert finished["metrics"]["saves_confirmed"] == 2
    assert finished["details"]["confirmed_topic_ids"] == [1, 2]


def test_dry_run_is_read_only_and_calls_nothing(scenario):
    finished = scenario.run("--save", "--dry-run")

    assert scenario.monitoring.started()["mode"] == "read_only"
    assert finished["details"]["run_kind"] == "dry_run"
    assert finished["status"] == "success"
    assert scenario.claude_calls == 0
    assert finished["metrics"]["labels_generated"] == 0
    assert finished["metrics"]["output_file_written"] is None
    assert not [r for r in scenario.requests if r.get_method() == "PATCH"]


def test_existing_labels_are_reused_with_zero_claude_calls(scenario):
    scenario.overview = [overview_row(1, labelled=True), overview_row(2, True)]

    finished = scenario.run("--save")

    assert scenario.claude_calls == 0
    assert finished["status"] == "success"
    assert finished["metrics"]["labels_reused"] == 2
    assert finished["metrics"]["labels_generated"] == 0
    assert finished["metrics"]["saves_confirmed"] == 0
    assert finished["metrics"]["usage_cost_usd"] == 0.0
    assert finished["details"]["reused_topic_ids"] == [1, 2]


def test_reused_and_generated_labels_are_counted_separately(scenario):
    scenario.overview = [overview_row(1, labelled=True), overview_row(2)]

    finished = scenario.run("--save")

    assert finished["status"] == "success"
    assert finished["metrics"]["labels_reused"] == 1
    assert finished["metrics"]["labels_generated"] == 1
    assert finished["metrics"]["saves_confirmed"] == 1
    assert finished["details"]["confirmed_topic_ids"] == [2]


def test_no_eligible_topics_is_no_data(scenario):
    scenario.overview = []

    with pytest.raises(SystemExit, match="No topics found"):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "no_data"
    assert scenario.claude_calls == 0


def test_only_invalid_input_is_failed_not_empty(scenario):
    scenario.articles = [article_row(1, title=""), article_row(2, link="")]

    with pytest.raises(SystemExit, match="No topics found"):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert finished["metrics"]["topics_excluded"] == 2
    assert finished["details"]["excluded_topics"] == [
        {"topic_id": 1, "reason": "article_missing_title"},
        {"topic_id": 2, "reason": "article_missing_link"},
    ]


def test_excluded_topics_that_shorten_the_list_make_it_partial(scenario):
    scenario.articles = [article_row(1), article_row(2, source="")]

    finished = scenario.run()

    assert finished["status"] == "partial"
    assert finished["metrics"]["topics_selected"] == 1
    assert finished["metrics"]["topics_excluded"] == 1
    assert "1 topics excluded (invalid data)" in finished["details"]["warnings"]


def test_excluded_topic_replaced_by_another_is_only_a_warning(scenario):
    scenario.overview = [overview_row(1), overview_row(2), overview_row(3)]
    scenario.articles = [article_row(1), article_row(2, source=""), article_row(3)]

    finished = scenario.run()

    assert finished["status"] == "success"
    assert finished["metrics"]["topics_selected"] == 2
    assert finished["metrics"]["topics_excluded"] == 1
    assert finished["details"]["warnings"] == ["1 topics excluded (invalid data)"]


def test_claude_failure_and_invalid_answer_are_counted_apart(scenario):
    scenario.overview = [overview_row(1), overview_row(2), overview_row(3)]
    scenario.articles = [article_row(1), article_row(2), article_row(3)]
    scenario.replies = [GOOD_REPLY, ClaudeError("Rate limit reached."), "not json"]

    finished = scenario.run("--top", "3")

    assert finished["status"] == "partial"
    metrics = finished["metrics"]
    assert metrics["labels_generated"] == 1
    assert metrics["claude_failures"] == 1
    assert metrics["invalid_responses"] == 1
    assert finished["details"]["generation_errors"] == [
        {"topic_id": 2, "kind": "claude_error"},
        {"topic_id": 3, "kind": "invalid_response"},
    ]


def test_every_claude_call_failing_is_failed(scenario):
    scenario.replies = [ClaudeError("down"), ClaudeError("down")]

    with pytest.raises(SystemExit, match="No topic was labelled"):
        scenario.run("--save")

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert finished["metrics"]["claude_failures"] == 2
    assert finished["metrics"]["saves_confirmed"] == 0


def test_partial_save_failure_keeps_confirmed_results(scenario):
    scenario.saves = [updated_row, HTTPError("u", 403, "Forbidden", {}, None)]

    finished = scenario.run("--save")

    assert finished["status"] == "partial"
    metrics = finished["metrics"]
    assert metrics["labels_generated"] == 2
    assert metrics["saves_confirmed"] == 1
    assert metrics["saves_failed"] == 1
    assert metrics["saves_uncertain"] == 0
    assert finished["details"]["confirmed_topic_ids"] == [1]
    assert finished["details"]["save_errors"][0]["topic_id"] == 2
    assert finished["details"]["save_errors"][0]["outcome"] == "failed"


def test_every_save_failing_is_failed(scenario):
    scenario.saves = [[], []]

    finished = scenario.run("--save")

    assert finished["status"] == "failed"
    assert finished["metrics"]["saves_failed"] == 2
    assert finished["metrics"]["labels_generated"] == 2


@pytest.mark.parametrize(
    "answer",
    [
        TimeoutError("timed out"),
        URLError("lost"),
        HTTPError("u", 503, "Unavailable", {}, None),
    ],
)
def test_uncertain_save_is_not_confirmed(scenario, answer):
    scenario.saves = [updated_row, answer]

    finished = scenario.run("--save")

    assert finished["status"] == "partial"
    assert finished["metrics"]["saves_confirmed"] == 1
    assert finished["metrics"]["saves_uncertain"] == 1
    assert finished["metrics"]["saves_failed"] == 0
    assert finished["details"]["save_errors"][0]["outcome"] == "uncertain"


def test_unexpected_save_error_keeps_earlier_confirmed_saves(scenario):
    scenario.overview = [overview_row(1), overview_row(2), overview_row(3)]
    scenario.articles = [article_row(1), article_row(2), article_row(3)]
    scenario.saves = [updated_row, updated_row, http.client.IncompleteRead(b"")]

    finished = scenario.run("--save", "--top", "3")

    assert finished["status"] == "partial"
    metrics = finished["metrics"]
    assert metrics["saves_confirmed"] == 2
    assert metrics["saves_uncertain"] == 1
    assert metrics["saves_failed"] == 0
    assert finished["details"]["confirmed_topic_ids"] == [1, 2]
    [error] = finished["details"]["save_errors"]
    assert error["topic_id"] == 3
    assert error["outcome"] == "uncertain"
    assert "IncompleteRead" in error["error"]


def test_unexpected_claude_error_keeps_tokens_and_cost(scenario):
    scenario.replies = [GOOD_REPLY, RuntimeError("connection dropped")]

    with pytest.raises(RuntimeError):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    metrics = finished["metrics"]
    assert metrics["input_tokens"] == 300
    assert metrics["output_tokens"] == 100
    assert metrics["usage_cost_usd"] > 0


def test_unexpected_error_in_save_labels_keeps_confirmed_saves(scenario, monkeypatch):
    real_patch = labeling.supabase_patch
    calls = []

    def patch_then_crash(*args, **kwargs):
        calls.append(args)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_patch(*args, **kwargs)

    monkeypatch.setattr(labeling, "supabase_patch", patch_then_crash)

    with pytest.raises(KeyboardInterrupt):
        scenario.run("--save")

    finished = scenario.monitoring.finished()
    assert finished["status"] == "partial"  # one save reached Supabase
    assert finished["metrics"]["saves_confirmed"] == 1
    assert finished["details"]["confirmed_topic_ids"] == [1]


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("article in topic 4 has no 'title'", "article_missing_title"),
        ("topic is missing 'score': {'id': 4}", "topic_missing_score"),
        ("topic 4 has no articles", "topic_without_articles"),
        ("something else: {'a': 1}", "invalid_topic_data"),
    ],
)
def test_exclusion_reason_codes(reason, code):
    assert labeling.exclusion_reason_code(reason) == code


@pytest.mark.parametrize("code", [None, 0])
def test_clean_exit_is_not_an_error(code):
    assert labeling.describe_stop(SystemExit(code)) is None


def test_output_file_failure_in_generation_run_is_failed(scenario, monkeypatch):
    def broken_save_list(*args):
        raise PermissionError("output is read-only")

    monkeypatch.setattr(labeling, "save_list", broken_save_list)

    with pytest.raises(PermissionError):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert finished["metrics"]["output_file_written"] is False
    assert "PermissionError" in finished["details"]["output_file_error"]


def test_output_file_failure_after_confirmed_saves_is_partial(scenario, monkeypatch):
    def broken_save_list(*args):
        raise OSError("disk full")

    monkeypatch.setattr(labeling, "save_list", broken_save_list)

    with pytest.raises(OSError):
        scenario.run("--save")

    finished = scenario.monitoring.finished()
    assert finished["status"] == "partial"
    assert finished["metrics"]["saves_confirmed"] == 2
    assert finished["metrics"]["output_file_written"] is False


def test_read_error_is_failed(scenario, monkeypatch):
    def broken_urlopen(request, timeout):
        raise URLError("no network")

    monkeypatch.setattr(labeling, "urlopen", broken_urlopen)

    with pytest.raises(SystemExit, match="Could not reach Supabase"):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert "Could not reach Supabase" in finished["details"]["run_error"]


def test_cost_above_limit_stops_before_calls_and_is_failed(scenario, monkeypatch):
    monkeypatch.setattr(labeling, "MAX_COST_USD", 0.0000001)

    with pytest.raises(SystemExit, match="above the limit"):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert scenario.claude_calls == 0
    assert finished["metrics"]["usage_cost_usd"] is None


def test_unknown_cost_is_recorded_as_null_not_zero(scenario, monkeypatch):
    monkeypatch.setenv("CONTENT_WRITER_MODEL", "unknown-model")

    with pytest.raises(SystemExit, match="unknown"):
        scenario.run()

    metrics = scenario.monitoring.finished()["metrics"]
    assert metrics["estimated_cost_usd"] is None
    assert metrics["usage_cost_usd"] is None


def test_unexpected_error_finishes_run_and_is_raised_again(scenario, monkeypatch):
    def broken_render(*args, **kwargs):
        raise KeyError("score")

    monkeypatch.setattr(labeling, "render_markdown", broken_render)

    with pytest.raises(KeyError):
        scenario.run()

    finished = scenario.monitoring.finished()
    assert finished["status"] == "failed"
    assert "Unexpected error: KeyError" in finished["details"]["run_error"]


def test_monitoring_start_failure_reads_and_calls_nothing(scenario):
    scenario.monitoring = FakeMonitoring(fail_on="POST")

    with pytest.raises(SystemExit, match="Labeling monitoring error"):
        scenario.run("--save")

    assert scenario.requests == []
    assert scenario.claude_calls == 0


def test_monitoring_finish_failure_exits_with_code_one(scenario):
    scenario.monitoring = FakeMonitoring(fail_on="PATCH")

    with pytest.raises(SystemExit) as stopped:
        scenario.run("--save")

    assert stopped.value.code == 1
    assert scenario.claude_calls == 2  # no extra Claude calls or retries
    assert len([c for c in scenario.monitoring.calls if c[0] == "PATCH"]) == 1


def test_original_error_wins_over_a_finish_failure(scenario):
    scenario.monitoring = FakeMonitoring(fail_on="PATCH")
    scenario.overview = []

    with pytest.raises(SystemExit, match="No topics found"):
        scenario.run()


def test_missing_settings_stop_before_monitoring(scenario, monkeypatch):
    monkeypatch.setenv("SUPABASE_KEY", "")

    with pytest.raises(SystemExit, match="SUPABASE_URL and SUPABASE_KEY"):
        scenario.run()

    assert scenario.monitoring.calls == []


def test_correlation_id_is_reused(scenario):
    correlation_id = "6f1f7a52-4d7d-4f4a-8d8a-0e8f6a1b2c3d"

    scenario.run("--correlation-id", correlation_id)

    assert scenario.monitoring.started()["correlation_id"] == correlation_id


def test_fixture_runs_are_not_recorded(monkeypatch):
    monitoring = FakeMonitoring()
    monkeypatch.setattr(labeling, "monitoring_request", monitoring)
    monkeypatch.setattr(labeling, "call_claude", lambda *a: pytest.fail("no call"))

    labeling.main(["--top", "2", "--dry-run"])

    assert monitoring.calls == []


def test_records_hold_no_prompts_content_or_key(scenario):
    scenario.articles = [article_row(1), article_row(2, source="")]

    scenario.run("--save")

    for method, url, payload in scenario.monitoring.calls:
        text = json.dumps(payload)
        assert CONTENT not in text
        assert "Title 1" not in text
        assert "<article" not in text
        assert labeling.SYSTEM_PROMPT[:40] not in text
        assert SECRET not in text
        assert SECRET not in url
