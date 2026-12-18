"""Typed settings loaded from the environment (and `.env` in development)."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_DEV_JWT_SECRET = "dev-only-jwt-secret-change-me-in-production-0123456789"  # noqa: S105 - rejected in production
_DEV_PASS_SECRET = "dev-only-pass-signing-secret-change-me-in-production"  # noqa: S105 - rejected in production


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    env: Literal["development", "test", "production"] = "development"
    port: int = 4003
    log_level: str = "INFO"
    log_json: bool | None = None

    # Database. Unset in development: an embedded PostgreSQL (pgserver) is started instead.
    database_url: str | None = None
    db_pool_size: int = 5
    db_max_overflow: int = 5
    embedded_pg_dir: str = ".pgdata"
    run_migrations_on_startup: bool = True
    seed_on_startup: bool = True

    # Comma-separated list of browser origins allowed for CORS and WebSocket handshakes.
    web_origin: str = "http://localhost:3003"

    # Auth
    jwt_secret: str = _DEV_JWT_SECRET
    access_token_ttl_seconds: int = 900
    refresh_token_ttl_days: int = 14
    refresh_reuse_grace_seconds: int = 20
    cookie_secure: bool | None = None
    ws_ticket_ttl_seconds: int = 30

    # Visitor passes: any high-entropy string; the Ed25519 key is derived from it with HKDF.
    pass_signing_secret: str = _DEV_PASS_SECRET
    attachment_url_ttl_seconds: int = 600

    # AI triage (Claude). Credentials come from ANTHROPIC_API_KEY or an `ant auth login` profile.
    ai_triage_enabled: bool = True
    anthropic_model: str = "claude-opus-5-5"
    ai_timeout_seconds: float = 5.0

    # Duplicate detection embeddings.
    embeddings_provider: Literal["fastembed", "hash"] = "fastembed"
    embeddings_model: str = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
    embeddings_cache_dir: str = ".cache/fastembed"

    # Background work
    jobs_enabled: bool = True
    job_workers: int = Field(default=2, ge=1, le=16)
    job_poll_seconds: float = 2.0
    scheduler_enabled: bool = True
    realtime_enabled: bool = True

    # Rate limits (requests per minute per client IP)
    rate_limit_auth_per_minute: int = 20
    rate_limit_ai_per_minute: int = 40

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def web_origins(self) -> list[str]:
        return [origin.strip().rstrip("/") for origin in self.web_origin.split(",") if origin.strip()]

    @property
    def primary_web_origin(self) -> str:
        origins = self.web_origins
        return origins[0] if origins else "http://localhost:3003"

    @property
    def secure_cookies(self) -> bool:
        return self.cookie_secure if self.cookie_secure is not None else self.is_production

    @property
    def json_logs(self) -> bool:
        return self.log_json if self.log_json is not None else self.is_production

    @model_validator(mode="after")
    def _check_production(self) -> Settings:
        if self.is_production:
            problems = []
            if not self.database_url:
                problems.append("DATABASE_URL is required in production")
            if self.jwt_secret == _DEV_JWT_SECRET or len(self.jwt_secret) < 32:
                problems.append("JWT_SECRET must be set to a random value of 32+ characters")
            if self.pass_signing_secret == _DEV_PASS_SECRET or len(self.pass_signing_secret) < 32:
                problems.append("PASS_SIGNING_SECRET must be set to a random value of 32+ characters")
            if problems:
                raise ValueError("; ".join(problems))
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
