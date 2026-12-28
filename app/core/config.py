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
    REDIS_SOCKET_CONNECT_TIMEOUT_SECONDS: float = 0.1
    REDIS_SOCKET_TIMEOUT_SECONDS: float = 0.15
    REDIS_CIRCUIT_FAILURE_THRESHOLD: int = 5
    REDIS_CIRCUIT_OPEN_SECONDS: float = 5.0

    ARGON2_MAX_CONCURRENCY: int = 1
    ARGON2_MAX_WAITERS: int = 20
    ARGON2_MAX_WAIT_SECONDS: float = 3.0

    SAFE_BROWSING_API_KEY: str = ""
    TRUSTED_PROXY_IPS: str = ""
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    LOG_LEVEL: str = "INFO"
    ENABLE_SERVER_TIMING: bool = False
    METRICS_ENABLED: bool = False
    METRICS_PORT: int = 9100
    HEALTH_DETAILS_TOKEN: str = ""
    REDIRECT_RATE_LIMIT_PER_MIN: int = 300
    UVICORN_WORKERS: int = 4

    # Analytics worker & retention settings.
    WORKER_BATCH_SIZE: int = 2500
    WORKER_CLAIM_MIN_IDLE_MS: int = 60_000
    WORKER_CLAIM_INTERVAL_SECONDS: float = 30.0
    WORKER_CONSUMER_NAME: str = ""
    CLICK_EVENT_RETENTION_DAYS: int = 90
    STREAM_LAG_WARN_THRESHOLD: int = 5000
    STREAM_PENDING_WARN_THRESHOLD: int = 5000

    # Pool sizing invariant (Postgres default max_connections = 100):
    # UVICORN_WORKERS * (DB_POOL_SIZE + DB_MAX_OVERFLOW)
    #   + WORKER_REPLICAS * (WORKER_DB_POOL_SIZE + WORKER_DB_MAX_OVERFLOW) < 100
    # Default (2 worker replicas): 4 * (8 + 8) + 2 * (4 + 4) = 80 < 100 (20 headroom).
    DB_POOL_SIZE: int = 8
    DB_MAX_OVERFLOW: int = 8
    DB_POOL_TIMEOUT_SECONDS: float = 2.0
    WORKER_DB_POOL_SIZE: int = 4
    WORKER_DB_MAX_OVERFLOW: int = 4

    # Redis default maxclients = 10000:
    # Default (2 worker replicas): 4 * 100 + 2 * 20 = 440 << 10000.
    REDIS_MAX_CONNECTIONS: int = 100
    WORKER_REDIS_MAX_CONNECTIONS: int = 20


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings instance."""
    return Settings()
