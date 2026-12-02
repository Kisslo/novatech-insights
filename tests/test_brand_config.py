from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


def _load_brand_config_module():
    candidates = [
        Path(__file__).resolve().parent.parent
        / "videofy_minimal"
        / "brands"
        / "brand_config.py",
        Path(__file__).resolve().parent / "videofy" / "brand_config.py",
    ]
    module_path = next((p for p in candidates if p.is_file()), None)
    if module_path is None:
        pytest.skip("brand_config.py not found in expected paths")

    spec = importlib.util.spec_from_file_location("brand_config", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["brand_config"] = module
    spec.loader.exec_module(module)
    return module


def _valid_brand_payload(brand_name: str = "Novatech Solutions") -> dict:
    return {
        "brand_name": brand_name,
        "openai": {
            "manuscriptModel": "gpt-4o",
            "mediaModel": "gpt-4o",
        },
        "options": {
            "segmentPauseSeconds": 0.4,
        },
        "exportDefaults": {
            "exportType": "Vertical",
            "logo": True,
            "audio": True,
            "voice": True,
            "music": True,
        },
        "people": {
            "default": {
                "voice": "h9K1sOblwDPp0OVDDPUJ",
                "model_id": "eleven_turbo_v2_5",
                "stability": 0.5,
                "similarity_boost": 0.8,
                "style": 0,
                "use_speaker_boost": True,
            }
        },
        "prompts": {
            "scriptPrompt": "Skriv ett kort videomanus på svenska.",
            "placementPrompt": "Placera medier mot manusraderna.",
            "describeImagesPrompt": "Beskriv bilden kort och sakligt.",
        },
        "player": {
            "logo": "/api/brand-assets/brand_assets/vs-logo.svg",
        },
    }


def test_novatech_brand_config_is_valid() -> None:
    mod = _load_brand_config_module()
    brands_dir = Path(__file__).resolve().parent.parent / "videofy_minimal" / "brands"
    if not (brands_dir / "novatech.json").is_file():
        pytest.skip("videofy_minimal/brands/novatech.json not found")

    cfg = mod.load_and_validate_brand_config(brands_dir, "novatech")
    assert cfg.brand_id == "novatech"
    assert cfg.brand_name == "Novatech Solutions"
    assert cfg.voice_id
    assert cfg.tts_model_id
    assert "svenska" in cfg.script_prompt.lower()
    assert cfg.logo


def test_rejects_missing_brand_config(tmp_path: Path) -> None:
    mod = _load_brand_config_module()
    with pytest.raises(mod.BrandConfigError, match="not found"):
        mod.load_and_validate_brand_config(tmp_path, "novatech")


def test_rejects_missing_voice_or_model(tmp_path: Path) -> None:
    mod = _load_brand_config_module()
    payload = _valid_brand_payload()
    payload["people"]["default"]["voice"] = ""
    (tmp_path / "novatech.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(mod.BrandConfigError, match="people.default.voice"):
        mod.load_and_validate_brand_config(tmp_path, "novatech")


def test_rejects_secret_keys_in_brand_config(tmp_path: Path) -> None:
    mod = _load_brand_config_module()
    payload = _valid_brand_payload()
    payload["openai_api_key"] = "sk-test-should-not-be-here"
    (tmp_path / "novatech.json").write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(mod.BrandConfigError, match="secret keys"):
        mod.load_and_validate_brand_config(tmp_path, "novatech")
