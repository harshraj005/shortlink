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

    LOG_LEVEL: str = "INFO"
    REDIRECT_RATE_LIMIT_PER_MIN: int = 300
    UVICORN_WORKERS: int = 4

    # Pool sizing invariant (Postgres default max_connections = 100):
    # UVICORN_WORKERS * (DB_POOL_SIZE + DB_MAX_OVERFLOW)
    #   + (WORKER_DB_POOL_SIZE + WORKER_DB_MAX_OVERFLOW) < 100
    # Default: 4 * (8 + 8) + (4 + 4) = 72 < 100 (28 headroom).
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 8
    WORKER_DB_POOL_SIZE: int = 4
    WORKER_DB_MAX_OVERFLOW: int = 4

    # Redis default maxclients = 10000:
    # Default: 4 * 100 + 20 = 420 << 10000.
    REDIS_MAX_CONNECTIONS: int = 100
    WORKER_REDIS_MAX_CONNECTIONS: int = 20


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
