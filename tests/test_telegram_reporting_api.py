import copy
import json
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

import telegram_reporting_api
from telegram_api import app

API_KEY = "test-key-that-is-long-enough-1234567890"
SUPABASE_KEY = "sb_secret_never_in_answers"
client = TestClient(app)


@pytest.fixture
def reports(monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_KEY", API_KEY)
    monkeypatch.setenv("SUPABASE_URL", "https://test.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", SUPABASE_KEY)
    state = {
        "rows": {},
        "calls": [],
        "fail_post": False,
        "fail_post_after_insert": False,
        "fail_patch": False,
    }

    def request_json(url, key, *, method="GET", payload=None):
        state["calls"].append((url, key, method, copy.deepcopy(payload)))
        query = parse_qs(urlparse(url).query)
        if method == "GET":
            run_filter = query.get("run_id", [None])[0]
            if run_filter is not None:
                row = state["rows"].get(run_filter.removeprefix("eq."))
                return [] if row is None else [copy.deepcopy(row)]
            topic_filter = query.get("details->>topic_id", [None])[0]
            if topic_filter is not None:
                topic_id = int(topic_filter.removeprefix("eq."))
                matching = [
                    row
                    for row in state["rows"].values()
                    if row["details"].get("topic_id") == topic_id
                    and row["correlation_id"] is not None
                ]
                return [
                    {"correlation_id": row["correlation_id"]} for row in matching[-1:]
                ]
            return []
        if method == "POST":
            if state["fail_post"]:
                raise OSError("simulated insert timeout")
            row = copy.deepcopy(payload)
            state["rows"][row["run_id"]] = row
            if state["fail_post_after_insert"]:
                raise OSError("simulated response timeout")
            return [{"run_id": row["run_id"]}]
        if method == "PATCH":
            if state["fail_patch"]:
                raise OSError("simulated update timeout")
            run_id = query["run_id"][0].removeprefix("eq.")
            row = state["rows"][run_id]
            if row["status"] != "running":
                return []
            row.update(copy.deepcopy(payload))
            return [{"run_id": run_id}]
        pytest.fail(f"Unexpected method: {method}")

    monkeypatch.setattr(telegram_reporting_api, "monitoring_request", request_json)
    return state


def report(payload, *, key=API_KEY):
    headers = {"X-API-Key": key} if key is not None else {}
    return client.post("/monitoring/telegram", headers=headers, json=payload)


def sample_report(**changes):
    payload = {
        "operation": "draft_messages",
        "status": "partial",
        "mode": "write",
        "idempotency_key": "7842:draft_messages",
        "execution_id": "7842",
        "topic_id": 321,
        "post_id": 654,
        "draft_id": 987,
        "version": 2,
        "api_outcome": "success",
        "api_http_status": 200,
        "expected_messages": 3,
        "confirmed_messages": 2,
        "failed_messages": 1,
        "uncertain_messages": None,
        "database_updates": [{"operation": "angle_saved", "outcome": "confirmed"}],
        "message_results": [
            {"index": 1, "outcome": "accepted", "telegram_message_id": 4101},
            {"index": 2, "outcome": "accepted", "telegram_message_id": 4102},
            {"index": 3, "outcome": "failed"},
        ],
    }
    payload.update(changes)
    return payload


def stored_payloads(state, method):
    return [call[3] for call in state["calls"] if call[2] == method]


def test_report_records_partial_delivery_without_sensitive_content(reports):
    response = report(sample_report())

    assert response.status_code == 200
    result = response.json()
    assert result["recorded"] is True
    assert result["duplicate"] is False
    assert result["status"] == "partial"

    created = stored_payloads(reports, "POST")[0]
    finished = stored_payloads(reports, "PATCH")[0]
    assert created["stage"] == "telegram"
    assert created["mode"] == "write"
    assert created["metrics"] == {
        "expected_messages": 3,
        "confirmed_messages": 2,
        "failed_messages": 1,
        "uncertain_messages": None,
        "duration_seconds": None,
    }
    assert finished["status"] == "partial"
    assert finished["details"]["message_results"][2]["outcome"] == "failed"
    serialized = json.dumps([created, finished, result])
    assert "7842:draft_messages" not in serialized
    assert API_KEY not in serialized
    assert SUPABASE_KEY not in serialized
    assert "kisslo_angle" not in serialized
    assert "message_text" not in serialized


def test_report_records_successful_workflow(reports):
    payload = sample_report(
        status="success",
        expected_messages=1,
        confirmed_messages=1,
        failed_messages=0,
        uncertain_messages=0,
        message_results=[{"index": 1, "outcome": "accepted"}],
    )

    response = report(payload)

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    assert (
        stored_payloads(reports, "PATCH")[0]["details"]["reported_status"] == "success"
    )


def test_api_failure_is_recorded_without_message_delivery(reports):
    payload = sample_report(
        operation="draft_handoff",
        status="failed",
        api_outcome="failed",
        api_http_status=502,
        expected_messages=None,
        confirmed_messages=None,
        failed_messages=None,
        uncertain_messages=None,
        database_updates=[],
        message_results=[],
    )

    response = report(payload)

    assert response.status_code == 200
    recorded = stored_payloads(reports, "PATCH")[0]
    assert recorded["status"] == "failed"
    assert recorded["details"]["api_outcome"] == "failed"
    assert recorded["details"]["api_http_status"] == 502


def test_database_update_failure_is_separate_from_message_send(reports):
    payload = sample_report(
        operation="angle_saved",
        status="failed",
        expected_messages=None,
        confirmed_messages=None,
        failed_messages=None,
        uncertain_messages=None,
        database_updates=[{"operation": "angle_saved", "outcome": "failed"}],
        message_results=[],
    )

    response = report(payload)

    assert response.status_code == 200
    recorded = stored_payloads(reports, "PATCH")[0]
    assert recorded["details"]["database_updates"] == [
        {"operation": "angle_saved", "outcome": "failed"}
    ]
    assert recorded["metrics"]["confirmed_messages"] is None


def test_uncertain_api_and_telegram_results_are_not_marked_failed(reports):
    payload = sample_report(
        status="partial",
        api_outcome="uncertain",
        api_http_status=None,
        expected_messages=2,
        confirmed_messages=1,
        failed_messages=0,
        uncertain_messages=1,
        message_results=[
            {"index": 1, "outcome": "accepted"},
            {"index": 2, "outcome": "uncertain"},
        ],
    )

    response = report(payload)

    assert response.status_code == 200
    recorded = stored_payloads(reports, "PATCH")[0]
    assert recorded["status"] == "partial"
    assert recorded["details"]["api_outcome"] == "uncertain"
    assert recorded["metrics"]["uncertain_messages"] == 1


def test_report_reuses_correlation_for_topic(reports):
    response = report(sample_report())

    assert response.status_code == 200
    assert response.json()["correlation_id"]
    lookup = next(
        call
        for call in reports["calls"]
        if call[2] == "GET" and "details-%3E%3Etopic_id" in call[0]
    )
    assert "details-%3E%3Etopic_id=eq.321" in lookup[0]


def test_same_key_and_payload_returns_existing_run(reports):
    payload = sample_report()
    first = report(payload)
    duplicate = report(payload)

    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True
    assert duplicate.json()["run_id"] == first.json()["run_id"]
    assert len(stored_payloads(reports, "POST")) == 1
    assert len(stored_payloads(reports, "PATCH")) == 1


def test_same_key_with_different_report_returns_409(reports):
    assert report(sample_report()).status_code == 200

    response = report(sample_report(confirmed_messages=1, failed_messages=2))

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Idempotency key was already used for a different report"
    }


def test_report_without_key_creates_new_run_each_time(reports):
    payload = sample_report(idempotency_key=None)

    first = report(payload)
    second = report(payload)

    assert first.status_code == second.status_code == 200
    assert first.json()["run_id"] != second.json()["run_id"]
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is False


def test_report_records_unknown_counts_as_null(reports):
    payload = sample_report(
        operation="topic_selection",
        status="success",
        expected_messages=None,
        confirmed_messages=None,
        failed_messages=None,
        uncertain_messages=None,
        message_results=[],
        database_updates=[],
    )

    response = report(payload)

    assert response.status_code == 200
    assert stored_payloads(reports, "POST")[0]["metrics"] == {
        "expected_messages": None,
        "confirmed_messages": None,
        "failed_messages": None,
        "uncertain_messages": None,
        "duration_seconds": None,
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"idempotency_key": "x" * 201},
        {"expected_messages": 2, "confirmed_messages": 3},
        {"kisslo_angle": "private text"},
        {"message_text": "private text"},
        {"status": "running"},
        {"operation_started_at": "2026-12-07T10:00:00"},
        {"status": "success"},  # sample has a failed message
        {
            "status": "success",
            "api_outcome": "uncertain",
            "failed_messages": 0,
            "message_results": [],
        },
        {"mode": "read_only"},  # sample has confirmed sends and updates
    ],
)
def test_invalid_or_sensitive_report_fields_are_rejected(reports, changes):
    response = report(sample_report(**changes))
    assert response.status_code == 422
    assert not stored_payloads(reports, "POST")


def test_missing_supabase_configuration_is_explicit(monkeypatch, reports):
    monkeypatch.delenv("SUPABASE_KEY")

    response = report(sample_report())

    assert response.status_code == 503
    assert response.json() == {"detail": "Monitoring is not configured"}


def test_supabase_insert_failure_is_explicit(reports):
    reports["fail_post"] = True

    response = report(sample_report())

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not record monitoring report"}


def test_insert_response_timeout_requires_explicit_idempotent_report(reports):
    reports["fail_post_after_insert"] = True
    payload = sample_report()

    first = report(payload)

    assert first.status_code == 502
    assert next(iter(reports["rows"].values()))["status"] == "running"

    reports["fail_post_after_insert"] = False
    second = report(payload)

    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["status"] == "partial"
    assert len(reports["rows"]) == 1
    assert len(stored_payloads(reports, "POST")) == 1


def test_finish_failure_is_explicit_and_retry_only_finishes_report(reports):
    reports["fail_patch"] = True
    payload = sample_report()

    first = report(payload)

    assert first.status_code == 502
    assert reports["rows"]
    assert next(iter(reports["rows"].values()))["status"] == "running"
    assert len(stored_payloads(reports, "PATCH")) == 1

    reports["fail_patch"] = False
    second = report(payload)

    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert second.json()["status"] == "partial"
    assert len(stored_payloads(reports, "POST")) == 1
    assert len(stored_payloads(reports, "PATCH")) == 2


def test_idempotency_key_and_execution_id_accept_opaque_strings(reports):
    payload = sample_report(
        idempotency_key="callback-query:opaque/id",
        execution_id="18446744073709551615",
        operation="angle_prompt",
        topic_id=321,
        post_id=None,
        draft_id=None,
        version=None,
    )

    response = report(payload)

    assert response.status_code == 200
    details = stored_payloads(reports, "PATCH")[0]["details"]
    assert details["execution_id"] == "18446744073709551615"
    assert "callback-query:opaque/id" not in json.dumps(details)
