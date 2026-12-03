"""Group recent news into topics and optionally save them (#72 monitoring).

How the existing workflow handles problems (monitoring only records it):
- Articles without a title are dropped before grouping. Articles with the
  same normalized link (or source and title) are counted once.
- Fewer than two articles left means nothing to group: the run ends.
- All texts are embedded in one call. If the model cannot be loaded or the
  call fails, no article is embedded and the run stops.
- An article that ends up in no qualifying group is not a failure.
- With --save, groups are saved one at a time with save_topic_group and the
  run stops at the first save that does not return a topic ID. Earlier
  saves stay committed. Groups after the stop are not attempted.

If anything else goes wrong, the run is still finished as failed (or
partial, if some groups were already confirmed saved) with the error in
details, and the error is then raised again.

Usage:
    python src/group_news.py [--save] [--correlation-id UUID]

    --save            Save the groups with save_topic_group (mode "write").
                      Without it nothing is saved (mode "read_only").
    --correlation-id  Reuse the id of the daily chain, so every stage of
                      one run shares it. Without it a new id is created.

Every run is recorded in public.pipeline_runs with stage "grouping" and a
final status: success, partial, failed or no_data. Embedding vectors,
article text and credentials are never recorded.

Exit code 0 means success or no_data: read the status in pipeline_runs to
tell them apart. Exit code 1 means the run failed, a save stopped the run,
or the run could not be recorded (monitoring error).
"""

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import numpy as np
from dotenv import load_dotenv
from sentence_transformers import SentenceTransformer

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
load_dotenv(ROOT / ".env")

SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_KEY = os.getenv("SUPABASE_KEY", "").strip()

MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

FETCH_PAGE_SIZE = 500
BATCH_SIZE = 64

SIMILARITY_THRESHOLD = 0.75
MAX_DAYS_APART = 7
TOP_GROUPS = 20
MAX_ARTICLES_PER_GROUP = 5

# Shared monitoring contract (see pipeline_monitoring.py and #79).
STAGE = "grouping"


class GroupSaveRefused(RuntimeError):
    """The database answered with an HTTP error: the group was not confirmed."""

    def __init__(self, message, status_code):
        super().__init__(message)
        self.status_code = status_code


class GroupSaveUncertain(RuntimeError):
    """No verified answer: the group may or may not be saved."""


TRACKING_PARAMS = {
    "fbclid",
    "gclid",
    "dclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "ref",
    "source",
}


def fetch_articles():
    """Hämta artiklar från public.news från de senaste sju dagarna."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("SUPABASE_URL eller SUPABASE_KEY saknas i .env")

    cutoff_date = datetime.now(timezone.utc) - timedelta(days=7)
    cutoff_string = cutoff_date.isoformat()

    articles = []
    offset = 0

    while True:
        request = Request(
            f"{SUPABASE_URL}/rest/v1/news"
            f"?select=id,title,link,source,published,description"
            f"&published=gte.{quote(cutoff_string, safe='')}"
            f"&order=id.asc&limit={FETCH_PAGE_SIZE}&offset={offset}",
            headers={"apikey": SUPABASE_KEY},
            method="GET",
        )

        with urlopen(request, timeout=60) as response:
            batch = json.loads(response.read().decode("utf-8"))

        if not batch:
            break

        articles.extend(batch)
        print(f"Hämtade {len(articles)} artiklar...")

        if len(batch) < FETCH_PAGE_SIZE:
            break

        offset += FETCH_PAGE_SIZE

    return articles


def normalize_url(url):
    """Ta bort vanliga spårningsparametrar från URL:er."""
    if not url:
        return ""

    url = url.strip()

    try:
        parts = urlsplit(url)
        scheme = parts.scheme.casefold() or "https"
        hostname = (parts.hostname or "").casefold()

        if not hostname:
            return url.rstrip("/")

        if hostname.startswith("www."):
            hostname = hostname[4:]

        if parts.port:
            hostname = f"{hostname}:{parts.port}"

        path = re.sub(r"/+", "/", parts.path).rstrip("/")

        query_items = []

        for key, value in parse_qsl(
            parts.query,
            keep_blank_values=True,
        ):
            key_lower = key.casefold()

            if key_lower.startswith("utm_"):
                continue

            if key_lower in TRACKING_PARAMS:
                continue

            query_items.append((key, value))

        query_items.sort()

        return urlunsplit(
            (
                scheme,
                hostname,
                path,
                urlencode(query_items, doseq=True),
                "",
            )
        )

    except ValueError, TypeError:
        return url


def normalize_title(title):
    return " ".join((title or "").casefold().split())


def deduplicate_articles(articles):
    """Ta bort URL-dubbletter i minnet, utan att ändra databasen."""
    unique_articles = {}
    duplicate_count = 0

    for article in articles:
        title = (article.get("title") or "").strip()

        if not title:
            continue

        normalized_link = normalize_url(article.get("link"))
        source = normalize_source(article.get("source"))
        normalized = normalize_title(title)

        if normalized_link:
            key = ("url", normalized_link)
        else:
            key = ("source_title", source, normalized)

        existing = unique_articles.get(key)

        if existing is None:
            unique_articles[key] = article
            continue

        duplicate_count += 1

        existing_length = len(
            (existing.get("title") or "") + (existing.get("description") or "")
        )
        new_length = len(
            (article.get("title") or "") + (article.get("description") or "")
        )

        if new_length > existing_length:
            unique_articles[key] = article

    result = list(unique_articles.values())

    print(f"Artiklar före lokal deduplicering: {len(articles)}")
    print(f"Dubbletter som hoppades över: {duplicate_count}")
    print(f"Unika artiklar efter deduplicering: {len(result)}")

    return result


def article_text(article):
    title = (article.get("title") or "").strip()
    description = (article.get("description") or "").strip()

    if description:
        return f"{title}. {description}"

    return title


def parse_published(value):
    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed
    except ValueError, TypeError:
        return None


def clusters_within_date_window(indices_a, indices_b, dates):
    """
    Kontrollera tidsavståndet mellan samtliga artiklar i två grupper.
    Om ett datum saknas ignoreras just det datumet.
    """
    valid_dates = [
        dates[index] for index in indices_a + indices_b if dates[index] is not None
    ]

    if len(valid_dates) < 2:
        return True

    return (
        max(valid_dates) - min(valid_dates)
    ).total_seconds() <= MAX_DAYS_APART * 24 * 60 * 60


def build_groups(articles, embeddings):
    """
    Skapa grupper med constrained complete-link clustering.

    Två grupper slås bara ihop om alla korsvisa artikelpar uppfyller
    likhetströskeln och gruppen håller sig inom tidsfönstret.
    """
    total = len(articles)

    if total < 2:
        return []

    print("Beräknar likheter mellan alla artiklar...")

    # Embeddingarna är normaliserade, så cosinuslikhet kan beräknas
    # direkt genom matrisprodukten.
    similarity_matrix = np.asarray(
        embeddings @ embeddings.T,
        dtype=np.float32,
    )
    np.clip(similarity_matrix, -1.0, 1.0, out=similarity_matrix)

    dates = [parse_published(article.get("published")) for article in articles]
    titles = [normalize_title(article.get("title")) for article in articles]

    # Skapa kandidatpar över tröskeln. Bearbeta de starkaste likheterna
    # först, vilket ger mer stabila startgrupper.
    upper_i, upper_j = np.triu_indices(total, k=1)
    candidate_mask = similarity_matrix[upper_i, upper_j] >= SIMILARITY_THRESHOLD

    candidate_i = upper_i[candidate_mask]
    candidate_j = upper_j[candidate_mask]
    candidate_scores = similarity_matrix[
        candidate_i,
        candidate_j,
    ]

    order = np.argsort(candidate_scores)[::-1]
    candidate_i = candidate_i[order]
    candidate_j = candidate_j[order]
    candidate_scores = candidate_scores[order]

    print(f"Artikelpar över tröskeln: {len(candidate_i)}")
    print("Bygger grupper utan svaga länkar mellan grupper...")

    parent = list(range(total))
    members = {index: [index] for index in range(total)}

    def find(item):
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]

        return item

    merged_count = 0

    for a, b, score in zip(
        candidate_i,
        candidate_j,
        candidate_scores,
    ):
        a = int(a)
        b = int(b)

        root_a = find(a)
        root_b = find(b)

        if root_a == root_b:
            continue

        group_a = members[root_a]
        group_b = members[root_b]

        # Samma normaliserade rubrik skapar inte i sig en grupplänk.
        # Dubbletter av URL:er har redan filtrerats bort.
        if titles[a] == titles[b]:
            continue

        if not clusters_within_date_window(group_a, group_b, dates):
            continue

        # Complete-link-kontroll:
        # Varje artikel i A måste likna varje artikel i B tillräckligt.
        cross_scores = similarity_matrix[np.ix_(group_a, group_b)]

        if float(cross_scores.min()) < SIMILARITY_THRESHOLD:
            continue

        # Slå ihop de två grupperna.
        # Den mindre gruppen flyttas in i den större för att minska kopiering.
        if len(group_a) < len(group_b):
            root_a, root_b = root_b, root_a
            group_a, group_b = group_b, group_a

        parent[root_b] = root_a
        members[root_a] = group_a + group_b
        del members[root_b]

        merged_count += 1

    print(f"Godkända sammanslagningar: {merged_count}")

    groups = []

    for indices in members.values():
        if len(indices) < 2:
            continue

        group_articles = [articles[index] for index in indices]

        sources = {
            normalize_source(article.get("source")) for article in group_articles
        }
        sources.discard("")

        if len(sources) < 2:
            continue

        group_similarities = similarity_matrix[np.ix_(indices, indices)]
        upper = group_similarities[np.triu_indices(len(indices), k=1)]

        cohesion = float(upper.mean())

        # Representanten är den artikel som i genomsnitt liknar
        # de övriga artiklarna mest.
        average_similarity = (group_similarities.sum(axis=1) - 1.0) / (len(indices) - 1)

        representative_local_index = int(np.argmax(average_similarity))
        representative_index = indices[representative_local_index]

        valid_dates = [dates[index] for index in indices if dates[index] is not None]

        groups.append(
            {
                "articles": group_articles,
                "source_count": len(sources),
                "article_count": len(group_articles),
                "cohesion": cohesion,
                "representative": articles[representative_index],
                "latest_published": (max(valid_dates) if valid_dates else None),
            }
        )

    groups.sort(
        key=lambda group: (
            group["source_count"],
            group["cohesion"],
            group["article_count"],
            group["latest_published"] or datetime.min.replace(tzinfo=timezone.utc),
        ),
        reverse=True,
    )

    return groups


def print_groups(groups):
    print("\nNYHETSGRUPPER")
    print("=" * 80)

    if not groups:
        print("Inga grupper hittades. Vi kan behöva utvärdera likhetströskeln.")
        return

    for number, group in enumerate(groups[:TOP_GROUPS], start=1):
        representative = group["representative"]

        sources = sorted(
            {
                (article.get("source") or "Okänd källa").strip()
                for article in group["articles"]
            }
        )

        print(f"\nGRUPP {number}")
        print(f"Representativ rubrik: {representative.get('title')}")
        print(f"Artiklar: {group['article_count']}")
        print(f"Unika källor: {group['source_count']}")
        print(f"Sammanhållning: {group['cohesion']:.3f}")
        print(f"Källor: {', '.join(sources)}")
        print("Artiklar:")

        sorted_members = sorted(
            group["articles"],
            key=lambda article: (
                parse_published(article.get("published"))
                or datetime.min.replace(tzinfo=timezone.utc)
            ),
            reverse=True,
        )

        for article in sorted_members[:MAX_ARTICLES_PER_GROUP]:
            source = article.get("source") or "Okänd källa"
            title = article.get("title") or "(Rubrik saknas)"

            print(f"  - [{source}] {title}")

            link = article.get("link")
            if link:
                print(f"    {link}")

        if len(sorted_members) > MAX_ARTICLES_PER_GROUP:
            remaining = len(sorted_members) - MAX_ARTICLES_PER_GROUP
            print(f"  ... och {remaining} ytterligare artiklar")

        print("-" * 80)


def save_group(group):
    """Save one complete group and return its database topic ID."""
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("SUPABASE_URL or SUPABASE_KEY is missing.")

    articles = group.get("articles")
    if not isinstance(articles, list) or not articles:
        raise ValueError("A group must contain articles.")

    article_ids = []
    for article in articles:
        if not isinstance(article, dict):
            raise ValueError("Each article must be an object.")

        news_id = article.get("id")
        if type(news_id) is not int or not 0 < news_id <= 9223372036854775807:
            raise ValueError("Each article needs a valid database ID.")

        article_ids.append(news_id)

    article_ids = sorted(set(article_ids))
    if len(article_ids) < 2:
        raise ValueError("A group needs at least two distinct articles.")

    request = Request(
        f"{SUPABASE_URL}/rest/v1/rpc/save_topic_group",
        data=json.dumps({"p_news_ids": article_ids}).encode("utf-8"),
        headers={
            "apikey": SUPABASE_KEY,
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(request, timeout=60) as response:
            topic_id = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise GroupSaveRefused(
            f"Saving group failed: HTTP {error.code}. "
            "Check the database function and backend permissions. "
            "Earlier groups may already be saved.",
            error.code,
        ) from None
    except URLError, TimeoutError, OSError:
        raise GroupSaveUncertain(
            "Connection interrupted while saving. "
            "The group may already be saved. "
            "Retrying the same article IDs reuses the existing topic."
        ) from None
    except ValueError, UnicodeError:
        raise GroupSaveUncertain(
            "Unexpected response while saving. The group may already be saved."
        ) from None

    if type(topic_id) is not int or topic_id <= 0:
        raise GroupSaveUncertain(
            "The database did not return a valid topic ID. "
            "The group may already be saved."
        )

    return topic_id


def empty_metrics():
    """Counters for one run, saved in pipeline_runs.metrics."""
    return {
        "articles_read": 0,
        "articles_excluded": 0,
        "excluded_missing_title": 0,
        "excluded_duplicate": 0,
        "articles_accepted": 0,
        "articles_embedded": 0,
        "embedding_failures": 0,
        "groups_produced": 0,
        "articles_in_groups": 0,
        "saves_attempted": 0,
        "saves_confirmed": 0,
        "saves_failed": 0,
        "saves_uncertain": 0,
        "saves_not_attempted": 0,
        "duration_seconds": None,
    }


def empty_details():
    """Errors, warnings and topic IDs for one run (pipeline_runs.details).

    Never holds embedding vectors, article content or credentials.
    """
    return {
        "run_error": None,
        "save_errors": [],
        "confirmed_topic_ids": [],
        "warnings": [],
        "monitoring_error": None,
    }


def count_exclusions(fetched, accepted, metrics):
    """Count what deduplicate_articles dropped, without changing it.

    It drops articles without a title and keeps one article per duplicate,
    so everything else that is missing is a duplicate.
    """
    missing_title = sum(
        1 for article in fetched if not (article.get("title") or "").strip()
    )
    metrics["articles_read"] = len(fetched)
    metrics["articles_accepted"] = len(accepted)
    metrics["excluded_missing_title"] = missing_title
    metrics["excluded_duplicate"] = len(fetched) - missing_title - len(accepted)
    metrics["articles_excluded"] = len(fetched) - len(accepted)


def save_groups(groups, metrics, details):
    """Save each group and count the outcome. Stops at the first problem.

    A group counts as saved only when save_group returns a topic ID. A
    reused topic counts as a confirmed save, not as a new topic.
    """
    for number, group in enumerate(groups, start=1):
        try:
            topic_id = save_group(group)
        except (ValueError, RuntimeError) as error:
            if isinstance(error, ValueError):
                outcome = "failed"
            elif isinstance(error, GroupSaveRefused):
                outcome = "failed" if error.status_code < 500 else "uncertain"
                metrics["saves_attempted"] += 1
            else:
                outcome = "uncertain"
                metrics["saves_attempted"] += 1
            metrics[f"saves_{outcome}"] += 1
            metrics["saves_not_attempted"] = len(groups) - number
            details["save_errors"].append(
                {"group": number, "outcome": outcome, "error": str(error)}
            )
            return f"Stopped at group {number}/{len(groups)}: {error}"

        metrics["saves_attempted"] += 1
        metrics["saves_confirmed"] += 1
        details["confirmed_topic_ids"].append(topic_id)
        print(f"Group {number}/{len(groups)} saved or reused: topic_id={topic_id}")

    print(f"\nFinished saving {len(groups)} groups.")
    return None


def calculate_status(mode, metrics, run_error):
    """Final status: success, partial, failed or no_data. Warnings never count."""
    if run_error is not None:
        if mode == "write" and metrics["saves_confirmed"]:
            return "partial"
        return "failed"
    if metrics["articles_accepted"] < 2 or metrics["groups_produced"] == 0:
        return "no_data"
    if mode == "write":
        if metrics["saves_confirmed"] == metrics["groups_produced"]:
            return "success"
        return "partial" if metrics["saves_confirmed"] else "failed"
    return "success"


def request_json(url, key, *, method="GET", payload=None):
    """Send one request to Supabase REST and return the JSON answer."""
    request = build_supabase_request(url, key, method=method, payload=payload)
    with urlopen(request, timeout=60) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body.strip() else []


def group_and_save(save, metrics, details):
    """The grouping workflow itself. Returns a run error or None."""
    try:
        fetched = fetch_articles()
    except (OSError, ValueError) as error:
        return f"Could not read articles: {type(error).__name__}: {error}"
    print(f"\nArtiklar hämtade från databasen: {len(fetched)}")

    articles = deduplicate_articles(fetched)
    count_exclusions(fetched, articles, metrics)

    if len(articles) < 2:
        print(f"För få unika artiklar: {len(articles)}")
        return None

    print(f"\nAntal artiklar att analysera: {len(articles)}")
    print(f"Embedding-modell: {MODEL_NAME}")
    print(f"Likhetströskel: {SIMILARITY_THRESHOLD}")
    print(f"Max tidsskillnad mellan en grupps artiklar: {MAX_DAYS_APART} dagar")

    try:
        model = SentenceTransformer(MODEL_NAME)
        texts = [article_text(article) for article in articles]
        embeddings = model.encode(
            texts,
            batch_size=BATCH_SIZE,
            show_progress_bar=True,
            normalize_embeddings=True,
            convert_to_numpy=True,
        )
    except Exception as error:
        metrics["embedding_failures"] = len(articles)
        return f"Embedding failed: {type(error).__name__}: {error}"
    metrics["articles_embedded"] = len(embeddings)
    print(f"Embedding-matrisens form: {embeddings.shape}")

    try:
        groups = build_groups(articles, embeddings)
    except Exception as error:
        return f"Grouping failed: {type(error).__name__}: {error}"
    metrics["groups_produced"] = len(groups)
    metrics["articles_in_groups"] = sum(len(group["articles"]) for group in groups)

    print(f"\nAntal grupper med minst två källor: {len(groups)}")
    print_groups(groups)

    if not save:
        print("\nRead-only run. No groups saved.")
        print("Use --save to save groups when deployment and permissions are ready.")
        return None

    return save_groups(groups, metrics, details)


def run_grouping(*, save=False, correlation_id=None, request=None):
    """Group the news, optionally save the groups, and record the run.

    The run is created in public.pipeline_runs first. If that fails,
    PipelineMonitoringError is raised and nothing is read or saved.
    """
    if not SUPABASE_URL or not SUPABASE_KEY:
        raise ValueError("SUPABASE_URL or SUPABASE_KEY is missing.")
    request = request or request_json
    mode = "write" if save else "read_only"
    started = perf_counter()
    metrics = empty_metrics()
    details = empty_details()

    run = create_pipeline_run(
        request,
        url=SUPABASE_URL,
        key=SUPABASE_KEY,
        stage=STAGE,
        mode=mode,
        correlation_id=correlation_id,
        metrics=metrics,
        details=details,
    )

    unexpected = None
    try:
        details["run_error"] = group_and_save(save, metrics, details)
    except BaseException as error:
        # Never leave the run in "running": record it, finish it, re-raise.
        unexpected = error
        details["run_error"] = f"Unexpected error: {type(error).__name__}: {error}"
    if details["run_error"]:
        print(f"Grouping error: {details['run_error']}", file=sys.stderr)
    if metrics["excluded_missing_title"]:
        details["warnings"].append(
            f"{metrics['excluded_missing_title']} articles without a title"
        )

    metrics["duration_seconds"] = round(perf_counter() - started, 3)
    status = calculate_status(mode, metrics, details["run_error"])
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
            url=SUPABASE_URL,
            key=SUPABASE_KEY,
            run_id=run["run_id"],
            stage=STAGE,
            status=status,
            metrics=metrics,
            details=details,
        )
    except PipelineMonitoringError as error:
        details["monitoring_error"] = str(error)
        result["monitoring_error"] = str(error)
        print(f"Grouping monitoring error: {error}", file=sys.stderr)

    print(f"Run ID: {run['run_id']}")
    print(f"Mode: {mode}")
    print(f"Status: {status}")
    if unexpected is not None:
        raise unexpected
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Group news articles and optionally save the groups."
    )
    parser.add_argument(
        "--save",
        action="store_true",
        help="Save all groups to Supabase using save_topic_group.",
    )
    parser.add_argument(
        "--correlation-id",
        help="Reuse the correlation ID of a related pipeline chain.",
    )
    args = parser.parse_args(argv)

    try:
        result = run_grouping(save=args.save, correlation_id=args.correlation_id)
    except (PipelineMonitoringError, ValueError) as error:
        print(f"Grouping monitoring error: {error}", file=sys.stderr)
        return 1

    if result["details"]["save_errors"]:
        raise SystemExit(result["details"]["run_error"])
    failed = result["status"] == "failed" or result["details"]["run_error"]
    return 1 if failed or result["monitoring_error"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
