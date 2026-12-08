# Running the pipeline

How to run each Python step and API in this repository, one section per
component. The overview of what the steps are for is in the
[README](../README.md). Moved here from the README during the handover
documentation update, with the wording kept except for the corrections below.

Corrections made when moving: the statement that migrations were not applied to
the shared Supabase now points to `supabase-database.md`, and relative links
were adjusted.

## News Collection

Run the collector from the repository root:

```powershell
uv run python src/collect_news.py
```

Sources are configured in `data/sources.csv`.
Results are saved to `data/news.csv`, which is local and ignored by Git.
Run the collector to create or update it.

- Supports RSS feeds with `channel/item` elements.
- Prevents duplicates by checking the exact article link.
- Stores publication dates in ISO 8601 format in UTC,
  for example `2026-10-15T09:30:00Z`.
- Keeps only articles published within the last seven days.
- Skips articles with missing, invalid, timezone-free,
  or future publication dates.
- Applies the same checks to previously saved articles.
- Saves articles with the newest first.

Change `MAX_AGE_DAYS` in `src/collect_news.py` to adjust
the time window.

Output columns: `title`, `link`, `source`, `published`, `subject`, `description`.

The shared article contract uses `published` for the publication date.
See [the data contract](article-data-contract.md).

The `subject` field is currently left blank for new articles.
The collector saves the RSS feed's `description` as plain text,
with HTML formatting removed and whitespace normalized.
Missing descriptions are saved as empty values.

Existing articles with empty descriptions are updated when they
are still available in the feed. Existing subjects are preserved.

Descriptions are supplied by publishers, not generated or verified
by our system. Their length varies, and the collector does not
shorten them or fetch article pages.

## Topic Classification

The topic classifier assigns news articles to topic categories using
the keywords defined in `src/group_topics.py`.

These legacy `subject` categories are separate from semantic
topic membership in `public.topic_articles`.

### Run the classifier

Run from the repository root:

```powershell
uv run python src/group_topics.py
```

The script reads `data/news.csv` and writes classified articles to
`data/news_with_topics.csv`. The input CSV must contain the columns
`title`, `link`, `source`, `published`, and `subject`. The `description`
column is used when available; older CSV files without it are supported.

Existing non-empty `subject` values are preserved during normal runs.
Only articles with an empty `subject` are classified.

To intentionally reclassify all articles, including those with an
existing subject, run:

```powershell
uv run python src/group_topics.py --reclassify
```

### Test topic classification

Run the topic classification tests:

```powershell
uv run --locked python -m pytest tests/test_group_topics.py
```

Run all tests and lint checks:

```powershell
uv run --locked python -m pytest
uv run --locked ruff check .
```

## Topic Ranking

Topics are scored from their articles using source weights, time
decay, source breadth, velocity and a Swedish-source signal, and
ranked through the shared calculation in `src/rank_topics.py`.
Sources classified as `authority` in `public.source_registry` get a
higher base weight plus a temporary start bonus with its own
half-life. Media, unclassified and missing sources are ranked with
the ordinary calculation.

The Supabase adapter `src/rank_topics_supabase.py` reads topics,
topic articles, news and the source registry, and can save the
resulting scores back to the database:

```powershell
uv run python src/rank_topics_supabase.py
uv run python src/rank_topics_supabase.py --write
```

Without `--write`, the run only reads and prints rankings. With
`--write`, only `score`, `score_calculated_at`, `score_version` and
`score_breakdown` are updated in `topics`. Parameters are configured
in `config/ranking.json`.

The model trained on Kisslo's ratings is still planned; the current
ranking uses the configured rule-based calculation.

For details on how topic scores are calculated, see
[Topic ranking](topic_ranking.md).

## Supabase News Storage

Validate the collected CSV without changing local or remote data:

```powershell
uv run python src/store_news.py
```

Upload valid articles to the `public.news` table:

```powershell
uv run python src/store_news.py --upload
```

The uploader:

- Reads `data/news.csv`.
- Requires title, link, source, and a valid publication timestamp.
- Accepts only timezone-aware dates within the last seven days.
- Converts publication timestamps to UTC.
- Removes duplicate links from the upload input.
- Uploads in batches of up to 100 articles through the REST API.
- Skips links already stored in Supabase without updating their fields.
- Reports inserted articles and skipped existing links.
- Leaves the CSV and the separate `news_articles` table unchanged.

The database generates `id` and `collected_at`.
A unique constraint on `link` prevents duplicate articles.
Row Level Security is enabled. The backend secret key uses
`service_role`, which bypasses RLS but still requires SQL grants.
The key must never be included in frontend code or committed to Git.

The seven-day filter applies to upload input. Previously uploaded
articles are not automatically deleted when they become older.

If an upload fails, earlier batches may already be saved.
Rerunning the command skips existing links.

## Semantic News Grouping

The project includes two scripts for semantic news analysis:

- `src/embed_news.py` finds similar news articles using multilingual
  sentence embeddings.
- `src/group_news.py` groups related articles into news events using
  cosine similarity and constrained complete-link clustering.

### Requirements

The scripts require the following environment variables in `.env`:

- `SUPABASE_URL`: The Supabase project URL.
- `SUPABASE_KEY`: The Supabase backend API key.

See the Environment Configuration section for setup instructions.
Never commit real credentials.

The scripts use the multilingual Sentence Transformers model:

`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`

The model is approximately 470 MB and is downloaded automatically
from Hugging Face the first time either script is run. An internet
connection is required for the initial download. Subsequent runs
reuse the locally cached model.

### Generate article embeddings and find similar articles

Run from the repository root:

```powershell
uv run python src/embed_news.py
```

The script retrieves articles from Supabase, generates embeddings,
and identifies the most similar article pairs from different sources.

### Group related news articles

Run from the repository root:

```powershell
uv run python src/group_news.py
```

By default, this reads articles and displays groups without
writing to the database.

The grouping script:

- Retrieves articles using a seven-day publication-date cutoff.
- Excludes articles without a publication date through the database
  date filter.
- Deduplicates articles locally while preserving their database IDs.
- Groups semantically similar articles from different sources.
- Requires articles in a group to meet the similarity threshold.
- Limits the publication-date spread within each group to seven days.

### Save groups to the database

Saving requires the explicit `--save` option:

```powershell
uv run python src/group_news.py --save
```

Before using this option, the target database must have migrations
002–006 applied in order and the required backend permissions.
The existing `public.news` table must already be present.

Migrations 001 to 016 are applied in the shared Supabase project (see
[supabase-database.md](supabase-database.md)). Check that `SUPABASE_URL` points
at the intended database before saving.

The command uses `SUPABASE_URL` and `SUPABASE_KEY` from `.env`.
Check that they identify the intended database before saving.

For each group, the script calls `public.save_topic_group(bigint[])`
through the Supabase REST API:

- Saves a topic and all its article links together.
- Reuses an existing topic with exactly the same article-ID set.
- Preserves existing labels and ranking fields when reusing a topic.
- Creates a new topic when no exact article-ID set matches.
- Saves all groups and their full memberships, regardless of
  terminal display limits.

Each group is saved in a separate transaction. If a later save
fails, earlier groups may already be committed. The script stops
processing subsequent groups.

A connection failure may leave the current request's outcome
uncertain. Retrying the same article-ID set reuses a topic that
was successfully saved.

Older or overlapping topics are not automatically replaced or
deleted. Their lifecycle still requires team agreement.

Grouping and saving do not modify original news records.
The save operation does not store embeddings or generate scores
or labels.

See [the data contract](article-data-contract.md) and
[verification results](topic-storage-verification.md)
for permissions, tested behavior and remaining limitations.

## Topic Summaries

`src/summarize_topic.py` creates one Swedish topic summary from articles
in `data/news.csv` using the Claude API.

```powershell
uv run python src/collect_news.py
uv run python src/summarize_topic.py --keyword agent --fetch --limit 3 --dry-run
uv run python src/summarize_topic.py --keyword agent --fetch --limit 3
```

`--dry-run` shows the selected articles and estimated cost without calling
Claude. A real run needs `ANTHROPIC_API_KEY` in `.env`. Use `--help` to see
all options.

Summaries are stored temporarily as Markdown files in `output/summaries/`,
which is ignored by Git. Database storage is planned in issue #5.

## Topic Labels and Top-N List

`src/label_topics.py` reads ranked topics with their best articles
(max 3 per topic), asks Claude for a Swedish label, a short explanation
of why the topic matters (`why_relevant_sv`) and a relevance rating from
1 to 5 (`llm_relevance`), and writes a top-N list as Markdown (issue #27).

```powershell
uv run python src/label_topics.py --top 5 --dry-run
uv run python src/label_topics.py --top 5
uv run python src/label_topics.py --source supabase --top 20 --dry-run
uv run python src/label_topics.py --source supabase --top 20 --save
```

- `--source fixture` (default) reads `tests/fixtures/sample_topics.json`.
- `--source supabase` reads two views through the Supabase REST API.
  Their names are set in `.env` with `TOPICS_OVERVIEW_VIEW`
  (default `topic_overview`) and `TOPICS_ARTICLES_VIEW`
  (default `topic_top_articles`). The views are part of issue #26.
  Without `--save`, Supabase is only read.
- `--top` sets the number of topics (default 20, e.g. 5 for Telegram).
- `--dry-run` shows the prompts, a preview of the list and the estimated
  cost without calling Claude. It does not need `ANTHROPIC_API_KEY`.
  With `--source fixture`, no API credentials are needed.
  With `--source supabase`, `SUPABASE_URL` and `SUPABASE_KEY` are
  still required to read the database. Nothing is written.
- `--save` (only with `--source supabase`, issue #42) writes `label`,
  `why_relevant_sv` and `llm_relevance` to the `topics` table
  (`TOPICS_TABLE` in `.env`). Topics that already have all three values
  are not sent to Claude again. Nothing else in `topics` is changed.
- `--relabel` (with `--save`) labels and saves every listed topic again.

A real run makes one Claude call per topic and needs `ANTHROPIC_API_KEY`
in `.env`. It stops before any call if the estimated cost is above
0.5 USD. A topic that fails is reported in the terminal and in the list,
and the run continues with the next topic. A topic with invalid data
(for example an article without title, source or link) is skipped and
reported; with `--source supabase` more topics are read page by page until
`--top` valid topics are found or the candidates run out (at most 20 pages),
so this does not make the list shorter than `--top`. If saving fails for one
topic, it is reported and the next topic is saved.

The list is saved in `output/top<N>_<date>_<time>.md`, which is ignored
by Git. Each topic shows its rank, label, score, number of sources and
articles, AI relevance and up to three article links with their `news_id`.

`--save` needs UPDATE permission on `topics.label`, `why_relevant_sv` and
`llm_relevance` for the backend key (granted in `sql/006_topic_backend_permissions.sql`).

## Telegram API

`src/telegram_api.py` is a small FastAPI app that n8n calls to get the
top topics as ready-to-send Telegram messages with the buttons **Skriv**
and **Skippa** (issue #42). It only reads labelled topics and never calls
Claude. The message text is built by `src/telegram_format.py`.

```powershell
uv run uvicorn telegram_api:app --app-dir src --port 8000
```

Requests need the header `X-API-Key` with `TELEGRAM_API_KEY` from `.env`.
`TELEGRAM_SOURCE` chooses `fixture` (default) or `supabase`.
See [telegram-api.md](telegram-api.md) for the response format,
errors, the tunnel used during development and the n8n settings.

n8n reports Telegram handover outcomes (sends, database updates) to
`POST /monitoring/telegram`, and Python records them in `pipeline_runs`. See
[docs/telegram-monitoring-reporting.md](telegram-monitoring-reporting.md).


## Article Drafts

`POST /drafts/{post_id}` in the same API writes a Swedish article draft and
a LinkedIn post for a post where Kisslo has given his angle (issue #30).
It makes two Claude calls: one writes, one removes AI-sounding phrasing.
Both get Kisslo's style guide. The draft is saved as a new version and the
post gets status `draft_generated`. The code is in `src/draft_api.py`,
`src/draft_article.py` and `src/draft_store.py`.

```powershell
curl.exe -X POST -H "X-API-Key: <key>" "http://127.0.0.1:8000/drafts/1?dry_run=true"
```

A real call takes 30–60 seconds and costs about 0.05 USD; `?dry_run=true`
costs nothing. With `TELEGRAM_SOURCE=supabase` it needs migration 010
(`post_drafts` and `save_post_draft`). See [docs/draft-api.md](draft-api.md).

When Kisslo presses Publicera, n8n calls `POST /drafts/{post_id}/publish`
with the version he read (issue #81). The endpoint checks that it is the
latest version and has no `[UNVERIFIED]` tags or placeholders, creates the
post in WordPress (a draft by default, `WORDPRESS_POST_STATUS`) and returns
the link and the LinkedIn post with the real link. A second call never
creates a second post. It needs the `WORDPRESS_*` settings in `.env` and,
with `TELEGRAM_SOURCE=supabase`, migration 013. See
[Publishing to WordPress](draft-api.md#publishing-to-wordpress).
