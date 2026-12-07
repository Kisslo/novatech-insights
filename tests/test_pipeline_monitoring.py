from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest

import pipeline_monitoring as monitoring

NOW = datetime(2026, 11, 19, 12, tzinfo=timezone.utc)


def test_create_run_identity_uses_two_separate_uuid_calls():
    run_id, correlation_id = monitoring.create_run_identity()

    assert run_id != correlation_id


def test_create_standalone_run_creates_separate_correlation_id():
    calls = []

    def request_json(url, key, *, method="GET", payload=None):
        assert payload is not None
        calls.append((method, url, payload))
        return [{"run_id": payload["run_id"]}]

    result = monitoring.create_pipeline_run(
        request_json,
        url="https://example.test",
        key="secret",
        stage="ranking",
        mode="read_only",
        run_id="10000000-0000-0000-0000-000000000001",
        started_at=NOW.isoformat(),
        metrics={"topics_total": None},
        details={"run_error": None},
    )

    assert result["run_id"] == "10000000-0000-0000-0000-000000000001"
    assert result["correlation_id"] != result["run_id"]
    payload = calls[0][2]
    assert payload["correlation_id"] == result["correlation_id"]
    assert payload["status"] == "running"


def test_create_related_run_reuses_correlation_id():
    calls = []

    def request_json(url, key, *, method="GET", payload=None):
        assert payload is not None
        calls.append((method, url, payload))
        return [{"run_id": payload["run_id"]}]

    result = monitoring.create_pipeline_run(
        request_json,
        url="https://example.test",
        key="secret",
        stage="ranking",
        mode="write",
        run_id="10000000-0000-0000-0000-000000000002",
        correlation_id="10000000-0000-0000-0000-000000000003",
    )

    assert result["run_id"] != result["correlation_id"]
    assert result["correlation_id"] == "10000000-0000-0000-0000-000000000003"
    assert calls[0][2]["correlation_id"] == result["correlation_id"]


@pytest.mark.parametrize("response", [[], [{"run_id": "wrong"}], [{}, {}]])
def test_create_requires_exact_confirmed_run_id(response):
    def request_json(url, key, *, method="GET", payload=None):
        return response

    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.create_pipeline_run(
            request_json,
            url="https://example.test",
            key="secret",
            stage="ranking",
            mode="read_only",
            run_id="10000000-0000-0000-0000-000000000004",
        )


def test_create_reports_request_failure():
    def request_json(url, key, *, method="GET", payload=None):
        raise RuntimeError("connection failed")

    with pytest.raises(
        monitoring.PipelineMonitoringError, match="Could not create ranking run"
    ):
        monitoring.create_pipeline_run(
            request_json,
            url="https://example.test",
            key="secret",
            stage="ranking",
            mode="read_only",
            run_id="10000000-0000-0000-0000-000000000005",
        )


def test_finish_requires_exact_confirmed_run_id():
    calls = []

    def request_json(url, key, *, method="GET", payload=None):
        calls.append((method, url, payload))
        return [{"run_id": "10000000-0000-0000-0000-000000000006"}]

    result = monitoring.finish_pipeline_run(
        request_json,
        url="https://example.test",
        key="secret",
        run_id="10000000-0000-0000-0000-000000000006",
        stage="ranking",
        status="success",
        finished_at=NOW.isoformat(),
        metrics={"topics_total": 2},
        details={"calculation_errors": {}},
    )

    assert result["status"] == "success"
    assert calls[0][0] == "PATCH"
    assert "&status=eq.running" in calls[0][1]


@pytest.mark.parametrize("response", [[], [{"run_id": "wrong"}], [{}, {}]])
def test_finish_requires_exact_confirmed_run_id_or_monitoring_error(response):
    def request_json(url, key, *, method="GET", payload=None):
        return response

    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.finish_pipeline_run(
            request_json,
            url="https://example.test",
            key="secret",
            run_id="10000000-0000-0000-0000-000000000007",
            stage="ranking",
            status="failed",
        )


def test_finish_reports_request_failure():
    def request_json(url, key, *, method="GET", payload=None):
        raise RuntimeError("connection failed")

    with pytest.raises(
        monitoring.PipelineMonitoringError, match="Could not finish ranking run"
    ):
        monitoring.finish_pipeline_run(
            request_json,
            url="https://example.test",
            key="secret",
            run_id="10000000-0000-0000-0000-000000000008",
            stage="ranking",
            status="failed",
        )


def test_legacy_jwt_receives_apikey_and_bearer_headers():
    key = "eyJhbGciOiJIUzI1NiJ9.test.signature"
    request = monitoring.build_supabase_request(
        "https://example.test/rest/v1/pipeline_runs",
        key,
        method="POST",
        payload={"run_id": "10000000-0000-0000-0000-000000000009"},
    )

    assert request.get_header("Apikey") == key
    assert request.get_header("Authorization") == f"Bearer {key}"
    assert request.get_header("Prefer") == "return=representation"


def test_secret_key_receives_apikey_without_bearer():
    key = "sb_secret_test123"
    request = monitoring.build_supabase_request(
        "https://example.test/rest/v1/pipeline_runs",
        key,
        method="POST",
        payload={"run_id": "10000000-0000-0000-0000-000000000010"},
    )

    assert request.get_header("Apikey") == key
    assert not request.has_header("Authorization")


@pytest.mark.parametrize(
    ("field_name", "value"),
    [("run_id", "not-a-uuid"), ("correlation_id", "not-a-uuid")],
)
def test_invalid_uuid_is_a_monitoring_error(field_name, value):
    kwargs = {
        "run_id": "10000000-0000-0000-0000-000000000011",
        "correlation_id": None,
    }
    kwargs[field_name] = value

    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.create_pipeline_run(
            lambda *args, **kwargs: [],
            url="https://example.test",
            key="secret",
            stage="ranking",
            mode="read_only",
            **kwargs,
        )


def test_finish_rejects_running_without_request():
    def request_json(*args, **kwargs):
        pytest.fail("No request should be made for status running")

    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.finish_pipeline_run(
            request_json,
            url="https://example.test",
            key="secret",
            run_id="10000000-0000-0000-0000-000000000006",
            status="running",
        )


def test_finish_omits_metrics_and_details_when_not_provided():
    calls = []
    run_id = "10000000-0000-0000-0000-000000000006"

    def request_json(url, key, *, method="GET", payload=None):
        calls.append(payload)
        return [{"run_id": run_id}]

    monitoring.finish_pipeline_run(
        request_json,
        url="https://example.test",
        key="secret",
        run_id=run_id,
        status="success",
        finished_at=NOW.isoformat(),
    )

    assert calls == [
        {
            "status": "success",
            "finished_at": NOW.isoformat(),
        }
    ]


def test_find_correlation_id_by_topic_uses_newest_matching_run():
    calls = []

    def request_json(url, key, *, method="GET", payload=None):
        calls.append((url, key, method, payload))
        return [{"correlation_id": "10000000-0000-0000-0000-000000000012"}]

    result = monitoring.find_correlation_id_by_topic(
        request_json,
        url="https://example.test/",
        key="secret",
        topic_id=42,
        stages=("draft_generation", "labeling"),
    )

    query = parse_qs(urlparse(calls[0][0]).query)
    assert result == "10000000-0000-0000-0000-000000000012"
    assert calls[0][1:3] == ("secret", "GET")
    assert query == {
        "select": ["correlation_id,started_at"],
        "stage": ["in.(draft_generation,labeling)"],
        "details->>topic_id": ["eq.42"],
        "correlation_id": ["not.is.null"],
        "order": ["started_at.desc"],
        "limit": ["1"],
    }


def test_find_correlation_id_by_topic_returns_none_for_no_rows():
    result = monitoring.find_correlation_id_by_topic(
        lambda *args, **kwargs: [],
        url="https://example.test",
        key="secret",
        topic_id=42,
        stages=("draft_generation",),
    )

    assert result is None


@pytest.mark.parametrize("answer", [None, {}, "not a list"])
def test_find_correlation_id_by_topic_rejects_non_list_answer(answer):
    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.find_correlation_id_by_topic(
            lambda *args, **kwargs: answer,
            url="https://example.test",
            key="secret",
            topic_id=42,
            stages=("draft_generation",),
        )


def test_find_correlation_id_by_topic_never_hides_read_failure():
    def failed_request(*args, **kwargs):
        raise OSError("unavailable")

    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.find_correlation_id_by_topic(
            failed_request,
            url="https://example.test",
            key="secret",
            topic_id=42,
            stages=("draft_generation",),
        )


@pytest.mark.parametrize("topic_id", ["42", 42.0, True, None])
def test_find_correlation_id_by_topic_requires_integer_id(topic_id):
    with pytest.raises(monitoring.PipelineMonitoringError):
        monitoring.find_correlation_id_by_topic(
            lambda *args, **kwargs: [],
            url="https://example.test",
            key="secret",
            topic_id=topic_id,
            stages=("draft_generation",),
        )
