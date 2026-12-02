-- Local/CI test only. Never run in shared Supabase.
-- Verifies the manual procedure in docs/pipeline-monitoring.md for marking a
-- stale running pipeline run as failed. Keep the UPDATE statement below
-- identical to the one in the documentation (only the values differ).
\set ON_ERROR_STOP on

BEGIN;

INSERT INTO public.pipeline_runs (
    run_id, stage, mode, status, started_at, finished_at, metrics, details
)
VALUES
    (
        '20000000-0000-0000-0000-000000000001', 'ranking', 'write', 'running',
        now() - interval '3 hours', NULL,
        '{"topics": 5}'::jsonb, '{"note": "kept"}'::jsonb
    ),
    (
        '20000000-0000-0000-0000-000000000002', 'ranking', 'write', 'success',
        now() - interval '3 hours', now() - interval '2 hours',
        '{}'::jsonb, '{}'::jsonb
    );

-- The procedure, applied to the running row.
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

-- The same statement on the finished row must change nothing.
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
WHERE run_id = '20000000-0000-0000-0000-000000000002'::uuid
  AND status = 'running'
RETURNING run_id;

DO $test$
DECLARE
    marked public.pipeline_runs%ROWTYPE;
    untouched public.pipeline_runs%ROWTYPE;
BEGIN
    SELECT * INTO marked FROM public.pipeline_runs
    WHERE run_id = '20000000-0000-0000-0000-000000000001'::uuid;
    SELECT * INTO untouched FROM public.pipeline_runs
    WHERE run_id = '20000000-0000-0000-0000-000000000002'::uuid;

    IF marked.status <> 'failed' OR marked.finished_at IS NULL THEN
        RAISE EXCEPTION 'FAIL: running row was not marked failed';
    END IF;
    IF marked.details->>'note' <> 'kept' THEN
        RAISE EXCEPTION 'FAIL: existing details were not preserved';
    END IF;
    IF marked.details->'manual_failure'->>'reason' IS NULL
       OR marked.details->'manual_failure'->>'previous_status' <> 'running'
       OR marked.details->'manual_failure'->>'marked_by' IS NULL
       OR marked.details->'manual_failure'->>'marked_at' IS NULL THEN
        RAISE EXCEPTION 'FAIL: manual_failure details are incomplete';
    END IF;
    IF marked.metrics <> '{"topics": 5}'::jsonb THEN
        RAISE EXCEPTION 'FAIL: metrics were changed';
    END IF;
    IF untouched.status <> 'success' OR untouched.details <> '{}'::jsonb THEN
        RAISE EXCEPTION 'FAIL: a finished run was changed by the procedure';
    END IF;
END;
$test$;

ROLLBACK;
