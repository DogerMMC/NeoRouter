"""Application configuration for NeoRouter."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

VERSION = "0.1.0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="NEOROUTER_", env_file=".env", extra="ignore")

    env: str = "development"
    data_dir: Path = Field(default_factory=lambda: Path("data"))
    database_url: str | None = None
    encryption_key: str | None = None
    admin_username: str = "admin"
    admin_password: str | None = None
    secure_cookies: bool | None = None
    allow_private_upstreams: bool | None = None
    max_body_bytes: int = 2_000_000
    gateway_timeout_seconds: float = 120.0
    stream_timeout_seconds: float = 300.0
    session_ttl_seconds: int = 3600
    session_max_concurrency: int = 1
    worker_poll_seconds: float = Field(default=1.0, gt=0)
    worker_lease_seconds: int = Field(default=60, gt=0)
    max_route_attempts: int = 4
    default_key_max_concurrency: int = 8
    default_channel_max_concurrency: int = 16
    trust_proxy_headers: bool = False
    build_sha: str = Field(default_factory=lambda: os.environ.get("NEOROUTER_BUILD_SHA", "dev"))
    allowed_origins: list[str] = Field(default_factory=list)

    @field_validator("data_dir", mode="before")
    @classmethod
    def _expand_data_dir(cls, value: object) -> Path:
        return Path(str(value)).expanduser()

    @property
    def is_production(self) -> bool:
        return self.env.lower() == "production"

    @property
    def effective_database_url(self) -> str:
        if self.database_url:
            return self.database_url
        db_path = (self.data_dir / "neorouter.db").resolve()
        return f"sqlite:///{db_path.as_posix()}"

    @property
    def effective_secure_cookies(self) -> bool:
        if self.secure_cookies is not None:
            return self.secure_cookies
        return self.is_production

    @property
    def effective_allow_private_upstreams(self) -> bool:
        if self.allow_private_upstreams is not None:
            return self.allow_private_upstreams
        return False


@lru_cache
def get_settings() -> Settings:
    return Settings()
