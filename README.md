# Novatech Insights

A pipeline that finds relevant news, ranks topics, and helps Novatech Solutions
turn the chosen ones into articles for novatech-solutions.se and short
LinkedIn posts. The goal is for Novatech to be found on Google and LinkedIn as
a Swedish voice on AI, automation and regulation for small businesses.

Kisslo (the editor) chooses topics and gives his angle from his phone in
Telegram. The system does the collecting, ranking, drafting and publishing
steps, and every draft needs his approval before it is published.

## How it works

| Step | Who | What | Where in the repo |
|---|---|---|---|
| 1. Collect | System | Fetch news into the `news` table | `src/collect_news.py`, `src/store_news.py` (an n8n RSS flow also fills `news`, see [n8n-workflows.md](docs/n8n-workflows.md)) |
| 2. Group and rank | System | Group articles into topics with embeddings, score the topics | `src/embed_news.py`, `src/group_news.py`, `src/rank_topics_supabase.py`, `config/ranking.json` |
| 3. Label | System | Claude writes a label and a short reason per top topic, in advance | `src/label_topics.py` |
| 4. Select | Kisslo | Telegram shows the top topics with Skriv and Skippa; Skriv asks for his angle | `GET /telegram/top`, n8n |
| 5. Draft | System | Claude writes an article and a LinkedIn post and a review pass cleans them | `POST /drafts/{post_id}` |
| 6. Review | Kisslo | Publicera, Ändra (change request) or Skippa (keep) | `/publish`, `/revise`, `/keep`, n8n |
| 7. Publish | System | Create the WordPress post and return the LinkedIn text with the real link | `src/wordpress_publish.py` |
| 8. Video | System | Short video per approved article with Videofy | Not merged: PR #100 |

Not built: search and pasted text as extra entry points, captions per channel,
and the ML model trained on Kisslo's ratings. Ranking is rule-based today.

## Architecture

- **Supabase (Postgres)** is the meeting place. Python writes news, topics and
  drafts. n8n reads and writes workflow state in `posts` and `topics`. Only
  Python writes monitoring rows in `pipeline_runs`.
- **Python** holds the batch steps (run by hand or on a schedule) and one
  FastAPI app, `src/telegram_api.py`, that n8n calls.
- **n8n** connects Telegram and the API: it sends messages, handles button
  presses and stores workflow state. Two exported flows are documented in
  [docs/n8n-workflows.md](docs/n8n-workflows.md).
- **Claude** writes labels, drafts and reviews. **WordPress** receives the
  published article.

Every endpoint below needs the header `X-API-Key: <TELEGRAM_API_KEY>`.

| Endpoint | Purpose | Documentation |
|---|---|---|
| `GET /telegram/top` | Top topics as ready Telegram messages with buttons | [telegram-api.md](docs/telegram-api.md) |
| `POST /drafts/{post_id}` | Write article and LinkedIn draft after the angle is saved | [draft-api.md](docs/draft-api.md) |
| `POST /drafts/{post_id}/publish` | Publish the version Kisslo read to WordPress | [draft-api.md](docs/draft-api.md) |
| `POST /drafts/{post_id}/revise` | New version from Kisslo's change request | [draft-api.md](docs/draft-api.md) |
| `POST /drafts/{post_id}/keep` | Keep a draft (Skippa) | [draft-api.md](docs/draft-api.md) |
| `POST /monitoring/telegram` | n8n reports the outcome of a Telegram handover (in PR #102) | [telegram-monitoring-reporting.md](docs/telegram-monitoring-reporting.md) |

Status in `posts.status` moves `angle_received`, `draft_generated`,
`publish_requested`, `published`. A change request gives `changes_requested`
and a new draft version. Skippa gives `draft_kept`. Each button carries the
version Kisslo read, and only the latest version can be published, revised or
kept.

## Monitoring

Every pipeline stage can record its runs in `public.pipeline_runs`, with a
`run_id` per execution and a `correlation_id` that links related runs. The
stages are `collection`, `upload`, `grouping`, `ranking`, `labeling`,
`draft_generation` and `telegram`. A read-only check finds missing, stuck and
stale runs:

```bash
uv run python src/check_pipeline_health.py
```

See [docs/pipeline-monitoring.md](docs/pipeline-monitoring.md) for the rules,
what is verified and what is not, and
[docs/telegram-monitoring-reporting.md](docs/telegram-monitoring-reporting.md)
for how n8n reports to it.

## Constraints

- RSS descriptions may be stored.
  Other source article text must not be copied into the system.
- LinkedIn must not be read automatically.
- Topic or genre information must be considered when defining
  the news data structure, based on Kisslo's feedback.
- News collection and topic grouping must account for the four
  to five search phrases and services Kisslo has identified as
  priorities. The specific list needs to be documented and
  must support future expansion.
- The Videofy integration must include Python code that sends
  articles to Videofy and a customer configuration file in JSON
  containing a logo, voice settings, and AI instructions.

## Quick start

Requires Python 3.14 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv sync --locked --dev
cp .env.example .env        # then fill in your own values; never commit .env
uv run python -m pytest     # tests use fake responses, no live services
uv run ruff check src tests
uv run ruff format --check src tests
```

Run the API locally (reachable only from your computer):

```bash
uv run uvicorn telegram_api:app --app-dir src --port 8000
```

`TELEGRAM_SOURCE=fixture` (default) serves test data. `supabase` uses the real
database and needs `SUPABASE_URL` and `SUPABASE_KEY`. Commands for each step
are in [docs/running-the-pipeline.md](docs/running-the-pipeline.md).

## Repository layout

| Path | Contents |
|---|---|
| `src/` | Batch steps, the FastAPI app and the monitoring code |
| `tests/` | pytest tests with fixtures and fake responses |
| `sql/` | Numbered migrations (`001` to `016`) and SQL tests |
| `config/` | Ranking parameters (`ranking.json`) |
| `data/` | The RSS feed list (`sources.csv`) |
| `.github/workflows/` | CI: Ruff, pytest and SQL tests |
| `experiments/` | Evaluation scripts for the grouping work, not part of the pipeline |
| `docs/` | Documentation, listed below |

## Documentation

| Document | Contents |
|---|---|
| [docs/running-the-pipeline.md](docs/running-the-pipeline.md) | How to run each step |
| [docs/code-map.md](docs/code-map.md) | Which file does what, and every setting in `.env` |
| [docs/development.md](docs/development.md) | Checks, CI, setup, dependencies, pull request workflow |
| [docs/pipeline-monitoring.md](docs/pipeline-monitoring.md) | Run history, correlation IDs, the health check |
| [docs/telegram-monitoring-reporting.md](docs/telegram-monitoring-reporting.md) | Contract for n8n reports to Python |
| [docs/n8n-workflows.md](docs/n8n-workflows.md) | The exported n8n flows, what they write, known risks |
| [docs/telegram-api.md](docs/telegram-api.md) | Topic list endpoint, tunnel and n8n settings |
| [docs/draft-api.md](docs/draft-api.md) | Draft, publish, revise and keep endpoints |
| [docs/telegram-selection-storage.md](docs/telegram-selection-storage.md) | Topic and post status storage |
| [docs/supabase-database.md](docs/supabase-database.md) | What the shared database contains and which migrations are applied |
| [docs/topic_ranking.md](docs/topic_ranking.md) | How topic scores are calculated |
| [docs/article-data-contract.md](docs/article-data-contract.md) | News and topic data contract (history, 2026-11-04) |
| [docs/authority-sources.md](docs/authority-sources.md), [docs/source-authority-plan.md](docs/source-authority-plan.md) | Authority sources and the source registry |
| [docs/videofy_research.md](docs/videofy_research.md) | Research on Videofy |
| [docs/draft-storage-proposal.md](docs/draft-storage-proposal.md), [docs/news-articles-migration-plan.md](docs/news-articles-migration-plan.md), [docs/topic-storage-verification.md](docs/topic-storage-verification.md) | Design history. Superseded by `supabase-database.md` |

## Status and known limits (2026-12-08)

- Steps 1 to 7 exist in the repository. Step 8 (Videofy delivery) is in PR #100,
  open.
- Monitoring of draft generation is in PR #101 and of Telegram handovers in PR
  #102, both open. No n8n node calls `POST /monitoring/telegram` yet, so no
  `telegram` runs exist. Publish, revise and keep monitoring (#99) is not
  started and needs migration 017.
- The n8n flows are not in this repository. The workflow that sends the topic
  list is not documented. Known risks in the flows are listed in
  [docs/n8n-workflows.md](docs/n8n-workflows.md).
- Applied migrations are recorded in
  [docs/supabase-database.md](docs/supabase-database.md), last checked
  2026-12-02. Supabase keeps no migration history table.

## Planned deployment

This is a plan, not a verified setup. The Content API is intended to run on the
same server as Videofy, with Docker Compose behind HTTPS. Novatech owns and
pays for the server. It would run the Content API, the daily Python steps
(collect, upload, group, rank and label) and the monitoring check. The secrets
(Anthropic, WordPress, Supabase) are kept by Kisslo, who restarts the server if
it stops.

## Contributing

Short version: one branch per change, a pull request to `main`, a review by
another contributor, tests with fake responses, and documentation updated in
the same pull request. No secrets in commits. The full rules are in
[docs/development.md](docs/development.md).
