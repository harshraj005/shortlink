from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ENV: str = "development"
    BASE_URL: str = "http://localhost:8000"
    SECRET_KEY: str = ""
    IP_HASH_SALT: str = ""

    POSTGRES_USER: str = "shortlink"
    POSTGRES_PASSWORD: str = ""
    POSTGRES_DB: str = "shortlink"
    DATABASE_URL: str

    REDIS_URL: str = "redis://localhost:6379/0"

    SAFE_BROWSING_API_KEY: str = ""
    TRUSTED_PROXY_IPS: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
