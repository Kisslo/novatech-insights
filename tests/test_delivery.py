from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from delivery import (
    BatchDeliveryError,
    DeliveryConfig,
    MissingDraftError,
    SupabaseDraftRepository,
    deliver_approved_drafts,
)
from videofy_client import FakeVideoArtifactStore, FakeVideofyClient


def _load_brand_config_module():
    module_path = Path(__file__).resolve().parent.parent / "videofy" / "brand_config.py"
    if not module_path.is_file():
        pytest.skip("brand_config.py not found")

    spec = importlib.util.spec_from_file_location("brand_config", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["brand_config"] = module
    spec.loader.exec_module(module)
    return module


class _FakeQuery:
    def __init__(
        self,
        rows: list[dict[str, Any]],
        table_name: str,
        db: dict[str, list[dict[str, Any]]],
    ) -> None:
        self._rows = rows
        self._table_name = table_name
        self._db = db
        self._eq_filters: list[tuple[str, Any]] = []
        self._is_null_cols: list[str] = []
        self._in_filters: list[tuple[str, set[Any]]] = []
        self._order_by: tuple[str, bool] | None = None
        self._update_payload: dict[str, Any] | None = None

    def select(self, _cols: str) -> _FakeQuery:
        return self

    def eq(self, col: str, val: Any) -> _FakeQuery:
        self._eq_filters.append((col, val))
        return self

    def is_(self, col: str, val: str) -> _FakeQuery:
        if val == "null":
            self._is_null_cols.append(col)
        return self

    def in_(self, col: str, vals: list[Any]) -> _FakeQuery:
        self._in_filters.append((col, set(vals)))
        return self

    def order(self, col: str, desc: bool = False) -> _FakeQuery:
        self._order_by = (col, desc)
        return self

    def update(self, payload: dict[str, Any]) -> _FakeQuery:
        self._update_payload = payload
        return self

    def execute(self) -> Any:
        matched = []
        for row in self._db[self._table_name]:
            if any(row.get(c) != v for c, v in self._eq_filters):
                continue
            if any(row.get(c) is not None for c in self._is_null_cols):
                continue
            if any(row.get(c) not in vals for c, vals in self._in_filters):
                continue
            matched.append(row)

        if self._update_payload is not None:
            for row in matched:
                row.update(self._update_payload)
            return type("Resp", (), {"data": matched})()

        if self._order_by is not None:
            col, desc = self._order_by
            matched = sorted(matched, key=lambda r: r.get(col), reverse=desc)

        return type("Resp", (), {"data": [dict(r) for r in matched]})()


class FakeSupabaseClient:
    def __init__(
        self,
        posts: list[dict[str, Any]],
        post_drafts: list[dict[str, Any]],
    ) -> None:
        self.db = {"posts": posts, "post_drafts": post_drafts}

    def table(self, name: str) -> _FakeQuery:
        return _FakeQuery(self.db[name], name, self.db)


def _make_config(tmp_path: Path, default_brand_id: str = "default") -> DeliveryConfig:
    return DeliveryConfig(
        supabase_url="https://example.supabase.co",
        supabase_key="test-service-role-key",
        videofy_base_url="http://videofy:8001",
        videofy_projects_dir=tmp_path,
        default_brand_id=default_brand_id,
    )


def test_delivery_config_from_env_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co/rest/v1")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "test-key")
    monkeypatch.setenv("VIDEOFY_BASE_URL", "http://127.0.0.1:8001")
    monkeypatch.delenv("VIDEOFY_PROJECTS_DIR", raising=False)
    monkeypatch.delenv("SUPABASE_APPROVED_STATUS", raising=False)

    cfg = DeliveryConfig.from_env()
    expected_dir = Path(__file__).resolve().parent.parent / "videofy" / "projects"
    assert cfg.supabase_url == "https://example.supabase.co"
    assert cfg.videofy_projects_dir == expected_dir
    assert cfg.approved_status == "published"


def test_delivers_latest_published_draft_and_stores_r2_url(tmp_path: Path) -> None:
    supabase = FakeSupabaseClient(
        posts=[
            {"id": 2, "status": "published", "video_url": None},
            {"id": 1, "status": "draft_generated", "video_url": None},
            {
                "id": 3,
                "status": "published",
                "video_url": "https://media.example.r2.dev/videos/post-3.mp4",
            },
        ],
        post_drafts=[
            {
                "id": 1,
                "post_id": 2,
                "version": 1,
                "article_text": "# Gammal rubrik\nGammal version 1.",
                "stance": "agree",
            },
            {
                "id": 6,
                "post_id": 2,
                "version": 2,
                "article_text": "# Så använder ni AI för att effektivisera\nSenaste godkända artikeln.",
                "stance": "agree",
            },
            {
                "id": 2,
                "post_id": 1,
                "version": 1,
                "article_text": "# Ej godkänd\nSka inte skickas.",
                "stance": "agree",
            },
        ],
    )
    repo = SupabaseDraftRepository(supabase, _make_config(tmp_path))  # type: ignore[arg-type]
    videofy = FakeVideofyClient(tmp_path)
    store = FakeVideoArtifactStore()

    report = deliver_approved_drafts(repo, videofy, store)

    assert report.ok
    assert report.processed_urls == {
        "2": "https://media.example.r2.dev/videos/post-2.mp4"
    }
    assert len(videofy.calls) == 1
    assert videofy.calls[0]["post_id"] == "2"
    assert videofy.calls[0]["title"] == "Så använder ni AI för att effektivisera"
    assert "Senaste godkända artikeln." in videofy.calls[0]["article_text"]
    assert (
        supabase.db["posts"][0]["video_url"]
        == "https://media.example.r2.dev/videos/post-2.mp4"
    )


def test_raises_when_published_post_has_no_draft_in_post_drafts(tmp_path: Path) -> None:
    supabase = FakeSupabaseClient(
        posts=[{"id": 99, "status": "published", "video_url": None}],
        post_drafts=[],
    )
    repo = SupabaseDraftRepository(supabase, _make_config(tmp_path))  # type: ignore[arg-type]
    videofy = FakeVideofyClient(tmp_path)
    store = FakeVideoArtifactStore()

    with pytest.raises(MissingDraftError, match="99"):
        deliver_approved_drafts(repo, videofy, store)


def test_surfaces_videofy_and_r2_errors_without_silently_skipping(
    tmp_path: Path,
) -> None:
    supabase = FakeSupabaseClient(
        posts=[
            {"id": 10, "status": "published", "video_url": None},
            {"id": 11, "status": "published", "video_url": None},
            {"id": 12, "status": "published", "video_url": None},
        ],
        post_drafts=[
            {
                "id": 101,
                "post_id": 10,
                "version": 1,
                "article_text": "# OK\nBra text",
                "stance": "agree",
            },
            {
                "id": 102,
                "post_id": 11,
                "version": 1,
                "article_text": "# Render Fail\nText",
                "stance": "agree",
            },
            {
                "id": 103,
                "post_id": 12,
                "version": 1,
                "article_text": "# Upload Fail\nText",
                "stance": "rebut",
            },
        ],
    )
    repo = SupabaseDraftRepository(supabase, _make_config(tmp_path))  # type: ignore[arg-type]
    videofy = FakeVideofyClient(tmp_path, fail_post_ids={"11"})
    store = FakeVideoArtifactStore(fail_post_ids={"12"})

    with pytest.raises(BatchDeliveryError) as exc_info:
        deliver_approved_drafts(repo, videofy, store)

    err = exc_info.value
    assert err.report.processed_urls == {
        "10": "https://media.example.r2.dev/videos/post-10.mp4"
    }
    assert {f.post_id for f in err.report.failures} == {"11", "12"}
    posts_by_id = {p["id"]: p for p in supabase.db["posts"]}
    assert (
        posts_by_id[10]["video_url"]
        == "https://media.example.r2.dev/videos/post-10.mp4"
    )
    assert posts_by_id[11]["video_url"] is None
    assert posts_by_id[12]["video_url"] is None


def test_blocks_delivery_when_brand_config_is_invalid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_brand_config_module()
    brands_dir = tmp_path / "brands"
    brands_dir.mkdir(parents=True, exist_ok=True)
    broken_payload = {
        "brand_name": "Novatech Solutions",
        "people": {"default": {"voice": "", "model_id": "eleven_turbo_v2_5"}},
        "prompts": {"scriptPrompt": "Kort manus"},
        "player": {"logo": "/api/brand-assets/brand_assets/vs-logo.svg"},
    }
    (brands_dir / "novatech.json").write_text(
        json.dumps(broken_payload), encoding="utf-8"
    )

    import delivery as delivery_mod

    monkeypatch.setattr(
        delivery_mod,
        "_validate_brand_before_delivery",
        lambda brand_id: mod.load_and_validate_brand_config(brands_dir, brand_id),
    )

    supabase = FakeSupabaseClient(
        posts=[
            {
                "id": 7,
                "status": "published",
                "video_url": None,
                "brand_id": "novatech",
            }
        ],
        post_drafts=[
            {
                "id": 70,
                "post_id": 7,
                "version": 1,
                "article_text": "# Rubrik\nBrödtext",
                "stance": "agree",
            }
        ],
    )
    repo = SupabaseDraftRepository(
        supabase, _make_config(tmp_path, default_brand_id="novatech")
    )  # type: ignore[arg-type]
    videofy = FakeVideofyClient(tmp_path)
    store = FakeVideoArtifactStore()

    with pytest.raises(BatchDeliveryError) as exc_info:
        deliver_approved_drafts(repo, videofy, store)

    assert len(videofy.calls) == 0
    assert len(exc_info.value.report.failures) == 1
    assert "people.default.voice" in exc_info.value.report.failures[0].error
