"""Gateway configuration loaded from environment variables."""

from __future__ import annotations

import json
from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class GatewaySettings(BaseSettings):
    """Settings for the FastAPI Policy & Guardrail Gateway."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    gateway_client_keys: str = "tn-ui-client-key:streamlit-ui,tn-eval-client-key:eval-client"
    litellm_url: str = "http://litellm:4000"
    litellm_master_key: str = "sk-telconova-litellm-master"
    gateway_request_timeout_seconds: float = 120.0
    log_level: str = "INFO"
    langfuse_host: str = ""
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # Amortized GPU CapEx + OpEx Token Rates (USD per 1M tokens)
    trusted_input_cost_per_1m: float = 0.12
    trusted_output_cost_per_1m: float = 0.36
    external_input_cost_per_1m: float = 0.06
    external_output_cost_per_1m: float = 0.18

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


def calculate_request_cost_usd(
    tier: str,
    prompt_tokens: int,
    completion_tokens: int,
    settings: GatewaySettings | None = None,
) -> tuple[float, float, float]:
    """Calculate amortized GPU CapEx+OpEx cost (input, output, total) in USD."""
    cfg = settings or get_settings()
    if tier == "trusted":
        in_rate = cfg.trusted_input_cost_per_1m
        out_rate = cfg.trusted_output_cost_per_1m
    elif tier == "external":
        in_rate = cfg.external_input_cost_per_1m
        out_rate = cfg.external_output_cost_per_1m
    else:
        return 0.0, 0.0, 0.0

    safe_prompt = max(0, int(prompt_tokens))
    safe_completion = max(0, int(completion_tokens))
    input_cost = round((safe_prompt / 1_000_000.0) * in_rate, 8)
    output_cost = round((safe_completion / 1_000_000.0) * out_rate, 8)
    total_cost = round(input_cost + output_cost, 8)
    return input_cost, output_cost, total_cost
