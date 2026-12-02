# Videofy Delivery and Cloudflare R2 Storage

This document describes how approved article drafts in Supabase are converted into short MP4 videos via `videofy_minimal` and uploaded to Cloudflare R2.

## Overview

The video delivery integration connects three parts of the repository:

1. **Delivery & Storage Client (`videofy/delivery.py`, `videofy/videofy_client.py`)**
   * Reads approved posts without a `video_url` from Supabase (`posts` and `post_drafts`).
   * Validates the brand configuration before rendering.
   * Calls `videofy_minimal` to generate a manuscript, voiceover, and rendered MP4.
   * Uploads the resulting MP4 to Cloudflare R2 (or saves it locally if R2 is not configured) and writes the public URL back to `posts.video_url`.

2. **Videofy Minimal Service (`videofy_minimal/`)**
   * FastAPI backend (`api`, port `8001`) and Next.js / Remotion renderer (`cms`, port `3000`).
   * Exposes `POST /api/projects/from-article`, creating a project under `videofy_minimal/projects/<project_id>/` and rendering `output/render-vertical.mp4` or `output/render-horizontal.mp4`.

3. **Brand Configuration (`videofy_minimal/brands/novatech.json`, `videofy_minimal/brands/brand_config.py`)**
   * Defines Novatech Solutions' Swedish AI prompts, ElevenLabs voice/TTS model, OpenAI models, logo, colors, background music, and intro/wipe/outro assets.

## End-to-End Flow

When running `uv run python videofy/delivery.py` (`run_from_env()`):

1. **Fetch eligible posts:** Queries `posts` in Supabase where `status = approved` (overridable via `SUPABASE_STATUS_COLUMN` and `SUPABASE_APPROVED_STATUS`) and `video_url IS NULL` (`SUPABASE_VIDEO_URL_COLUMN`).
2. **Select latest draft:** Queries `post_drafts` (`SUPABASE_DRAFTS_TABLE`) for the matching `post_id`s and picks the row with the highest `version`.
   * If an approved post has no row in `post_drafts`, `MissingDraftError` is raised.
   * If `article_text` is empty, the post is recorded as a failure in `DeliveryReport`.
   * The leading Markdown `#` heading (if present) is extracted as the video `title`, while the full Markdown text is sent as `article_text`.
3. **Validate brand config:** Calls `load_and_validate_brand_config` against `videofy_minimal/brands/<brand_id>.json` (defaulting to `VIDEOFY_BRAND_ID`, e.g. `novatech`).
   * Ensures required fields exist (`brand_name`, `people.default.voice`, `people.default.model_id`, `prompts.scriptPrompt`, `player.logo`).
   * Blocks delivery if any secret keys (`api_key`, `openai_api_key`, `elevenlabs_api_key`, `secret`, `secret_key`, `token`, `access_key`) are embedded in the JSON file.
4. **Render via Videofy:** `HttpVideofyClient.render_article_video()` posts the article to `POST <VIDEOFY_BASE_URL>/api/projects/from-article`.
   * Resolves the output MP4 from `VIDEOFY_PROJECTS_DIR/<project_id>/output/render-<aspect>.mp4`.
   * Translates Linux container paths (`/app/projects/...`) to local host paths when needed, and falls back to downloading `/projects/<project_id>/files/output/render-<aspect>.mp4` over HTTP if the file is not directly accessible on disk.
5. **Upload artifact:**
   * **Cloudflare R2 (`R2VideoArtifactStore`):** Used whenever `R2_ENDPOINT_URL` is configured. Uploads the MP4 with `ContentType: video/mp4` to `<R2_KEY_PREFIX>/post-<post_id>.mp4` in `R2_BUCKET_NAME` and returns `<R2_PUBLIC_BASE_URL>/<object_key>`.
   * **Local fallback (`LocalVideoArtifactStore`):** Used when `R2_ENDPOINT_URL` is unset. Copies the MP4 to `VIDEOFY_LOCAL_OUTPUT_DIR/post-<post_id>.mp4` (default `videofy/generated_videos/`) and returns a `file://` URI.
6. **Persist URL & report errors:** Updates `posts.video_url` in Supabase. If one or more posts fail during a batch run, `BatchDeliveryError` is raised after processing the remaining posts so failures are never silently ignored.

## Environment Configuration

### Root `.env` (Repository Root)

Copy `.env.example` to `.env` and configure the Supabase, Videofy, and Cloudflare R2 variables:

| Variable | Required | Default / Example | Description |
| --- | --- | --- | --- |
| `SUPABASE_URL` | Yes | `https://<project-ref>.supabase.co` | Supabase project base URL (trailing `/rest/v1` is stripped automatically). |
| `SUPABASE_SERVICE_ROLE_KEY` / `SUPABASE_KEY` | Yes | — | Backend secret key with read/write access to `posts` and `post_drafts`. |
| `SUPABASE_POSTS_TABLE` | No | `posts` | Table containing post status and `video_url`. |
| `SUPABASE_DRAFTS_TABLE` | No | `post_drafts` | Table containing versioned article drafts. |
| `SUPABASE_STATUS_COLUMN` | No | `status` | Status column name in `posts`. |
| `SUPABASE_APPROVED_STATUS` | No | `approved` | Status value indicating a post is ready for video generation. |
| `SUPABASE_VIDEO_URL_COLUMN` | No | `video_url` | Column updated with the resulting video URL. |
| `VIDEOFY_BASE_URL` | Yes | `http://127.0.0.1:8001` | Base URL for the `videofy_minimal` FastAPI service. |
| `VIDEOFY_PROJECTS_DIR` | No | `videofy_minimal/projects` | Path to Videofy project output folders. |
| `VIDEOFY_BRAND_ID` | No | `default` (`novatech` in `.env.example`) | Default brand ID used when `posts.brand_id` is empty. |
| `VIDEOFY_ASPECT` | No | `vertical` | Render orientation (`vertical` or `horizontal`). |
| `VIDEOFY_LOCAL_OUTPUT_DIR` | No | `videofy/generated_videos` | Local fallback directory when R2 is not configured. |
| `R2_ENDPOINT_URL` | For R2 | `https://<account-id>.r2.cloudflarestorage.com` | Cloudflare R2 S3 API endpoint. |
| `R2_ACCESS_KEY_ID` | For R2 | — | Cloudflare R2 S3 API access key ID. |
| `R2_SECRET_ACCESS_KEY` | For R2 | — | Cloudflare R2 S3 API secret access key. |
| `R2_BUCKET_NAME` | For R2 | — | Name of the target Cloudflare R2 bucket. |
| `R2_PUBLIC_BASE_URL` | For R2 | `https://<pub-id>.r2.dev` | Public Development URL or custom domain for the bucket. |
| `R2_KEY_PREFIX` | No | `videos` (`novatech-insights-videos/videos` in `.env.example`) | Key prefix prepended to `post-<id>.mp4` inside the bucket. |

### `videofy_minimal/.env`

Credentials used directly by the `videofy_minimal` service belong in `videofy_minimal/.env` (which is ignored by Git):

* `OPENAI_API_KEY`: Used for manuscript generation (`gpt-4o`) and visual placement/image description.
* `ELEVENLABS_API_KEY`: Used for Swedish voiceover synthesis (`eleven_turbo_v2_5`).
* Service URLs and runtime settings (see `videofy_minimal/.env.example`): `APP_BASE_URL`, `CMS_BASE_URL`, `PROJECTS_ROOT`, `CONFIG_ROOT`, `MINIMAL_DATA_API_URL`, `MINIMAL_FILE_BASE_URL`, `MINIMAL_PREWARM_REMOTION_BUNDLE`.

## Brand Configuration (`novatech.json`)

Brand files live in `videofy_minimal/brands/*.json` and are validated by `videofy_minimal/brands/brand_config.py` (as well as automatically by `delivery.py` before rendering).

### Customizing AI Voice, Models, Prompts, and Player Styling

To adjust the voice, AI models, prompts, or visual styling for Novatech Solutions, edit `videofy_minimal/brands/novatech.json`:

* **AI voice and ElevenLabs settings (`people.default`):**
  * `voice`: ElevenLabs voice ID (for example `zyfJspwEDo0sxPeFmtsn`).
  * `model_id`: ElevenLabs TTS model ID (for example `eleven_turbo_v2_5`).
  * Voice tuning parameters: `stability`, `similarity_boost`, `style`, and `use_speaker_boost` control vocal stability, similarity, and expression.
* **OpenAI models (`openai`):**
  * `manuscriptModel` and `mediaModel` (for example `gpt-4o`) select which OpenAI models generate the manuscript and match/describe media.
* **Manuscript and media prompts (`prompts`):**
  * `scriptPrompt`: Controls how the spoken script is generated (written in Swedish, max 3 lines, max 12 words per line, tailored for Swedish small businesses, accounting firms, and non-profit organizations).
  * `placementPrompt` and `describeImagesPrompt`: Control how videos, images, and maps are matched to script lines and described.
* **Player, logo, and export settings (`player`, `exportDefaults`, `options`):**
  * `player.logo` (`/api/brand-assets/brand_assets/vs-logo.svg`), `player.logoStyle`, `player.colors` (`#2563EB`), `player.defaultCameraMovements`, `player.backgroundMusic`, and `intro` / `wipe` / `outro` assets control the Remotion video appearance.
  * `exportDefaults.exportType` and `VIDEOFY_ASPECT` control the default orientation (`vertical` or `horizontal`).

> **Security note:** Never put API keys or secrets (`OPENAI_API_KEY`, `ELEVENLABS_API_KEY`, etc.) inside `videofy_minimal/brands/*.json`. `brand_config.py` explicitly rejects files containing secret keys; keep all API credentials in the git-ignored `videofy_minimal/.env` file.

## Running the Pipeline

1. Start `videofy_minimal` (either via Docker Compose in `videofy_minimal/` or locally on ports `8001` and `3000`; see `videofy_minimal/README.md`).
2. Run the delivery script from the repository root:

```bash
uv run python videofy/delivery.py
```

## Testing and Code Quality

All automated tests run offline using fakes/mocks and require no live Supabase, OpenAI, ElevenLabs, or R2 credentials:

* `tests/conftest.py`: Adds the repository root and `videofy/` to `sys.path`.
* `tests/test_delivery.py`: Tests environment configuration, latest-version draft selection, R2 URL persistence in `posts.video_url`, `MissingDraftError`, `BatchDeliveryError`, and blocking invalid brand configs.
* `tests/test_brand_config.py`: Validates `videofy_minimal/brands/novatech.json` and verifies rejection of missing fields or embedded secret keys.
* `tests/test_from_article_endpoint.py`: Tests `POST /api/projects/from-article` end-to-end against a local mock CMS renderer.

Run linting, formatting, and the test suite from the repository root before committing:

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked python -m pytest
```

## Troubleshooting

* **404 on R2 public URLs:** Verify that **Public Development URL** (or a custom domain) is enabled on the R2 bucket and that `R2_KEY_PREFIX` matches the actual object path in the bucket so `<R2_PUBLIC_BASE_URL>/<R2_KEY_PREFIX>/post-<id>.mp4` resolves to the uploaded object.
* **Re-delivering existing posts:** `delivery.py` only processes rows where `video_url` is `NULL`. If an earlier run saved an outdated URL, update `video_url` directly in Supabase or set it to `NULL` before re-running `videofy/delivery.py`.
* **IDE TypeScript warnings in `videofy_minimal/cms`:** Local editor squiggles on imports like `next/server` or `@videofy/types` occur when Node packages are only installed inside the Docker container; `.github/workflows/ci.yml` only runs Ruff, pytest, and PostgreSQL tests.