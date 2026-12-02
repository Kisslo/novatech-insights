from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

VIDEOFY_MINIMAL_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(VIDEOFY_MINIMAL_DIR / ".env", VIDEOFY_MINIMAL_DIR.parent / ".env"),
        env_file_encoding="utf-8",
        populate_by_name=True,
        extra="ignore",
    )

    app_host: str = "0.0.0.0"
    app_port: int = 8001
    app_base_url: str = "http://127.0.0.1:8001"
    cms_base_url: str = "http://127.0.0.1:3000"

    projects_root: Path = Field(default=VIDEOFY_MINIMAL_DIR / "projects")
    config_root: Path = Field(default=VIDEOFY_MINIMAL_DIR / "brands")

    openai_api_key: str = ""
    openai_model: str = "gpt-4o-mini"

    elevenlabs_api_key: str = ""

    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"

    segment_pause_seconds: float = 0.4
    cors_allow_origins: str = "http://127.0.0.1:3000,http://localhost:3000"

    @property
    def projects_root_abs(self) -> Path:
        return self.projects_root.resolve()

    @property
    def config_root_abs(self) -> Path:
        return self.config_root.resolve()

    @property
    def cors_allow_origins_list(self) -> list[str]:
        return [
            origin.strip()
            for origin in self.cors_allow_origins.split(",")
            if origin.strip()
        ]


def get_settings() -> Settings:
    return Settings()
