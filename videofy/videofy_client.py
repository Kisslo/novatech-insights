from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import httpx


class VideofyError(RuntimeError):
    """Raised when Videofy rejects a request or fails to produce a video."""


class ArtifactUploadError(RuntimeError):
    """Raised when storing or uploading the rendered MP4 artifact fails."""


@dataclass(frozen=True)
class RenderedVideoArtifact:
    project_id: str
    local_mp4_path: Path


@dataclass(frozen=True)
class VideoJobResult:
    video_url: str
    project_id: str | None = None


class VideofyClient(Protocol):
    def render_article_video(
        self,
        *,
        post_id: int | str,
        title: str,
        article_text: str,
        brand_id: str = "default",
    ) -> RenderedVideoArtifact:
        """Submit an approved article/manuscript to Videofy and return the rendered MP4 path."""
        ...


class VideoArtifactStore(Protocol):
    def upload_mp4(self, *, post_id: int | str, local_path: Path) -> str:
        """Persist a rendered MP4 and return a video URL or file path."""
        ...


class HttpVideofyClient:
    """Client for self-hosted videofy_minimal FastAPI service on an internal Docker network."""

    def __init__(
        self,
        base_url: str,
        projects_dir: Path | str,
        *,
        aspect: str = "vertical",
        timeout_seconds: float = 300.0,
    ) -> None:
        if not base_url:
            raise ValueError("VIDEOFY_BASE_URL must be set")

        self._base_url = base_url.rstrip("/")
        self._projects_dir = Path(projects_dir)
        self._aspect = aspect
        self._timeout = timeout_seconds

    def render_article_video(
        self,
        *,
        post_id: int | str,
        title: str,
        article_text: str,
        brand_id: str = "default",
    ) -> RenderedVideoArtifact:
        payload = {
            "external_id": str(post_id),
            "title": title,
            "article_text": article_text,
            "brand_id": brand_id,
            "aspect": self._aspect,
        }

        try:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.post(
                    f"{self._base_url}/api/projects/from-article",
                    json=payload,
                )
                response.raise_for_status()
        except httpx.HTTPError as exc:
            raise VideofyError(
                f"Videofy request failed for post '{post_id}': {exc}"
            ) from exc

        data = response.json()
        project_id = str(data.get("project_id") or data.get("id") or "").strip()
        if not project_id:
            raise VideofyError(
                f"Videofy response for post '{post_id}' missing project_id: {data}"
            )

        output_filename = (
            "render-horizontal.mp4"
            if self._aspect == "horizontal"
            else "render-vertical.mp4"
        )
        raw_output_path = str(data.get("output_path") or "").strip()

        candidate_paths: list[Path] = [
            self._projects_dir / project_id / "output" / output_filename
        ]

        if raw_output_path:
            normalized = raw_output_path.replace("\\", "/")
            if normalized.startswith("/app/projects/"):
                rel_from_projects = normalized[len("/app/projects/") :]
                candidate_paths.append(self._projects_dir / rel_from_projects)
            elif normalized.startswith("/app/projects"):
                rel_from_projects = normalized[len("/app/projects") :].lstrip("/")
                if rel_from_projects:
                    candidate_paths.append(self._projects_dir / rel_from_projects)
            candidate_paths.append(Path(raw_output_path))

        mp4_path = next((p for p in candidate_paths if p.is_file()), None)

        if mp4_path is None:
            download_url = (
                f"{self._base_url}/projects/{project_id}/files/output/{output_filename}"
            )
            target_dir = self._projects_dir / project_id / "output"
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
            except OSError:
                target_dir = (
                    Path(tempfile.gettempdir()) / "videofy_renders" / project_id
                )
                target_dir.mkdir(parents=True, exist_ok=True)

            fallback_path = target_dir / output_filename
            try:
                with httpx.Client(timeout=self._timeout) as client:
                    file_resp = client.get(download_url)
                    file_resp.raise_for_status()
                fallback_path.write_bytes(file_resp.content)
                if fallback_path.is_file():
                    mp4_path = fallback_path
            except httpx.HTTPError:
                mp4_path = None

        if mp4_path is None or not mp4_path.is_file():
            tried = ", ".join(str(p) for p in candidate_paths) or raw_output_path
            raise VideofyError(
                f"Rendered MP4 not found for post '{post_id}' (checked: {tried})"
            )

        return RenderedVideoArtifact(project_id=project_id, local_mp4_path=mp4_path)


class LocalVideoArtifactStore:
    """Temporarily saves rendered MP4 files in a local folder until R2 is connected."""

    def __init__(self, output_dir: Path | str) -> None:
        self._output_dir = Path(output_dir)

    @classmethod
    def from_env(cls) -> LocalVideoArtifactStore:
        default_dir = Path(__file__).resolve().parent / "generated_videos"
        raw_dir = os.getenv("VIDEOFY_LOCAL_OUTPUT_DIR", "").strip()
        return cls(Path(raw_dir) if raw_dir else default_dir)

    def upload_mp4(self, *, post_id: int | str, local_path: Path) -> str:
        if not local_path.is_file():
            raise ArtifactUploadError(f"Rendered MP4 does not exist: '{local_path}'")

        try:
            self._output_dir.mkdir(parents=True, exist_ok=True)
            target_path = self._output_dir / f"post-{post_id}.mp4"
            shutil.copy2(local_path, target_path)
        except Exception as exc:
            raise ArtifactUploadError(
                f"Failed saving local video for post '{post_id}' to '{self._output_dir}': {exc}"
            ) from exc

        return target_path.resolve().as_uri()


class R2VideoArtifactStore:
    """Uploads rendered MP4 files to Cloudflare R2 via S3-compatible boto3 client."""

    def __init__(
        self,
        *,
        endpoint_url: str,
        access_key_id: str,
        secret_access_key: str,
        bucket_name: str,
        public_base_url: str,
        key_prefix: str = "videos",
        s3_client: object | None = None,
    ) -> None:
        self._bucket_name = bucket_name
        self._public_base_url = public_base_url.rstrip("/")
        self._key_prefix = key_prefix.strip("/")

        if s3_client is not None:
            self._s3 = s3_client
        else:
            import boto3

            self._s3 = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key_id,
                aws_secret_access_key=secret_access_key,
                region_name="auto",
            )

    @classmethod
    def from_env(cls) -> R2VideoArtifactStore:
        required = {
            "R2_ENDPOINT_URL": os.getenv("R2_ENDPOINT_URL", "").strip(),
            "R2_ACCESS_KEY_ID": os.getenv("R2_ACCESS_KEY_ID", "").strip(),
            "R2_SECRET_ACCESS_KEY": os.getenv("R2_SECRET_ACCESS_KEY", "").strip(),
            "R2_BUCKET_NAME": os.getenv("R2_BUCKET_NAME", "").strip(),
            "R2_PUBLIC_BASE_URL": os.getenv("R2_PUBLIC_BASE_URL", "").strip(),
        }
        missing = [k for k, v in required.items() if not v]
        if missing:
            raise EnvironmentError(
                f"Missing required R2 environment variables: {', '.join(missing)}"
            )

        return cls(
            endpoint_url=required["R2_ENDPOINT_URL"],
            access_key_id=required["R2_ACCESS_KEY_ID"],
            secret_access_key=required["R2_SECRET_ACCESS_KEY"],
            bucket_name=required["R2_BUCKET_NAME"],
            public_base_url=required["R2_PUBLIC_BASE_URL"],
            key_prefix=os.getenv("R2_KEY_PREFIX", "videos"),
        )

    def upload_mp4(self, *, post_id: int | str, local_path: Path) -> str:
        object_key = (
            f"{self._key_prefix}/post-{post_id}.mp4"
            if self._key_prefix
            else f"post-{post_id}.mp4"
        )
        try:
            self._s3.upload_file(  # type: ignore[attr-defined]
                str(local_path),
                self._bucket_name,
                object_key,
                ExtraArgs={"ContentType": "video/mp4"},
            )
        except Exception as exc:
            raise ArtifactUploadError(
                f"Failed uploading '{local_path}' to R2 bucket '{self._bucket_name}/{object_key}': {exc}"
            ) from exc

        return f"{self._public_base_url}/{object_key}"


class FakeVideofyClient:
    """Test double returning deterministic rendered MP4 artifacts or simulated errors."""

    def __init__(
        self,
        tmp_dir: Path,
        fail_post_ids: set[str] | None = None,
    ) -> None:
        self._tmp_dir = tmp_dir
        self.fail_post_ids = fail_post_ids or set()
        self.calls: list[dict[str, str]] = []

    def render_article_video(
        self,
        *,
        post_id: int | str,
        title: str,
        article_text: str,
        brand_id: str = "default",
    ) -> RenderedVideoArtifact:
        pid = str(post_id)
        self.calls.append(
            {
                "post_id": pid,
                "title": title,
                "article_text": article_text,
                "brand_id": brand_id,
            }
        )
        if pid in self.fail_post_ids:
            raise VideofyError(f"Simulated Videofy failure for post '{pid}'")

        out_dir = self._tmp_dir / f"proj-{pid}" / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        mp4 = out_dir / "render-vertical.mp4"
        mp4.write_bytes(b"fake-mp4-bytes")
        return RenderedVideoArtifact(project_id=f"proj-{pid}", local_mp4_path=mp4)


class FakeVideoArtifactStore:
    """Test double for artifact storage."""

    def __init__(
        self,
        public_base_url: str = "https://media.example.r2.dev/videos",
        fail_post_ids: set[str] | None = None,
    ) -> None:
        self._public_base_url = public_base_url.rstrip("/")
        self.fail_post_ids = fail_post_ids or set()
        self.uploads: list[dict[str, str]] = []

    def upload_mp4(self, *, post_id: int | str, local_path: Path) -> str:
        pid = str(post_id)
        if pid in self.fail_post_ids:
            raise ArtifactUploadError(f"Simulated upload failure for post '{pid}'")
        url = f"{self._public_base_url}/post-{pid}.mp4"
        self.uploads.append({"post_id": pid, "local_path": str(local_path), "url": url})
        return url
