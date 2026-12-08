# Code map

Which file does what, and which settings the code reads. Commands for each
step are in [running-the-pipeline.md](running-the-pipeline.md). Files marked
with a PR number exist only on that pull request until it is merged.

## Source files in `src/`

### Collecting and storing news

| File | Purpose |
|---|---|
| `collect_news.py` | Fetches RSS feeds from `data/sources.csv` into `data/news.csv` and records the run |
| `store_news.py` | Validates collected articles and uploads them to Supabase with `--upload` |
| `source_normalization.py` | One shared function that normalizes source names for storage and grouping |
| `backfill_source_normalization.py` | Checks or repairs normalized source names in existing rows |
| `group_topics.py` | Keyword classification of articles into categories (older, rule-based) |

### Grouping, ranking and labeling

| File | Purpose |
|---|---|
| `embed_news.py` | Multilingual embeddings used to find similar articles |
| `group_news.py` | Groups recent news into topics and saves them |
| `rank_topics.py` | The shared score calculation (breadth, velocity, source weight) |
| `rank_topics_supabase.py` | Reads topics through Supabase REST, ranks them and optionally updates them |
| `ranking_config.py` | Loads and validates `config/ranking.json` and `data/sources.csv` |
| `summarize_topic.py` | Swedish summary for one topic from selected articles |
| `label_topics.py` | Claude writes a label and a reason per top topic and saves the top-N list |
| `content_tools.py` | Shared helpers: article fetching with robots.txt check, Claude calls, cost estimate, link check |

### API for n8n

| File | Purpose |
|---|---|
| `telegram_api.py` | The FastAPI app. `GET /telegram/top` and the router that includes the endpoints below |
| `telegram_format.py` | Turns one labelled topic into a Telegram message with two buttons |
| `draft_api.py`, `draft_article.py`, `draft_store.py` | `POST /drafts/{post_id}`: write, review and store a draft version |
| `publish_api.py`, `publish_store.py`, `wordpress_publish.py` | `POST /drafts/{post_id}/publish`: create the WordPress post once |
| `revise_api.py`, `revise_store.py` | `POST /drafts/{post_id}/revise` and `/keep`: change request and Skippa |
| `telegram_reporting_api.py` | `POST /monitoring/telegram`: n8n reports a handover outcome (PR #102) |

### Monitoring

| File | Purpose |
|---|---|
| `pipeline_monitoring.py` | Start and finish helpers for `public.pipeline_runs` |
| `api_monitoring.py` | Recording of API calls as runs, with correlation IDs (PR #101) |
| `pipeline_expectations.py` | What each stage should produce and how often |
| `pipeline_health.py` | Finds missing, stuck and stale runs |
| `check_pipeline_health.py` | Command line entry for the health check |

Details: [pipeline-monitoring.md](pipeline-monitoring.md).

## Other folders

| Path | Contents |
|---|---|
| `config/ranking.json` | Ranking parameters, validated by `ranking_config.py` |
| `data/sources.csv` | The RSS feed list: name, feed URL, language |
| `sql/` | Migrations `001` to `016`, plus `test_*.sql` files that CI runs against a local database. See [supabase-database.md](supabase-database.md) |
| `tests/` | pytest tests, one file per module, fixtures in `tests/fixtures/` |
| `experiments/` | Scripts used to evaluate the grouping. Not part of the pipeline |
| `.github/workflows/ci.yml` | Ruff, pytest and the SQL tests. See [development.md](development.md) |

## Settings

Copy `.env.example` to `.env`. Never commit `.env`.

| Variable | Used by | Meaning |
|---|---|---|
| `SUPABASE_URL`, `SUPABASE_KEY` | All steps that use the database | Project base URL (without `/rest/v1`) and a backend secret key |
| `ANTHROPIC_API_KEY` | Labels, summaries, drafts | Claude API key |
| `CONTENT_WRITER_MODEL`, `CONTENT_WRITER_EFFORT` | Labels, drafts | Claude model and effort for writing |
| `CONTENT_REVIEWER_MODEL` | Nothing in `src/` | Listed in `.env.example` but not read by any code at the time of writing |
| `TOPICS_OVERVIEW_VIEW`, `TOPICS_ARTICLES_VIEW`, `TOPICS_TABLE` | `label_topics.py` | Names of the views read and the table written |
| `TELEGRAM_API_KEY` | The API | Key that n8n sends in `X-API-Key`, at least 32 characters |
| `TELEGRAM_SOURCE` | The API | `fixture` (test data, default) or `supabase` |
| `WORDPRESS_URL`, `WORDPRESS_USER`, `WORDPRESS_APP_PASSWORD` | Publishing | Site and an application password for a dedicated user |
| `WORDPRESS_POST_STATUS`, `WORDPRESS_CATEGORY_ID` | Publishing | `draft` (default) or `publish`; optional category |
