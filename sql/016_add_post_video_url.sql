-- Video URL for a post (#66, delivery plan steps 7-8).
-- Videofy renders the clip, Python uploads the MP4 to R2 and saves its URL
-- here. The URL is always saved, whatever the file size.
-- Captions and video review statuses are open questions in #66 and will
-- come in a separate migration.
-- Apply after migrations 001–015.

BEGIN;

ALTER TABLE public.posts
    ADD COLUMN video_url text;

ALTER TABLE public.posts
    ADD CONSTRAINT posts_video_url_valid
        CHECK (
            video_url IS NULL
            OR video_url ~ '^https://[^[:space:]]+$'
        );

-- The backend saves the URL with a normal update of this column only.
-- It already reads posts through its table-level SELECT grant from 008.
DO $permissions$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles WHERE rolname = 'service_role'
    ) THEN
        GRANT UPDATE (video_url) ON public.posts TO service_role;
    ELSE
        RAISE NOTICE
            'service_role does not exist; video_url grant was skipped';
    END IF;
END;
$permissions$;

COMMENT ON COLUMN public.posts.video_url IS
'HTTPS URL of the rendered video in R2 (#66). NULL until a video exists.
Saved by the backend whatever the file size. Telegram sends the file
when it is small enough and otherwise this URL.';

COMMIT;
