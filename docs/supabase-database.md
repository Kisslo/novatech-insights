# Shared Supabase database

What the shared Supabase database contains and how it got that way.
Most of this happened outside GitHub, in the Supabase SQL Editor, so it
cannot be read from the repo alone.

Last checked: 2026-12-02, with the read-only queries at the end of this
file.

## In short

- Every migration from `001` to `016` in `sql/` is applied.
- Migrations are run by hand in the Supabase SQL Editor. Supabase does not
  keep a migration history table, so the exact date of most migrations is
  not recorded.
- The old n8n drafts table was renamed to `post_drafts_n8n_old` before
  migration 010 created the new `post_drafts`. The rename is not in any
  file in `sql/`.
- `news_articles` and `rss_feeds` are older tables from before `news`.
  No file in `sql/` creates them, and they are kept on purpose.
- `seed_source_registry.sql` and `classify_authority_sources.sql` are not
  migrations, but they have been run in Supabase (latest on 2026-12-01).

## Migrations

All are applied in shared Supabase. "When" is known only where someone
noted it.

| File | What it does | When |
| --- | --- | --- |
| 001_create_news.sql | Table `news` (one row per article, unique `link`) | First, before the others |
| 002_create_topic_storage.sql | `vector` extension, `news.embedding` (384 dims), `news.source_normalized` | Not recorded |
| 003_create_topics_and_links.sql | Tables `topics` and `topic_articles` | Not recorded |
| 004_create_topic_read_views.sql | Views `topic_overview` and `topic_top_articles` | Not recorded |
| 005_save_topic_group.sql | Function `save_topic_group(bigint[])`, used by `src/group_news.py --save` | Not recorded |
| 006_topic_backend_permissions.sql | Backend grants for `service_role`, no access for `anon` | Not recorded |
| 007_require_normalized_sources.sql | `news.source_normalized` becomes NOT NULL (after the backfill below) | Not recorded |
| 008_create_topic_status_and_posts.sql | `topics.status` and table `posts` (one row per topic, unique `topic_id`) | Not recorded |
| 009_create_source_registry.sql | Table `source_registry` (`media` or `authority`) | Not recorded |
| 010_create_post_drafts.sql | New table `post_drafts` (versioned drafts), function `save_post_draft`, more `posts` statuses | After the old table was renamed |
| 011_create_pipeline_runs.sql | Table `pipeline_runs` (monitoring) | Not recorded |
| 012_add_pipeline_run_correlation.sql | `pipeline_runs.correlation_id`, all seven stages allowed | Not recorded |
| 013_create_publish_workflow.sql | `request_publish`, `mark_post_published`, `cancel_publish_request`, status `draft_kept`, publication columns on `posts`, `post_drafts.change_request` | Not recorded |
| 014_keep_and_change_drafts.sql | `keep_draft` (Skippa) and `request_draft_changes` (Ändra) | Not recorded |
| 015_keep_draft_after_change_request.sql | `keep_draft` also works after a failed Ändra | Not recorded |
| 016_add_post_video_url.sql | `posts.video_url`, which only the backend can update | 2026-11-30 |

The order matters. Each file says in its header which migrations it needs
first.

## Tables in shared Supabase

| Table | Purpose | Created by |
| --- | --- | --- |
| news | Collected articles | 001, changed in 002 and 007 |
| topics | Grouped topics, with label, score and status | 003, changed in 008 |
| topic_articles | Which articles belong to which topic | 003 |
| posts | One post per selected topic, with Kisslo's angle, status and publication details | 008, changed in 010, 013 and 016 |
| post_drafts | Every draft version of a post | 010, changed in 013 |
| source_registry | Known sources and their type (`media` or `authority`) | 009 |
| pipeline_runs | One row per pipeline run, with status and metrics | 011, changed in 012 |
| post_drafts_n8n_old | The old n8n drafts table, kept but not used | Renamed by hand before 010 |
| news_articles | Older article table from before `news` | Not in `sql/` |
| rss_feeds | Older feed list from the n8n setup | Not in `sql/` |

The feeds the collector reads today are in `data/sources.csv`, not in
`rss_feeds`.

### The old drafts table

Before migration 010, n8n had created its own `post_drafts` table, with
the columns `article_draft`, `linkedin_draft`, `sources`, `editorial_note`,
`status` and `updated_at`, and two test rows. Migration 010 could not run
while that name was taken, so the table was renamed to
`post_drafts_n8n_old`. Its rows were not copied to the new `post_drafts`.
See `docs/draft-storage-proposal.md` for the background.

Nothing should write to `post_drafts_n8n_old`. Drafts are saved only
through `save_post_draft`.

## Scripts run by hand

These are not migrations, but they have changed the shared database.

| File | What it does | Run |
| --- | --- | --- |
| src/backfill_source_normalization.py | Filled `news.source_normalized` for old rows, needed before 007 | Before 007 |
| sql/seed_source_registry.sql | Adds each source to `source_registry`, keeps existing rows | Latest 2026-12-01 |
| sql/classify_authority_sources.sql | Marks the six authorities as `authority` | Latest 2026-12-01 |

Both SQL files can be run again safely. After a change to
`data/sources.csv`, run the seed first and then the classification.

Result on 2026-12-01: 36 sources, of which 6 are authorities (including
Skatteverket, Konsumentverket and the European Data Protection Board).

## Never run in Supabase

- `sql/setup_supabase_permission_test.sql`: CI setup only.
- `sql/test_*.sql`: tests for a local database or CI.

## How we apply a migration

1. Write the migration as the next number in `sql/`, inside
   `BEGIN; ... COMMIT;`, with a header that says what it needs first.
2. Add a `sql/test_*.sql` file and a step in `.github/workflows/ci.yml`.
   CI runs it in a plain PostgreSQL database and in one with
   Supabase-style default grants.
3. Test locally in Docker.
4. Open a pull request. It needs green CI and one approval.
5. After the merge, the author runs the file in the Supabase SQL Editor
   and tells the team in the chat.
6. Check the result with a read-only query, and update the table above
   with the date.

## How to check what is applied

Read-only. It lists every table and its columns:

```sql
SELECT c.table_name,
       string_agg(c.column_name, ', ' ORDER BY c.ordinal_position) AS columns
FROM information_schema.columns c
JOIN information_schema.tables t
  ON t.table_schema = c.table_schema AND t.table_name = c.table_name
WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'
GROUP BY c.table_name
ORDER BY c.table_name;
```

Read-only. It returns `true` for each migration that is applied. 015 is
not in the list, because it only replaces the body of `keep_draft`.

```sql
SELECT migration, is_run
FROM (VALUES
  ('001', to_regclass('public.news') IS NOT NULL),
  ('002', EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public' AND table_name = 'news'
                    AND column_name = 'embedding')),
  ('003', to_regclass('public.topics') IS NOT NULL
          AND to_regclass('public.topic_articles') IS NOT NULL),
  ('004', to_regclass('public.topic_overview') IS NOT NULL),
  ('005', to_regprocedure('public.save_topic_group(bigint[])') IS NOT NULL),
  ('006', CASE WHEN to_regprocedure('public.save_topic_group(bigint[])') IS NULL
               THEN false
               ELSE NOT has_function_privilege(
                 'anon', 'public.save_topic_group(bigint[])', 'EXECUTE') END),
  ('007', EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public' AND table_name = 'news'
                    AND column_name = 'source_normalized'
                    AND is_nullable = 'NO')),
  ('008', to_regclass('public.posts') IS NOT NULL),
  ('009', to_regclass('public.source_registry') IS NOT NULL),
  ('010', EXISTS (SELECT 1 FROM pg_proc
                  WHERE pronamespace = 'public'::regnamespace
                    AND proname = 'save_post_draft')),
  ('011', to_regclass('public.pipeline_runs') IS NOT NULL),
  ('012', to_regclass('public.pipeline_runs_correlation_started_at_idx')
          IS NOT NULL),
  ('013', EXISTS (SELECT 1 FROM pg_proc
                  WHERE pronamespace = 'public'::regnamespace
                    AND proname = 'request_publish')),
  ('014', EXISTS (SELECT 1 FROM pg_proc
                  WHERE pronamespace = 'public'::regnamespace
                    AND proname = 'request_draft_changes')),
  ('016', EXISTS (SELECT 1 FROM information_schema.columns
                  WHERE table_schema = 'public' AND table_name = 'posts'
                    AND column_name = 'video_url'))
) AS t(migration, is_run);
```

## Open questions

- Should `post_drafts_n8n_old`, `news_articles` and `rss_feeds` be kept,
  archived or dropped? Decide together with Türker before anyone changes
  them.
- A small `schema_migrations` table that records each migration and its
  date would make the "When" column above reliable in the future.
