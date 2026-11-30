-- LOCAL/CI ONLY. All test data is rolled back.
BEGIN;

DO $tests$
DECLARE
    test_topic_id bigint;
    test_post_id bigint;
    blocked boolean;
    bad_url text;
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'posts'
          AND column_name = 'video_url'
          AND data_type = 'text'
          AND is_nullable = 'YES'
    ) THEN
        RAISE EXCEPTION 'FAIL: posts.video_url is missing or has the wrong type';
    END IF;

    INSERT INTO public.topics DEFAULT VALUES RETURNING id INTO test_topic_id;
    INSERT INTO public.posts (topic_id, status, kisslo_angle, telegram_chat_id)
    VALUES (test_topic_id, 'angle_received', 'Video angle', -100123456789)
    RETURNING id INTO test_post_id;

    -- A new post has no video yet.
    IF (SELECT video_url FROM public.posts WHERE id = test_post_id) IS NOT NULL THEN
        RAISE EXCEPTION 'FAIL: video_url is not NULL by default';
    END IF;

    -- An HTTPS URL is accepted.
    UPDATE public.posts
    SET video_url = 'https://pub-123.r2.dev/0b6f0c1e-4d2a-4b8e-9f3a-1c2d3e4f5a6b.mp4'
    WHERE id = test_post_id;

    -- Invalid URLs are rejected.
    FOREACH bad_url IN ARRAY ARRAY[
        'http://pub-123.r2.dev/video.mp4',
        '',
        '   ',
        'https://pub-123.r2.dev/with space.mp4',
        'not a url'
    ] LOOP
        blocked := false;
        BEGIN
            UPDATE public.posts SET video_url = bad_url WHERE id = test_post_id;
        EXCEPTION WHEN check_violation THEN
            blocked := true;
        END;
        IF NOT blocked THEN
            RAISE EXCEPTION 'FAIL: invalid video_url accepted: %', bad_url;
        END IF;
    END LOOP;

    -- The URL can be removed again.
    UPDATE public.posts SET video_url = NULL WHERE id = test_post_id;

    RAISE NOTICE 'PASS: video_url column, default and URL validation';
END;
$tests$;

DO $permissions_test$
DECLARE
    role_name text;
BEGIN
    IF NOT has_column_privilege(
        'service_role', 'public.posts', 'video_url', 'SELECT'
    ) OR NOT has_column_privilege(
        'service_role', 'public.posts', 'video_url', 'UPDATE'
    ) THEN
        RAISE EXCEPTION 'FAIL: backend cannot read and update video_url';
    END IF;

    -- The grant covers video_url only, not the publishing columns from 013.
    IF has_column_privilege(
        'service_role', 'public.posts', 'published_url', 'UPDATE'
    ) OR has_column_privilege(
        'service_role', 'public.posts', 'wordpress_post_id', 'UPDATE'
    ) THEN
        RAISE EXCEPTION 'FAIL: backend can write publishing columns directly';
    END IF;

    FOR role_name IN
        SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')
    LOOP
        IF has_column_privilege(role_name, 'public.posts', 'video_url', 'SELECT')
           OR has_column_privilege(role_name, 'public.posts', 'video_url', 'UPDATE')
        THEN
            RAISE EXCEPTION 'FAIL: % can access video_url', role_name;
        END IF;
    END LOOP;

    RAISE NOTICE 'PASS: video_url permissions';
END;
$permissions_test$;

-- Save a URL as the real backend role.
CREATE TEMP TABLE video_backend_context (post_id bigint NOT NULL)
ON COMMIT DROP;

DO $fixture$
DECLARE
    new_topic_id bigint;
    new_post_id bigint;
BEGIN
    INSERT INTO public.topics DEFAULT VALUES RETURNING id INTO new_topic_id;
    INSERT INTO public.posts (topic_id, status, kisslo_angle, telegram_chat_id)
    VALUES (new_topic_id, 'angle_received', 'Backend video', -100123456790)
    RETURNING id INTO new_post_id;
    INSERT INTO pg_temp.video_backend_context VALUES (new_post_id);
END;
$fixture$;

GRANT SELECT ON pg_temp.video_backend_context TO service_role;

SET LOCAL ROLE service_role;

DO $backend_test$
DECLARE
    test_post_id bigint;
BEGIN
    SELECT post_id INTO STRICT test_post_id FROM pg_temp.video_backend_context;

    UPDATE public.posts
    SET video_url = 'https://pub-123.r2.dev/backend.mp4'
    WHERE id = test_post_id;

    IF NOT EXISTS (
        SELECT 1 FROM public.posts
        WHERE id = test_post_id
          AND video_url = 'https://pub-123.r2.dev/backend.mp4'
    ) THEN
        RAISE EXCEPTION 'FAIL: backend cannot verify saved video_url';
    END IF;

    RAISE NOTICE 'PASS: service_role saved and read video_url';
END;
$backend_test$;

RESET ROLE;

ROLLBACK;
