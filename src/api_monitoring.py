"""API-specific helpers for recording runs in public.pipeline_runs."""

import json
import logging
import os
import time
from urllib.request import urlopen

from fastapi import HTTPException

from pipeline_monitoring import (
    PipelineMonitoringError,
    build_supabase_request,
    create_pipeline_run,
    find_correlation_id_by_topic,
    finish_pipeline_run,
)

logger = logging.getLogger("api_monitoring")
MONITORING_TIMEOUT_SECONDS = 30


def monitoring_request(url, key, *, method="GET", payload=None):
    """Make one JSON request to Supabase's REST API."""
    request = build_supabase_request(url, key, method=method, payload=payload)
    with urlopen(request, timeout=MONITORING_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


class ApiRun:
    def __init__(self, run, *, url, key, stage, started_clock):
        self.run_id = run["run_id"]
        self.correlation_id = run["correlation_id"]
        self._url = url
        self._key = key
        self._stage = stage
        self._started_at = started_clock
        self._finished = False

    @classmethod
    def start(
        cls,
        stage,
        mode,
        post_id,
        topic_id,
        details,
        correlation_stages,
    ):
        if os.getenv("TELEGRAM_SOURCE", "fixture").strip() != "supabase":
            return None

        started_clock = time.monotonic()
        url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        key = os.getenv("SUPABASE_KEY", "").strip()
        try:
            if not url or not key:
                raise PipelineMonitoringError(
                    "SUPABASE_URL and SUPABASE_KEY must be configured."
                )
            correlation_id = find_correlation_id_by_topic(
                monitoring_request,
                url=url,
                key=key,
                topic_id=topic_id,
                stages=correlation_stages,
            )
            run = create_pipeline_run(
                monitoring_request,
                url=url,
                key=key,
                stage=stage,
                mode=mode,
                correlation_id=correlation_id,
                details=details,
            )
        except Exception as error:
            logger.error("Could not start monitoring for post %s: %s", post_id, error)
            raise HTTPException(
                status_code=502, detail="Could not start monitoring"
            ) from None
        return cls(run, url=url, key=key, stage=stage, started_clock=started_clock)

    def finish(self, status, metrics, details):
        if self._finished:
            return None
        self._finished = True
        try:
            details = dict(details)
            details["monitoring_error"] = None
            metrics = dict(metrics)
            metrics["duration_seconds"] = round(time.monotonic() - self._started_at, 3)
            finish_pipeline_run(
                monitoring_request,
                url=self._url,
                key=self._key,
                run_id=self.run_id,
                status=status,
                stage=self._stage,
                metrics=metrics,
                details=details,
            )
        except Exception as error:
            logger.error("Could not finish monitoring run %s: %s", self.run_id, error)
            return "Could not finish monitoring"
        return None
