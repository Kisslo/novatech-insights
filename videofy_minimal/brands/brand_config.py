from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BRAND_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
FORBIDDEN_SECRET_KEYS = {
    "api_key",
    "openai_api_key",
    "elevenlabs_api_key",
    "secret",
    "secret_key",
    "token",
    "access_key",
}


class BrandConfigError(ValueError):
    """Raised when a brand configuration file is missing or invalid."""


@dataclass(frozen=True)
class BrandConfig:
    brand_id: str
    brand_name: str
    voice_id: str
    tts_model_id: str
    script_prompt: str
    placement_prompt: str
    describe_images_prompt: str
    logo: str
    default_export_type: str
    raw: dict[str, Any]


def _find_forbidden_secret_keys(obj: Any, path: str = "") -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key)
            current_path = f"{path}.{key_str}" if path else key_str
            if key_str.lower() in FORBIDDEN_SECRET_KEYS and value:
                found.append(current_path)
            found.extend(_find_forbidden_secret_keys(value, current_path))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            found.extend(_find_forbidden_secret_keys(item, f"{path}[{idx}]"))
    return found


def load_and_validate_brand_config(
    brands_dir: Path | str,
    brand_id: str,
) -> BrandConfig:
    cleaned_id = brand_id.strip()
    if not cleaned_id or not BRAND_ID_PATTERN.match(cleaned_id):
        raise BrandConfigError(f"Invalid brand_id '{brand_id}'")

    config_path = Path(brands_dir) / f"{cleaned_id}.json"
    if not config_path.is_file():
        raise BrandConfigError(f"Brand config file not found: '{config_path}'")

    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raw_text = config_path.read_text(encoding="cp1252")

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise BrandConfigError(f"Invalid JSON in '{config_path}': {exc}") from exc

    if not isinstance(data, dict):
        raise BrandConfigError(f"Brand config '{config_path}' must be a JSON object")

    forbidden = _find_forbidden_secret_keys(data)
    if forbidden:
        raise BrandConfigError(
            f"Brand config '{config_path}' must not contain secret keys: {', '.join(forbidden)}"
        )

    brand_name = data.get("brand_name")
    if not isinstance(brand_name, str) or not brand_name.strip():
        raise BrandConfigError(f"Missing or invalid 'brand_name' in '{config_path}'")

    people = data.get("people")
    if not isinstance(people, dict):
        raise BrandConfigError(f"Missing or invalid 'people' in '{config_path}'")

    default_person = people.get("default")
    if not isinstance(default_person, dict):
        raise BrandConfigError(
            f"Missing or invalid 'people.default' in '{config_path}'"
        )

    voice_id = default_person.get("voice")
    if not isinstance(voice_id, str) or not voice_id.strip():
        raise BrandConfigError(
            f"Missing or invalid 'people.default.voice' in '{config_path}'"
        )

    tts_model_id = default_person.get("model_id") or default_person.get("modelId")
    if not isinstance(tts_model_id, str) or not tts_model_id.strip():
        raise BrandConfigError(
            f"Missing or invalid 'people.default.model_id' in '{config_path}'"
        )

    prompts = data.get("prompts")
    if not isinstance(prompts, dict):
        raise BrandConfigError(f"Missing or invalid 'prompts' in '{config_path}'")

    script_prompt = prompts.get("scriptPrompt")
    if not isinstance(script_prompt, str) or not script_prompt.strip():
        raise BrandConfigError(
            f"Missing or invalid 'prompts.scriptPrompt' in '{config_path}'"
        )

    placement_prompt = prompts.get("placementPrompt", "")
    if not isinstance(placement_prompt, str):
        raise BrandConfigError(f"Invalid 'prompts.placementPrompt' in '{config_path}'")

    describe_images_prompt = prompts.get("describeImagesPrompt", "")
    if not isinstance(describe_images_prompt, str):
        raise BrandConfigError(
            f"Invalid 'prompts.describeImagesPrompt' in '{config_path}'"
        )

    player = data.get("player")
    if not isinstance(player, dict):
        raise BrandConfigError(f"Missing or invalid 'player' in '{config_path}'")

    logo = player.get("logo")
    if not isinstance(logo, str) or not logo.strip():
        raise BrandConfigError(f"Missing or invalid 'player.logo' in '{config_path}'")

    export_defaults = data.get("exportDefaults", {})
    default_export_type = (
        str(export_defaults.get("exportType", "Vertical"))
        if isinstance(export_defaults, dict)
        else "Vertical"
    )

    return BrandConfig(
        brand_id=cleaned_id,
        brand_name=brand_name.strip(),
        voice_id=voice_id.strip(),
        tts_model_id=tts_model_id.strip(),
        script_prompt=script_prompt.strip(),
        placement_prompt=placement_prompt.strip(),
        describe_images_prompt=describe_images_prompt.strip(),
        logo=logo.strip(),
        default_export_type=default_export_type,
        raw=data,
    )
