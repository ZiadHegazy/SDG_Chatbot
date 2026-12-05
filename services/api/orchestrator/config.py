"""Orchestrator configuration loaded from environment variables."""

from __future__ import annotations

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class OrchestratorSettings(BaseSettings):
    """Settings for the TelcoNova Orchestrator service."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    telconova_database_url: str = "postgresql://telconova:change_me_postgres_password@postgres:5432/telconova"
    gateway_url: str = "http://gateway:8000"
    gateway_api_key: str = "tn-ui-key-change-me"
    gateway_request_timeout_seconds: float = 120.0
    log_level: str = "INFO"


@lru_cache
def get_settings() -> OrchestratorSettings:
    """Return cached OrchestratorSettings instance."""
    return OrchestratorSettings()
