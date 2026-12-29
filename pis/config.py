"""Typed application settings for the PIS service.

Environment variables (mirrors the APS backend so one ``.env`` configures the
whole stack; Docker Compose supplies them via ``compose.yaml``):

- ``POSTGRES_HOST``, ``POSTGRES_PORT``, ``POSTGRES_USER``,
  ``POSTGRES_PASSWORD``, ``POSTGRES_DB`` — the shared repository database
- ``ERPNEXT_WEBHOOK_URL`` — outbound webhook target in ERPNext. Empty (the
  default) disables emission; snapshots can still be frozen and served.
- ``ERPNEXT_WEBHOOK_TOKEN`` — optional ERPNext API ``key:secret`` pair, sent
  as ``Authorization: token <token>`` so the receiver can authenticate the
  caller (e.g. the ``pis_bridge`` app's ``receive_snapshot`` endpoint).
- ``ERPNEXT_WEBHOOK_TIMEOUT_SECONDS``, ``ERPNEXT_WEBHOOK_MAX_ATTEMPTS``
- ``PIS_API_TOKEN`` — optional shared bearer token for inbound API requests.
  When set, every ``/api/v1/*`` route except ``/api/v1/health`` requires
  ``Authorization: Bearer <token>``. Empty disables inbound auth (dev default).
- ``LOG_LEVEL``
"""

from functools import lru_cache
from typing import Literal, TypedDict

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class DatabaseKwargs(TypedDict):
    host: str
    port: int
    user: str
    password: str
    dbname: str


class Settings(BaseSettings):
    """Single typed source of runtime configuration."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
    )

    # Shared repository PostgreSQL (service ``pis-postgres``)
    postgres_host: str = "pis-postgres"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_user: str = "postgresUser"
    postgres_password: str = "postgresPass"
    postgres_db: str = "postgresDB"

    # Outbound webhooks to ERPNext (idempotent, timestamped payloads).
    erpnext_webhook_url: str = ""
    erpnext_webhook_token: str = ""
    erpnext_webhook_timeout_seconds: float = Field(default=10.0, gt=0)
    erpnext_webhook_max_attempts: int = Field(default=3, ge=1, le=10)

    # Optional inbound API authentication; empty keeps local development open.
    pis_api_token: str = ""

    # APS policy mirror: when false, APS schedules may span non-working time.
    include_calendars: bool = False

    # Operations
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    def database_kwargs(self) -> DatabaseKwargs:
        """Connection parameters for psycopg2."""
        return {
            "host": self.postgres_host,
            "port": self.postgres_port,
            "user": self.postgres_user,
            "password": self.postgres_password,
            "dbname": self.postgres_db,
        }


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance (FastAPI dependency-safe)."""
    return Settings()
