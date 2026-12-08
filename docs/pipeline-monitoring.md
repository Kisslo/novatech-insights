# Pipeline monitoring

Status: 2 December 2026. Owner of the shared monitoring code: @maathis-af.
Changes to `src/pipeline_monitoring.py` and to migrations for
`public.pipeline_runs` are coordinated with the owner.

Monitoring has two halves:

- Instrumentation (#70 to #76) records what happened. Each stage writes a row
  to `public.pipeline_runs` when it starts and updates it when it finishes.
- The check (#77, `src/check_pipeline_health.py`) finds what did not happen:
  runs that never started, runs stuck in `running`, and deliveries that are too
  old. It only reads.

## What is verified and what is not

Verified in the repository:

- The table, constraints and shared helpers described below.
- The check, with simulated history in tests, and the manual marking
  procedure, with a SQL test in CI.

Not verified from the repository (n8n and the shared Supabase are outside it):

- What runs in n8n, its triggers and its time zone. No schedule is configured
  in this repository. Whether n8n starts the stages manually or on a schedule
  is not confirmed. A schedule mentioned for 05:00 UTC may belong to the older
  GitHub Actions run. This is not confirmed.
- Whether n8n creates a `correlation_id` and passes it to each stage.
- Which migrations have been applied in the shared Supabase and when.

## The table `public.pipeline_runs`

Columns: `run_id`, `correlation_id` (nullable, migration 012), `stage`, `mode`,
`status`, `started_at`, `finished_at`, `metrics` (jsonb), `details` (jsonb).

| Field | Allowed values |
|---|---|
| `stage` | collection, upload, grouping, ranking, labeling, draft_generation, telegram |
| `mode` | `read_only`, `write` |
| `status` | running, success, partial, failed, no_data |

- `running` requires `finished_at` to be NULL. Every other status requires it.
- `service_role` may SELECT, INSERT and UPDATE. It may not DELETE.
- There is no column for topic, environment or schedule, and no heartbeat.
- There is no stage for publishing yet. It needs a migration that changes the
  stage CHECK constraint (next free number, check `main`).

Status rules for all stages:

- `success`: all work is done and, where it applies, confirmed saved.
- `partial`: something useful was delivered and something else failed.
- `failed`: the run could not finish, or no delivery was confirmed.
- `no_data`: nothing to process, without technical errors.
- Warnings alone do not change the status.
- A `read_only` run does not prove that anything was saved.

Confirmed delivery for a stage that writes is: the stage, mode `write` and
status `success`. If Supabase cannot confirm the start or finish row, the code
raises `PipelineMonitoringError` instead of pretending it went well.

## Two ids

- `run_id` identifies one execution and is always new.
- `correlation_id` identifies a chain of related runs. An incoming id is
  reused, otherwise a new one is created. `finish_pipeline_run()` never changes
  it. The instrumented Python scripts accept it as `--correlation-id`.

Decided chains:

- The daily chain (collection to telegram) shares one `correlation_id`, created
  by n8n when the chain starts.
- The post chain (after Kisslo chooses Write) has its own `correlation_id`,
  linked to the topic with `topic_id` inside `details`. There is no `topic_id`
  column. A later step in a new n8n execution reuses the `correlation_id` of the
  latest run with the same `topic_id`. The lookup is made in Python, not in n8n.
  n8n writes workflow state to `posts` and `topics`, but never writes monitoring
  rows to `pipeline_runs`.
- There is no index on `details`. Data volumes are small.

## Draft generation (#75)

With `TELEGRAM_SOURCE=supabase`, `POST /drafts/{post_id}` starts a
`draft_generation` run after the post row is read and before status, topic and
input checks. Failures before that read do not create a run. Dry runs use
`read_only`; real calls use `write`. The endpoint returns `run_id`,
`correlation_id` and `monitoring_error`. With the fixture source, monitoring is
inactive and the response is unchanged.

A run is `success` only when a dry-run preview is produced or a real draft save
is confirmed. Everything else is `failed`, including rejected requests;
rejections have `details.outcome = request_rejected` and a `reason_code`.
Warnings and review fallback do not change success.

Metrics record Claude token counts, known usage cost, dry-run estimated cost,
duration, draft word count and unverified-tag count. Details record the action,
run kind, post and topic ids, stance, model, furthest phase, outcome, HTTP
status and rejection reason where applicable, review state and review-guard
result, warning count, saved draft id/version, save outcome and a
`monitoring_error` field (null on the row; a finish failure is returned
separately). They never record article or LinkedIn text, reviewer notes,
Kisslo's angle, prompts or keys.

`review_guard_kept_original` is `true` when the review guard kept the text from
the first call for the article or the LinkedIn post, and `false` when the
reviewed texts were used. It is `null` when the review did not run (the review
call failed or its answer could not be read) and for runs that ended before
generation, such as dry runs and rejected requests. It does not change the run
status.

## Telegram handovers (#76)

`POST /monitoring/telegram` lets n8n report the final outcome of a bounded
handover (topic list, selection, angle prompt, angle saved, draft handoff,
draft messages). Python writes one terminal `telegram` run per report. The
request contract, status rules and errors are in
[telegram-monitoring-reporting.md](telegram-monitoring-reporting.md); the
exported workflows are described in [n8n-workflows.md](n8n-workflows.md).

The endpoint is built, but no n8n node calls it yet, so no `telegram` runs exist
until the Callback workflow is extended. "Accepted" means Telegram accepted the
send, not that Kisslo read it. Waiting for Kisslo is never a failure and is not
reported as a run.

## Time

- Stored and compared times are UTC. Schedules are written as local clock time
  plus an IANA zone name (default `UTC`), never as a fixed offset, so daylight
  saving is handled by the zone.
- New code uses UTC. These files still use the computer's local time through
  `datetime.now().astimezone()`: `publish_store.py`, `draft_store.py`,
  `label_topics.py`, `summarize_topic.py`, `draft_article.py`.

## The check

Run it from the repository root:

```
uv run python src/check_pipeline_health.py          # readable report
uv run python src/check_pipeline_health.py --json   # machine-readable
```

It needs `SUPABASE_URL` and `SUPABASE_KEY` (read access to `pipeline_runs`),
from the environment or `.env`. The environment it assesses is the database
that `SUPABASE_URL` points to. There is no environment column.

Exit codes: `0` when every configured stage was assessed and there are no
findings. `1` when there are findings, or when the assessment could not be made
(unreadable or incomplete history, missing configuration). Stages that are not
configured or are paused do not count as findings.

The command is a plain command line program, so whatever later runs it
(a person, a scheduler, n8n) only needs the exit code or the JSON. How and where
it runs automatically is not decided.

### What it reports

Four kinds of findings, separate from the status of individual runs. Each
carries the stage, the run id if there is one, the evidence (timestamps) and the
threshold that was used.

| Finding | Meaning |
|---|---|
| `missing_run` | A scheduled start is overdue: no run in the expected mode started since the scheduled time plus grace |
| `stuck_run` | A run has been in `running` longer than the stage's limit |
| `stale_delivery` | The latest confirmed delivery is older than the stage's limit, or there is none |
| `assessment_unavailable` | The history could not be read, is incomplete, or covers too short a period |

Per stage the state is `assessed`, `not_configured`, `paused` or `unavailable`.
A stage without configuration is never reported as healthy.

### Rules

- Only the latest due scheduled occurrence is checked per stage. The check shows
  the current state, not an audit: a missed run stops being reported once a later
  scheduled run has started. An older gap is caught by stale delivery.
- Only stages with a configured schedule can have a missing run. Manual and
  event-driven stages are never reported as missing. No stage has a schedule
  today, so a missing run is currently shown only in tests.
- Only runs in the stage's expected mode (default `write`) count as the schedule
  having started. A `read_only` run never hides a missing production run. Any
  status counts as started.
- A `read_only` run never counts as a delivery, but it can be reported as stuck.
- Waiting for Kisslo is not a stuck stage.
- Boundaries: a finding appears only when the limit is exceeded. Exactly on the
  limit is not a finding.
- Daylight saving: a local time that does not exist (spring) uses the offset
  before the change. A time that occurs twice (autumn) uses its first
  occurrence.
- Grace is part of the history window requirement (max delivery age plus grace)
  but is not added to the delivery age check itself.

### History that is read

The check reads runs started inside the history window and every run that is
still `running`, regardless of age. Without the second part a run that got stuck
ten days ago would be invisible. The window is computed from the expectations
(for ranking: 7 days). If the window is too short for a stage, or any page of
history fails, the stage is `unavailable`. A history of more than 20000 rows in
the window is treated as a read failure, never as a complete history.

### Expectations

The expectations live in `src/pipeline_expectations.py`, in code that is
reviewed through pull requests. They are not stored in Supabase. Changing a
threshold or adding a stage is an edit to that file.

Starting values (they cannot be derived from the repository; adjust after real
runs, with the stage owner):

| Stages | Max running | Max delivery age |
|---|---|---|
| Batch: collection, upload, grouping, ranking, labeling | 60 minutes | 7 days |
| API: draft_generation, publishing, telegram | 10 minutes | no requirement |

Only `ranking` is configured. Do not configure `publishing` before the
migration that adds it has been applied in the shared Supabase.

## Marking a stuck run as failed (manual)

The check never changes a status. A stuck run may still be running, or may have
finished without recording its final update. Exceeding the time limit alone is
not a reason to change it.

1. Confirm that the underlying process is gone and that the run did not
   complete (check n8n, the server and the result, for example the topics or
   the WordPress post).
2. Run the statement below in the Supabase SQL editor, with your own run id, reason and
   name.
3. Check that exactly one row was returned. Zero rows means the run is not
   `running` (it may have finished in the meantime), and nothing was changed.

```sql
UPDATE public.pipeline_runs
SET status = 'failed',
    finished_at = now(),
    details = details || jsonb_build_object(
        'manual_failure', jsonb_build_object(
            'reason', 'Process confirmed gone; no completion recorded',
            'marked_at', now(),
            'marked_by', 'test',
            'previous_status', 'running'
        )
    )
WHERE run_id = '20000000-0000-0000-0000-000000000001'::uuid
  AND status = 'running'
RETURNING run_id, stage, status, started_at, finished_at, details;
```

Replace `reason`, `marked_by` and the run id. The `details ||` merge keeps the
existing details. `finish_pipeline_run()` replaces `details` as a whole, so do
not use it for this. The statement is tested in CI by
`sql/test_mark_stale_run_failed.sql`, which must stay identical to this block
except for the values.

## Known limits

- Monitoring can show that the top list was produced, but it cannot confirm that
  the Telegram message reached Kisslo. n8n writes workflow state to `posts` and
  `topics`, but never writes monitoring rows to `pipeline_runs`; delivery
  confirmation requires a report from n8n through Python.
- The check reads only `pipeline_runs`. A post stuck in
  `posts.status = publish_requested` is not read directly. It is caught only if
  a `publishing` run stayed in `running` (needs the publishing stage).
- No schedules are configured in `pipeline_expectations.py`, so missing-run
  detection waits for them.

## Not built yet

- Schedules for any stage, and a place to run the check automatically.
- Alerts. They are added after this check, if time allows.
- The stage `publishing` and instrumentation of publish and revise.
- n8n nodes that call `POST /monitoring/telegram`, and the topic-list workflow
  that sends `GET /telegram/top` (it is not in the exported workflows).
