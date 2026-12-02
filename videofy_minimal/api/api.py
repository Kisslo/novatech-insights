from __future__ import annotations

import logging
import mimetypes
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from .config_resolver import ConfigResolverError
from .pipeline import PipelineService
from .project_store import ProjectStore, ProjectStoreError
from .schemas import (
    ArticleInput,
    FromArticleRequest,
    FromArticleResponse,
    GenerateRequest,
    GenerationManifest,
    GenerationManifestOptions,
    GenerationResponse,
    ProcessRequest,
    UploadResponse,
)

logger = logging.getLogger(__name__)


@dataclass
class AppState:
    store: ProjectStore
    pipeline: PipelineService
    app_base_url: str
    cms_base_url: str = "http://127.0.0.1:3000"


router = APIRouter(prefix="/api")


def get_state(request: Request) -> AppState:
    state: AppState | None = getattr(request.app.state, "app_state", None)
    if state is None:
        raise RuntimeError("Application state not initialized")
    return state


def _save_uploaded_file(
    state: AppState,
    project_id: str,
    file: UploadFile,
    upload_kind: str,
) -> UploadResponse:
    suffix = Path(file.filename or "upload.bin").suffix
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        tmp.write(file.file.read())
        tmp_path = Path(tmp.name)

    try:
        saved = state.store.save_upload(
            project_id, "working/uploads", tmp_path, file.filename or upload_kind
        )
        project_relative_path = state.store.rel_to_project(project_id, saved)
        return UploadResponse(
            path=project_relative_path,
            url=f"{state.app_base_url}/projects/{project_id}/files/{project_relative_path}",
        )
    except ProjectStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        tmp_path.unlink(missing_ok=True)


def _rewrite_urls_for_cms(value, public_bases: list[str], internal_base: str):
    if isinstance(value, str):
        rewritten = value
        for base in public_bases:
            if base:
                rewritten = rewritten.replace(
                    base.rstrip("/"), internal_base.rstrip("/")
                )
        return rewritten
    if isinstance(value, list):
        return [
            _rewrite_urls_for_cms(item, public_bases, internal_base) for item in value
        ]
    if isinstance(value, dict):
        return {
            k: _rewrite_urls_for_cms(v, public_bases, internal_base)
            for k, v in value.items()
        }
    return value


def _sanitize_project_id(raw_id: str) -> str:
    cleaned = "".join(
        ch if (ch.isalnum() or ch in "._-") else "-" for ch in raw_id.strip()
    )
    cleaned = cleaned.strip("._-")
    return cleaned or "article-project"


def _render_mp4_via_cms(
    state: AppState,
    project_id: str,
    aspect: str,
    processed_payload: dict,
    resolved_config,
) -> None:
    export_defaults = resolved_config.export_defaults or {}
    voice_enabled = bool(export_defaults.get("voice", True))
    music_enabled = bool(export_defaults.get("music", True))
    logo_enabled = bool(export_defaults.get("logo", True))

    internal_api_url = os.getenv("INTERNAL_API_URL", "http://api:8001").rstrip("/")
    public_bases = [
        state.app_base_url,
        "http://localhost:8001",
        "http://127.0.0.1:8001",
    ]

    player_config = dict(resolved_config.player or {})
    player_config.setdefault("assetBaseUrl", internal_api_url)
    player_config = _rewrite_urls_for_cms(player_config, public_bases, internal_api_url)
    cms_manuscripts = [
        _rewrite_urls_for_cms(processed_payload, public_bases, internal_api_url)
    ]

    render_payload = {
        "projectId": project_id,
        "orientation": aspect,
        "manuscripts": cms_manuscripts,
        "playerConfig": player_config,
        "voice": voice_enabled,
        "backgroundMusic": music_enabled,
        "disabledLogo": not logo_enabled,
    }

    cms_url = state.cms_base_url.rstrip("/")
    logger.info(
        "[api] Requesting MP4 render via CMS at %s/api/render/local for '%s'",
        cms_url,
        project_id,
    )
    with httpx.Client(timeout=600.0) as client:
        response = client.post(f"{cms_url}/api/render/local", json=render_payload)
        response.raise_for_status()


@router.get("/projects")
def list_projects(state: AppState = Depends(get_state)) -> dict:
    return {"projects": state.store.list_projects()}


@router.get("/projects/{project_id}")
def get_project(project_id: str, state: AppState = Depends(get_state)) -> dict:
    try:
        state.store.ensure_layout(project_id)
        article = state.store.load_article(project_id).model_dump(
            mode="json", exclude_none=True
        )
        manifest = state.store.load_generation_manifest(project_id).model_dump(
            mode="json", exclude_none=True
        )
    except ProjectStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    project_dir = state.store.project_path(project_id)
    has_manuscript = (project_dir / "working/manuscript.json").exists()
    has_processed = (project_dir / "output/processed_manuscript.json").exists()

    return {
        "project_id": project_id,
        "manifest": manifest,
        "article": article,
        "has_manuscript": has_manuscript,
        "has_processed": has_processed,
    }


@router.post("/projects/from-article", response_model=FromArticleResponse)
def create_project_from_article(
    payload: FromArticleRequest,
    state: AppState = Depends(get_state),
) -> FromArticleResponse:
    base_id = payload.external_id or payload.title
    project_id = _sanitize_project_id(base_id)

    try:
        state.store.ensure_layout(project_id)
        now = datetime.now(timezone.utc)
        manifest = GenerationManifest(
            projectId=project_id,
            brandId=payload.brand_id.strip() or "default",
            options=GenerationManifestOptions(orientationDefault=payload.aspect),
            createdAt=now,
            updatedAt=now,
        )
        state.store.save_generation_manifest(manifest)

        article_input = ArticleInput(
            title=payload.title,
            byline="",
            pubdate=now,
            text=payload.article_text,
        )
        state.store.save_json(
            project_id,
            "input/article.json",
            article_input.model_dump(mode="json", exclude_none=True),
        )

        manuscript = state.pipeline.generate_manuscript(project_id)
        processed = state.pipeline.process_manuscript(project_id, manuscript)
        processed_payload = state.store.load_json(
            project_id, "output/processed_manuscript.json"
        )
        resolved_config = state.pipeline.config_resolver.resolve(manifest)

        _render_mp4_via_cms(
            state=state,
            project_id=project_id,
            aspect=payload.aspect,
            processed_payload=processed_payload,
            resolved_config=resolved_config,
        )
    except ProjectStoreError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ConfigResolverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except httpx.HTTPError as exc:
        logger.exception("[api] CMS MP4 render failed for project '%s'", project_id)
        raise HTTPException(
            status_code=502, detail=f"CMS MP4 render failed: {exc}"
        ) from exc
    except Exception as exc:
        logger.exception(
            "[api] /projects/from-article failed for project '%s'", project_id
        )
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    output_filename = (
        "render-horizontal.mp4"
        if payload.aspect == "horizontal"
        else "render-vertical.mp4"
    )
    candidate_mp4 = state.store.project_path(project_id) / "output" / output_filename

    if not candidate_mp4.is_file():
        raise HTTPException(
            status_code=500,
            detail=f"Render completed but MP4 was not found at '{candidate_mp4}'",
        )

    return FromArticleResponse(
        project_id=project_id,
        status="rendered",
        output_path=str(candidate_mp4),
        manuscript_json=manuscript.model_dump(mode="json", exclude_none=True),
        processed_json=processed.model_dump(mode="json", exclude_none=True),
    )


@router.post("/projects/{project_id}/generate", response_model=GenerationResponse)
def generate_project(
    project_id: str,
    payload: GenerateRequest,
    state: AppState = Depends(get_state),
) -> GenerationResponse:
    logger.info("[api] /generate started for project '%s'", project_id)
    try:
        manuscript = state.pipeline.generate_manuscript(
            project_id,
            script_prompt_override=payload.script_prompt,
        )
    except ProjectStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigResolverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info(
        "[api] /generate finished for project '%s' (segments=%d)",
        project_id,
        len(manuscript.segments),
    )
    return GenerationResponse(
        project_id=project_id,
        status="generated",
        manuscript_json=manuscript.model_dump(mode="json", exclude_none=True),
        processed_json=None,
    )


@router.post("/projects/{project_id}/process", response_model=GenerationResponse)
def process_project(
    project_id: str,
    payload: ProcessRequest,
    state: AppState = Depends(get_state),
) -> GenerationResponse:
    try:
        processed = state.pipeline.process_manuscript(project_id, payload.manuscript)
    except ProjectStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ConfigResolverError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return GenerationResponse(
        project_id=project_id,
        status="processed",
        manuscript_json=None,
        processed_json=processed.model_dump(mode="json", exclude_none=True),
    )


@router.post("/projects/{project_id}/upload-image", response_model=UploadResponse)
def upload_image(
    project_id: str,
    file: UploadFile = File(...),
    state: AppState = Depends(get_state),
) -> UploadResponse:
    return _save_uploaded_file(
        state=state, project_id=project_id, file=file, upload_kind="image"
    )


@router.post("/projects/{project_id}/upload-audio", response_model=UploadResponse)
def upload_audio(
    project_id: str,
    file: UploadFile = File(...),
    state: AppState = Depends(get_state),
) -> UploadResponse:
    return _save_uploaded_file(
        state=state, project_id=project_id, file=file, upload_kind="audio"
    )


@router.get("/projects/{project_id}/article")
def get_project_article(project_id: str, state: AppState = Depends(get_state)) -> dict:
    try:
        article = state.store.load_article(project_id)
        return article.model_dump(mode="json", exclude_none=True)
    except ProjectStoreError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _resolve_brand_asset_path(asset_path: str) -> Path:
    cleaned = asset_path.lstrip("/")
    roots = [
        Path("/app/brand_assets").resolve(),
        Path("/app/intro_outro_wipes").resolve(),
        Path("/app/brands").resolve(),
    ]

    for root in roots:
        candidate = (root / cleaned).resolve()
        if candidate == root or root in candidate.parents:
            if candidate.is_file():
                return candidate

        # Hantera fall där sökvägen redan börjar med mappnamnet, t.ex. "brand_assets/vs-logo.svg"
        if cleaned.startswith(f"{root.name}/"):
            trimmed = cleaned[len(root.name) + 1 :]
            alt_candidate = (root / trimmed).resolve()
            if (
                alt_candidate == root or root in alt_candidate.parents
            ) and alt_candidate.is_file():
                return alt_candidate

    raise HTTPException(status_code=404, detail="Brand asset not found")


@router.get("/brand-assets/{asset_path:path}")
def get_brand_asset(asset_path: str):
    file_path = _resolve_brand_asset_path(asset_path)
    media_type, _ = mimetypes.guess_type(str(file_path))
    if file_path.suffix.lower() == ".svg":
        media_type = "image/svg+xml"
    elif file_path.suffix.lower() == ".webm":
        media_type = "video/webm"
    return FileResponse(file_path, media_type=media_type)


def create_files_router(state: AppState) -> APIRouter:
    files_router = APIRouter()

    @files_router.get("/projects/{project_id}/files/{file_path:path}")
    def project_file(project_id: str, file_path: str):
        try:
            path = state.store.resolve_asset_path(project_id, file_path)
            return FileResponse(path)
        except ProjectStoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    return files_router
