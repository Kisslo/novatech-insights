from __future__ import annotations

import json
import sys
import threading
import types
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

if "multipart" not in sys.modules:
    fake_multipart = types.ModuleType("multipart")
    fake_multipart.__version__ = "0.0.20"
    fake_submodule = types.ModuleType("multipart.multipart")
    fake_submodule.parse_options_header = lambda value: (value, {})
    sys.modules["multipart"] = fake_multipart
    sys.modules["multipart.multipart"] = fake_submodule

if "openai" not in sys.modules:
    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = object
    sys.modules["openai"] = fake_openai


VIDEOF_MINIMAL_DIR = Path(__file__).resolve().parent.parent / "videofy_minimal"
if str(VIDEOF_MINIMAL_DIR) not in sys.path:
    sys.path.insert(0, str(VIDEOF_MINIMAL_DIR))

if "api.pipeline" not in sys.modules:
    fake_pipeline_mod = types.ModuleType("api.pipeline")
    fake_pipeline_mod.PipelineService = object
    sys.modules["api.pipeline"] = fake_pipeline_mod


from api.api import AppState, create_files_router, router  # noqa: E402
from api.config_resolver import ConfigResolver  # noqa: E402
from api.project_store import ProjectStore  # noqa: E402
from api.schemas import Manuscript, ManuscriptMeta, Segment, TextLine  # noqa: E402


class _FakePipeline:
    def __init__(self, store: ProjectStore, resolver: ConfigResolver) -> None:
        self.store = store
        self.config_resolver = resolver

    def generate_manuscript(
        self, project_id: str, script_prompt_override: str | None = None
    ) -> Manuscript:
        article = self.store.load_article(project_id)
        manuscript = Manuscript(
            meta=ManuscriptMeta(
                title=article.title,
                byline=article.byline,
                pubdate=article.pubdate,
                uniqueId="test-unique-id",
                id=1,
                articleUrl=project_id,
                audio={},
            ),
            segments=[
                Segment(
                    id=1,
                    texts=[TextLine(text="Kort sammanfattning på svenska.", line_id=1)],
                    text="Kort sammanfattning på svenska.",
                )
            ],
            media=[],
        )
        self.store.save_json(
            project_id,
            "working/manuscript.json",
            manuscript.model_dump(mode="json", exclude_none=True),
        )
        return manuscript

    def process_manuscript(
        self, project_id: str, manuscript: Manuscript | None = None
    ) -> Manuscript:
        target = manuscript or self.generate_manuscript(project_id)
        payload = target.model_dump(mode="json", exclude_none=True)
        payload["meta"]["processedAt"] = datetime.now(timezone.utc).isoformat()
        self.store.save_json(project_id, "output/processed_manuscript.json", payload)
        return target


def test_from_article_creates_project_and_returns_mp4_path(tmp_path: Path) -> None:
    projects_dir = tmp_path / "projects"
    brands_dir = tmp_path / "brands"
    brands_dir.mkdir(parents=True, exist_ok=True)
    (brands_dir / "novatech.json").write_text(
        json.dumps(
            {
                "brand_name": "Novatech Solutions",
                "people": {
                    "default": {"voice": "voice-123", "model_id": "eleven_turbo_v2_5"}
                },
                "prompts": {"scriptPrompt": "Skriv kort manus på svenska."},
                "player": {"logo": "/api/brand-assets/brand_assets/vs-logo.svg"},
                "exportDefaults": {"voice": True, "music": True, "logo": True},
            }
        ),
        encoding="utf-8",
    )

    received_payloads: list[dict] = []

    class _FakeCmsHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            parsed = json.loads(raw.decode("utf-8"))
            received_payloads.append(parsed)

            proj_id = parsed["projectId"]
            orientation = parsed.get("orientation", "vertical")
            mp4_path = projects_dir / proj_id / "output" / f"render-{orientation}.mp4"
            mp4_path.parent.mkdir(parents=True, exist_ok=True)
            mp4_path.write_bytes(b"fake-mp4-content")

            body = json.dumps(
                {
                    "downloadUrl": f"http://localhost:8001/projects/{proj_id}/files/output/render-{orientation}.mp4"
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeCmsHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        store = ProjectStore(projects_dir)
        resolver = ConfigResolver(brands_dir)
        pipeline = _FakePipeline(store=store, resolver=resolver)

        app = FastAPI()
        state = AppState(
            store=store,
            pipeline=pipeline,  # type: ignore[arg-type]
            app_base_url="http://127.0.0.1:8001",
            cms_base_url=f"http://127.0.0.1:{port}",
        )
        app.state.app_state = state
        app.include_router(router)
        app.include_router(create_files_router(state))

        with TestClient(app) as client:
            resp = client.post(
                "/api/projects/from-article",
                json={
                    "external_id": "42",
                    "title": "Nyhet för småföretag",
                    "article_text": "# Nyhet för småföretag\nViktig text för svenska företag.",
                    "brand_id": "novatech",
                    "aspect": "vertical",
                },
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["project_id"] == "42"
        assert data["status"] == "rendered"
        assert data["output_path"] is not None
        assert Path(data["output_path"]).is_file()
        assert len(received_payloads) == 1
        assert received_payloads[0]["projectId"] == "42"
        assert received_payloads[0]["orientation"] == "vertical"
        assert (
            received_payloads[0]["playerConfig"]["logo"]
            == "/api/brand-assets/brand_assets/vs-logo.svg"
        )
    finally:
        server.shutdown()
        server.server_close()
