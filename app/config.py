from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    database_url: str = "sqlite:///./dellivery_ndr.db"

    llm_mode: str = "mock"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"

    tms_base_url: str = "http://127.0.0.1:8000/mock-tms"
    tms_rate_limit_per_sec: float = 2.0
    tms_max_retries: int = 3
    tms_timeout_seconds: float = 5.0

    ops_api_key: str = "dev-ops-key"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
