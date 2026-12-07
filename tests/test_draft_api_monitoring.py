import copy
import json

import pytest
from fastapi.testclient import TestClient

import api_monitoring
import draft_api
from content_tools import ClaudeError
from draft_store import PostNotFound, PostNotReady, StoreError
from telegram_api import app

API_KEY = "test-key-that-is-long-enough-1234567890"
SUPABASE_KEY = "sb_secret_never_in_answers"
ANGLE = "A private angle that must not be monitored."
ARTICLE = "# Private generated draft text"
LINKEDIN = "Private LinkedIn text."

POST = {
    "id": 1,
    "topic_id": 101,
    "status": "angle_received",
    "kisslo_angle": ANGLE,
}
TOPIC = {
    "id": 101,
    "score": 5,
    "article_count": 3,
    "source_count": 3,
    "label": "A topic",
    "why_relevant_sv": "Relevant.",
    "llm_relevance": 4,
    "articles": [
        {
            "news_id": news_id,
            "title": f"Title {news_id}",
            "source": f"Source {news_id}",
            "link": f"https://example.test/{news_id}",
            "description": f"Description {news_id}",
            "rank_in_topic": rank,
        }
        for rank, news_id in enumerate((1001, 1002, 1003), start=1)
    ],
}
DRAFT = {
    "article": ARTICLE,
    "linkedin": LINKEDIN,
    "notes": "Private reviewer notes.",
    "review_notes": "Private review notes.",
    "reviewed": True,
    "warnings": [],
    "stats": {"words": 501, "sections": 3, "linkedin_sentences": 3, "unverified": 2},
    "source_news_ids": [1001],
    "tokens_in": 1200,
    "tokens_out": 800,
    "cost": 0.0123,
}

client = TestClient(app)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_KEY", API_KEY)
    monkeypatch.setenv("TELEGRAM_SOURCE", "supabase")
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", SUPABASE_KEY)
    monkeypatch.setenv("CONTENT_WRITER_MODEL", "test-model")
    draft_api._in_progress.clear()

    state = {
        "post": dict(POST),
        "topic": copy.deepcopy(TOPIC),
        "post_error": None,
        "topic_error": None,
        "draft": copy.deepcopy(DRAFT),
        "draft_error": None,
        "save_error": None,
        "check_save_error": None,
        "lookup_rows": [],
        "fail_start": None,
        "fail_finish": False,
        "calls": [],
        "claude_calls": [],
        "save_calls": [],
        "check_save_calls": [],
    }

    def load_post(source, post_id):
        if state["post_error"] is not None:
            raise state["post_error"]
        return state["post"]

    def load_topic(source, topic_id):
        if state["topic_error"] is not None:
            raise state["topic_error"]
        return state["topic"]

    def check_can_save(source):
        state["check_save_calls"].append(source)
        if state["check_save_error"] is not None:
            raise state["check_save_error"]

    def write_draft(*args, **kwargs):
        state["claude_calls"].append((args, kwargs))
        if state["draft_error"] is not None:
            raise state["draft_error"]
        return copy.deepcopy(state["draft"])

    def save_version(source, post, row):
        state["save_calls"].append((source, post, row))
        if state["save_error"] is not None:
            raise state["save_error"]
        return {"draft_id": 55, "version": 3, "status": "draft_generated"}

    def monitoring_request(url, key, *, method="GET", payload=None):
        state["calls"].append((url, key, method, copy.deepcopy(payload)))
        if method == "GET":
            if state["fail_start"] == "lookup":
                raise OSError("lookup unavailable")
            return state["lookup_rows"]
        if method == "POST":
            if state["fail_start"] == "create":
                raise OSError("create unavailable")
            return [{"run_id": payload["run_id"]}]
        if method == "PATCH":
            if state["fail_finish"]:
                raise OSError("finish unavailable")
            run_id = url.split("run_id=eq.", 1)[1].split("&", 1)[0]
            return [{"run_id": run_id}]
        pytest.fail(f"Unexpected monitoring method: {method}")

    monkeypatch.setattr(draft_api, "load_post", load_post)
    monkeypatch.setattr(draft_api, "load_topic", load_topic)
    monkeypatch.setattr(draft_api, "check_can_save", check_can_save)
    monkeypatch.setattr(draft_api, "write_draft", write_draft)
    monkeypatch.setattr(draft_api, "save_version", save_version)
    monkeypatch.setattr(
        draft_api,
        "estimate_draft_cost",
        lambda model, prompt: {
            "input_tokens": 100,
            "max_output_tokens": 200,
            "max_cost_usd": 0.025,
        },
    )
    monkeypatch.setattr(api_monitoring, "monitoring_request", monitoring_request)
    yield state
    draft_api._in_progress.clear()


def post_draft(**kwargs):
    return client.post(
        "/drafts/1",
        headers={"X-API-Key": API_KEY},
        **kwargs,
    )


def api_payloads(state, method):
    return [call[3] for call in state["calls"] if call[2] == method]


def final_details(state):
    return api_payloads(state, "PATCH")[-1]["details"]


def test_real_draft_records_success_and_only_non_content_details(api):
    response = post_draft()

    assert response.status_code == 200
    data = response.json()
    assert data["run_id"]
    assert data["correlation_id"]
    assert data["monitoring_error"] is None
    create = api_payloads(api, "POST")[0]
    assert create["stage"] == "draft_generation"
    assert create["mode"] == "write"
    details = final_details(api)
    metrics = api_payloads(api, "PATCH")[0]["metrics"]
    assert details["action"] == "generate"
    assert details["run_kind"] == "real"
    assert details["outcome"] == "completed"
    assert details["phase_reached"] == "respond"
    assert details["reviewed"] is True
    assert details["review_guard_kept_original"] is None
    assert details["warnings_count"] == 0
    assert details["draft_id"] == 55
    assert details["version"] == 3
    assert details["save_outcome"] == "confirmed"
    assert metrics["tokens_in"] == 1200
    assert metrics["tokens_out"] == 800
    assert metrics["usage_cost_usd"] == 0.0123
    assert metrics["estimated_cost_usd"] is None
    assert metrics["draft_words"] == 501
    assert metrics["unverified_tags"] == 2
    assert metrics["duration_seconds"] >= 0
    recorded = json.dumps([call[3] for call in api["calls"]])
    for private_value in (
        ANGLE,
        ARTICLE,
        LINKEDIN,
        "Private reviewer notes.",
        "Private review notes.",
        SUPABASE_KEY,
    ):
        assert private_value not in recorded


def test_dry_run_records_read_only_mode_and_estimated_cost_without_claude(api):
    response = post_draft(params={"dry_run": "true"})

    assert response.status_code == 200
    data = response.json()
    assert data["dry_run"] is True
    assert data["monitoring_error"] is None
    assert data["run_id"] and data["correlation_id"]
    assert api_payloads(api, "POST")[0]["mode"] == "read_only"
    assert api_payloads(api, "PATCH")[0]["status"] == "success"
    assert api_payloads(api, "PATCH")[0]["metrics"]["estimated_cost_usd"] == 0.025
    assert api["claude_calls"] == []
    assert api["save_calls"] == []


def test_post_not_found_creates_no_run(api):
    api["post_error"] = PostNotFound("Post 1 was not found.")

    response = post_draft()

    assert response.status_code == 404
    assert response.json() == {"detail": "Post not found"}
    assert api["calls"] == []


def test_wrong_post_status_is_recorded_as_rejection_without_claude(api):
    api["post"]["status"] = "approved"

    response = post_draft()

    assert response.status_code == 409
    assert api["claude_calls"] == []
    assert api["save_calls"] == []
    details = final_details(api)
    assert api_payloads(api, "PATCH")[0]["status"] == "failed"
    assert details["outcome"] == "request_rejected"
    assert details["reason_code"] == "post_status"
    assert details["phase_reached"] == "read_post"
    assert details["http_status"] == 409


def test_unusable_inputs_are_recorded_as_rejection_without_claude(api):
    api["topic"] = {**TOPIC, "label": "", "articles": []}

    response = post_draft()

    assert response.status_code == 409
    assert api["claude_calls"] == []
    details = final_details(api)
    assert details["outcome"] == "request_rejected"
    assert details["reason_code"] == "inputs_unusable"
    assert details["phase_reached"] == "check_inputs"


def test_duplicate_request_is_recorded_without_claude_or_save(api):
    draft_api._in_progress.add(1)

    response = post_draft()

    assert response.status_code == 409
    assert api["claude_calls"] == []
    assert api["save_calls"] == []
    details = final_details(api)
    assert details["outcome"] == "request_rejected"
    assert details["reason_code"] == "duplicate_request"
    assert details["http_status"] == 409


def test_topic_read_failure_finishes_existing_run(api):
    api["topic_error"] = StoreError("topic read failed")

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not read the post"}
    assert len(api_payloads(api, "POST")) == 1
    details = final_details(api)
    assert details["phase_reached"] == "read_topic"
    assert details["outcome"] == "infrastructure_failure"
    assert details["http_status"] == 502


def test_check_can_save_failure_is_recorded_before_claude(api):
    api["check_save_error"] = StoreError("missing draft table")

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Drafts cannot be saved"}
    assert api["claude_calls"] == []
    details = final_details(api)
    assert details["phase_reached"] == "check_save"
    assert details["outcome"] == "infrastructure_failure"
    assert details["save_outcome"] == "not_attempted"


def test_claude_failure_is_recorded_as_infrastructure_failure(api):
    api["draft_error"] = ClaudeError("provider unavailable")

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not write the draft"}
    assert api["save_calls"] == []
    details = final_details(api)
    assert details["phase_reached"] == "generate"
    assert details["outcome"] == "infrastructure_failure"
    assert api_payloads(api, "PATCH")[0]["metrics"]["usage_cost_usd"] is None


def test_review_fallback_and_warnings_still_finish_successfully(api):
    api["draft"].update(reviewed=False, warnings=["Review unavailable"])

    response = post_draft()

    assert response.status_code == 200
    assert response.json()["reviewed"] is False
    assert final_details(api)["outcome"] == "completed"
    assert final_details(api)["warnings_count"] == 1
    assert api_payloads(api, "PATCH")[0]["status"] == "success"


@pytest.mark.parametrize(
    ("save_error", "save_outcome"),
    [
        (StoreError("refused"), "failed"),
        (StoreError("timed out", uncertain=True), "uncertain"),
    ],
)
def test_save_error_records_failed_or_uncertain_and_paid_usage(
    api, save_error, save_outcome
):
    api["save_error"] = save_error

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not save the draft"}
    details = final_details(api)
    metrics = api_payloads(api, "PATCH")[0]["metrics"]
    assert api_payloads(api, "PATCH")[0]["status"] == "failed"
    assert details["outcome"] == "infrastructure_failure"
    assert details["save_outcome"] == save_outcome
    assert details["phase_reached"] == "save"
    assert metrics["usage_cost_usd"] == 0.0123
    assert details["http_status"] == 502


@pytest.mark.parametrize(
    "save_error",
    [
        PostNotFound("Post 1 does not exist."),
        PostNotReady("Post 1 cannot receive a draft."),
    ],
)
def test_save_refusal_records_rejection_and_paid_usage(api, save_error):
    api["save_error"] = save_error

    response = post_draft()

    assert response.status_code in (404, 409)
    details = final_details(api)
    metrics = api_payloads(api, "PATCH")[0]["metrics"]
    assert api_payloads(api, "PATCH")[0]["status"] == "failed"
    assert details["outcome"] == "request_rejected"
    assert details["reason_code"] == "status_changed_during_generation"
    assert details["save_outcome"] == "failed"
    assert metrics["usage_cost_usd"] == 0.0123


@pytest.mark.parametrize("failure", ["lookup", "create"])
def test_monitoring_start_failure_gives_502_before_claude_or_save(api, failure):
    api["fail_start"] = failure

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not start monitoring"}
    assert api["claude_calls"] == []
    assert api["save_calls"] == []
    assert api_payloads(api, "PATCH") == []


@pytest.mark.parametrize("setting", ["SUPABASE_URL", "SUPABASE_KEY"])
def test_missing_monitoring_settings_gives_502_before_claude(api, monkeypatch, setting):
    monkeypatch.delenv(setting)

    response = post_draft()

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not start monitoring"}
    assert api["calls"] == []
    assert api["claude_calls"] == []
    assert api["save_calls"] == []


def test_trailing_slash_in_supabase_url_is_handled(api, monkeypatch):
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co/")

    response = post_draft()

    assert response.status_code == 200
    assert all("//rest/v1" not in call[0] for call in api["calls"])


def test_finish_failure_keeps_successful_draft_and_sets_monitoring_error(api):
    api["fail_finish"] = True

    response = post_draft()

    assert response.status_code == 200
    assert response.json()["draft_id"] == 55
    assert response.json()["monitoring_error"] == "Could not finish monitoring"
    assert len(api["save_calls"]) == 1
    assert len(api_payloads(api, "PATCH")) == 1


@pytest.mark.parametrize(
    ("lookup_rows", "expected_correlation"),
    [
        (
            [{"correlation_id": "10000000-0000-0000-0000-000000000075"}],
            "10000000-0000-0000-0000-000000000075",
        ),
        ([], None),
    ],
)
def test_correlation_id_is_reused_or_created(api, lookup_rows, expected_correlation):
    api["lookup_rows"] = lookup_rows

    response = post_draft()

    assert response.status_code == 200
    created = api_payloads(api, "POST")[0]
    if expected_correlation is None:
        assert created["correlation_id"]
        assert created["correlation_id"] != created["run_id"]
    else:
        assert created["correlation_id"] == expected_correlation
        assert response.json()["correlation_id"] == expected_correlation


def test_fixture_source_records_nothing_and_keeps_answer_shape(api, monkeypatch):
    monkeypatch.setenv("TELEGRAM_SOURCE", "fixture")

    response = post_draft()

    assert response.status_code == 200
    assert not {"run_id", "correlation_id", "monitoring_error"} & response.json().keys()
    assert api["calls"] == []


@pytest.mark.parametrize("kept", [True, False, None])
def test_review_guard_outcome_is_recorded(api, kept):
    api["draft"]["review_guard_kept_original"] = kept

    response = post_draft()

    assert response.status_code == 200
    assert final_details(api)["review_guard_kept_original"] is kept
