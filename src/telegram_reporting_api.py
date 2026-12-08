"""n8n reporting endpoint for Telegram workflow outcomes."""

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api_monitoring import monitoring_request
from pipeline_monitoring import (
    PipelineMonitoringError,
    create_pipeline_run,
    find_correlation_id_by_topic,
    finish_pipeline_run,
)

logger = logging.getLogger("telegram_reporting_api")
router = APIRouter()

REPORT_NAMESPACE = uuid.UUID("c50fa4a8-88c3-4f4e-9f63-80e9c3aa3e0f")
MAX_REPORT_KEY_LENGTH = 200
CORRELATION_STAGES = ("telegram", "draft_generation")

ReportStatus = Literal["success", "partial", "failed", "no_data"]
ReportOperation = Literal[
    "topic_list",
    "topic_selection",
    "angle_prompt",
    "angle_saved",
    "draft_handoff",
    "draft_messages",
]
DatabaseOperation = Literal[
    "post_created",
    "post_reset_for_angle",
    "angle_saved",
    "topic_marked_skipped",
    "topic_marked_selected",
    "topic_marked_shown",
    "prompt_message_id_saved",
]
DatabaseOutcome = Literal["confirmed", "failed", "uncertain", "not_attempted"]
MessageOutcome = Literal["accepted", "failed", "uncertain", "not_attempted"]
ApiOutcome = Literal[
    "success", "failed", "uncertain", "not_attempted", "not_applicable"
]


class DatabaseUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation: DatabaseOperation
    outcome: DatabaseOutcome


class MessageResult(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    index: int = Field(ge=1, strict=True)
    outcome: MessageOutcome
    telegram_message_id: int | None = Field(default=None, ge=1, strict=True)


class TelegramReport(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    operation: ReportOperation
    status: ReportStatus
    mode: Literal["read_only", "write"]
    idempotency_key: str | None = Field(
        default=None, min_length=1, max_length=MAX_REPORT_KEY_LENGTH
    )
    execution_id: str | None = Field(
        default=None, min_length=1, max_length=200, pattern=r"^[0-9]+$"
    )
    correlation_id: uuid.UUID | None = None
    topic_id: int | None = Field(default=None, ge=1, strict=True)
    post_id: int | None = Field(default=None, ge=1, strict=True)
    draft_id: int | None = Field(default=None, ge=1, strict=True)
    version: int | None = Field(default=None, ge=1, strict=True)
    operation_started_at: datetime | None = None
    operation_finished_at: datetime | None = None
    api_outcome: ApiOutcome = "not_applicable"
    api_http_status: int | None = Field(default=None, ge=100, le=599, strict=True)
    expected_messages: int | None = Field(default=None, ge=0, strict=True)
    confirmed_messages: int | None = Field(default=None, ge=0, strict=True)
    failed_messages: int | None = Field(default=None, ge=0, strict=True)
    uncertain_messages: int | None = Field(default=None, ge=0, strict=True)
    database_updates: list[DatabaseUpdate] | None = Field(default=None, max_length=25)
    message_results: list[MessageResult] | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def validate_report(self):
        if (self.operation_started_at is None) != (self.operation_finished_at is None):
            raise ValueError(
                "operation_started_at and operation_finished_at must be supplied together"
            )
        if self.operation_started_at is not None:
            if (
                self.operation_started_at.utcoffset() is None
                or self.operation_finished_at.utcoffset() is None
            ):
                raise ValueError("operation timestamps must include a timezone")
            if self.operation_finished_at < self.operation_started_at:
                raise ValueError("operation_finished_at must not precede its start")

        message_counts = (
            self.confirmed_messages,
            self.failed_messages,
            self.uncertain_messages,
        )
        if self.expected_messages is not None:
            if any(
                count is not None and count > self.expected_messages
                for count in message_counts
            ):
                raise ValueError(
                    "message outcome counts cannot exceed expected_messages"
                )
            known_total = sum(count or 0 for count in message_counts)
            if known_total > self.expected_messages:
                raise ValueError(
                    "message outcome counts cannot exceed expected_messages"
                )

        self._check_status_matches_outcomes()

        indexes = [result.index for result in self.message_results or []]
        if len(indexes) != len(set(indexes)):
            raise ValueError("message result indexes must be unique")
        if self.expected_messages is not None and any(
            index > self.expected_messages for index in indexes
        ):
            raise ValueError("message result index cannot exceed expected_messages")
        return self

    def _check_status_matches_outcomes(self) -> None:
        """Reject reports whose status contradicts their own outcomes."""
        updates = self.database_updates or []
        results = self.message_results or []
        if self.mode == "read_only" and any(
            update.outcome != "not_attempted" for update in updates
        ):
            raise ValueError("read_only reports cannot include database writes")
        if self.mode == "read_only" and any(
            result.outcome != "not_attempted" for result in results
        ):
            raise ValueError("read_only reports cannot include Telegram sends")
        if self.status != "success":
            return
        problems = (
            bool(self.failed_messages),
            bool(self.uncertain_messages),
            self.api_outcome in {"failed", "uncertain"},
            any(update.outcome in {"failed", "uncertain"} for update in updates),
            any(result.outcome in {"failed", "uncertain"} for result in results),
        )
        if any(problems):
            raise ValueError(
                "status success cannot include failed or uncertain outcomes"
            )


def _key_digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _report_fingerprint(report: TelegramReport) -> str:
    payload = report.model_dump(mode="json", exclude={"idempotency_key"})
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _run_id_for_key(key: str) -> str:
    return str(uuid.uuid5(REPORT_NAMESPACE, key))


def _read_report(run_id: str, url: str, key: str) -> dict | None:
    query = urlencode(
        {
            "select": "run_id,correlation_id,stage,status,metrics,details",
            "run_id": f"eq.{run_id}",
            "limit": "1",
        },
        safe="(),.",
    )
    rows = monitoring_request(f"{url}/rest/v1/pipeline_runs?{query}", key)
    if not isinstance(rows, list):
        raise PipelineMonitoringError("Supabase returned an unreadable report lookup.")
    if not rows:
        return None
    if (
        len(rows) != 1
        or not isinstance(rows[0], dict)
        or rows[0].get("run_id") != run_id
        or rows[0].get("stage") != "telegram"
        or rows[0].get("status")
        not in {"running", "success", "partial", "failed", "no_data"}
        or not isinstance(rows[0].get("correlation_id"), str)
        or not isinstance(rows[0].get("details"), dict)
        or not isinstance(rows[0].get("metrics"), dict)
    ):
        raise PipelineMonitoringError("Supabase returned an unreadable report row.")
    return rows[0]


def _check_existing_report(row: dict, key_hash: str, fingerprint: str) -> None:
    details = row["details"]
    if (
        details.get("idempotency_key_hash") != key_hash
        or details.get("report_fingerprint") != fingerprint
    ):
        raise HTTPException(
            status_code=409,
            detail="Idempotency key was already used for a different report",
        )


def _finish_report(row: dict, url: str, key: str) -> dict:
    if row["status"] == "running":
        finish_pipeline_run(
            monitoring_request,
            url=url,
            key=key,
            run_id=row["run_id"],
            status=row["details"]["reported_status"],
            stage="telegram",
            finished_at=row["details"]["reported_finished_at"],
            metrics=row["metrics"],
            details=row["details"],
        )
        row["status"] = row["details"]["reported_status"]
    return row


def _response(row: dict, *, duplicate: bool) -> dict:
    return {
        "run_id": row["run_id"],
        "correlation_id": row["correlation_id"],
        "status": row["status"],
        "recorded": True,
        "duplicate": duplicate,
    }


@router.post("/monitoring/telegram")
def report_telegram_workflow(report: TelegramReport) -> dict:
    """Record a completed n8n handover without accepting message content."""
    url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    key = os.getenv("SUPABASE_KEY", "").strip()
    if not url or not key:
        logger.error(
            "SUPABASE_URL and SUPABASE_KEY are required for Telegram reporting"
        )
        raise HTTPException(status_code=503, detail="Monitoring is not configured")

    idempotency_hash = (
        _key_digest(report.idempotency_key)
        if report.idempotency_key is not None
        else None
    )
    fingerprint = _report_fingerprint(report)
    run_id = (
        _run_id_for_key(report.idempotency_key)
        if report.idempotency_key is not None
        else None
    )

    try:
        if run_id is not None:
            existing = _read_report(run_id, url, key)
            if existing is not None:
                _check_existing_report(existing, idempotency_hash, fingerprint)
                try:
                    existing = _finish_report(existing, url, key)
                except Exception:
                    latest = _read_report(run_id, url, key)
                    if (
                        latest is not None
                        and latest["status"] != "running"
                        and latest["details"].get("report_fingerprint") == fingerprint
                    ):
                        return _response(latest, duplicate=True)
                    raise
                return _response(existing, duplicate=True)

        correlation_id = (
            str(report.correlation_id) if report.correlation_id is not None else None
        )
        if correlation_id is None and report.topic_id is not None:
            correlation_id = find_correlation_id_by_topic(
                monitoring_request,
                url=url,
                key=key,
                topic_id=report.topic_id,
                stages=CORRELATION_STAGES,
            )

        now = datetime.now(timezone.utc)
        started_at = report.operation_started_at or now
        finished_at = report.operation_finished_at or now
        duration = (
            round((finished_at - started_at).total_seconds(), 3)
            if report.operation_started_at is not None
            else None
        )
        metrics = {
            "expected_messages": report.expected_messages,
            "confirmed_messages": report.confirmed_messages,
            "failed_messages": report.failed_messages,
            "uncertain_messages": report.uncertain_messages,
            "duration_seconds": duration,
        }
        details = {
            "action": "n8n_report",
            "operation": report.operation,
            "execution_id": report.execution_id,
            "topic_id": report.topic_id,
            "post_id": report.post_id,
            "draft_id": report.draft_id,
            "version": report.version,
            "api_outcome": report.api_outcome,
            "api_http_status": report.api_http_status,
            "database_updates": None
            if report.database_updates is None
            else [update.model_dump(mode="json") for update in report.database_updates],
            "message_results": None
            if report.message_results is None
            else [result.model_dump(mode="json") for result in report.message_results],
            "reported_status": report.status,
            "reported_finished_at": finished_at.isoformat(),
            "idempotency_key_hash": idempotency_hash,
            "report_fingerprint": fingerprint,
        }
        try:
            created = create_pipeline_run(
                monitoring_request,
                url=url,
                key=key,
                stage="telegram",
                mode=report.mode,
                correlation_id=correlation_id,
                run_id=run_id,
                started_at=started_at.isoformat(),
                metrics=metrics,
                details=details,
            )
        except Exception:
            if run_id is not None:
                existing = _read_report(run_id, url, key)
                if existing is not None:
                    _check_existing_report(existing, idempotency_hash, fingerprint)
                    if existing["status"] != "running":
                        return _response(existing, duplicate=True)
            raise
        row = {
            **created,
            "stage": "telegram",
            "status": "running",
            "metrics": metrics,
            "details": details,
        }
        try:
            row = _finish_report(row, url, key)
        except Exception:
            if run_id is not None:
                latest = _read_report(run_id, url, key)
                if (
                    latest is not None
                    and latest["details"].get("report_fingerprint") == fingerprint
                    and latest["status"] != "running"
                ):
                    return _response(latest, duplicate=True)
            raise
        return _response(row, duplicate=False)
    except HTTPException:
        raise
    except Exception as error:
        logger.error("Could not record Telegram monitoring report: %s", error)
        raise HTTPException(
            status_code=502, detail="Could not record monitoring report"
        ) from None
