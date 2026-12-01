import argparse
import csv
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from dotenv import load_dotenv

if __package__:
    from .pipeline_monitoring import (
        PipelineMonitoringError,
        build_supabase_request,
        create_pipeline_run,
        finish_pipeline_run,
    )
    from .source_normalization import normalize_source
else:
    from pipeline_monitoring import (
        PipelineMonitoringError,
        build_supabase_request,
        create_pipeline_run,
        finish_pipeline_run,
    )
    from source_normalization import normalize_source

ROOT = Path(__file__).resolve().parent.parent
CSV_FILE = ROOT / "data" / "news.csv"

FIELDS = ["title", "link", "source", "published", "subject", "description"]
BATCH_SIZE = 100

# Shared monitoring contract (see pipeline_monitoring.py and #79).
STAGE = "upload"


def empty_metrics():
    """Counters for one run, saved in pipeline_runs.metrics."""
    return {
        "rows_read": 0,
        "articles_accepted": 0,
        "articles_rejected": 0,
        "rejected_invalid_date": 0,
        "rejected_missing_fields": 0,
        "rejected_missing_timezone": 0,
        "rejected_outside_window": 0,
        "duplicate_links_in_input": 0,
        "batches_total": 0,
        "batches_confirmed": 0,
        "inserts_confirmed": 0,
        "existing_skipped": 0,
        "writes_failed": 0,
        "writes_uncertain": 0,
        "writes_not_attempted": 0,
        "duration_seconds": None,
    }


def empty_details():
    """Errors and warnings for one run, saved in pipeline_runs.details.

    Never holds credentials or article content.
    """
    return {
        "run_error": None,
        "batch_errors": [],
        "warnings": [],
        "monitoring_error": None,
    }


def load_articles(metrics=None):
    """Read and validate unique articles from the last seven days.

    If metrics is given, the counters and rejection reasons are added to it.
    """
    metrics = metrics if metrics is not None else empty_metrics()
    now = datetime.now(UTC)
    cutoff = now - timedelta(days=7)
    articles = {}
    skipped = 0
    duplicates = 0

    with CSV_FILE.open(encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file)

        if reader.fieldnames != FIELDS:
            raise ValueError(f"Unexpected CSV columns: {reader.fieldnames}")

        for row in reader:
            metrics["rows_read"] += 1
            article = {field: (row.get(field) or "").strip() for field in FIELDS}

            try:
                published = datetime.fromisoformat(article["published"])
            except ValueError:
                skipped += 1
                metrics["rejected_invalid_date"] += 1
                continue

            if not article["title"] or not article["link"] or not article["source"]:
                reason = "rejected_missing_fields"
            elif published.tzinfo is None:
                reason = "rejected_missing_timezone"
            elif not cutoff <= published <= now:
                reason = "rejected_outside_window"
            else:
                reason = None

            if reason:
                skipped += 1
                metrics[reason] += 1
                continue

            if article["link"] in articles:
                duplicates += 1
                continue

            article["published"] = (
                published.astimezone(UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z")
            )
            article["source_normalized"] = normalize_source(article["source"])
            articles[article["link"]] = article

    metrics["articles_accepted"] = len(articles)
    metrics["articles_rejected"] = skipped
    metrics["duplicate_links_in_input"] = duplicates

    print(f"Valid unique articles: {len(articles)}")
    print(f"Rows skipped as invalid or outside last 7 days: {skipped}")
    print(f"Duplicate CSV links skipped: {duplicates}")

    return list(articles.values())


def record_batch_problem(metrics, details, batch_number, batch, outcome, error):
    """Record a failed or uncertain batch and the batches that were not sent."""
    if outcome == "failed":
        metrics["writes_failed"] += len(batch)
    else:
        metrics["writes_uncertain"] += len(batch)
    details["batch_errors"].append(
        {
            "batch": batch_number,
            "articles": len(batch),
            "outcome": outcome,
            "error": error,
        }
    )


def upload_articles(articles, metrics=None, details=None, *, url=None, key=None):
    """Insert articles into Supabase without changing existing links.

    An article counts as inserted only when the response confirms it.
    A refused request (HTTP 4xx) is a failed write. A timeout, a lost
    connection, an HTTP 5xx answer or a response that cannot be read is an
    uncertain write: the batch may or may not be saved. Earlier batches stay
    saved when a later batch fails.
    """
    metrics = metrics if metrics is not None else empty_metrics()
    details = details if details is not None else empty_details()

    if url is None or key is None:
        load_dotenv(ROOT / ".env")
        url = os.getenv("SUPABASE_URL", "").strip()
        key = os.getenv("SUPABASE_KEY", "").strip()
    url = url.rstrip("/")

    if not url or not key:
        raise ValueError("Missing SUPABASE_URL or SUPABASE_KEY in .env")

    if not articles:
        print("No valid articles to upload.")
        return

    inserted = 0
    duplicates = 0
    batch_count = (len(articles) + BATCH_SIZE - 1) // BATCH_SIZE
    metrics["batches_total"] = batch_count

    for number, start in enumerate(range(0, len(articles), BATCH_SIZE), start=1):
        batch = articles[start : start + BATCH_SIZE]
        not_sent = len(articles) - start - len(batch)

        request = Request(
            f"{url}/rest/v1/news?on_conflict=link&select=id",
            data=json.dumps(batch, ensure_ascii=False).encode("utf-8"),
            headers={
                "apikey": key,
                "Content-Type": "application/json",
                "Prefer": (
                    "resolution=ignore-duplicates,return=representation,missing=default"
                ),
            },
            method="POST",
        )

        try:
            with urlopen(request, timeout=30) as response:
                saved = json.load(response)
        except HTTPError as error:
            outcome = "failed" if 400 <= error.code < 500 else "uncertain"
            record_batch_problem(
                metrics, details, number, batch, outcome, f"HTTP {error.code}"
            )
            metrics["writes_not_attempted"] += not_sent
            raise RuntimeError(
                f"Upload stopped: HTTP {error.code}. "
                "Earlier batches may already be saved. "
                "Rerunning skips existing links."
            ) from None
        except (URLError, TimeoutError) as error:
            record_batch_problem(
                metrics, details, number, batch, "uncertain", type(error).__name__
            )
            metrics["writes_not_attempted"] += not_sent
            raise RuntimeError(
                "Connection interrupted. Some articles may already be saved. "
                "Rerunning skips existing links."
            ) from error
        except ValueError as error:
            record_batch_problem(
                metrics, details, number, batch, "uncertain", "Unreadable response"
            )
            metrics["writes_not_attempted"] += not_sent
            raise RuntimeError(
                "Upload stopped: the response could not be verified. "
                "Some articles may already be saved. "
                "Rerunning skips existing links."
            ) from error

        if not isinstance(saved, list) or len(saved) > len(batch):
            record_batch_problem(
                metrics, details, number, batch, "uncertain", "Unexpected response"
            )
            metrics["writes_not_attempted"] += not_sent
            raise RuntimeError(
                "Upload stopped: the response could not be verified. "
                "Some articles may already be saved. "
                "Rerunning skips existing links."
            )

        inserted += len(saved)
        duplicates += len(batch) - len(saved)
        metrics["batches_confirmed"] += 1
        metrics["inserts_confirmed"] += len(saved)
        metrics["existing_skipped"] += len(batch) - len(saved)

        print(f"Processed {start + len(batch)}/{len(articles)} articles")

    print(f"New articles inserted: {inserted}")
    print(f"Existing links skipped: {duplicates}")


def request_json(url, key, *, method="GET", payload=None):
    """Send one request to Supabase REST and return the JSON answer."""
    request = build_supabase_request(url, key, method=method, payload=payload)
    with urlopen(request, timeout=60) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body.strip() else []


def calculate_status(mode, metrics, input_failed, run_error):
    """Final status: success, partial, failed or no_data.

    Missing or unreadable input is failed. Valid input with nothing to
    process is no_data. An all-duplicate upload is a success.
    """
    if input_failed:
        return "failed"
    if metrics["articles_accepted"] == 0:
        return "failed" if metrics["articles_rejected"] else "no_data"
    if mode == "write":
        write_problem = (
            run_error is not None
            or metrics["writes_failed"]
            or metrics["writes_uncertain"]
            or metrics["writes_not_attempted"]
        )
        if write_problem:
            handled = metrics["inserts_confirmed"] + metrics["existing_skipped"]
            return "partial" if handled else "failed"
    elif run_error is not None:
        return "failed"
    return "partial" if metrics["articles_rejected"] else "success"


def run_upload(*, url, key, upload=False, correlation_id=None, request=request_json):
    """Validate news.csv, optionally upload it, and record the run.

    The run is created in public.pipeline_runs before the CSV is read. If
    that fails, PipelineMonitoringError is raised and nothing is read or
    written. Validation-only runs write no articles.
    """
    if not url or not key:
        raise ValueError("SUPABASE_URL and SUPABASE_KEY are required.")
    url = url.rstrip("/")
    mode = "write" if upload else "read_only"
    started = perf_counter()
    metrics = empty_metrics()
    details = empty_details()

    run = create_pipeline_run(
        request,
        url=url,
        key=key,
        stage=STAGE,
        mode=mode,
        correlation_id=correlation_id,
        metrics=metrics,
        details=details,
    )

    input_failed = False
    try:
        articles = load_articles(metrics)
    except (OSError, ValueError, csv.Error, UnicodeDecodeError) as error:
        input_failed = True
        articles = []
        details["run_error"] = f"Could not read {CSV_FILE.name}: {error}"
        print(f"Input error: {details['run_error']}", file=sys.stderr)

    if not input_failed:
        if upload:
            try:
                upload_articles(articles, metrics, details, url=url, key=key)
            except RuntimeError as error:
                details["run_error"] = str(error)
                print(f"Upload error: {error}", file=sys.stderr)
        else:
            print("Validation only. Nothing uploaded or changed.")
            print("Use --upload to save articles to Supabase.")

    if metrics["duplicate_links_in_input"]:
        details["warnings"].append(
            f"{metrics['duplicate_links_in_input']} duplicate links in the input"
        )

    metrics["duration_seconds"] = round(perf_counter() - started, 3)
    status = calculate_status(mode, metrics, input_failed, details["run_error"])
    result = {
        "run_id": run["run_id"],
        "correlation_id": run["correlation_id"],
        "mode": mode,
        "status": status,
        "metrics": metrics,
        "details": details,
        "monitoring_error": None,
    }

    try:
        finish_pipeline_run(
            request,
            url=url,
            key=key,
            run_id=run["run_id"],
            stage=STAGE,
            status=status,
            metrics=metrics,
            details=details,
        )
    except PipelineMonitoringError as error:
        details["monitoring_error"] = str(error)
        result["monitoring_error"] = str(error)
        print(f"Upload monitoring error: {error}", file=sys.stderr)

    print(f"Run ID: {run['run_id']}")
    print(f"Mode: {mode}")
    print(f"Status: {status}")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Validate RSS articles and optionally upload to Supabase."
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload validated articles to the Supabase news table",
    )
    parser.add_argument(
        "--correlation-id",
        help="Reuse the correlation ID of a related pipeline chain.",
    )
    args = parser.parse_args(argv)
    load_dotenv(ROOT / ".env")

    try:
        result = run_upload(
            url=os.getenv("SUPABASE_URL", "").strip(),
            key=os.getenv("SUPABASE_KEY", "").strip(),
            upload=args.upload,
            correlation_id=args.correlation_id,
        )
    except (PipelineMonitoringError, ValueError) as error:
        print(f"Upload monitoring error: {error}", file=sys.stderr)
        return 1

    failed = result["status"] == "failed" or result["details"]["run_error"]
    return 1 if failed or result["monitoring_error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
