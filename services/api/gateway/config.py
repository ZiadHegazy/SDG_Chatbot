"""Gateway configuration loaded from environment variables."""

from __future__ import annotations

import json
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """Settings for the FastAPI Policy & Guardrail Gateway."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gateway_client_keys: str = "tn-ui-key-change-me:streamlit-ui,tn-eval-key-change-me:eval-client"
    litellm_url: str = "http://litellm:4000"
    litellm_master_key: str = "sk-telconova-litellm-change-me"
    gateway_request_timeout_seconds: float = 120.0
    log_level: str = "INFO"
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    def parse_client_keys(self) -> dict[str, str]:
        """Parse GATEWAY_CLIENT_KEYS into a {api_key: client_id} mapping."""
        raw = self.gateway_client_keys.strip()
        if not raw:
            return {}
        if raw.startswith("{"):
            parsed = json.loads(raw)
            return {str(k): str(v) for k, v in parsed.items()}

        mapping: dict[str, str] = {}
        for pair in raw.split(","):
            pair = pair.strip()
            if not pair:
                continue
            if ":" in pair:
                key, client_id = pair.split(":", 1)
                mapping[key.strip()] = client_id.strip()
            else:
                mapping[pair] = "default-client"
        return mapping


@lru_cache
def get_settings() -> GatewaySettings:
    """Return cached GatewaySettings instance."""
    return GatewaySettings()
