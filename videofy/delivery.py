from __future__ import annotations

import importlib.util
import logging
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from supabase import Client

try:
    from videofy.videofy_client import (
        ArtifactUploadError,
        HttpVideofyClient,
        R2VideoArtifactStore,
        VideoArtifactStore,
        VideofyClient,
        VideofyError,
    )
except ModuleNotFoundError:
    from videofy_client import (
        ArtifactUploadError,
        HttpVideofyClient,
        R2VideoArtifactStore,
        VideoArtifactStore,
        VideofyClient,
        VideofyError,
    )


def _load_project_dotenv() -> None:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=env_path, override=False)
    except ModuleNotFoundError:
        for raw_line in env_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key:
                os.environ.setdefault(key, value)


logger = logging.getLogger(__name__)


def _resolve_brands_dir() -> Path:
    raw_dir = os.getenv("VIDEOFY_BRANDS_DIR", "").strip()
    if raw_dir:
        return Path(raw_dir)
    return Path(__file__).resolve().parent / "brands"


def _validate_brand_before_delivery(brand_id: str) -> None:
    brands_dir = _resolve_brands_dir()
    brand_config_candidates = [
        Path(__file__).resolve().parent / "brand_config.py",
        brands_dir / "brand_config.py",
    ]
    brand_config_path = next((p for p in brand_config_candidates if p.is_file()), None)
    if brand_config_path is None:
        return

    module = sys.modules.get("brand_config")
    if module is None:
        spec = importlib.util.spec_from_file_location("brand_config", brand_config_path)
        if spec is None or spec.loader is None:
            return
        module = importlib.util.module_from_spec(spec)
        sys.modules["brand_config"] = module
        spec.loader.exec_module(module)

    validator = getattr(module, "load_and_validate_brand_config", None)
    if callable(validator) and brands_dir.is_dir():
        validator(brands_dir, brand_id)


@dataclass(frozen=True)
class ApprovedArticleDraft:
    post_id: int
    draft_id: int
    version: int
    title: str
    article_text: str
    brand_id: str = "default"
    stance: str | None = None


@dataclass(frozen=True)
class DeliveryConfig:
    supabase_url: str
    supabase_key: str
    videofy_base_url: str
    videofy_projects_dir: Path
    default_brand_id: str = "default"
    videofy_aspect: str = "vertical"
    posts_table: str = "posts"
    drafts_table: str = "post_drafts"
    status_column: str = "status"
    approved_status: str = "published"
    video_url_column: str = "video_url"

    @classmethod
    def from_env(cls) -> DeliveryConfig:
        supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
        if supabase_url.endswith("/rest/v1"):
            supabase_url = supabase_url[: -len("/rest/v1")]

        supabase_key = (
            os.getenv("SUPABASE_SERVICE_ROLE_KEY", "").strip()
            or os.getenv("SUPABASE_KEY", "").strip()
        )
        videofy_base_url = os.getenv("VIDEOFY_BASE_URL", "").strip()

        missing = []
        if not supabase_url:
            missing.append("SUPABASE_URL")
        if not supabase_key:
            missing.append("SUPABASE_SERVICE_ROLE_KEY (or SUPABASE_KEY)")
        if not videofy_base_url:
            missing.append("VIDEOFY_BASE_URL")
        if missing:
            raise EnvironmentError(
                f"Missing required environment variables: {', '.join(missing)}"
            )

        default_projects_dir = Path(__file__).resolve().parent / "projects"
        raw_projects_dir = os.getenv("VIDEOFY_PROJECTS_DIR", "").strip()
        projects_dir = (
            Path(raw_projects_dir) if raw_projects_dir else default_projects_dir
        )

        return cls(
            supabase_url=supabase_url,
            supabase_key=supabase_key,
            videofy_base_url=videofy_base_url,
            videofy_projects_dir=projects_dir,
            default_brand_id=os.getenv("VIDEOFY_BRAND_ID", "default").strip()
            or "default",
            videofy_aspect=os.getenv("VIDEOFY_ASPECT", "vertical").strip()
            or "vertical",
            posts_table=os.getenv("SUPABASE_POSTS_TABLE", "posts"),
            drafts_table=os.getenv("SUPABASE_DRAFTS_TABLE", "post_drafts"),
            status_column=os.getenv("SUPABASE_STATUS_COLUMN", "status"),
            approved_status=os.getenv("SUPABASE_APPROVED_STATUS", "published"),
            video_url_column=os.getenv("SUPABASE_VIDEO_URL_COLUMN", "video_url"),
        )


class DraftDeliveryRepository(Protocol):
    def fetch_approved_drafts_without_video(self) -> list[ApprovedArticleDraft]: ...

    def save_video_url(self, post_id: int, video_url: str) -> None: ...


class MissingDraftError(RuntimeError):
    """Raised when an approved post has no corresponding row in post_drafts."""


def extract_title_and_body(article_text: str, fallback_title: str) -> tuple[str, str]:
    """Extract leading Markdown '# Title' if present; keep full text intact for Videofy."""
    cleaned = article_text.strip()
    lines = cleaned.splitlines()
    if lines and lines[0].lstrip().startswith("#"):
        heading = lines[0].lstrip("#").strip()
        if heading:
            return heading, cleaned
    return fallback_title, cleaned


class SupabaseDraftRepository:
    def __init__(self, client: Client, config: DeliveryConfig) -> None:
        self._client = client
        self._config = config

    def fetch_approved_drafts_without_video(self) -> list[ApprovedArticleDraft]:
        posts_resp = (
            self._client.table(self._config.posts_table)
            .select("*")
            .eq(self._config.status_column, self._config.approved_status)
            .is_(self._config.video_url_column, "null")
            .execute()
        )
        posts = list(posts_resp.data or [])
        if not posts:
            return []

        post_ids = [int(p["id"]) for p in posts if p.get("id") is not None]
        if not post_ids:
            return []

        drafts_resp = (
            self._client.table(self._config.drafts_table)
            .select("id, post_id, version, article_text, stance")
            .in_("post_id", post_ids)
            .order("version", desc=True)
            .execute()
        )
        drafts_rows = list(drafts_resp.data or [])

        latest_by_post: dict[int, dict[str, Any]] = {}
        for row in drafts_rows:
            pid = int(row["post_id"])
            if pid not in latest_by_post or int(row["version"]) > int(
                latest_by_post[pid]["version"]
            ):
                latest_by_post[pid] = row

        result: list[ApprovedArticleDraft] = []
        for post in posts:
            pid = int(post["id"])
            draft = latest_by_post.get(pid)
            if draft is None:
                raise MissingDraftError(
                    f"Approved post '{pid}' has no matching draft in '{self._config.drafts_table}'"
                )

            raw_article = str(draft.get("article_text") or "").strip()
            title, body = extract_title_and_body(
                raw_article, fallback_title=f"Post {pid}"
            )
            brand_id = str(
                post.get("brand_id") or self._config.default_brand_id
            ).strip()

            result.append(
                ApprovedArticleDraft(
                    post_id=pid,
                    draft_id=int(draft["id"]),
                    version=int(draft["version"]),
                    title=title,
                    article_text=body,
                    brand_id=brand_id,
                    stance=str(draft["stance"])
                    if draft.get("stance") is not None
                    else None,
                )
            )

        return result

    def save_video_url(self, post_id: int, video_url: str) -> None:
        (
            self._client.table(self._config.posts_table)
            .update({self._config.video_url_column: video_url})
            .eq("id", post_id)
            .execute()
        )


@dataclass(frozen=True)
class PostFailure:
    post_id: str
    error: str


@dataclass
class DeliveryReport:
    processed_urls: dict[str, str] = field(default_factory=dict)
    failures: list[PostFailure] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return len(self.failures) == 0


class BatchDeliveryError(RuntimeError):
    """Raised when one or more posts fail delivery so errors are never silently dropped."""

    def __init__(self, report: DeliveryReport) -> None:
        self.report = report
        details = "; ".join(f"{f.post_id}: {f.error}" for f in report.failures)
        super().__init__(
            f"Completed with {len(report.failures)} failure(s) and "
            f"{len(report.processed_urls)} success(es): {details}"
        )


def deliver_approved_drafts(
    repo: DraftDeliveryRepository,
    videofy: VideofyClient,
    artifact_store: VideoArtifactStore,
    *,
    raise_on_error: bool = True,
) -> DeliveryReport:
    report = DeliveryReport()
    drafts = repo.fetch_approved_drafts_without_video()

    for draft in drafts:
        pid_str = str(draft.post_id)

        if not draft.article_text.strip():
            err_msg = f"Approved post '{pid_str}' (draft v{draft.version}) has empty 'article_text'"
            logger.error(err_msg)
            report.failures.append(PostFailure(post_id=pid_str, error=err_msg))
            continue

        try:
            _validate_brand_before_delivery(draft.brand_id)
            rendered = videofy.render_article_video(
                post_id=draft.post_id,
                title=draft.title,
                article_text=draft.article_text,
                brand_id=draft.brand_id,
            )
            video_url = artifact_store.upload_mp4(
                post_id=draft.post_id,
                local_path=rendered.local_mp4_path,
            )
            repo.save_video_url(post_id=draft.post_id, video_url=video_url)
            report.processed_urls[pid_str] = video_url
            logger.info(
                "Delivered post '%s' (draft id=%s v%s) -> %s",
                pid_str,
                draft.draft_id,
                draft.version,
                video_url,
            )
        except (VideofyError, ArtifactUploadError, Exception) as exc:
            err_msg = str(exc)
            logger.error(
                "Failed delivering post '%s' to Videofy/R2: %s", pid_str, err_msg
            )
            report.failures.append(PostFailure(post_id=pid_str, error=err_msg))

    if report.failures and raise_on_error:
        raise BatchDeliveryError(report)

    return report


def run_from_env() -> DeliveryReport:
    from supabase import create_client

    try:
        from videofy.videofy_client import LocalVideoArtifactStore
    except ModuleNotFoundError:
        from videofy_client import LocalVideoArtifactStore

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s - %(message)s",
    )
    _load_project_dotenv()
    config = DeliveryConfig.from_env()
    supabase_client = create_client(config.supabase_url, config.supabase_key)
    repo = SupabaseDraftRepository(supabase_client, config)
    videofy = HttpVideofyClient(
        base_url=config.videofy_base_url,
        projects_dir=config.videofy_projects_dir,
        aspect=config.videofy_aspect,
    )
    artifact_store: VideoArtifactStore = (
        R2VideoArtifactStore.from_env()
        if os.getenv("R2_ENDPOINT_URL", "").strip()
        else LocalVideoArtifactStore.from_env()
    )
    return deliver_approved_drafts(
        repo=repo,
        videofy=videofy,
        artifact_store=artifact_store,
        raise_on_error=True,
    )


if __name__ == "__main__":
    run_from_env()
